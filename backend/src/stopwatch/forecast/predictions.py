"""Compact the per-minute prediction log into one Parquet file per service day.

Keeps one row per (trip, stop_sequence, horizon): the earliest capture, which is the first moment a rider
would have seen that lead time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.platform.agencies import AgencyConfig
from stopwatch.platform.blobstore import BlobStore
from stopwatch.platform.duck import connect

from .lake import fetch_all

PREDICTION_COLUMNS = {
    "service_date": "VARCHAR",
    "trip_id": "VARCHAR",
    "route_id": "VARCHAR",
    "direction_id": "INTEGER",
    "trip_status": "VARCHAR",
    "stop_id": "VARCHAR",
    "stop_sequence": "INTEGER",
    "vehicle_id": "VARCHAR",
    "horizon_s": "INTEGER",
    "predicted_at": "BIGINT",
    "predicted_arrival": "BIGINT",
    "next_stop_sequence": "INTEGER",
}


def curated_predictions_key(agency_id: str, d: date) -> str:
    return f"curated/predictions/agency={agency_id}/service_date={d.isoformat()}/part-0.parquet"


@dataclass(frozen=True)
class PredictionCompactResult:
    service_date: date
    log_files: int
    rows: int
    written: bool


def compact_predictions(
    agency: AgencyConfig, lake: BlobStore, catalog: ScheduleCatalog, service_date: date, workdir: Path
) -> PredictionCompactResult:
    """Idempotent. Writes nothing when the day's own log is missing, so re-running an old date after the
    raw log has expired can never replace a complete file with a partial one."""
    d = service_date
    first_day = lake.list(f"predictions/agency={agency.id}/dt={d.isoformat()}/")
    # A service day runs past midnight UTC (and past local midnight), so it also needs the next UTC day.
    next_day = lake.list(f"predictions/agency={agency.id}/dt={(d + timedelta(days=1)).isoformat()}/")
    if not first_day:
        return PredictionCompactResult(d, 0, 0, written=False)
    files = fetch_all(lake, first_day + next_day, workdir)

    con = connect(workdir)
    routes = catalog.table_path(catalog.version_for(d), "routes", workdir).as_posix()
    cols = ", ".join(f"'{k}': '{v}'" for k, v in PREDICTION_COLUMNS.items())
    file_list = ", ".join(f"'{p.as_posix()}'" for p in files)
    con.execute(f"""
        CREATE TABLE preds AS
        SELECT * REPLACE (CAST(service_date AS DATE) AS service_date)
        FROM read_json([{file_list}], format='newline_delimited', compression='gzip', columns={{{cols}}})
        WHERE service_date = '{d.isoformat()}' AND route_id IN (SELECT route_id FROM '{routes}')
        QUALIFY row_number() OVER (PARTITION BY trip_id, stop_sequence, horizon_s ORDER BY predicted_at) = 1""")
    count = con.execute("SELECT count(*) FROM preds").fetchone()
    rows = int(count[0]) if count else 0
    if rows:
        out = workdir / f"predictions-{d.isoformat()}.parquet"
        con.execute(f"""COPY (SELECT * FROM preds ORDER BY route_id, trip_id, stop_sequence, horizon_s)
                        TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd)""")
        lake.put(curated_predictions_key(agency.id, d), out.read_bytes(), content_type="application/vnd.apache.parquet")
    con.close()
    return PredictionCompactResult(d, len(files), rows, written=rows > 0)
