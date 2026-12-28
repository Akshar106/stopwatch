"""Live scoring: turn the minute-by-minute event files into forecasts as they happen.

The training features are computed in SQL over a whole day; here the same features are kept up to date one
minute at a time. Two implementations of one definition is where forecasting systems quietly go wrong, so
tests/unit/test_forecast_live.py replays a day through both and requires identical values.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.core.gtfs import service_day_reference
from stopwatch.platform.agencies import AgencyConfig
from stopwatch.platform.blobstore import BlobStore
from stopwatch.platform.duck import connect
from stopwatch.rollups.compact import DELAY_VALID_MAX_S, DELAY_VALID_MIN_S

from .card import CATEGORY, numeric_features
from .features import ROUTE_WINDOW_S, history_key
from .lake import fetch
from .model import DelayModel

STATE_VERSION = 1
Row = dict[str, Any]


def live_state_key(agency_id: str) -> str:
    return f"state/forecast/{agency_id}.json.gz"


def forecasts_key(agency_id: str, day: str, feed_ts: int) -> str:
    return f"forecasts/agency={agency_id}/dt={day}/{feed_ts}.jsonl.gz"


def read_lines(data: bytes) -> list[Row]:
    return [json.loads(line) for line in gzip.decompress(data).splitlines() if line]


def _join(*parts: object) -> str:
    return "|".join(str(p) for p in parts)


@dataclass
class LiveState:
    """What has been observed so far. Every entry carries the feed time at which we learned it."""

    cursor: int = 0  # last feed timestamp processed
    trips: dict[str, list[int]] = field(default_factory=dict)  # date|trip -> [observed_at, stop_sequence, delay]
    routes: dict[str, list[list[int]]] = field(default_factory=dict)  # date|route|dir -> [[observed_at, sum, n]]
    stops: dict[str, list[int]] = field(default_factory=dict)  # date|route|dir|stop -> [observed_at, delay, arrived]

    def observe(self, ts: int, arrivals: Iterable[Row]) -> None:
        """Add one minute of arrivals: rows need delay_s and arrived_at besides the event's own fields."""
        totals: dict[str, list[int]] = {}
        for a in arrivals:
            sd, delay = a["service_date"], a["delay_s"]
            trip = self.trips.get(key := _join(sd, a["trip_id"]))
            if trip is None or trip[0] != ts or a["stop_sequence"] > trip[1]:
                self.trips[key] = [ts, a["stop_sequence"], delay]
            stop = self.stops.get(key := _join(sd, a["route_id"], a["direction_id"], a["stop_id"]))
            if stop is None or stop[0] != ts or a["arrived_at"] > stop[2]:
                self.stops[key] = [ts, delay, a["arrived_at"]]
            total = totals.setdefault(_join(sd, a["route_id"], a["direction_id"]), [ts, 0, 0])
            total[1] += delay
            total[2] += 1
        for key, total in totals.items():
            self.routes.setdefault(key, []).append(total)

    def forget(self, ts: int, oldest_day: str) -> None:
        self.trips = {k: v for k, v in self.trips.items() if k[:10] >= oldest_day}
        self.stops = {k: v for k, v in self.stops.items() if k[:10] >= oldest_day}
        self.routes = {
            k: recent
            for k, v in self.routes.items()
            if k[:10] >= oldest_day and (recent := [e for e in v if e[0] > ts - ROUTE_WINDOW_S])
        }

    def features(self, p: Row) -> Row:
        """Live part of the features for one forecast moment (``p`` is a row of the prediction log)."""
        asof, sd = p["predicted_at"], p["service_date"]
        trip = self.trips.get(_join(sd, p["trip_id"]))
        window = [
            e for e in self.routes.get(_join(sd, p["route_id"], p["direction_id"]), []) if e[0] > asof - ROUTE_WINDOW_S
        ]
        n = sum(e[2] for e in window)
        ahead = self.stops.get(_join(sd, p["route_id"], p["direction_id"], p["stop_id"]))
        return {
            "trip_last_delay_s": trip[2] if trip else None,
            "trip_last_obs_age_s": asof - trip[0] if trip else None,
            "trip_stops_to_go": p["stop_sequence"] - trip[1] if trip else None,
            "route_recent_n": n,
            "route_recent_delay_s": sum(e[1] for e in window) / n if n else None,
            "prev_vehicle_delay_s": ahead[1] if ahead else None,
            "prev_vehicle_age_s": asof - ahead[0] if ahead else None,
        }

    def dumps(self) -> bytes:
        body = {"v": STATE_VERSION, "cursor": self.cursor, "trips": self.trips, "routes": self.routes}
        return gzip.compress(json.dumps(body | {"stops": self.stops}, separators=(",", ":")).encode(), 5, mtime=0)

    @staticmethod
    def loads(data: bytes) -> LiveState:
        d = json.loads(gzip.decompress(data))
        if d.pop("v", None) != STATE_VERSION:
            return LiveState()  # unknown format: start again; it refills within half an hour
        return LiveState(**d)


