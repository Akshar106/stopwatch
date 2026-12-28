"""Nightly check of yesterday's live forecasts: how far off were they, did the inputs change, were they fast?

The answer to every forecast arrives within the hour, so this measures real live error, not a proxy.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from stopwatch.platform.agencies import AgencyConfig
from stopwatch.platform.blobstore import BlobStore
from stopwatch.platform.duck import connect
from stopwatch.rollups.compact import arrivals_key

from . import registry
from .card import ModelCard
from .lake import fetch, fetch_all

PUBLISHED_DAYS = 60
RECENT_DAYS = 7

# Thresholds for the public status
DRIFT_LIMIT = 0.25  # population stability index; above 0.25 is conventionally a real shift
ERROR_GROWTH_LIMIT = 1.25  # live error vs the error measured before go-live
MIN_SCORED_PCT = 80.0
MAX_P95_AGE_S = 180  # from the MBTA's feed timestamp to the finished forecast

FORECAST_TYPES = {
    "service_date": "VARCHAR",
    "trip_id": "VARCHAR",
    "route_id": "VARCHAR",
    "stop_id": "VARCHAR",
    "model_version": "VARCHAR",
    "direction_id": "INTEGER",
    "stop_sequence": "INTEGER",
    "horizon_s": "INTEGER",
    "asof_ts": "BIGINT",
    "scored_at": "BIGINT",
    "route_type": "INTEGER",
    "sched_hour": "INTEGER",
    "iso_dow": "INTEGER",
    "sched_remaining_s": "INTEGER",
    "trip_last_delay_s": "INTEGER",
    "trip_last_obs_age_s": "INTEGER",
    "trip_stops_to_go": "INTEGER",
    "route_recent_delay_s": "DOUBLE",
    "route_recent_n": "INTEGER",
    "prev_vehicle_delay_s": "INTEGER",
    "prev_vehicle_age_s": "INTEGER",
    "hist_delay_s": "DOUBLE",
    "hist_stop_n": "INTEGER",
    "agency_delay_s": "INTEGER",
    "has_vehicle": "BOOLEAN",
    "forecast_delay_s": "DOUBLE",
}


def curated_forecasts_key(agency_id: str, d: date) -> str:
    return f"curated/forecasts/agency={agency_id}/service_date={d.isoformat()}/part-0.parquet"


def daily_report_key(agency_id: str, d: date) -> str:
    return f"reports/forecast/agency={agency_id}/service_date={d.isoformat()}.json"


def published_key(agency_id: str) -> str:
    return f"data/v1/forecast/{agency_id}.json"


def stability_index(expected: list[float], actual: list[float], floor: float = 1e-4) -> float:
    """Population stability index between two sets of shares: 0 = identical, above 0.25 = clearly different."""
    return sum(
        (a - e) * math.log(a / e)
        for e, a in ((max(e, floor), max(a, floor)) for e, a in zip(expected, actual, strict=True))
    )


def _drift(con: Any, reference: dict[str, dict[str, Any]]) -> dict[str, float]:
    out = {}
    for name, ref in reference.items():
        edges = ref["edges"]
        column = f"CAST({name} AS DOUBLE)"
        bucket = "CASE " + " ".join(f"WHEN {column} <= {e!r} THEN {i}" for i, e in enumerate(edges))
        bucket = f"{bucket} ELSE {len(edges)} END" if edges else "0"
        counts = dict(
            con.execute(
                f"SELECT CASE WHEN {name} IS NULL THEN -1 ELSE {bucket} END, count(*) FROM fc GROUP BY 1"
            ).fetchall()
        )
        total = sum(counts.values()) or 1
        shares = [counts.get(i, 0) / total for i in range(len(edges) + 1)]
        out[name] = round(stability_index([*ref["shares"], ref["null_share"]], [*shares, counts.get(-1, 0) / total]), 4)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


ERRORS_SQL = """
    count(*) AS n,
    round(avg(abs(forecast_delay_s - delay_s)), 2) AS mae_s,
    round(avg(abs(agency_delay_s - delay_s)), 2) AS agency_mae_s,
    round(avg(abs(coalesce(trip_last_delay_s, route_recent_delay_s, hist_delay_s, 0) - delay_s)), 2) AS simple_mae_s,
    round(100.0 * avg(CAST(abs(forecast_delay_s - delay_s) <= 60 AS INTEGER)), 1) AS within_60s_pct,
    round(100.0 * avg(CAST(abs(agency_delay_s - delay_s) <= 60 AS INTEGER)), 1) AS agency_within_60s_pct
