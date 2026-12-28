"""Training rows: checked against a slow, obvious Python version, and against deliberate leaks."""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import mean, median

import duckdb
import pytest

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.core.gtfs import service_day_reference
from stopwatch.core.inference import HORIZONS_S
from stopwatch.forecast.checks import check_features
from stopwatch.forecast.features import (
    BACKFILL_TOLERANCE_S,
    ROUTE_WINDOW_S,
    MissingInputError,
    build_day,
    features_key,
)
from stopwatch.forecast.predictions import curated_predictions_key
from stopwatch.jobs.build_features import report_key, run
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.blobstore import BlobStore
from stopwatch.rollups.compact import arrivals_key
from tests.pipeline_helpers import make_lake

MBTA = get_agency("mbta")
D = date(2026, 10, 21)  # a Wednesday
ROUTES = [("1", 0), ("1", 1), ("39", 0)]
Row = dict


def simulate_day(d: date, seed: int, trips_per_route: int = 14, stops: int = 16) -> list[Row]:
    """A small, noisy service day with everything the real data has: gaps, low confidence, added trips."""
    rng = random.Random(seed)
    ref = int(service_day_reference(d, "America/New_York").timestamp())
    rows = []
    for route, direction in ROUTES:
        for n in range(trips_per_route):
            start = 7 * 3600 + n * 600
            delay = rng.randint(-60, 300)
            added = rng.random() < 0.05
            for seq in range(1, stops + 1):
                delay += rng.randint(-40, 70)
                if rng.random() < 0.04:
                    continue  # skipped or missed
                sched_s = start + seq * 150
                arrived = ref + sched_s + delay
                rows.append(
                    {
                        "service_date": d,
                        "trip_id": f"{d:%m%d}-{route}-{direction}-{n}",
                        "route_id": route,
                        "direction_id": direction,
                        "stop_id": f"{route}-{direction}-{seq}",
                        "stop_sequence": seq,
                        "vehicle_id": f"v{n}",
                        "sched_s": None if added else sched_s,
                        "scheduled_arrival": None if added else datetime.fromtimestamp(ref + sched_s, UTC),
                        "est_arrival": datetime.fromtimestamp(arrived, UTC),
                        "delay_s": None if added else delay,
                        "delay_valid": None if added else True,
                        "method": "last_prediction",
                        "confidence": rng.choices(["high", "medium", "low"], [8, 2, 1])[0],
                        "stop_status": "served",
                        "trip_status": "added" if added else "scheduled",
                        # we find out at the next one-minute tick
                        "observed_at": datetime.fromtimestamp((arrived // 60 + 1) * 60, UTC),
                    }
                )
    return rows


ARRIVAL_TYPES = {
    "service_date": "DATE",
    "direction_id": "INTEGER",
    "stop_sequence": "INTEGER",
    "sched_s": "INTEGER",
    "delay_s": "INTEGER",
    "delay_valid": "BOOLEAN",
    "scheduled_arrival": "TIMESTAMPTZ",
    "est_arrival": "TIMESTAMPTZ",
    "observed_at": "TIMESTAMPTZ",
}
PREDICTION_TYPES = {
    "stop_sequence": "INTEGER",
    "horizon_s": "INTEGER",
    "predicted_at": "BIGINT",
    "predicted_arrival": "BIGINT",
}


def put_parquet(lake: BlobStore, key: str, rows: list[Row], types: dict[str, str], tmp: Path) -> None:
    con = duckdb.connect()
    src = tmp / "put.jsonl"
    src.write_text("\n".join(json.dumps(r, default=lambda v: v.isoformat()) for r in rows))
    cols = ", ".join(f"'{c}': '{types.get(c, 'VARCHAR')}'" for c in rows[0])
    con.execute(f"CREATE TABLE t AS SELECT * FROM read_json('{src}', format='newline_delimited', columns={{{cols}}})")
    out = tmp / "put.parquet"
    con.execute(f"COPY t TO '{out}' (FORMAT parquet)")
    lake.put(key, out.read_bytes())


def prediction_log(rows: list[Row], seed: int) -> list[Row]:
    """Agency predictions near each horizon, wrong by a few minutes."""
    rng = random.Random(seed)
    out = []
    for r in rows:
        for h in HORIZONS_S:
            seen = int(r["est_arrival"].timestamp()) - h + rng.randint(-240, 240)
            out.append(
                {
                    "trip_id": r["trip_id"],
                    "stop_sequence": r["stop_sequence"],
                    "horizon_s": h,
                    "predicted_at": seen,
                    "predicted_arrival": seen + h - rng.randint(0, 59),
                    "vehicle_id": rng.choice(["v1", None]),
                    "trip_status": r["trip_status"],
                }
            )
    return out


@pytest.fixture
def world(tmp_path: Path) -> dict:
    lake, _ = make_lake(tmp_path)
    days = {D - timedelta(days=i): simulate_day(D - timedelta(days=i), seed=i) for i in range(4)}
    for d, rows in days.items():
        put_parquet(lake, arrivals_key("mbta", d), rows, ARRIVAL_TYPES, tmp_path)
    preds = prediction_log(days[D], seed=9)
    put_parquet(lake, curated_predictions_key("mbta", D), preds, PREDICTION_TYPES, tmp_path)
    return {"lake": lake, "days": days, "preds": preds, "catalog": ScheduleCatalog(lake, "mbta"), "tmp": tmp_path}


def ts(v: datetime | None) -> int | None:
    return None if v is None else int(v.timestamp())


def expected_rows(world: dict, source: str) -> dict[tuple, Row]:
    """The same definitions as features.py, written as plain loops over what was known at ``asof_ts``."""
    today = [r for r in world["days"][D] if r["trip_status"] == "scheduled"]
    by_visit = {(r["trip_id"], r["stop_sequence"]): r for r in today}
    past = [
        r
        for d, rows in world["days"].items()
        if d < D and d.weekday() < 5  # D is a weekday, and weekdays are compared with weekdays
        for r in rows
        if r["trip_status"] == "scheduled" and r["confidence"] != "low"
    ]
    moments: list[tuple[str, int, int, int, int | None]] = []
    if source == "logged":
        moments = [
            (p["trip_id"], p["stop_sequence"], p["horizon_s"], p["predicted_at"], p["predicted_arrival"])
            for p in world["preds"]
        ]
    else:
        for r in today:
            for h in HORIZONS_S:
                for t in sorted({ts(u["observed_at"]) for u in today if u["trip_id"] == r["trip_id"]}):
                    latest = max(
                        (u for u in today if u["trip_id"] == r["trip_id"] and ts(u["observed_at"]) == t),
                        key=lambda u: u["stop_sequence"],
                    )
                    if latest["stop_sequence"] >= r["stop_sequence"]:
                        continue
                    lead = ts(r["scheduled_arrival"]) + latest["delay_s"] - t  # type: ignore[operator]
                    if lead <= h:
                        if lead > h - BACKFILL_TOLERANCE_S:
                            moments.append((r["trip_id"], r["stop_sequence"], h, t, None))
                        break
    out = {}
    for trip, seq, h, asof_ts, agency in moments:
        r = by_visit.get((trip, seq))
        if r is None or r["confidence"] == "low" or ts(r["observed_at"]) <= asof_ts:  # type: ignore[operator]
            continue
        known = [u for u in today if ts(u["observed_at"]) <= asof_ts]  # type: ignore[operator]
        route = [u for u in known if (u["route_id"], u["direction_id"]) == (r["route_id"], r["direction_id"])]
        mine = sorted((u for u in known if u["trip_id"] == trip), key=lambda u: (u["observed_at"], u["stop_sequence"]))
        recent = [u["delay_s"] for u in route if ts(u["observed_at"]) > asof_ts - ROUTE_WINDOW_S]  # type: ignore[operator]
        ahead = sorted(
            (u for u in route if u["stop_id"] == r["stop_id"]), key=lambda u: (u["observed_at"], u["est_arrival"])
        )
        normal = [
            u["delay_s"] for u in past if u["stop_id"] == r["stop_id"] and u["sched_s"] // 3600 == r["sched_s"] // 3600
        ]
        out[(trip, seq, h)] = {
            "asof_ts": asof_ts,
            "trip_last_delay_s": mine[-1]["delay_s"] if mine else None,
            "trip_stops_to_go": seq - mine[-1]["stop_sequence"] if mine else None,
            "route_recent_n": len(recent),
            "route_recent_delay_s": pytest.approx(mean(recent)) if recent else None,
            "prev_vehicle_delay_s": ahead[-1]["delay_s"] if ahead else None,
            "prev_vehicle_age_s": asof_ts - ts(ahead[-1]["observed_at"]) if ahead else None,  # type: ignore[operator]
            "hist_stop_n": len(normal),
            "sched_remaining_s": ts(r["scheduled_arrival"]) - asof_ts,  # type: ignore[operator]
            "agency_delay_s": None if agency is None else agency - ts(r["scheduled_arrival"]),  # type: ignore[operator]
            "label_delay_s": r["delay_s"],
            "label_remaining_s": ts(r["est_arrival"]) - asof_ts,  # type: ignore[operator]
        } | ({"hist_delay_s": median(normal)} if normal else {})
    return out


def read(path: Path) -> list[Row]:
    con = duckdb.connect()
    cur = con.execute(f"SELECT * FROM '{path}'")
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


@pytest.mark.parametrize("source", ["logged", "backfill"])
def test_every_value_matches_a_plain_python_version(world: dict, source: str) -> None:
    build = build_day(MBTA, world["lake"], world["catalog"], D, source, world["tmp"] / "w")  # type: ignore[arg-type]
    got = {(r["trip_id"], r["stop_sequence"], r["horizon_s"]): r for r in read(build.path)}
    want = expected_rows(world, source)
    assert len(want) > 300 and build.rows == len(got) and build.history_days == 3
    assert got.keys() == want.keys()
    for key, expected in want.items():
        assert {k: got[key][k] for k in expected} == expected, key


@pytest.mark.parametrize("source", ["logged", "backfill"])
def test_changing_the_future_does_not_change_the_features(world: dict, source: str) -> None:
    """Rewrite everything observed after 08:30 and rebuild: rows asked for before then must not move."""
    lake, tmp = world["lake"], world["tmp"]
    cutoff = int(service_day_reference(D, "America/New_York").timestamp()) + int(8.5 * 3600)
    model_inputs = lambda r: {k: v for k, v in r.items() if not k.startswith("label_")}  # noqa: E731

    def early() -> dict[tuple, Row]:
        build = build_day(MBTA, lake, world["catalog"], D, source, tmp / "w")  # type: ignore[arg-type]
        return {
            (r["trip_id"], r["stop_sequence"], r["horizon_s"]): model_inputs(r)
            for r in read(build.path)
            if r["asof_ts"] <= cutoff
        }

    before = early()
    changed = []
    for r in world["days"][D]:
        c = dict(r)
        if ts(r["observed_at"]) > cutoff and r["delay_s"] is not None:  # type: ignore[operator]
            c["delay_s"] += 900
            c["est_arrival"] += timedelta(seconds=900)
            c["observed_at"] += timedelta(seconds=900)
        changed.append(c)
    put_parquet(lake, arrivals_key("mbta", D), changed, ARRIVAL_TYPES, tmp)
    assert len(before) > 100
    assert early() == before


def _tamper(path: Path, assignment: str, out: Path) -> Path:
    con = duckdb.connect()
    con.execute(f"COPY (SELECT * REPLACE ({assignment}) FROM '{path}') TO '{out}' (FORMAT parquet)")
    return out


@pytest.mark.parametrize(
    ("assignment", "check"),
    [
        ("label_observed_at - 7200 AS label_observed_at", "label_not_yet_known"),
        ("prev_vehicle_obs_at + 7200 AS prev_vehicle_obs_at", "features_from_the_past"),
        ("1 AS stop_sequence", "unique_rows"),
        ("600 AS horizon_s", "every_horizon"),
        ("CAST(NULL AS INTEGER) AS agency_delay_s", "agency_forecast_present"),
        ("9000 AS label_delay_s", "label_range"),
    ],
)
def test_checks_catch_bad_rows(world: dict, assignment: str, check: str) -> None:
    tmp = world["tmp"]
    build = build_day(MBTA, world["lake"], world["catalog"], D, "logged", tmp / "w")
    assert check_features(build.path, D, "logged", tmp / "c", min_rows=100).failed == []
    bad = _tamper(build.path, assignment, tmp / "bad.parquet")
    assert check in check_features(bad, D, "logged", tmp / "c", min_rows=100).failed


def test_job_publishes_good_days_reports_bad_ones_and_skips_missing(world: dict) -> None:
    lake = world["lake"]
    ok = run(lake, "mbta", D - timedelta(days=5), D, "backfill", world["tmp"] / "job", min_rows=100)
    assert list(ok["published"]) == [(D - timedelta(days=i)).isoformat() for i in (3, 2, 1, 0)]
    assert ok["skipped"] == ["2026-10-16", "2026-10-17"] and ok["failed"] == {}
    assert lake.get(features_key("mbta", "backfill", D)) is not None

    bad = run(lake, "mbta", D, D, "logged", world["tmp"] / "job", min_rows=10**6)
    assert bad["failed"] == {D.isoformat(): ["row_count"]}
    assert lake.get(features_key("mbta", "logged", D)) is None
    assert lake.get(report_key("mbta", "logged", D)) is not None


def test_logged_source_needs_a_prediction_log(world: dict) -> None:
    with pytest.raises(MissingInputError, match="no prediction log"):
        build_day(MBTA, world["lake"], world["catalog"], D - timedelta(days=1), "logged", world["tmp"] / "w")
