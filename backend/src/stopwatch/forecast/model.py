"""The delay model as an artifact: feature encoding, prediction and (de)serialization.

Needs only NumPy and, for tree models, LightGBM. PyTorch is used for training; the trained network is
stored as plain weight matrices so the scoring image does not have to ship it.

Every model predicts a *correction* to a simple base forecast rather than the delay itself. The base is
already decent ("it stays as late as it is now"), so the model only has to learn when that is wrong.
"""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from .card import CATEGORY, ModelCard, Variant, numeric_features

Floats = NDArray[np.float64]
Columns = Mapping[str, NDArray[Any]]


def as_float(values: Any) -> Floats:
    """Column to float64 with NaN for missing (DuckDB returns masked arrays for nullable columns)."""
    if isinstance(values, np.ma.MaskedArray):
        return np.asarray(values.astype(np.float64).filled(np.nan), dtype=np.float64)
    return np.asarray(values, dtype=np.float64)


def _first_known(*columns: Floats) -> Floats:
    out = columns[0].copy()
    for c in columns[1:]:
        out = np.where(np.isnan(out), c, out)
    return np.nan_to_num(out, nan=0.0)


def keep_current_delay(cols: Columns) -> Floats:
    """Baseline: the trip stays as late as it was last seen; else like its route right now; else as usual."""
    return _first_known(
        as_float(cols["trip_last_delay_s"]), as_float(cols["route_recent_delay_s"]), as_float(cols["hist_delay_s"])
    )


def late_stays_late(cols: Columns) -> Floats:
    """Tougher baseline: a late trip stays late, an early one waits and is on time again."""
    return np.maximum(keep_current_delay(cols), 0.0)


def only_seen_at_first_stop(cols: Columns) -> NDArray[np.bool_]:
    return np.asarray(as_float(cols["stop_sequence"]) - as_float(cols["trip_stops_to_go"]) <= 1)


def best_rule(cols: Columns) -> Floats:
    """Toughest baseline: a vehicle waiting at its first stop leaves on time unless late; a moving one keeps its delay."""
    return np.where(only_seen_at_first_stop(cols), late_stays_late(cols), keep_current_delay(cols))


def base_forecast(cols: Columns, variant: Variant) -> Floats:
    current = keep_current_delay(cols)
    if variant == "independent":
        return current
    agency = as_float(cols["agency_delay_s"])
    return np.where(np.isnan(agency), current, agency)


def category_codes(values: NDArray[Any], categories: list[str]) -> NDArray[np.int64]:
    """Index of each route in ``categories``; routes unseen in training get ``len(categories)``."""
    index = {c: i for i, c in enumerate(categories)}
    return np.fromiter((index.get(str(v), len(categories)) for v in values), dtype=np.int64, count=len(values))


def design_matrix(cols: Columns, variant: Variant, categories: list[str]) -> Floats:
    codes = category_codes(cols[CATEGORY], categories).astype(np.float64)
    return np.column_stack([*(as_float(cols[name]) for name in numeric_features(variant)), codes])


class Predictor(Protocol):
    kind: str

    def correction(self, x: Floats) -> Floats: ...

    def payload(self) -> bytes: ...


class TreePredictor:
    kind = "lightgbm"

    def __init__(self, text: str) -> None:
        import lightgbm

        self._text = text
        self._booster = lightgbm.Booster(model_str=text)

    def correction(self, x: Floats) -> Floats:
        return np.asarray(self._booster.predict(x), dtype=np.float64)

    def payload(self) -> bytes:
        return self._text.encode()


class NetPredictor:
    """Forward pass of the small PyTorch network, in NumPy."""

    kind = "mlp"

    def __init__(self, arrays: Mapping[str, NDArray[Any]]) -> None:
        self.arrays = {k: np.asarray(v, dtype=np.float64) for k, v in arrays.items()}
        self.layers = sum(1 for k in self.arrays if k.startswith("w"))

    @staticmethod
    def inputs(x: Floats, mean: Floats, std: Floats) -> Floats:
        """Standardized values with missing ones set to the mean, plus a flag for each missing value."""
        numeric = x[:, :-1]
        missing = np.isnan(numeric)
        scaled = np.where(missing, 0.0, (numeric - mean) / std)
        return np.hstack([np.clip(scaled, -8.0, 8.0), missing.astype(np.float64)])

    def correction(self, x: Floats) -> Floats:
        a = self.arrays
        codes = x[:, -1].astype(np.int64)
        h = np.hstack([self.inputs(x, a["mean"], a["std"]), a["embedding"][codes]])
        for i in range(self.layers):
            h = h @ a[f"w{i}"].T + a[f"b{i}"]
            if i < self.layers - 1:
                h = np.maximum(h, 0.0)
        return np.asarray(h[:, 0] * a["scale"], dtype=np.float64)

    def payload(self) -> bytes:
        buf = io.BytesIO()
        np.savez_compressed(buf, **self.arrays)  # type: ignore[arg-type]
        return buf.getvalue()


def load_predictor(kind: str, payload: bytes) -> Predictor:
    if kind == TreePredictor.kind:
        return TreePredictor(payload.decode())
    if kind == NetPredictor.kind:
        with np.load(io.BytesIO(payload), allow_pickle=False) as data:
            return NetPredictor({k: data[k] for k in data.files})
    raise ValueError(f"unknown model kind {kind!r}")


@dataclass
class DelayModel:
    card: ModelCard
    predictor: Predictor

    def predict(self, cols: Columns) -> Floats:
        x = design_matrix(cols, self.card.variant, self.card.categories)
        return base_forecast(cols, self.card.variant) + self.predictor.correction(x)

    def card_json(self) -> bytes:
        return json.dumps(asdict(self.card), indent=2).encode()
