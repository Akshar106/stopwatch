"""Load published training rows into memory."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from stopwatch.platform.blobstore import BlobStore
from stopwatch.platform.duck import connect

from .card import AGENCY_NUMERIC, CATEGORY, NUMERIC
from .features import Source, features_key
from .lake import fetch_all
from .model import Columns, Floats

LOAD = (*NUMERIC, *AGENCY_NUMERIC, CATEGORY)


@dataclass(frozen=True)
class Rows:
    cols: Columns
    actual: Floats
    day: NDArray[Any]
    seen_at_stop: NDArray[np.bool_]  # arrival confirmed by a vehicle position, not by the last prediction

    def __len__(self) -> int:
        return len(self.actual)

    def where(self, mask: NDArray[np.bool_]) -> Rows:
        return Rows(
            {k: v[mask] for k, v in self.cols.items()}, self.actual[mask], self.day[mask], self.seen_at_stop[mask]
        )


def load_rows(
    lake: BlobStore, agency_id: str, source: Source, days: Sequence[date], workdir: Path, *, max_rows_per_day: int
) -> Rows:
    """Whole trips are sampled, not rows, so a busy day costs memory in proportion to the cap."""
    files = fetch_all(lake, [features_key(agency_id, source, d) for d in days], workdir)
    file_list = ", ".join(f"'{p.as_posix()}'" for p in files)
    con = connect(workdir)
    data = con.execute(f"""
        WITH r AS (SELECT *, count(*) OVER (PARTITION BY service_date) AS day_rows
                   FROM read_parquet([{file_list}], hive_partitioning=false))
        SELECT {", ".join(LOAD)}, label_delay_s, CAST(service_date AS VARCHAR) AS day,
               label_method = 'vp_stopped' AS seen_at_stop
        FROM r WHERE hash(trip_id || service_date) % 10000 < 10000.0 * {max_rows_per_day} / day_rows
        ORDER BY service_date, trip_id, stop_sequence, horizon_s""").fetchnumpy()
    con.close()
    return Rows(
        cols={k: data[k] for k in LOAD},
        actual=np.asarray(data["label_delay_s"], dtype=np.float64),
        day=np.asarray(data["day"]).astype(str),
        seen_at_stop=np.asarray(data["seen_at_stop"], dtype=bool),
    )
