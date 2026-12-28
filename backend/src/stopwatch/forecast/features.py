"""Point-in-time training rows for the delay model: one Parquet file per service day.

Each row is a *forecast moment*: a trip, a stop it has yet to reach, and the time ``asof_ts`` at which we
would have been asked "when will it get there?". Every feature uses only what had been **observed** by
``asof_ts``. That is ``observed_at`` (when our collector learned of an arrival), not ``est_arrival`` (when it
happened): the two differ by up to a minute, and using the second one leaks the future.

Two ways of choosing forecast moments, one feature definition:

* ``logged``   the agency's own prediction reached 10/20/30 minutes (curated/predictions). These rows carry
               the agency's prediction, so they are the ones that can answer "do we beat the MBTA?".
* ``backfill`` for days before the prediction log existed. When a trip serves a stop, assume it keeps its
               current delay; the moment that puts a later stop 10/20/30 minutes away is the forecast moment.
               No agency columns. Only covers trips already under way.

Neither rule looks at the actual arrival, so the choice of rows does not leak the label.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.core.inference import HORIZONS_S
from stopwatch.platform.agencies import AgencyConfig
from stopwatch.platform.blobstore import BlobStore
from stopwatch.platform.duck import connect
from stopwatch.rollups.compact import arrivals_key

from .lake import fetch, fetch_all
from .predictions import curated_predictions_key

FEATURE_VERSION = "v1"
HISTORY_DAYS = 14  # service days before the row's own day used for "what is normal here"
ROUTE_WINDOW_S = 1800  # how far back "current conditions on this route" looks
BACKFILL_TOLERANCE_S = 180  # stops are up to a few minutes apart, so crossings are coarser than the feed's

Source = Literal["logged", "backfill"]
DAY_TYPE_SQL = "CASE dayofweek({col}) WHEN 0 THEN 'sun' WHEN 6 THEN 'sat' ELSE 'wkd' END"


class MissingInputError(RuntimeError):
    pass


def features_key(agency_id: str, source: Source, d: date) -> str:
    return (
        f"features/delay/{FEATURE_VERSION}/source={source}/agency={agency_id}"
        f"/service_date={d.isoformat()}/part-0.parquet"
    )


def available_days(lake: BlobStore, agency_id: str, source: Source) -> list[date]:
    prefix = features_key(agency_id, source, date.min).split("service_date=")[0]
    found = (re.search(r"service_date=(\d{4}-\d{2}-\d{2})/", k) for k in lake.list(prefix))
    return sorted(date.fromisoformat(m.group(1)) for m in found if m)


@dataclass(frozen=True)
class FeatureBuild:
    service_date: date
    source: Source
    path: Path
    rows: int
    anchors: int  # forecast moments before joining to an actual arrival
    history_days: int  # earlier days that were available (0 on the first day of collection)


def _load_day(con: Any, path: Path) -> None:
    """Served stops of the day. ``arr`` keeps everything observed; labels are filtered later."""
    con.execute(f"""
        CREATE TABLE arr AS
        SELECT trip_id, route_id, direction_id, stop_id, stop_sequence, sched_s, confidence, method, delay_s,
               delay_valid AND trip_status = 'scheduled' AND sched_s IS NOT NULL AS usable,
               CAST(epoch(scheduled_arrival) AS BIGINT) AS sched_at,
               CAST(epoch(est_arrival) AS BIGINT) AS arrived_at,
               CAST(epoch(observed_at) AS BIGINT) AS observed_at
        FROM '{path.as_posix()}' WHERE stop_status = 'served'""")
    # The furthest stop a trip was known to have reached, at each moment we learned something about it.
    con.execute("""
        CREATE TABLE progress AS
        SELECT trip_id, observed_at, max(stop_sequence) AS last_seq, arg_max(delay_s, stop_sequence) AS last_delay_s
        FROM arr WHERE usable GROUP BY trip_id, observed_at""")


def _anchors_logged(con: Any, path: Path) -> None:
    con.execute(f"""
        CREATE TABLE anchors AS
        SELECT trip_id, stop_sequence, horizon_s, predicted_at AS asof_ts, predicted_arrival AS agency_arrival,
               vehicle_id IS NOT NULL AS has_vehicle
        FROM '{path.as_posix()}' WHERE trip_status = 'scheduled'""")


def _anchors_backfill(con: Any) -> None:
    horizons = ", ".join(f"({h})" for h in HORIZONS_S)
    con.execute(f"""
        CREATE TABLE anchors AS
        WITH leads AS (
          SELECT a.trip_id, a.stop_sequence, h.horizon_s, p.observed_at AS asof_ts,
                 a.sched_at + p.last_delay_s - p.observed_at AS lead_s
          FROM progress p
          JOIN arr a ON a.trip_id = p.trip_id AND a.stop_sequence > p.last_seq AND a.usable
          CROSS JOIN (VALUES {horizons}) h(horizon_s)
          WHERE a.sched_at + p.last_delay_s - p.observed_at <= h.horizon_s),
        first_below AS (
          SELECT trip_id, stop_sequence, horizon_s, min(asof_ts) AS asof_ts, arg_min(lead_s, asof_ts) AS lead_s
          FROM leads GROUP BY trip_id, stop_sequence, horizon_s)
        SELECT trip_id, stop_sequence, horizon_s, asof_ts, CAST(NULL AS BIGINT) AS agency_arrival,
               true AS has_vehicle
        FROM first_below WHERE lead_s > horizon_s - {BACKFILL_TOLERANCE_S}""")


def _load_history(con: Any, paths: list[Path]) -> None:
    """Typical delay on earlier days, by stop and hour, and by route and hour as the fallback."""
    if paths:
        files = ", ".join(f"'{p.as_posix()}'" for p in paths)
        con.execute(f"""
            CREATE TABLE past AS
            SELECT service_date, route_id, direction_id, stop_id, delay_s, CAST(sched_s // 3600 AS INTEGER) AS hour,
                   {DAY_TYPE_SQL.format(col="service_date")} AS day_type
            FROM read_parquet([{files}])
            WHERE stop_status = 'served' AND delay_valid AND trip_status = 'scheduled' AND sched_s IS NOT NULL
              AND confidence IN ('high', 'medium')""")
    else:
        con.execute("""CREATE TABLE past (service_date DATE, route_id VARCHAR, direction_id INTEGER, stop_id VARCHAR,
                       delay_s INTEGER, hour INTEGER, day_type VARCHAR)""")
    con.execute("""
        CREATE TABLE hist_stop AS SELECT route_id, direction_id, stop_id, day_type, hour,
               median(delay_s) AS med, count(*) AS n FROM past GROUP BY ALL""")
    con.execute("""
        CREATE TABLE hist_route AS SELECT route_id, direction_id, day_type, hour,
               median(delay_s) AS med, count(*) AS n FROM past GROUP BY ALL""")


def history_key(agency_id: str, d: date, table: str) -> str:
    return f"features/delay/{FEATURE_VERSION}/history/agency={agency_id}/service_date={d.isoformat()}/{table}.parquet"


def _history_files(lake: BlobStore, agency_id: str, d: date, workdir: Path) -> list[Path]:
    available = set(lake.list(f"curated/arrivals/agency={agency_id}/"))
    keys = [arrivals_key(agency_id, d - timedelta(days=i)) for i in range(1, HISTORY_DAYS + 1)]
    return fetch_all(lake, [k for k in keys if k in available], workdir)


def write_history(agency: AgencyConfig, lake: BlobStore, d: date, workdir: Path) -> int:
    """Publish what "normal" means for service day ``d``, for live scoring. Same tables as training."""
    files = _history_files(lake, agency.id, d, workdir)
    con = connect(workdir)
    _load_history(con, files)
    for table in ("stop", "route"):
        out = workdir / f"history-{table}.parquet"
        con.execute(f"COPY hist_{table} TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd)")
        lake.put(history_key(agency.id, d, table), out.read_bytes(), content_type="application/vnd.apache.parquet")
    con.close()
    return len(files)


def _build_table(con: Any, d: date, source: Source, routes: Path) -> None:
    # Running totals make "mean delay on this route over the last 30 minutes" two lookups per row.
    con.execute("""
        CREATE TABLE route_totals AS
        SELECT route_id, direction_id, observed_at,
               sum(sum(delay_s)) OVER w AS cum_delay, sum(count(*)) OVER w AS cum_n
        FROM arr WHERE usable GROUP BY route_id, direction_id, observed_at
        WINDOW w AS (PARTITION BY route_id, direction_id ORDER BY observed_at)""")
    con.execute("""
        CREATE TABLE stop_log AS
        SELECT route_id, direction_id, stop_id, observed_at, arg_max(delay_s, arrived_at) AS delay_s
        FROM arr WHERE usable GROUP BY ALL""")
    con.execute(f"""
        CREATE TABLE features AS
        WITH labelled AS (
          SELECT DATE '{d.isoformat()}' AS service_date, '{source}' AS source,
                 x.trip_id, a.route_id, a.direction_id, a.stop_id, x.stop_sequence, x.horizon_s, x.asof_ts,
                 x.agency_arrival, x.has_vehicle, a.sched_s, a.sched_at,
                 a.delay_s AS label_delay_s, a.arrived_at AS label_arrived_at,
                 a.observed_at AS label_observed_at, a.confidence AS label_confidence, a.method AS label_method
          FROM anchors x JOIN arr a USING (trip_id, stop_sequence)
          WHERE a.usable AND a.confidence IN ('high', 'medium') AND a.observed_at > x.asof_ts),
        with_trip AS (
          SELECT l.*, p.last_seq, p.last_delay_s, p.observed_at AS trip_obs_at
          FROM labelled l ASOF LEFT JOIN progress p ON p.trip_id = l.trip_id AND p.observed_at <= l.asof_ts),
        with_route AS (
          SELECT t.*, n.cum_n AS n1, n.cum_delay AS s1, n.observed_at AS route_obs_at
          FROM with_trip t ASOF LEFT JOIN route_totals n
            ON n.route_id = t.route_id AND n.direction_id = t.direction_id AND n.observed_at <= t.asof_ts),
        with_route_start AS (
          SELECT t.*, o.cum_n AS n0, o.cum_delay AS s0
          FROM with_route t ASOF LEFT JOIN route_totals o
            ON o.route_id = t.route_id AND o.direction_id = t.direction_id
           AND o.observed_at <= t.asof_ts - {ROUTE_WINDOW_S}),
        with_prev AS (
          SELECT t.*, s.delay_s AS prev_vehicle_delay_s, s.observed_at AS prev_vehicle_obs_at
          FROM with_route_start t ASOF LEFT JOIN stop_log s
            ON s.route_id = t.route_id AND s.direction_id = t.direction_id AND s.stop_id = t.stop_id
           AND s.observed_at <= t.asof_ts)
        SELECT f.service_date, f.source, f.trip_id, f.route_id, f.direction_id, f.stop_id, f.stop_sequence,
               f.horizon_s, f.asof_ts,
               -- schedule and calendar
               r.route_type, CAST(f.sched_s // 3600 AS INTEGER) AS sched_hour,
               CAST(isodow(f.service_date) AS INTEGER) AS iso_dow,
               CAST(f.sched_at - f.asof_ts AS INTEGER) AS sched_remaining_s,
               -- this trip so far
               f.last_delay_s AS trip_last_delay_s,
               CAST(f.asof_ts - f.trip_obs_at AS INTEGER) AS trip_last_obs_age_s,
               f.stop_sequence - f.last_seq AS trip_stops_to_go,
               -- the route right now
               CAST(coalesce(f.n1, 0) - coalesce(f.n0, 0) AS INTEGER) AS route_recent_n,
               CASE WHEN coalesce(f.n1, 0) > coalesce(f.n0, 0)
                    THEN (f.s1 - coalesce(f.s0, 0)) / (f.n1 - coalesce(f.n0, 0)) END AS route_recent_delay_s,
               -- the vehicle ahead at this stop
               f.prev_vehicle_delay_s,
               CAST(f.asof_ts - f.prev_vehicle_obs_at AS INTEGER) AS prev_vehicle_age_s,
               -- what is normal here, from earlier days only
               coalesce(hs.med, hr.med) AS hist_delay_s, CAST(coalesce(hs.n, 0) AS INTEGER) AS hist_stop_n,
               -- the agency's own forecast (null for backfill)
               CAST(f.agency_arrival - f.sched_at AS INTEGER) AS agency_delay_s, f.has_vehicle,
               -- labels
               f.label_delay_s, CAST(f.label_arrived_at - f.asof_ts AS INTEGER) AS label_remaining_s,
               f.label_confidence, f.label_method,
               -- audit columns for the leakage check; never model inputs
               f.label_observed_at, f.trip_obs_at, f.route_obs_at, f.prev_vehicle_obs_at
        FROM with_prev f
        LEFT JOIN '{routes.as_posix()}' r ON r.route_id = f.route_id
        LEFT JOIN hist_stop hs ON hs.route_id = f.route_id AND hs.direction_id = f.direction_id
          AND hs.stop_id = f.stop_id AND hs.hour = f.sched_s // 3600
          AND hs.day_type = {DAY_TYPE_SQL.format(col="f.service_date")}
        LEFT JOIN hist_route hr ON hr.route_id = f.route_id AND hr.direction_id = f.direction_id
          AND hr.hour = f.sched_s // 3600 AND hr.day_type = {DAY_TYPE_SQL.format(col="f.service_date")}""")


def build_day(
    agency: AgencyConfig, lake: BlobStore, catalog: ScheduleCatalog, d: date, source: Source, workdir: Path
) -> FeatureBuild:
    """Build one day's rows into ``workdir``. Publishing is separate so a failed check publishes nothing."""
    available = set(lake.list(f"curated/arrivals/agency={agency.id}/"))
    if arrivals_key(agency.id, d) not in available:
        raise MissingInputError(f"no curated arrivals for {d}; run the daily rollup first")
    if source == "logged" and not lake.list(curated_predictions_key(agency.id, d)):
        raise MissingInputError(f"no prediction log for {d}; use source=backfill")

    history = _history_files(lake, agency.id, d, workdir)

    con = connect(workdir)
    _load_day(con, fetch(lake, arrivals_key(agency.id, d), workdir))
    if source == "logged":
        _anchors_logged(con, fetch(lake, curated_predictions_key(agency.id, d), workdir))
    else:
        _anchors_backfill(con)
    _load_history(con, history)
    _build_table(con, d, source, catalog.table_path(catalog.version_for(d), "routes", workdir))

    out = workdir / f"features-{source}-{d.isoformat()}.parquet"
    con.execute(f"""COPY (SELECT * FROM features ORDER BY route_id, trip_id, stop_sequence, horizon_s)
                    TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd)""")
    counts = con.execute("SELECT (SELECT count(*) FROM features), (SELECT count(*) FROM anchors)").fetchone()
    con.close()
    assert counts is not None
    return FeatureBuild(d, source, out, int(counts[0]), int(counts[1]), len(history))
