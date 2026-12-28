"""Error measures, honest comparisons, and the rule that decides whether a new model goes live."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .model import Floats

MODE_NAMES = {0: "light_rail", 1: "subway", 3: "bus"}

# Promotion rule
MIN_IMPROVEMENT_PCT = 1.0
MAX_HORIZON_REGRESSION_PCT = 2.0


def score(
    pred: Floats, actual: Floats, horizon: NDArray[Any] | None = None, mode: NDArray[Any] | None = None
) -> dict[str, Any]:
    """Mean absolute error is the headline: "off by 74 seconds on average" needs no explaining."""
    if len(actual) == 0:
        return {"n": 0}
    err = pred - actual
    size = np.abs(err)
    out: dict[str, Any] = {
        "n": len(actual),
        "mae_s": round(float(size.mean()), 2),
        "median_ae_s": round(float(np.median(size)), 2),
        "p90_ae_s": round(float(np.quantile(size, 0.9)), 2),
        "within_60s_pct": round(float((size <= 60).mean() * 100), 2),
        "within_120s_pct": round(float((size <= 120).mean() * 100), 2),
        "bias_s": round(float(err.mean()), 2),  # positive = predicts too late
    }
    if horizon is not None:
        out["by_horizon"] = {str(int(h)): round(float(size[horizon == h].mean()), 2) for h in np.unique(horizon)}
    if mode is not None:
        out["by_mode"] = {
            MODE_NAMES.get(int(m), str(int(m))): round(float(size[mode == m].mean()), 2) for m in np.unique(mode)
        }
    return out


@dataclass(frozen=True)
class Comparison:
    """How much better ``new`` is than ``old`` on the same rows. Positive improvement = new is better."""

    improvement_pct: float
    difference_s: float
    ci_low_s: float
    ci_high_s: float
    days: int

    @property
    def clearly_better(self) -> bool:
        return self.ci_low_s > 0


def compare(
    new: Floats, old: Floats, actual: Floats, days: NDArray[Any], *, resamples: int = 2000, seed: int = 0
) -> Comparison:
    """Paired comparison with a 95% interval from resampling whole days.

    Thousands of rows from one snowy morning are close to one observation, not thousands. Resampling rows
    would give an interval that is far too narrow.
    """
    gain = np.abs(old - actual) - np.abs(new - actual)
    _, day_index = np.unique(days, return_inverse=True)
    totals = np.bincount(day_index, weights=gain)
    counts = np.bincount(day_index).astype(np.float64)
    picks = np.random.default_rng(seed).integers(0, len(counts), size=(resamples, len(counts)))
    means = totals[picks].sum(axis=1) / counts[picks].sum(axis=1)
    low, high = np.quantile(means, [0.025, 0.975])
    old_mae = float(np.abs(old - actual).mean())
    return Comparison(
        improvement_pct=round(100 * float(gain.mean()) / old_mae, 2) if old_mae else 0.0,
        difference_s=round(float(gain.mean()), 2),
        ci_low_s=round(float(low), 2),
        ci_high_s=round(float(high), 2),
        days=len(counts),
    )


@dataclass(frozen=True)
class GateDecision:
    promote: bool
    against: str
    reasons: list[str]
    comparison: dict[str, Any]


def promotion_gate(
    candidate: Floats, current: Floats, actual: Floats, days: NDArray[Any], horizon: NDArray[Any], *, against: str
) -> GateDecision:
    """Promote only a clear win: at least 1% lower error, a 95% interval above zero, no horizon much worse."""
    c = compare(candidate, current, actual, days)
    reasons = []
    if c.improvement_pct < MIN_IMPROVEMENT_PCT:
        reasons.append(f"improves error by {c.improvement_pct}%, needs {MIN_IMPROVEMENT_PCT}%")
    if not c.clearly_better:
        reasons.append(f"95% interval of the gain [{c.ci_low_s}, {c.ci_high_s}] s includes zero")
    for h in np.unique(horizon):
        m = horizon == h
        old = float(np.abs(current[m] - actual[m]).mean())
        new = float(np.abs(candidate[m] - actual[m]).mean())
        change = 100 * (new - old) / old if old else 0.0
        if change > MAX_HORIZON_REGRESSION_PCT:
            reasons.append(f"{int(h) // 60}-minute forecasts get {change:.1f}% worse")
    return GateDecision(promote=not reasons, against=against, reasons=reasons, comparison=asdict(c))


def flatten(prefix: str, values: Mapping[str, Any]) -> dict[str, float]:
    """Nested metrics to flat names for the experiment tracker."""
    out: dict[str, float] = {}
    for k, v in values.items():
        name = f"{prefix}.{k}"
        if isinstance(v, Mapping):
            out |= flatten(name, v)
        elif isinstance(v, int | float) and not isinstance(v, bool):
            out[name] = float(v)
    return out
