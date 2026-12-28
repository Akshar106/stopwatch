"""Train the delay model, compare it with simple baselines and the live model, and promote it if it wins.

python -m stopwatch.jobs.train_delay --source backfill                 # train and report
python -m stopwatch.jobs.train_delay --source auto --promote           # what the weekly workflow runs
python -m stopwatch.jobs.train_delay --rollback                        # go back to the previous live model

Needs the training group: uv sync --all-extras --group train
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from stopwatch.forecast import registry, training
from stopwatch.forecast.card import ModelCard, Variant
from stopwatch.forecast.dataset import Rows, load_rows
from stopwatch.forecast.evaluate import compare, flatten, promotion_gate, score
from stopwatch.forecast.features import Source, available_days
from stopwatch.forecast.model import DelayModel, Floats, Predictor, as_float, keep_current_delay
from stopwatch.forecast.splits import DateSplit, NotEnoughDaysError, split_by_date
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.platform.config import get_settings
from stopwatch.platform.observability import get_logger

log = get_logger("train")
SPLIT = {"valid_days": 5, "test_days": 7, "gap_days": 1, "min_train_days": 14}
MAX_ROWS_PER_DAY = 100_000
EXPERIMENT = "delay-model"


def choose_source(lake: BlobStore, agency_id: str, split: dict[str, int]) -> Source:
    """Rows with the agency's forecast as soon as there are enough days of them."""
    try:
        split_by_date(available_days(lake, agency_id, "logged"), **split)
    except NotEnoughDaysError:
        return "backfill"
    return "logged"


def baselines(rows: Rows, source: Source) -> dict[str, Floats]:
    out = {
        "on_schedule": np.zeros(len(rows)),
        "usual_delay": np.nan_to_num(as_float(rows.cols["hist_delay_s"])),
        "keep_current_delay": keep_current_delay(rows.cols),
    }
    if source == "logged":
        out["mbta"] = as_float(rows.cols["agency_delay_s"])
    return out


def _score(pred: Floats, rows: Rows) -> dict[str, Any]:
    return score(pred, rows.actual, as_float(rows.cols["horizon_s"]), as_float(rows.cols["route_type"]))


def _fit(name: str, train: Rows, valid: Rows, variant: Variant, cats: list[str]) -> tuple[Predictor, dict[str, Any]]:
    if name == "lightgbm":
        return training.train_lightgbm(train, valid, variant, cats)
    return training.train_mlp(train, valid, variant, cats)


def run(
    lake: BlobStore,
    workdir: Path,
    *,
    agency_id: str = "mbta",
    source: Source | Literal["auto"] = "auto",
    models: Sequence[str] = ("lightgbm", "mlp"),
    promote: bool = False,
    tracking_uri: str | None = None,
    split: dict[str, int] | None = None,
    max_rows_per_day: int = MAX_ROWS_PER_DAY,
    until: date | None = None,
) -> dict[str, Any]:
    split_sizes = split or SPLIT
    chosen: Source = choose_source(lake, agency_id, split_sizes) if source == "auto" else source
    days = [d for d in available_days(lake, agency_id, chosen) if until is None or d <= until]
    parts: DateSplit = split_by_date(days, **split_sizes)
    log.info("loading", source=chosen, train=len(parts.train), valid=len(parts.valid), test=len(parts.test))
    train, valid, test = (
        load_rows(lake, agency_id, chosen, part, workdir, max_rows_per_day=max_rows_per_day)
        for part in (parts.train, parts.valid, parts.test)
    )

    variants: tuple[Variant, ...] = ("independent", "with_agency") if chosen == "logged" else ("independent",)
    categories = training.route_categories(train)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidates: dict[str, DelayModel] = {}
    valid_mae: dict[str, float] = {}
    for variant in variants:
        for name in models:
            predictor, params = _fit(name, train, valid, variant, categories)
            label = f"{name}_{variant}"
            card = ModelCard(
                version=f"{stamp}-{label.replace('_', '-')}",
                kind=predictor.kind,
                variant=variant,
                source=chosen,
                categories=categories,
                train_days=[d.isoformat() for d in parts.train],
                valid_days=[d.isoformat() for d in parts.valid],
                test_days=[d.isoformat() for d in parts.test],
                code_version=os.environ.get("GITHUB_SHA", get_settings().version),
                params=params,
            )
            candidates[label] = DelayModel(card, predictor)
            valid_mae[label] = float(np.abs(candidates[label].predict(valid.cols) - valid.actual).mean())
            log.info("trained", model=label, valid_mae_s=round(valid_mae[label], 2))

    # Chosen on validation days; the test days are only used to report and for the go-live decision.
    best = min(valid_mae, key=lambda k: valid_mae[k])
    model = candidates[best]
    predictions = baselines(test, chosen) | {k: m.predict(test.cols) for k, m in candidates.items()}
    results = {k: _score(p, test) for k, p in predictions.items()}
    model.card.test_mae_s = results[best]["mae_s"]
    model.card.reference = training.reference_distribution(train, model.card.variant)

    best_simple = min(("on_schedule", "usual_delay", "keep_current_delay"), key=lambda k: results[k]["mae_s"])
    report: dict[str, Any] = {
        "version": model.card.version,
        "best": best,
        "source": chosen,
        "rows": {"train": len(train), "valid": len(valid), "test": len(test)},
        "days": {k: [v[0].isoformat(), v[-1].isoformat(), len(v)] for k, v in asdict(parts).items()},
        "valid_mae_s": {k: round(v, 2) for k, v in valid_mae.items()},
        "test": results,
        "vs_best_simple": {"baseline": best_simple}
        | asdict(compare(predictions[best], predictions[best_simple], test.actual, test.day)),
    }
    if chosen == "logged":
        report["vs_mbta"] = asdict(compare(predictions[best], predictions["mbta"], test.actual, test.day))
        # The usual "actual" time leans on the MBTA's last prediction; these rows do not.
        seen = test.where(test.seen_at_stop)
        if len(seen):
            report["seen_at_stop"] = {
                best: _score(model.predict(seen.cols), seen),
                "mbta": _score(as_float(seen.cols["agency_delay_s"]), seen),
            }
    report["gate"] = _decide(lake, model, predictions, best, best_simple, test, chosen)

    registry.save_version(lake, model, report)
    if promote and report["gate"]["promote"]:
        registry.promote(lake, model.card.version, reason=f"beats {report['gate']['against']}")
        report["promoted"] = True
    if tracking_uri:
        _track(tracking_uri, report, candidates, workdir)
    return report


