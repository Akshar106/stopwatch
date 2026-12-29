"""Fit the candidate models. Both minimize absolute error, the measure they are judged on."""

from __future__ import annotations

import itertools
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import numpy as np

from stopwatch.platform.observability import get_logger

from .card import CATEGORY, Variant, numeric_features
from .dataset import Rows
from .model import (
    Floats,
    NetPredictor,
    Predictor,
    TreePredictor,
    as_float,
    base_forecast,
    design_matrix,
)

log = get_logger("train")

LIGHTGBM_PARAMS: dict[str, Any] = {
    "objective": "l1",
    "learning_rate": 0.05,
    "num_leaves": 63,
    "min_data_in_leaf": 200,
    "feature_fraction": 0.9,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "seed": 7,
    "deterministic": True,
    "force_row_wise": True,
    "verbosity": -1,
}
NET_PARAMS: dict[str, Any] = {"hidden": [128, 64], "embedding": 8, "lr": 2e-3, "batch": 4096, "patience": 3}


def route_categories(rows: Rows) -> list[str]:
    return sorted({str(v) for v in rows.cols[CATEGORY]})


def target(rows: Rows, variant: Variant) -> Floats:
    return rows.actual - base_forecast(rows.cols, variant)


def train_lightgbm(
    train: Rows, valid: Rows, variant: Variant, categories: list[str], *, rounds: int = 2000
) -> tuple[TreePredictor, dict[str, Any]]:
    import lightgbm

    names = [*numeric_features(variant), CATEGORY]
    dtrain = lightgbm.Dataset(
        design_matrix(train.cols, variant, categories),
        target(train, variant),
        feature_name=names,
        categorical_feature=[CATEGORY],
        free_raw_data=True,
    )
    dvalid = dtrain.create_valid(design_matrix(valid.cols, variant, categories), target(valid, variant))
    params = LIGHTGBM_PARAMS | {"min_data_in_leaf": min(200, max(20, len(train) // 500))}
    booster = lightgbm.train(
        params, dtrain, rounds, valid_sets=[dvalid], callbacks=[lightgbm.early_stopping(50, verbose=False)]
    )
    text = booster.model_to_string(num_iteration=booster.best_iteration)
    gain = booster.feature_importance("gain")
    share = gain / gain.sum() if gain.sum() else gain
    importance = {n: round(float(v), 4) for n, v in sorted(zip(names, share, strict=True), key=lambda p: -p[1])}
    return TreePredictor(text), params | {"rounds": booster.best_iteration, "importance": importance}


def fit(
    name: str, train: Rows, valid: Rows, variant: Variant, categories: list[str]
) -> tuple[Predictor, dict[str, Any]]:
    if name == "lightgbm":
        return train_lightgbm(train, valid, variant, categories)
    # LightGBM and PyTorch each bring their own OpenMP, and on macOS the two can hang or crash when one
    # process uses both. A process of its own also gives the network's memory back when it is done.
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(train_mlp, train, valid, variant, categories).result()


def train_mlp(
    train: Rows, valid: Rows, variant: Variant, categories: list[str], *, max_epochs: int = 30, seed: int = 7
) -> tuple[NetPredictor, dict[str, Any]]:
    import torch
    from torch import nn

    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    x_train = design_matrix(train.cols, variant, categories)
    x_valid = design_matrix(valid.cols, variant, categories)
    y_train, y_valid = target(train, variant), target(valid, variant)
    with np.errstate(all="ignore"):
        mean = np.nan_to_num(np.nanmean(x_train[:, :-1], axis=0))
        std = np.nan_to_num(np.nanstd(x_train[:, :-1], axis=0))
    std[std == 0] = 1.0
    scale = float(np.abs(y_train).mean()) or 1.0

    def tensors(x: Floats) -> tuple[Any, Any]:
        numeric = np.empty((len(x), 2 * (x.shape[1] - 1)), dtype=np.float32)
        for start in range(0, len(x), 250_000):  # in pieces, so millions of rows never exist twice in float64
            part = slice(start, start + 250_000)
            numeric[part] = NetPredictor.inputs(x[part], mean, std)
        return torch.from_numpy(numeric), torch.from_numpy(x[:, -1].astype(np.int64))

    size, hidden = NET_PARAMS["embedding"], NET_PARAMS["hidden"]
    embedding = nn.Embedding(len(categories) + 1, size)
    widths = [2 * (x_train.shape[1] - 1) + size, *hidden, 1]
    linears: Any = nn.ModuleList(nn.Linear(a, b) for a, b in itertools.pairwise(widths))

    def forward(numeric: Any, codes: Any) -> Any:
        h = torch.cat([numeric, embedding(codes)], dim=1)
        for i, layer in enumerate(linears):
            h = layer(h)
            if i < len(linears) - 1:
                h = torch.relu(h)
        return h[:, 0]

    params = [*embedding.parameters(), *linears.parameters()]
    optimizer = torch.optim.AdamW(params, lr=NET_PARAMS["lr"], weight_decay=1e-4)
    loss_fn = nn.L1Loss()
    n_train, c_train = tensors(x_train)
    n_valid, c_valid = tensors(x_valid)
    del x_valid
    t_train = torch.from_numpy((y_train / scale).astype(np.float32))
    t_valid = torch.from_numpy((y_valid / scale).astype(np.float32))

    best, best_state, waited, epochs = float("inf"), None, 0, 0
    for epoch in range(max_epochs):
        order = torch.from_numpy(rng.permutation(len(t_train)))
        for start in range(0, len(order), NET_PARAMS["batch"]):
            idx = order[start : start + NET_PARAMS["batch"]]
            codes = c_train[idx].clone()
            # Hide the route now and then, so the slot for routes unseen in training learns something sensible.
            codes[torch.rand(len(codes)) < 0.02] = len(categories)
            optimizer.zero_grad()
            loss_fn(forward(n_train[idx], codes), t_train[idx]).backward()
            optimizer.step()
        with torch.no_grad():
            loss = float(loss_fn(forward(n_valid, c_valid), t_valid))
        epochs = epoch + 1
        log.info("network epoch", epoch=epochs, valid_mae_s=round(float(loss) * scale, 2))
        if loss < best - 1e-5:
            best, waited = loss, 0
            best_state = [p.detach().clone() for p in params]
        else:
            waited += 1
            if waited >= NET_PARAMS["patience"]:
                break
    assert best_state is not None
    with torch.no_grad():
        for p, b in zip(params, best_state, strict=True):
            p.copy_(b)

    arrays = {"mean": mean, "std": std, "scale": np.array(scale), "embedding": embedding.weight.detach().numpy()}
    for i, layer in enumerate(linears):
        arrays[f"w{i}"] = layer.weight.detach().numpy()
        arrays[f"b{i}"] = layer.bias.detach().numpy()
    return NetPredictor(arrays), NET_PARAMS | {"epochs": epochs}


def reference_distribution(rows: Rows, variant: Variant, bins: int = 10) -> dict[str, dict[str, Any]]:
    """What each input looked like in training, for the drift check (forecast/monitor.py)."""
    out = {}
    for name in numeric_features(variant):
        v = as_float(rows.cols[name])
        known = v[~np.isnan(v)]
        edges: list[float] = []
        if len(known):
            edges = sorted({float(q) for q in np.quantile(known, np.linspace(0, 1, bins + 1)[1:-1])})
        counts = np.bincount(np.searchsorted(edges, known, side="left"), minlength=len(edges) + 1)
        out[name] = {
            "edges": edges,
            "shares": [round(float(c) / max(len(v), 1), 6) for c in counts],
            "null_share": round(float(np.isnan(v).mean()), 6),
        }
    return out
