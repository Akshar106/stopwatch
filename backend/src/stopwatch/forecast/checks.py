"""Checks a day of training rows must pass before it is published."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from stopwatch.core.inference import HORIZONS_S
from stopwatch.platform.duck import connect

MIN_ROWS = 1000
MAX_ABS_LABEL_S = 2 * 3600
# Logged rows include trips that have not left yet: 69% on the first real evening (2026-12-28). This check is
# for a broken join between predictions and arrivals, which would leave close to 100% empty.
MAX_TRIP_STATE_NULL_PCT = 85.0


@dataclass
class CheckReport:
    service_date: str
    source: str
    rows: int
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks.values())

    @property
    def failed(self) -> list[str]:
        return [k for k, c in self.checks.items() if not c["ok"]]


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 2) if whole else 0.0


def check_features(path: Path, d: date, source: str, workdir: Path, *, min_rows: int = MIN_ROWS) -> CheckReport:
    con = connect(workdir)
    src = f"'{path.as_posix()}'"
    row = con.execute(f"""
        SELECT count(*),
               count(*) - count(DISTINCT (trip_id, stop_sequence, horizon_s)),
               count(*) FILTER (WHERE label_observed_at <= asof_ts),
               count(*) FILTER (WHERE trip_obs_at > asof_ts OR route_obs_at > asof_ts OR prev_vehicle_obs_at > asof_ts),
               count(*) FILTER (WHERE label_delay_s IS NULL OR route_type IS NULL OR sched_remaining_s IS NULL),
               count(*) FILTER (WHERE abs(label_delay_s) > {MAX_ABS_LABEL_S}),
               count(*) FILTER (WHERE trip_last_delay_s IS NULL),
               count(*) FILTER (WHERE service_date <> DATE '{d.isoformat()}'),
               count(*) FILTER (WHERE agency_delay_s IS NULL)
        FROM {src}""").fetchone()
    horizons = dict(con.execute(f"SELECT horizon_s, count(*) FROM {src} GROUP BY 1").fetchall())
    con.close()
    assert row is not None
    n, dupes, seen_label, future, nulls, wild, no_trip, wrong_day, no_agency = (int(v) for v in row)
    report = CheckReport(d.isoformat(), source, n)

    def add(name: str, value: Any, ok: bool, **extra: Any) -> None:
        report.checks[name] = {"value": value, "ok": ok, **extra}

    add("row_count", n, n >= min_rows, min=min_rows)
    add("unique_rows", dupes, dupes == 0)
    add("label_not_yet_known", seen_label, seen_label == 0)
    add("features_from_the_past", future, future == 0)
    add("required_values", nulls, nulls == 0)
    add("label_range", wild, wild == 0, max_abs_s=MAX_ABS_LABEL_S)
    add("service_date", wrong_day, wrong_day == 0)
    add("every_horizon", horizons, all(horizons.get(h, 0) > 0 for h in HORIZONS_S))
    pct = _pct(no_trip, n)
    add("trip_state_known", pct, pct <= MAX_TRIP_STATE_NULL_PCT, max_null_pct=MAX_TRIP_STATE_NULL_PCT)
    if source == "logged":
        add("agency_forecast_present", no_agency, no_agency == 0)
    return report