class ReferenceData:
    """Schedule and history lookups, cached between runs of a warm container."""

    def __init__(self, agency: AgencyConfig, lake: BlobStore, workdir: Path) -> None:
        self.agency, self.lake, self.workdir = agency, lake, workdir
        self.catalog = ScheduleCatalog(lake, agency.id)
        self._con = connect(workdir)
        self._trips: dict[str, dict[str, dict[int, int]]] = {}  # date -> trip -> stop_sequence -> scheduled seconds
        self._routes: dict[str, dict[str, int]] = {}
        self._history: dict[str, tuple[dict[tuple[Any, ...], Any], dict[tuple[Any, ...], Any]]] = {}

    def _table(self, sd: str, table: str) -> str:
        version = self.catalog.version_for(date.fromisoformat(sd))
        return self.catalog.table_path(version, table, self.workdir).as_posix()

    def start_of_service_day(self, sd: str) -> int:
        return int(service_day_reference(date.fromisoformat(sd), self.agency.timezone).timestamp())

    def route_types(self, sd: str) -> dict[str, int]:
        if sd not in self._routes:
            rows = self._con.execute(f"SELECT route_id, route_type FROM '{self._table(sd, 'routes')}'").fetchall()
            self._routes[sd] = {r: int(t) for r, t in rows}
        return self._routes[sd]

    def load_trips(self, sd: str, trip_ids: set[str]) -> None:
        known = self._trips.setdefault(sd, {})
        missing = sorted(trip_ids - known.keys())
        if not missing:
            return
        rows = self._con.execute(
            f"""SELECT trip_id, stop_sequence, arrival_s FROM '{self._table(sd, "stop_times")}'
                WHERE arrival_s IS NOT NULL AND trip_id IN (SELECT unnest(?))""",
            [missing],
        ).fetchall()
        for trip in missing:
            known[trip] = {}  # also remembers trips that are not in the schedule
        for trip, seq, arrival in rows:
            known[trip][seq] = arrival

    def scheduled(self, sd: str, trip_id: str, stop_sequence: int) -> int | None:
        return self._trips.get(sd, {}).get(trip_id, {}).get(stop_sequence)

    def usual(self, sd: str, p: Row, hour: int) -> tuple[float | None, int]:
        """Median delay on earlier days at this stop and hour (else on the route), and how many arrivals."""
        if sd not in self._history:
            self._history[sd] = self._load_history(sd)
        by_stop, by_route = self._history[sd]
        place = (p["route_id"], p["direction_id"])
        median, n = by_stop.get((*place, p["stop_id"], hour), (None, 0))
        return (median if median is not None else by_route.get((*place, hour))), n

    def _load_history(self, sd: str) -> tuple[dict[tuple[Any, ...], Any], dict[tuple[Any, ...], Any]]:
        day = date.fromisoformat(sd)
        day_type = {5: "sat", 6: "sun"}.get(day.weekday(), "wkd")
        # Normally built last night. If that job failed, a table a few days old is still a good guess.
        for back in range(8):
            source = day - timedelta(days=back)
            if not self.lake.list(history_key(self.agency.id, source, "stop")):
                continue
            stop, route = (fetch(self.lake, history_key(self.agency.id, source, t), self.workdir) for t in _HISTORY)
            by_stop = {
                (r, d, s, h): (med, int(n))
                for r, d, s, h, med, n in self._con.execute(
                    f"SELECT route_id, direction_id, stop_id, hour, med, n FROM '{stop}' WHERE day_type = ?", [day_type]
                ).fetchall()
            }
            by_route = {
                (r, d, h): med
                for r, d, h, med in self._con.execute(
                    f"SELECT route_id, direction_id, hour, med FROM '{route}' WHERE day_type = ?", [day_type]
                ).fetchall()
            }
            return by_stop, by_route
        return {}, {}

    def forget(self, oldest_day: str) -> None:
        for cache in (self._trips, self._routes, self._history):
            for sd in [k for k in cache if k < oldest_day]:
                del cache[sd]


