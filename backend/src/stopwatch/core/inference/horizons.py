"""Capture what the agency predicted when a vehicle was 10, 20 and 30 minutes away.

The feed never repeats an old prediction, so the forecast riders saw 20 minutes ahead is lost unless it is
saved at that moment. A prediction is captured on the first snapshot where its lead time (predicted arrival
minus feed time) falls to a horizon or below. Lead times shrink by about a minute per tick, so each stop
visit yields about one row per horizon.

Stateless: only the previous snapshot is needed. A prediction that slips back above a horizon and crosses
it again yields a second row; compaction keeps the earliest.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .model import Snapshot, TripStatus

HORIZONS_S: tuple[int, ...] = (600, 1200, 1800)
# A capture must be this close to its horizon. After a gap in collection a lead can jump well past the
# horizon, and a "20 minutes ahead" row that was really 15 minutes ahead would flatter the agency.
HORIZON_TOLERANCE_S = 120


@dataclass(frozen=True, slots=True)
class HorizonPrediction:
    service_date: str  # YYYY-MM-DD
    trip_id: str
    route_id: str
    direction_id: int
    trip_status: TripStatus
    stop_id: str
    stop_sequence: int
    vehicle_id: str | None  # None: usually a schedule-based prediction, no vehicle assigned yet
    horizon_s: int
    predicted_at: int  # feed timestamp of the snapshot carrying the prediction
    predicted_arrival: int
    next_stop_sequence: int  # first stop the trip still had to serve at that moment


def horizon_predictions(
    prev: Snapshot | None,
    cur: Snapshot,
    horizons: Sequence[int] = HORIZONS_S,
    tolerance_s: int = HORIZON_TOLERANCE_S,
) -> list[HorizonPrediction]:
    """Predictions in ``cur`` that reached a horizon since ``prev``, in a deterministic order.

    Returns [] without a previous snapshot: on a cold start we cannot tell a crossing from a prediction that
    has been below the horizon for a while.
    """
    if prev is None or cur.feed_ts <= prev.feed_ts:
        return []
    out: list[HorizonPrediction] = []
    for key in sorted(cur.trips):
        trip = cur.trips[key]
        if trip.status is TripStatus.CANCELED:
            continue
        pending = [s for s in trip.stops.values() if not s.skipped and s.time is not None]
        if not pending:
            continue
        next_seq = min(s.stop_sequence for s in pending)
        before = prev.trips.get(key)
        for stop in sorted(pending, key=lambda s: s.stop_sequence):
            assert stop.time is not None
            lead = stop.time - cur.feed_ts
            old = before.stops.get(stop.stop_sequence) if before else None
            old_lead = old.time - prev.feed_ts if old and old.time is not None and not old.skipped else None
            for horizon in horizons:
                if not horizon - tolerance_s < lead <= horizon:
                    continue
                if old_lead is not None and old_lead <= horizon:
                    continue  # already captured on an earlier tick
                d = key.start_date
                out.append(
                    HorizonPrediction(
                        service_date=f"{d[:4]}-{d[4:6]}-{d[6:8]}",
                        trip_id=key.trip_id,
                        route_id=trip.route_id,
                        direction_id=trip.direction_id,
                        trip_status=trip.status,
                        stop_id=stop.stop_id,
                        stop_sequence=stop.stop_sequence,
                        vehicle_id=trip.vehicle_id,
                        horizon_s=horizon,
                        predicted_at=cur.feed_ts,
                        predicted_arrival=stop.time,
                        next_stop_sequence=next_seq,
                    )
                )
    return out
