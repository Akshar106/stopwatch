"""The delay model end to end on a simulated network: collect, train, go live, forecast, grade, retrain."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pytest

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.core.gtfs import service_day_reference
from stopwatch.forecast import registry
from stopwatch.forecast.card import CATEGORY, NUMERIC, ModelCard
from stopwatch.forecast.dataset import load_rows
from stopwatch.forecast.features import available_days, build_day, features_key
from stopwatch.forecast.live import LiveState, live_state_key, read_lines
from stopwatch.forecast.model import DelayModel, NetPredictor, keep_current_delay, load_predictor
from stopwatch.forecast.monitor import published_key
from stopwatch.forecast.predictions import compact_predictions
from stopwatch.jobs import build_features, check_delay, forecast_nightly, train_delay
from stopwatch.jobs.forecast_score import SETTLE_S, Scorer
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.rollups.compact import compact_day
from tests.lambda_permissions import GuardedStore, s3_permissions
from tests.simulated_transit import Network

MBTA = get_agency("mbta")
FIRST = date(2026, 11, 2)
DAYS = [FIRST + timedelta(days=i) for i in range(18)]
LIVE_DAY = DAYS[-1] + timedelta(days=1)
SPLIT = {"valid_days": 2, "test_days": 4, "gap_days": 1, "min_train_days": 10}


class ZeroCorrection:
    """A stand-in model: forecasts exactly the base (keep the current delay)."""

    kind = "mlp"

    @staticmethod
    def install(lake: BlobStore, version: str, source: str = "logged") -> None:
        n = len(NUMERIC)
        arrays = {
            "mean": np.zeros(n),
            "std": np.ones(n),
            "scale": np.array(1.0),
            "embedding": np.zeros((4, 1)),
            "w0": np.zeros((1, 2 * n + 1)),
            "b0": np.zeros(1),
        }
        card = ModelCard(version, "mlp", "independent", source, ["1", "39", "Red"], ["2026-11-01"], [], [])
        registry.save_version(lake, DelayModel(card, NetPredictor(arrays)), {})
        registry.promote(lake, version, "test")


@pytest.fixture(scope="module")
def world() -> Iterator[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        lake, site = open_blobstore(f"file://{root}/lake"), open_blobstore(f"file://{root}/site")
        net = Network()
        net.install_schedule(lake, root)
        catalog = ScheduleCatalog(lake, "mbta")
        for d in DAYS:
            net.write_day(lake, d, seed=1)
            compact_day(MBTA, lake, catalog, d, root / "w")
            compact_predictions(MBTA, lake, catalog, d, root / "w")
        for source in ("logged", "backfill"):
            built = build_features.run(lake, "mbta", DAYS[0], DAYS[-1], source, root / "w", min_rows=500)  # type: ignore[arg-type]
            assert built["failed"] == {} and len(built["published"]) == len(DAYS)
        yield {"root": root, "lake": lake, "site": site, "net": net, "catalog": catalog}


def _run_live(world: dict, d: date, *, every_s: int = 60, workdir: str = "live") -> list[dict]:
    """Run the scorer through a day the way the scheduler would."""
    lake: BlobStore = world["lake"]
    ref = int(service_day_reference(d, "America/New_York").timestamp())
    results = []
    guarded = GuardedStore(lake, s3_permissions("forecast-score", "lake"))
    scorer = Scorer(guarded, "mbta", world["root"] / workdir)
    for now in range(ref + 6 * 3600 - 2400, ref + 13 * 3600, every_s):
        results.append(scorer.run(now + SETTLE_S))
    return results


def _forecasts(lake: BlobStore, d: date) -> list[dict]:
    keys = lake.list(f"forecasts/agency=mbta/dt={d}/")
    return [r for k in keys for r in read_lines(lake.get(k).data)]  # type: ignore[union-attr]


def test_live_features_equal_training_features(world: dict) -> None:
    """The most important test here: a model must see live exactly what it saw in training."""
    lake, net, root = world["lake"], world["net"], world["root"]
    d = LIVE_DAY
    ZeroCorrection.install(lake, "parity")
    forecast_nightly.write_history(MBTA, lake, d, root / "w")
    net.write_day(lake, d, seed=1)
    results = _run_live(world, d)
    assert {r["outcome"] for r in results} == {"ok"}
    live = {(r["trip_id"], r["stop_sequence"], r["horizon_s"]): r for r in reversed(_forecasts(lake, d))}

    compact_day(MBTA, lake, world["catalog"], d, root / "w")
    compact_predictions(MBTA, lake, world["catalog"], d, root / "w")
    build = build_day(MBTA, lake, world["catalog"], d, "logged", root / "w")
    cur = duckdb.connect().execute(f"SELECT * FROM '{build.path}'")
    names = [c[0] for c in cur.description]
    offline = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
    assert len(offline) > 4000
    columns = [*NUMERIC, "agency_delay_s", "has_vehicle", CATEGORY, "asof_ts"]
    known = 0
    for row in offline:
        got = live[(row["trip_id"], row["stop_sequence"], row["horizon_s"])]
        assert {c: got[c] for c in columns} == {
            c: pytest.approx(row[c]) if isinstance(row[c], float) else row[c] for c in columns
        }
        known += row["trip_last_delay_s"] is not None and row["prev_vehicle_delay_s"] is not None
    assert known > 1000  # the comparison was not just nulls

    # Zero correction, so the forecast is the documented base: keep the current delay.
    base = keep_current_delay({c: np.array([r[c] for r in live.values()], dtype=float) for c in NUMERIC})
    assert np.allclose([r["forecast_delay_s"] for r in live.values()], base, atol=0.06)


def test_scorer_catches_up_after_an_outage_and_never_repeats(world: dict) -> None:
    lake, net = world["lake"], world["net"]
    d = LIVE_DAY + timedelta(days=1)
    ZeroCorrection.install(lake, "outage")
    lake.delete(live_state_key("mbta"))
    net.write_day(lake, d, seed=1)
    noon = int(service_day_reference(d, "America/New_York").timestamp()) + 9 * 3600
    scorer = Scorer(lake, "mbta", world["root"] / "outage")
    first = scorer.run(noon)
    assert first["minutes"] == 44 and first["forecasts"] > 0  # cold start: the last 45 min, less the settle time
    assert scorer.run(noon)["minutes"] == 0
    assert scorer.run(noon + 600)["minutes"] == 10  # ten missed minutes are worked through
    state = LiveState.loads(lake.get(live_state_key("mbta")).data)  # type: ignore[union-attr]
    assert state.cursor == noon + 600 - 60


def test_scorer_waits_for_a_model(tmp_path: Path) -> None:
    lake = open_blobstore(f"file://{tmp_path}/lake")
    Network().install_schedule(lake, tmp_path)
    assert Scorer(lake, "mbta", tmp_path / "w").run(1_800_000_000)["outcome"] == "no_model"


def test_training_learns_goes_live_and_is_graded(world: dict) -> None:
    pytest.importorskip("lightgbm")
    lake, site, net, root = world["lake"], world["site"], world["net"], world["root"]
    for key in lake.list("models/"):
        lake.delete(key)
    tracking = f"sqlite:///{root}/mlflow.db"
    has_training_group = _has("torch") and _has("mlflow")
    models = ("lightgbm", "mlp") if has_training_group else ("lightgbm",)
    report = train_delay.run(
        lake,
        root / "t",
        source="auto",
        models=models,
        promote=True,
        split=SPLIT,
        until=DAYS[-1],
        tracking_uri=tracking if has_training_group else None,
    )
    assert report["source"] == "logged"
    test = report["test"]
    assert test[report["best"]]["mae_s"] < 0.9 * test["keep_current_delay"]["mae_s"]
    assert test["lightgbm_with_agency"]["mae_s"] < test["mbta"]["mae_s"]  # the simulated agency is beatable
    assert report["vs_best_simple"]["ci_low_s"] > 0
    assert report["gate"]["against"] in train_delay.SIMPLE and report["promoted"]
    assert "Promoted" in train_delay.markdown(report)
    live = registry.current(lake)
    assert live is not None and live.version == report["version"]
    if has_training_group:
        _check_tracking(tracking, report)

    checked = check_delay.run(lake, root / "check", report["version"])
    assert "Leak check" in checked and "already under way" in checked
    assert "trip input too new 0, route input too new 0, vehicle ahead too new 0, answer already seen 0" in checked

    # Same data again: the new model is no better than the live one, so nothing changes.
    again = train_delay.run(lake, root / "t2", models=("lightgbm",), promote=True, split=SPLIT, until=DAYS[-1])
    assert not again["gate"]["promote"] and "promoted" not in again
    assert registry.current(lake) == live

    # A new day arrives, is forecast live, and is graded that night.
    d = LIVE_DAY + timedelta(days=3)
    forecast_nightly.write_history(MBTA, lake, d, root / "w")
    net.write_day(lake, d, seed=1)
    _run_live(world, d, every_s=120, workdir="graded")
    compact_day(MBTA, lake, world["catalog"], d, root / "w")
    compact_predictions(MBTA, lake, world["catalog"], d, root / "w")
    summary = forecast_nightly.run(
        GuardedStore(lake, s3_permissions("forecast-nightly", "lake")),
        GuardedStore(site, s3_permissions("forecast-nightly", "site")),
        "mbta",
        d,
        root / "n",
    )
    assert summary["graded"] > 4000 and summary["mae_s"] < summary["agency_mae_s"]
    doc = json.loads(site.get(published_key("mbta")).data)  # type: ignore[union-attr]
    assert doc["model"]["version"] == live.version and doc["days"][-1]["service_date"] == d.isoformat()
    assert doc["days"][-1]["scored_pct"] == 100.0 and set(doc["recent"]["by_horizon"]) == {"600", "1200", "1800"}
    assert doc["recent"]["mae_s"] == pytest.approx(summary["mae_s"])

    # Rolling back is one step.
    ZeroCorrection.install(lake, "bad-model")
    assert registry.rollback(lake).version == live.version


def test_monitor_notices_a_day_unlike_the_training_data(world: dict) -> None:
    lake, site, net, root = world["lake"], world["site"], world["net"], world["root"]
    live = registry.current(lake)
    if live is None or not live.version.startswith("20"):
        pytest.skip("runs after the training test")
    d = LIVE_DAY + timedelta(days=5)
    forecast_nightly.write_history(MBTA, lake, d, root / "w")
    net.write_day(lake, d, seed=1, shock=6.0)  # a storm
    _run_live(world, d, every_s=300, workdir="storm")
    compact_day(MBTA, lake, world["catalog"], d, root / "w")
    compact_predictions(MBTA, lake, world["catalog"], d, root / "w")
    summary = forecast_nightly.run(lake, site, "mbta", d, root / "n2")
    assert summary["status"] != "ok"
    assert any("training data" in f for f in summary["findings"])


def test_backfill_model_does_not_guess_about_trips_that_have_not_left(world: dict) -> None:
    lake = world["lake"]
    d = LIVE_DAY + timedelta(days=7)
    ZeroCorrection.install(lake, "from-backfill", source="backfill")
    lake.delete(live_state_key("mbta"))
    world["net"].write_day(lake, d, seed=1)
    _run_live(world, d, every_s=300, workdir="backfill")
    rows = _forecasts(lake, d)
    assert rows and all(r["trip_last_delay_s"] is not None for r in rows)


def test_rows_load_by_day_and_respect_the_cap(world: dict) -> None:
    lake, root = world["lake"], world["root"]
    assert available_days(lake, "mbta", "logged") == DAYS
    everything = load_rows(lake, "mbta", "logged", DAYS[:2], root / "l", max_rows_per_day=10**9)
    capped = load_rows(lake, "mbta", "logged", DAYS[:2], root / "l", max_rows_per_day=1000)
    assert set(everything.day) == {d.isoformat() for d in DAYS[:2]}
    assert 1000 < len(capped) < 0.35 * len(everything)
    assert lake.get(features_key("mbta", "logged", DAYS[0])) is not None


def test_pytorch_never_loads_next_to_lightgbm(world: dict) -> None:
    """On a Mac the two hang or crash when they share a process."""
    if not (_has("torch") and _has("lightgbm")):
        pytest.skip("needs the training group")
    code = (
        "import sys\n"
        "from datetime import date\n"
        "from pathlib import Path\n"
        "from stopwatch.forecast import training\n"
        "from stopwatch.forecast.dataset import load_rows\n"
        "from stopwatch.platform.blobstore import open_blobstore\n"
        "if __name__ == '__main__':\n"
        "    lake, day, work = open_blobstore(sys.argv[1]), date.fromisoformat(sys.argv[2]), Path(sys.argv[3])\n"
        "    rows = load_rows(lake, 'mbta', 'logged', [day], work, max_rows_per_day=2000)\n"
        "    cats = training.route_categories(rows)\n"
        "    kinds = [training.fit(m, rows, rows, 'with_agency', cats)[0].kind for m in ('lightgbm', 'mlp')]\n"
        "    assert kinds == ['lightgbm', 'mlp'] and 'lightgbm' in sys.modules and 'torch' not in sys.modules\n"
    )
    script = world["root"] / "both_models.py"
    script.write_text(code)
    args = [sys.executable, str(script), world["lake"].url, DAYS[0].isoformat(), str(world["root"] / "b")]
    subprocess.run(args, check=True, cwd=Path(__file__).parents[2])


def test_network_in_numpy_matches_pytorch(world: dict) -> None:
    torch = pytest.importorskip("torch")
    from stopwatch.forecast import training

    rows = load_rows(world["lake"], "mbta", "logged", DAYS[:3], world["root"] / "l", max_rows_per_day=2000)
    cats = training.route_categories(rows)
    net, params = training.train_mlp(rows, rows, "with_agency", cats, max_epochs=2)
    assert params["epochs"] == 2
    again = load_predictor("mlp", net.payload())
    from stopwatch.forecast.model import design_matrix

    x = design_matrix(rows.cols, "with_agency", cats)
    a = net.arrays
    h = torch.cat(
        [
            torch.from_numpy(NetPredictor.inputs(x, a["mean"], a["std"])),
            torch.from_numpy(a["embedding"])[torch.from_numpy(x[:, -1].astype(np.int64))],
        ],
        dim=1,
    )
    for i in range(3):
        h = torch.nn.functional.linear(h, torch.from_numpy(a[f"w{i}"]), torch.from_numpy(a[f"b{i}"]))
        h = torch.relu(h) if i < 2 else h
    assert np.allclose(again.correction(x), h[:, 0].numpy() * a["scale"])
    unseen = dict(rows.cols) | {CATEGORY: np.array(["brand-new"] * len(rows))}
    assert np.isfinite(again.correction(design_matrix(unseen, "with_agency", cats))).all()


def test_nightly_job_runs_without_the_ml_packages() -> None:
    """It ships in jobs.zip, which has DuckDB but neither NumPy nor LightGBM."""
    code = (
        "import sys, stopwatch.jobs.forecast_nightly, stopwatch.jobs.daily_rollup;"
        "bad = {'numpy', 'lightgbm', 'torch', 'mlflow'} & set(sys.modules); sys.exit(f'imports {bad}' if bad else 0)"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).parents[2], env={"PYTHONPATH": "src"})


def _has(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None


def _check_tracking(uri: str, report: dict) -> None:
    import mlflow

    mlflow.set_tracking_uri(uri)
    runs = mlflow.search_runs(experiment_names=[train_delay.EXPERIMENT])
    assert set(runs["tags.role"]) == {"model", "baseline"} and len(runs) == len(report["test"])
    selected = runs[runs["tags.selected"] == "True"].iloc[0]
    assert selected["metrics.test.mae_s"] == report["test"][report["best"]]["mae_s"]
    assert selected["tags.promoted"] == "True"