"""


@dataclass(frozen=True)
class DayResult:
    service_date: date
    report: dict[str, Any] | None  # None: nothing was forecast that day


def evaluate_day(agency: AgencyConfig, lake: BlobStore, d: date, workdir: Path) -> DayResult:
    first = lake.list(f"forecasts/agency={agency.id}/dt={d.isoformat()}/")
    after = lake.list(f"forecasts/agency={agency.id}/dt={(d + timedelta(days=1)).isoformat()}/")
    if not first or not lake.list(arrivals_key(agency.id, d)):
        return DayResult(d, None)
    con = connect(workdir)
    files = ", ".join(f"'{p.as_posix()}'" for p in fetch_all(lake, first + after, workdir))
    columns = ", ".join(f"'{k}': '{v}'" for k, v in FORECAST_TYPES.items())
    con.execute(f"""
        CREATE TABLE fc AS SELECT * REPLACE (CAST(service_date AS DATE) AS service_date)
        FROM read_json([{files}], format='newline_delimited', compression='gzip', columns={{{columns}}})
        WHERE service_date = '{d.isoformat()}'
        QUALIFY row_number() OVER (PARTITION BY trip_id, stop_sequence, horizon_s ORDER BY asof_ts) = 1""")
    out = workdir / f"forecasts-{d.isoformat()}.parquet"
    con.execute(f"COPY fc TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd)")
    lake.put(curated_forecasts_key(agency.id, d), out.read_bytes(), content_type="application/vnd.apache.parquet")

    arrivals = fetch(lake, arrivals_key(agency.id, d), workdir)
    con.execute(f"""
        CREATE TABLE scored AS
        SELECT f.*, a.delay_s, a.method
        FROM fc f JOIN '{arrivals.as_posix()}' a USING (trip_id, stop_sequence)
        WHERE a.stop_status = 'served' AND a.delay_valid AND a.trip_status = 'scheduled'
          AND a.confidence IN ('high', 'medium') AND epoch(a.observed_at) > f.asof_ts""")

    def table(group: str | None = None, where: str = "true") -> list[dict[str, Any]]:
        select = f"{group} AS key, " if group else ""
        cur = con.execute(
            f"SELECT {select}{ERRORS_SQL} FROM scored WHERE {where}"
            + (f" GROUP BY {group} ORDER BY 1" if group else "")
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    ages = con.execute("SELECT count(*), median(scored_at - asof_ts), quantile_cont(scored_at - asof_ts, 0.95) FROM fc")
    made, age_p50, age_p95 = ages.fetchone() or (0, None, None)
    version_row = con.execute("SELECT mode(model_version) FROM fc").fetchone()
    version = version_row[0] if version_row else None
    logged = _count_logged(con, agency, lake, d, workdir)
    try:
        card: ModelCard | None = registry.load_card(lake, version) if version else None
    except registry.NoModelError:
        card = None
    drift = _drift(con, card.reference) if card else {}
    overall = table()[0]
    report = {
        "service_date": d.isoformat(),
        "model_version": version,
        **overall,
        "forecasts_made": int(made),
        "scored_pct": round(100.0 * made / logged, 1) if logged else None,
        "age_p50_s": round(age_p50) if age_p50 is not None else None,
        "age_p95_s": round(age_p95) if age_p95 is not None else None,
        "by_horizon": {str(r.pop("key")): r for r in table("horizon_s")},
        "by_mode": {str(r.pop("key")): r for r in table("route_type")},
        "seen_at_stop": table(where="method = 'vp_stopped'")[0],
        "drift": drift,
    }
    con.close()
    lake.put(daily_report_key(agency.id, d), json.dumps(report, indent=2).encode(), content_type="application/json")
    return DayResult(d, report)


def _count_logged(con: Any, agency: AgencyConfig, lake: BlobStore, d: date, workdir: Path) -> int:
    from .predictions import curated_predictions_key

    key = curated_predictions_key(agency.id, d)
    if not lake.list(key):
        return 0
    path = fetch(lake, key, workdir)
    row = con.execute(f"SELECT count(*) FROM '{path.as_posix()}' WHERE trip_status = 'scheduled'").fetchone()
    return int(row[0]) if row else 0


def _mean(days: list[dict[str, Any]], key: str) -> float | None:
    """Average over days weighted by the number of forecasts."""
    rows = [(r[key], r["n"]) for r in days if r.get(key) is not None and r["n"]]
    total = sum(n for _, n in rows)
    return round(sum(v * n for v, n in rows) / total, 2) if total else None


def problems(recent: list[dict[str, Any]], card: ModelCard | None) -> list[dict[str, str]]:
    """Plain-language findings, worst first. ``recent`` is the last week, oldest first."""
    out: list[dict[str, str]] = []
    if not recent:
        return out
    mae, simple = _mean(recent, "mae_s"), _mean(recent, "simple_mae_s")
    last = recent[-1]
    if mae is not None and simple is not None and mae > simple:
        out.append({"level": "problem", "text": "Forecasts are worse than assuming trips keep their current delay."})
    if card and card.test_mae_s and mae is not None and mae > ERROR_GROWTH_LIMIT * card.test_mae_s:
        growth = round(100 * (mae / card.test_mae_s - 1))
        out.append({"level": "watch", "text": f"Live error is {growth}% higher than it was before go-live."})
    shifted = [k for k, v in last["drift"].items() if v > DRIFT_LIMIT and k not in ("iso_dow", "sched_hour")]
    if shifted:
        count = f"{len(shifted)} of the model's inputs look" if len(shifted) > 1 else "1 of the model's inputs looks"
        out.append({"level": "watch", "text": f"{count} different from the training data."})
    if last["scored_pct"] is not None and last["scored_pct"] < MIN_SCORED_PCT and not (card and card.needs_trip_state):
        out.append({"level": "watch", "text": f"Only {last['scored_pct']}% of expected forecasts were made."})
    if last["age_p95_s"] is not None and last["age_p95_s"] > MAX_P95_AGE_S:
        out.append({"level": "watch", "text": f"1 in 20 forecasts took longer than {last['age_p95_s']} s to make."})
    return out


def publish(agency: AgencyConfig, lake: BlobStore, site: BlobStore, end: date) -> dict[str, Any] | None:
    """Rebuild the public page's data from the stored daily reports."""
    days = []
    for i in range(PUBLISHED_DAYS - 1, -1, -1):
        blob = lake.get(daily_report_key(agency.id, end - timedelta(days=i)))
        if blob:
            days.append(json.loads(blob.data))
    if not days:
        return None
    since = (end - timedelta(days=RECENT_DAYS - 1)).isoformat()
    recent = [r for r in days if r["service_date"] >= since]
    live = registry.current(lake)
    card = registry.load_card(lake, live.version) if live else None
    findings = problems(recent, card)
    level = "problem" if any(f["level"] == "problem" for f in findings) else "watch" if findings else "ok"
    doc = {
        "schema_version": 1,
        "agency_id": agency.id,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "status": level,
        "findings": findings,
        "model": {
            "version": card.version,
            "kind": card.kind,
            "uses_agency_forecast": card.variant == "with_agency",
            "trained_through": card.train_days[-1],
            "live_since": live.promoted_at,
            "test_mae_s": card.test_mae_s,
        }
        if live and card
        else None,
        "recent": {
            "days": len(recent),
            "n": sum(r["n"] for r in recent),
            **{k: _mean(recent, k) for k in _HEADLINE},
            "by_horizon": {
                h: {k: _mean([r["by_horizon"][h] for r in recent if h in r["by_horizon"]], k) for k in _HEADLINE}
                for h in sorted({h for r in recent for h in r["by_horizon"]}, key=int)
            },
        },
        "days": [
            {
                **{k: r[k] for k in ("service_date", "model_version", "n", *_HEADLINE, "scored_pct", "age_p95_s")},
                "max_drift": max(r["drift"].values(), default=None),
            }
            for r in days
        ],
        "drift": days[-1]["drift"],
        "drift_limit": DRIFT_LIMIT,
    }
    site.put(
        published_key(agency.id),
        json.dumps(doc, separators=(",", ":")).encode(),
        content_type="application/json",
        cache_control="public, max-age=300",
    )
    return doc


_HEADLINE = ("mae_s", "agency_mae_s", "simple_mae_s", "within_60s_pct", "agency_within_60s_pct")
