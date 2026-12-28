"""Lambda entry point, after the daily rollup: grade yesterday's forecasts and prepare today's history table.

python -m stopwatch.jobs.forecast_nightly                    # yesterday (agency local time)
python -m stopwatch.jobs.forecast_nightly --date 2027-01-10
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from stopwatch.forecast.features import write_history
from stopwatch.forecast.monitor import evaluate_day, publish
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.platform.config import get_settings
from stopwatch.platform.observability import get_logger

log = get_logger("forecast_nightly")


def run(lake: BlobStore, site: BlobStore, agency_id: str, service_date: date | None, workdir: Path) -> dict[str, Any]:
    agency = get_agency(agency_id)
    d = service_date or datetime.now(ZoneInfo(agency.timezone)).date() - timedelta(days=1)
    # First, because live scoring needs it today; grading yesterday can be re-run at any time.
    history_days = write_history(agency, lake, d + timedelta(days=1), workdir)
    result = evaluate_day(agency, lake, d, workdir)
    doc = publish(agency, lake, site, d)
    summary = {
        "agency": agency_id,
        "service_date": d.isoformat(),
        "history_days": history_days,
        "graded": result.report["n"] if result.report else 0,
        "mae_s": result.report["mae_s"] if result.report else None,
        "agency_mae_s": result.report["agency_mae_s"] if result.report else None,
        "status": doc["status"] if doc else "no_forecasts",
        "findings": [f["text"] for f in doc["findings"]] if doc else [],
    }
    (log.warning if summary["findings"] else log.info)("forecast check", **summary)
    return summary


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    settings = get_settings()
    lake, site = open_blobstore(settings.lake_url), open_blobstore(settings.site_url)
    d = date.fromisoformat(event["date"]) if event and event.get("date") else None
    results = []
    for agency_id in settings.agency_ids:
        with tempfile.TemporaryDirectory(prefix="forecast-") as tmp:
            results.append(run(lake, site, agency_id, d, Path(tmp)))
    return {"results": results}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date")
    print(json.dumps(handler({"date": ap.parse_args().date}, None), indent=2))
    sys.exit(0)
