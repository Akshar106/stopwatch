"""A small simulated transit network, driven through the real ingest code.

Used to exercise the delay model end to end. Delays have structure a model can learn (some segments lose
time in the rush hour, vehicles that run late make up time at the timepoint) and the simulated agency
forecast is decent but biased. Nothing measured here says anything about real MBTA performance.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import duckdb

from stopwatch.catalog.schedule import current_key, table_key
from stopwatch.core.gtfs import service_day_reference
from stopwatch.core.inference import (
    Snapshot,
    StopPrediction,
    TripKey,
    TripState,
    TripStatus,
    horizon_predictions,
    infer_events,
)
from stopwatch.ingest.tick import encode_events, encode_predictions, events_key, predictions_key
from stopwatch.platform.blobstore import BlobStore

SPACING_S = 180
TIMEPOINT = 8


@dataclass(frozen=True)
class Line:
    route_id: str
    route_type: int
    drift: float  # how badly rush hour hits it


LINES = (Line("1", 3, 1.0), Line("39", 3, 1.5), Line("Red", 1, 0.4))


@dataclass
class Network:
    lines: tuple[Line, ...] = LINES
    stops: int = 14
    first_s: int = 6 * 3600
    last_s: int = 11 * 3600
    headway_s: int = 900
    trips: list[tuple[str, Line, int, int]] = field(default_factory=list)  # id, line, direction, start

    def __post_init__(self) -> None:
        for line in self.lines:
            for direction in (0, 1):
                for start in range(self.first_s, self.last_s, self.headway_s):
                    self.trips.append((f"{line.route_id}-{direction}-{start}", line, direction, start))

    def install_schedule(self, lake: BlobStore, tmp: Path) -> None:
        con = duckdb.connect()
        stop_times = [
            {
                "trip_id": t,
                "stop_sequence": s,
                "stop_id": f"{line.route_id}-{d}-{s}",
                "arrival_s": start + s * SPACING_S,
            }
            for t, line, d, start in self.trips
            for s in range(1, self.stops + 1)
        ]
        tables = {
            "routes": [{"route_id": x.route_id, "route_type": x.route_type} for x in self.lines],
            "trips": [
                {"route_id": line.route_id, "service_id": "all", "trip_id": t, "direction_id": d}
                for t, line, d, _ in self.trips
            ],
            "stop_times": stop_times,
        }
        for name, rows in tables.items():
            src = tmp / f"{name}.jsonl"
            src.write_text("\n".join(json.dumps(r) for r in rows))
            con.execute(
                f"COPY (SELECT * REPLACE (CAST(route_id AS VARCHAR) AS route_id) FROM read_json('{src}')) "
                f"TO '{tmp / name}.parquet' (FORMAT parquet)"
                if name != "stop_times"
                else f"COPY (FROM read_json('{src}')) TO '{tmp / name}.parquet' (FORMAT parquet)"
            )
        con.execute(
            f"""COPY (SELECT 'all' AS service_id, true mon, true tue, true wed, true thu, true fri, true sat, true sun,
                DATE '2026-01-01' AS start_date, DATE '2027-12-31' AS end_date)
                TO '{tmp}/calendar.parquet' (FORMAT parquet)"""
        )
        con.execute(
            f"""COPY (SELECT 'x' AS service_id, DATE '2026-01-01' AS "date", 1 AS exception_type WHERE false)
                TO '{tmp}/calendar_dates.parquet' (FORMAT parquet)"""
        )
        for name in ("routes", "trips", "stop_times", "calendar", "calendar_dates"):
            lake.put(table_key("mbta", "sim", name), (tmp / f"{name}.parquet").read_bytes())
        version = {"version": "sim", "start_date": "2026-01-01", "end_date": "2027-12-31", "imported_at": "2026-01-01"}
        lake.put(current_key("mbta"), json.dumps({"version": "sim", "versions": [version]}).encode())

    def _delays(self, line: Line, direction: int, start: int, mood: float, rng: random.Random) -> list[float]:
        delay = rng.gauss(30, 40)
        out = []
        for s in range(1, self.stops + 1):
            hour = (start + s * SPACING_S) / 3600
            rush = max(0.0, 1 - abs(hour - 8.25) / 1.5)
            slow_segment = 1.0 if s in (4, 5, 6, 11, 12) else 0.15
            delay += 75 * line.drift * rush * slow_segment * mood * (1.2 if direction else 0.8) + rng.gauss(0, 14)
            if s == TIMEPOINT and delay > 60:
                delay = 60 + (delay - 60) * 0.45
            out.append(delay)
        return out

    def write_day(
        self, lake: BlobStore, d: date, *, seed: int, log_predictions: bool = True, shock: float = 1.0
    ) -> None:
        """Every minute of one service day: build the feed the agency would send, then ingest it for real."""
        rng = random.Random(f"{d}-{seed}")
        mood = rng.uniform(0.6, 1.5) * shock
        ref = int(service_day_reference(d, "America/New_York").timestamp())
        running = []
        for trip_id, line, direction, start in self.trips:
            actual = [
                ref + start + s * SPACING_S + x
                for s, x in enumerate(self._delays(line, direction, start, mood, rng), start=1)
            ]
            for i in range(1, len(actual)):
                actual[i] = max(actual[i], actual[i - 1] + 20)
            running.append((TripKey(trip_id, d.strftime("%Y%m%d")), line, direction, start, actual))
        prev: Snapshot | None = None
        stopped: dict[tuple[TripKey, int], int] = {}
        for now in range(ref + self.first_s - 2400, ref + self.last_s + self.stops * SPACING_S + 3000, 60):
            trips = {}
            for key, line, direction, start, actual in running:
                if now < ref + start - 2100 or now >= actual[-1]:
                    continue
                left = [i for i, t in enumerate(actual) if t > now]
                late = actual[left[0]] - (ref + start + (left[0] + 1) * SPACING_S)
                stops = {}
                for i in left:
                    planned = ref + start + (i + 1) * SPACING_S
                    lead = actual[i] - now
                    # Sees part of the trouble ahead, misses the rest, and is noisier further out.
                    guess = planned + late + 0.5 * (actual[i] - planned - late) + rng.gauss(0, 4 + lead / 60)
                    stops[i + 1] = StopPrediction(i + 1, f"{line.route_id}-{direction}-{i + 1}", int(max(guess, now)))
                trips[key] = TripState(key, line.route_id, direction, "v", TripStatus.SCHEDULED, stops)
                for i, t in enumerate(actual):
                    if now - 60 <= t < now and i % 2:
                        stopped[(key, i + 1)] = int(t)
            cur = Snapshot(now, trips)
            for key, _line, _direction, _start, actual in running:
                if actual[-1] < now and (key, len(actual)) not in stopped and actual[-1] >= now - 60:
                    stopped[(key, len(actual))] = int(actual[-1])
            if events := infer_events(prev, cur, stopped):
                lake.put(events_key("mbta", now), encode_events(events))
            if log_predictions and (rows := horizon_predictions(prev, cur)):
                lake.put(predictions_key("mbta", now), encode_predictions(rows))
            prev = cur