def _decide(
    lake: BlobStore,
    model: DelayModel,
    predictions: dict[str, Floats],
    best: str,
    best_simple: str,
    test: Rows,
    source: Source,
) -> dict[str, Any]:
    horizon = as_float(test.cols["horizon_s"])
    live = registry.current(lake)
    if live is None:
        against, reference = best_simple, predictions[best_simple]
    else:
        champion = registry.load_version(lake, live.version)
        if champion.card.variant == "with_agency" and source != "logged":
            return {"promote": False, "against": live.version, "reasons": ["live model needs logged rows"]}
        against, reference = live.version, champion.predict(test.cols)
    return asdict(promotion_gate(predictions[best], reference, test.actual, test.day, horizon, against=against))


def _track(uri: str, report: dict[str, Any], candidates: dict[str, DelayModel], workdir: Path) -> None:
    """One MLflow run per candidate and baseline, so they line up in one table."""
    os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")
    import mlflow

    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment(EXPERIMENT)
    for name, result in report["test"].items():
        with mlflow.start_run(run_name=f"{report['version'][:15]}-{name}"):
            candidate = candidates.get(name)
            mlflow.set_tags(
                {
                    "training_run": report["version"][:15],
                    "role": "model" if candidate else "baseline",
                    "selected": str(name == report["best"]),
                    "promoted": str(bool(report.get("promoted")) and name == report["best"]),
                }
            )
            mlflow.log_params({"source": report["source"], **{f"{k}_rows": v for k, v in report["rows"].items()}})
            mlflow.log_params({f"{k}_days": f"{v[0]}..{v[1]} ({v[2]})" for k, v in report["days"].items()})
            mlflow.log_metrics(flatten("test", result))
            if candidate:
                mlflow.log_params({k: v for k, v in candidate.card.params.items() if k != "importance"})
                mlflow.log_params({"variant": candidate.card.variant, "code_version": candidate.card.code_version})
                mlflow.log_metric("valid.mae_s", report["valid_mae_s"][name])
                mlflow.log_dict(candidate.card.params.get("importance", {}), "feature_importance.json")
            if name == report["best"]:
                mlflow.log_dict(report, "report.json")


def markdown(report: dict[str, Any]) -> str:
    """Short summary for the terminal and the GitHub Actions run page."""
    lines = [
        f"### Delay model {report['version']}",
        "",
        f"Trained on {report['days']['train'][2]} days, tested on {report['days']['test'][2]} later days "
        f"({report['days']['test'][0]} to {report['days']['test'][1]}), {report['source']} rows.",
        "",
        "| Forecast | Avg error (s) | 10 min | 20 min | 30 min | Within 1 min |",
        "|---|---|---|---|---|---|",
    ]
    for name, r in sorted(report["test"].items(), key=lambda kv: kv[1]["mae_s"]):
        h = r["by_horizon"]
        cells = " | ".join(str(h.get(k, "-")) for k in ("600", "1200", "1800"))
        mark = " (selected)" if name == report["best"] else ""
        lines.append(f"| {name}{mark} | {r['mae_s']} | {cells} | {r['within_60s_pct']}% |")
    gate = report["gate"]
    verdict = "passes" if gate["promote"] else "does not pass"
    lines += ["", f"Go-live check against `{gate['against']}`: **{verdict}**."]
    lines += [f"- {r}" for r in gate["reasons"]]
    if report.get("promoted"):
        lines += ["", "**Promoted: this model is now live.**"]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=("auto", "logged", "backfill"), default="auto")
    ap.add_argument("--models", default="lightgbm,mlp")
    ap.add_argument("--promote", action="store_true", help="make it live if it passes the go-live check")
    ap.add_argument("--rollback", action="store_true", help="make the previous live model live again")
    ap.add_argument("--agency", default="mbta")
    ap.add_argument("--max-rows-per-day", type=int, default=MAX_ROWS_PER_DAY)
    ap.add_argument("--tracking-uri", default=os.environ.get("MLFLOW_TRACKING_URI", "sqlite:///mlflow.db"))
    a = ap.parse_args()
    lake = open_blobstore(get_settings().lake_url)
    if a.rollback:
        print(json.dumps(asdict(registry.rollback(lake)), indent=2))
        return 0
    with tempfile.TemporaryDirectory(prefix="train-") as tmp:
        report = run(
            lake,
            Path(tmp),
            agency_id=a.agency,
            source=a.source,
            models=a.models.split(","),
            promote=a.promote,
            tracking_uri=a.tracking_uri or None,
            max_rows_per_day=a.max_rows_per_day,
        )
    summary = markdown(report)
    print(summary)
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(step_summary).open("a") as f:
            f.write(summary + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
