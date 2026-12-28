"""Build the delay model's training rows, one service day at a time.

python -m stopwatch.jobs.build_features --from 2026-10-20 --to 2026-12-22 --source backfill
python -m stopwatch.jobs.build_features --from 2027-01-05 --source logged      # one day
python -m stopwatch.jobs.build_features --days 60 --source logged --skip-existing

Reads and writes LAKE_URL. A day that fails its checks is reported and not published; the exit code is 1
if any day failed. Days with no input are skipped and listed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from stopwatch.catalog.schedule import ScheduleCatalog
from stopwatch.forecast.checks import MIN_ROWS, check_features
from stopwatch.forecast.features import MissingInputError, Source, available_days, build_day, features_key
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.platform.config import get_settings
from stopwatch.platform.observability import get_logger

log = get_logger("features")


def report_key(agency_id: str, source: Source, d: date) -> str:
    return f"reports/features/source={source}/agency={agency_id}/service_date={d.isoformat()}.json"


def run(
    lake: BlobStore,
    agency_id: str,
    start: date,
    end: date,
    source: Source,
    workdir: Path,
    *,
    min_rows: int = MIN_ROWS,
    skip_existing: bool = False,
) -> dict[str, Any]:
    agency = get_agency(agency_id)
    catalog = ScheduleCatalog(lake, agency.id)
    summary: dict[str, Any] = {"source": source, "published": {}, "failed": {}, "skipped": []}
    done = set(available_days(lake, agency.id, source)) if skip_existing else set()
    d = start
    while d <= end:
        day = d.isoformat()
        if d in done:
            d += timedelta(days=1)
            continue
        try:
            build = build_day(agency, lake, catalog, d, source, workdir)
        except MissingInputError as exc:
            log.warning("day skipped", service_date=day, reason=str(exc))
            summary["skipped"].append(day)
        else:
            report = check_features(build.path, d, source, workdir, min_rows=min_rows)
            body = {
                **asdict(report),
                "passed": report.passed,
                "anchors": build.anchors,
                "history_days": build.history_days,
            }
            lake.put(
                report_key(agency.id, source, d),
                json.dumps(body, indent=2, default=str).encode(),
                content_type="application/json",
            )
            if report.passed:
                lake.put(
                    features_key(agency.id, source, d),
                    build.path.read_bytes(),
                    content_type="application/vnd.apache.parquet",
                )
                summary["published"][day] = build.rows
            else:
                log.error("checks failed; day not published", service_date=day, checks=report.failed)
                summary["failed"][day] = report.failed
            build.path.unlink()
        d += timedelta(days=1)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", type=date.fromisoformat)
    ap.add_argument("--days", type=int, help="instead of --from/--to: the last N complete service days")
    ap.add_argument("--to", dest="end", type=date.fromisoformat, help="default: same as --from")
    ap.add_argument("--source", choices=("logged", "backfill"), required=True)
    ap.add_argument("--agency", default="mbta")
    ap.add_argument("--min-rows", type=int, default=MIN_ROWS)
    ap.add_argument("--skip-existing", action="store_true", help="keep days that are already built")
    a = ap.parse_args()
    if (a.start is None) == (a.days is None):
        ap.error("give either --from (and optionally --to) or --days")
    if a.days:
        a.end = datetime.now(ZoneInfo(get_agency(a.agency).timezone)).date() - timedelta(days=1)
        a.start = a.end - timedelta(days=a.days - 1)
    end = a.end or a.start
    if end < a.start:
        ap.error("--to is before --from")
    with tempfile.TemporaryDirectory(prefix="features-") as tmp:
        summary = run(
            open_blobstore(get_settings().lake_url),
            a.agency,
            a.start,
            end,
            a.source,
            Path(tmp),
            min_rows=a.min_rows,
            skip_existing=a.skip_existing,
        )
    print(json.dumps(summary, indent=2))
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