_HISTORY = ("stop", "route")


def usable_arrivals(events: list[Row], ref: ReferenceData) -> list[Row]:
    """Arrivals with a trustworthy delay: the same rule as curated ``delay_valid`` on scheduled trips."""
    arrivals = [e for e in events if e["kind"] == "arrival" and e["trip_status"] == "scheduled"]
    _load_all(arrivals, ref)
    out = []
    for e in arrivals:
        sched = ref.scheduled(e["service_date"], e["trip_id"], e["stop_sequence"])
        if sched is None or e["route_id"] not in ref.route_types(e["service_date"]):
            continue
        delay = e["est_arrival"] - (ref.start_of_service_day(e["service_date"]) + sched)
        if DELAY_VALID_MIN_S <= delay <= DELAY_VALID_MAX_S:
            out.append(e | {"delay_s": delay, "arrived_at": e["est_arrival"]})
    return out


def _load_all(rows: list[Row], ref: ReferenceData) -> None:
    by_day: dict[str, set[str]] = {}
    for r in rows:
        by_day.setdefault(r["service_date"], set()).add(r["trip_id"])
    for sd, trips in by_day.items():
        ref.load_trips(sd, trips)


def forecast_rows(predictions: list[Row], state: LiveState, ref: ReferenceData) -> list[Row]:
    """Complete feature rows for one minute's forecast moments."""
    wanted = [p for p in predictions if p["trip_status"] == "scheduled"]
    _load_all(wanted, ref)
    out = []
    for p in wanted:
        sd = p["service_date"]
        sched = ref.scheduled(sd, p["trip_id"], p["stop_sequence"])
        route_type = ref.route_types(sd).get(p["route_id"])
        if sched is None or route_type is None:
            continue
        sched_at = ref.start_of_service_day(sd) + sched
        usual, usual_n = ref.usual(sd, p, sched // 3600)
        out.append(
            {
                **{k: p[k] for k in ("service_date", "trip_id", "route_id", "direction_id", "stop_id")},
                "stop_sequence": p["stop_sequence"],
                "horizon_s": p["horizon_s"],
                "asof_ts": p["predicted_at"],
                "route_type": route_type,
                "sched_hour": sched // 3600,
                "iso_dow": date.fromisoformat(sd).isoweekday(),
                "sched_remaining_s": sched_at - p["predicted_at"],
                **state.features(p),
                "hist_delay_s": usual,
                "hist_stop_n": usual_n,
                "agency_delay_s": p["predicted_arrival"] - sched_at,
                "has_vehicle": p["vehicle_id"] is not None,
            }
        )
    return out


def predict(model: DelayModel, rows: list[Row]) -> list[Row]:
    """Rows the model can score, with ``forecast_delay_s`` added."""
    if model.card.needs_trip_state:
        rows = [r for r in rows if r["trip_last_delay_s"] is not None]
    if not rows:
        return []
    cols = {
        name: np.array([np.nan if r[name] is None else r[name] for r in rows], dtype=np.float64)
        for name in {*numeric_features("with_agency")}
    }
    values = model.predict(cols | {CATEGORY: np.array([r[CATEGORY] for r in rows])})
    return [
        r | {"forecast_delay_s": round(float(v), 1), "model_version": model.card.version}
        for r, v in zip(rows, values, strict=True)
    ]
