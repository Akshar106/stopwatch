"""Where does a trained model win, and could it be cheating? Reads a saved version; changes nothing.

python -m stopwatch.jobs.check_delay                    # the newest saved version
python -m stopwatch.jobs.check_delay --version <name>

A large gain can come from a leak or from a weak baseline, so this prints the gain over the best simple
guess for each kind of trip, and counts rows whose inputs were seen after the forecast was made.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from stopwatch.forecast import registry
from stopwatch.forecast.dataset import Rows, load_rows
from stopwatch.forecast.evaluate import MODE_NAMES, compare
from stopwatch.forecast.features import features_key
from stopwatch.forecast.lake import fetch_all
from stopwatch.forecast.model import Floats, as_float
from stopwatch.jobs.train_delay import SIMPLE, baselines
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.platform.config import get_settings
from stopwatch.platform.duck import connect

ALL_ROWS = 10_000_000


def groups(rows: Rows) -> dict[str, NDArray[np.bool_]]:
    c = rows.cols
    delay, mode = as_float(c["trip_last_delay_s"]), as_float(c["route_type"])
    last_seen = as_float(c["stop_sequence"]) - as_float(c["trip_stops_to_go"])
    out = {
        "all trips": np.ones(len(rows), dtype=bool),
        "seen only at first stop": last_seen <= 1,
        "already under way": last_seen > 1,
        "now early by 2+ min": delay < -120,
        "now within 2 min": np.abs(delay) <= 120,
        "now late by 2-10 min": (delay > 120) & (delay <= 600),
        "now late by 10+ min": delay > 600,
    }
    out |= {MODE_NAMES.get(int(m), f"mode {int(m)}"): mode == m for m in np.unique(mode[~np.isnan(mode)])}
    out |= {f"{int(h) // 60} min ahead": c["horizon_s"] == h for h in np.unique(c["horizon_s"])}
    return out | {str(d): rows.day == d for d in np.unique(rows.day)}


def late_inputs(lake: BlobStore, agency: str, source: Any, days: list[date], workdir: Path) -> dict[str, int]:
    """Rows that used something observed after the forecast moment, or whose answer was already known."""
    files = ", ".join(
        f"'{p.as_posix()}'" for p in fetch_all(lake, [features_key(agency, source, d) for d in days], workdir)
    )
    con = connect(workdir)
    row = con.execute(f"""
        SELECT count(*), count(*) FILTER (trip_obs_at > asof_ts), count(*) FILTER (route_obs_at > asof_ts),
               count(*) FILTER (prev_vehicle_obs_at > asof_ts), count(*) FILTER (label_observed_at <= asof_ts),
               count(*) FILTER (label_remaining_s <= 0)
        FROM read_parquet([{files}], hive_partitioning=false)""").fetchone()
    con.close()
    assert row is not None
    names = ("rows", "trip input too new", "route input too new", "vehicle ahead too new", "answer already seen")
    return dict(zip((*names, "arrived but not seen yet"), map(int, row), strict=True))


def run(lake: BlobStore, workdir: Path, version: str | None = None, agency: str = "mbta") -> str:
    if version is None:
        cards = [k for k in lake.list(f"{registry.ROOT}/versions/") if k.endswith("/card.json")]
        if not cards:
            raise SystemExit("no saved model yet; run make train first")
        version = max(cards).split("/")[-2]
    model = registry.load_version(lake, version)
    card = model.card
    days = [date.fromisoformat(d) for d in card.test_days]
    source: Any = card.source
    rows = load_rows(lake, agency, source, days, workdir, max_rows_per_day=ALL_ROWS)
    guesses = baselines(rows, source)
    pred = model.predict(rows.cols)
    simple = {k: guesses[k] for k in SIMPLE}

    def mae(p: Floats, mask: NDArray[np.bool_]) -> float:
        return float(np.abs(p[mask] - rows.actual[mask]).mean())

    lines = [f"### Check of {version}", "", f"{len(rows):,} rows, {days[0]} to {days[-1]}.", ""]
    lines += [
        "| Trips | Share | Model (s) | Best simple guess (s) | Better by | Which guess |",
        "|---|---|---|---|---|---|",
    ]
    for name, mask in groups(rows).items():
        if not mask.any():
            continue
        best = min(simple, key=lambda k: mae(simple[k], mask))
        ours, theirs = mae(pred, mask), mae(simple[best], mask)
        share, gain = 100 * mask.mean(), 100 * (1 - ours / theirs)
        lines.append(f"| {name} | {share:.1f}% | {ours:.1f} | {theirs:.1f} | {gain:.1f}% | {best} |")
    everyone = np.ones(len(rows), dtype=bool)
    best = min(simple, key=lambda k: mae(simple[k], everyone))
    c = compare(pred, simple[best], rows.actual, rows.day)
    lines += ["", f"Overall vs `{best}`: {c.improvement_pct}% better, {c.difference_s} s"]
    lines[-1] += f" (95% interval {c.ci_low_s} to {c.ci_high_s} s, {c.days} days)."
    late = late_inputs(lake, agency, source, days, workdir)
    lines += ["", "Leak check: " + ", ".join(f"{k} {v:,}" for k, v in late.items()) + "."]
    used = sorted((card.params.get("importance") or {}).items(), key=lambda kv: -kv[1])[:8]
    lines += ["", "Inputs used most: " + ", ".join(f"{k} {100 * v:.0f}%" for k, v in used) + "."]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="check-") as tmp:
        print(run(open_blobstore(get_settings().lake_url), Path(tmp), a.version))
    return 0


if __name__ == "__main__":
    sys.exit(main())
