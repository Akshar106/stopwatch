"""The daily job must work with exactly the S3 permissions Terraform gives it.

It once failed 7 nights out of 8 because it could not read its own quality reports, and then because it
could not delete old builds. Both only show up once there is history, so the job runs twice here.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from stopwatch.ingest.replay import replay_into_lake
from stopwatch.jobs import daily_rollup
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.config import get_settings, reset_settings_cache
from stopwatch.rollups import publish as pub
from stopwatch.rollups.quality import report_key
from tests.lambda_permissions import GuardedStore, s3_permissions
from tests.pipeline_helpers import SAMPLE_DATE, SAMPLE_RT, make_lake

D = date.fromisoformat(SAMPLE_DATE)


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_daily_job_has_every_permission_it_needs(env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lake, site = make_lake(tmp_path)
    replay_into_lake(SAMPLE_RT, get_agency("mbta"), lake, site)
    lake.put(report_key("mbta", D - timedelta(days=1)), b'{"stats": {"arrivals": 100}}')
    pub.publish(site, "20260101T000000Z", {"old.json": b"{}"}, {})
    stores = {
        lake.url: GuardedStore(lake, s3_permissions("daily-rollup", "lake", env)),
        site.url: GuardedStore(site, s3_permissions("daily-rollup", "site", env)),
    }
    monkeypatch.setenv("LAKE_URL", lake.url)
    monkeypatch.setenv("SITE_URL", site.url)
    monkeypatch.setattr(daily_rollup, "database_configured", lambda: False)
    monkeypatch.setattr(daily_rollup, "open_blobstore", stores.__getitem__)
    monkeypatch.setattr(pub, "KEEP_BUILDS", 1)
    reset_settings_cache()
    try:
        assert get_settings().lake_url in stores
        summary = daily_rollup.run(D, force=True)
    finally:
        reset_settings_cache()
    assert summary["published"] and summary["agencies"]["mbta"]["predictions"] > 100
    assert pub.list_builds(site) == [summary["build_id"]]


def test_a_failed_cleanup_does_not_fail_the_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, site = make_lake(tmp_path)
    monkeypatch.setattr(pub, "KEEP_BUILDS", 1)
    allowed = {"GetObject": ["*"], "PutObject": ["*"], "ListBucket": ["*"]}
    for build_id in ("B1", "B2"):
        pub.publish(GuardedStore(site, allowed), build_id, {"a.json": b"{}"}, {"build_id": build_id})
    assert pub.list_builds(site) == ["B1", "B2"]
