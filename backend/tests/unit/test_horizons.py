"""Capturing agency predictions as they reach 10, 20 and 30 minutes ahead."""

from __future__ import annotations

import itertools

from hypothesis import given
from hypothesis import strategies as st

from stopwatch.core.inference import (
    HORIZONS_S,
    Snapshot,
    StopPrediction,
    TripKey,
    TripState,
    TripStatus,
    horizon_predictions,
)

T0 = 1_792_400_000
KEY = TripKey("t1", "20261019")


def snap(
    ts: int,
    arrivals: dict[int, int | None],
    *,
    status: TripStatus = TripStatus.SCHEDULED,
    skipped: tuple[int, ...] = (),
    vehicle: str | None = "v1",
) -> Snapshot:
    stops = {seq: StopPrediction(seq, f"s{seq}", t, seq in skipped) for seq, t in arrivals.items()}
    return Snapshot(ts, {KEY: TripState(KEY, "1", 0, vehicle, status, stops)})


def test_captured_once_when_the_lead_reaches_the_horizon() -> None:
    arrival = T0 + 1200 + 70
    ticks = [snap(T0 + 60 * i, {1: T0 + 300, 5: arrival}) for i in range(5)]
    rows = [r for a, b in itertools.pairwise(ticks) for r in horizon_predictions(a, b) if r.stop_sequence == 5]
    assert len(rows) == 1
    r = rows[0]
    assert (r.horizon_s, r.predicted_at, r.predicted_arrival) == (1200, T0 + 120, arrival)
    assert (r.service_date, r.route_id, r.vehicle_id, r.next_stop_sequence) == ("2026-10-19", "1", "v1", 1)


def test_nothing_on_a_cold_start_or_when_the_feed_did_not_advance() -> None:
    s = snap(T0, {1: T0 + 590})
    assert horizon_predictions(None, s) == []
    assert horizon_predictions(s, s) == []


def test_a_jump_past_the_horizon_is_not_passed_off_as_that_horizon() -> None:
    # After a gap the lead went from 25 to 15 minutes: neither a 20-minute nor a 10-minute forecast.
    assert horizon_predictions(snap(T0, {1: T0 + 1500}), snap(T0 + 600, {1: T0 + 1500})) == []


def test_canceled_trips_skipped_stops_and_missing_times_are_ignored() -> None:
    prev, later = snap(T0, {1: T0 + 650}), T0 + 60
    assert horizon_predictions(prev, snap(later, {1: T0 + 650}, status=TripStatus.CANCELED)) == []
    assert horizon_predictions(prev, snap(later, {1: T0 + 650}, skipped=(1,))) == []
    assert horizon_predictions(prev, snap(later, {1: None})) == []
    assert len(horizon_predictions(prev, snap(later, {1: T0 + 650}))) == 1


def test_a_stop_that_appears_already_inside_the_band_is_captured() -> None:
    rows = horizon_predictions(snap(T0, {1: T0 + 100}), snap(T0 + 60, {1: T0 + 100, 2: T0 + 60 + 580}))
    assert [(r.stop_sequence, r.horizon_s) for r in rows] == [(2, 600)]


@given(
    prev=st.dictionaries(st.integers(1, 30), st.integers(-300, 4000), max_size=30),
    cur=st.dictionaries(st.integers(1, 30), st.integers(-300, 4000), max_size=30),
    step=st.integers(1, 900),
)
def test_captures_are_always_near_their_horizon_and_unique(prev: dict, cur: dict, step: int) -> None:
    now = T0 + step
    rows = horizon_predictions(
        snap(T0, {k: T0 + v for k, v in prev.items()}), snap(now, {k: now + v for k, v in cur.items()})
    )
    for r in rows:
        assert r.horizon_s in HORIZONS_S
        assert r.horizon_s - 120 < r.predicted_arrival - r.predicted_at <= r.horizon_s
        assert r.next_stop_sequence == min(cur)
    assert len({(r.stop_sequence, r.horizon_s) for r in rows}) == len(rows)
