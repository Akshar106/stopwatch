"""Error measures, day-level comparison and the go-live rule."""

from __future__ import annotations

import numpy as np
import pytest

from stopwatch.forecast.evaluate import compare, flatten, promotion_gate, score
from stopwatch.forecast.monitor import stability_index

DAYS = np.repeat(np.arange(7), 300)
HORIZON = np.tile([600.0, 1200.0, 1800.0], 700)
RNG = np.random.default_rng(3)
ACTUAL = RNG.normal(120, 90, 2100)


def test_score_by_hand() -> None:
    s = score(
        np.array([0.0, 100.0, 200.0]), np.array([30.0, 100.0, 50.0]), np.array([600, 600, 1200]), np.array([1, 3, 3])
    )
    assert s["mae_s"] == 60.0 and s["bias_s"] == 40.0 and s["median_ae_s"] == 30.0
    assert s["within_60s_pct"] == pytest.approx(66.67) and s["by_horizon"] == {"600": 15.0, "1200": 150.0}
    assert s["by_mode"] == {"subway": 30.0, "bus": 75.0}
    assert score(np.array([]), np.array([])) == {"n": 0}


def _off_by(size: float, actual: np.ndarray = ACTUAL) -> np.ndarray:
    return actual + size * np.where(RNG.random(len(actual)) < 0.5, 1, -1)


def test_a_consistent_gain_is_clear() -> None:
    c = compare(_off_by(80), _off_by(100), ACTUAL, DAYS)
    assert c.improvement_pct == 20.0 and c.difference_s == 20.0 and c.clearly_better and c.days == 7


def test_one_lucky_day_is_not_a_clear_gain() -> None:
    """Thousands of rows agree, but they all come from the same day."""
    new, old = _off_by(100), _off_by(100)
    lucky = DAYS == 2
    new = np.where(lucky, ACTUAL, new)
    c = compare(new, old, ACTUAL, DAYS)
    assert c.improvement_pct > 10 and not c.clearly_better


def test_gate_promotes_a_clear_win() -> None:
    d = promotion_gate(_off_by(80), _off_by(100), ACTUAL, DAYS, HORIZON, against="old")
    assert d.promote and d.reasons == [] and d.against == "old"


def test_gate_refuses_small_uncertain_or_uneven_gains() -> None:
    small = promotion_gate(_off_by(99.5), _off_by(100), ACTUAL, DAYS, HORIZON, against="old")
    assert not small.promote and "needs 1.0%" in small.reasons[0]
    same = promotion_gate(_off_by(100), _off_by(100), ACTUAL, DAYS, HORIZON, against="old")
    assert not same.promote and any("includes zero" in r for r in same.reasons)
    sizes = np.where(HORIZON == 1800, 110, 60)
    uneven = promotion_gate(ACTUAL + sizes, ACTUAL + 100, ACTUAL, DAYS, HORIZON, against="old")
    assert uneven.reasons == ["30-minute forecasts get 10.0% worse"]


def test_stability_index() -> None:
    assert stability_index([0.5, 0.5], [0.5, 0.5]) == 0
    assert stability_index([0.5, 0.5], [0.52, 0.48]) < 0.01
    assert stability_index([0.5, 0.5], [0.9, 0.1]) > 0.25
    assert np.isfinite(stability_index([1.0, 0.0], [0.0, 1.0]))


def test_flatten_for_the_tracker() -> None:
    assert flatten("t", {"a": 1, "b": {"600": 2.5}, "skip": "x", "flag": True}) == {"t.a": 1.0, "t.b.600": 2.5}
