"""Container entry point: forecast every new minute of data (EventBridge Scheduler, every minute).

Works through whatever has arrived since the last run, so a missed minute is caught up, not lost. Does
nothing until a model has been promoted.
"""

from __future__ import annotations

import gzip
import json
import re
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from stopwatch.forecast import registry
from stopwatch.forecast.live import (
    LiveState,
    ReferenceData,
    forecast_rows,
    forecasts_key,
    live_state_key,
    predict,
    read_lines,
    usable_arrivals,
)
from stopwatch.forecast.model import DelayModel
from stopwatch.platform.agencies import get_agency
from stopwatch.platform.blobstore import BlobStore, open_blobstore
from stopwatch.platform.config import get_settings
from stopwatch.platform.observability import get_logger

log = get_logger("forecast")

SETTLE_S = 45  # the ingest tick writes arrivals, then predictions; give it time to finish both
WARM_UP_S = 45 * 60  # on a cold start, replay enough to fill the 30-minute route window
MAX_MINUTES_PER_RUN = 60
REFERENCE_MAX_AGE_S = 3600


class Scorer:
    """Holds what a warm container can reuse: the model and the schedule."""

    def __init__(self, lake: BlobStore, agency_id: str, workdir: Path) -> None:
        self.lake, self.agency, self.workdir = lake, get_agency(agency_id), workdir
        self.model: DelayModel | None = None
        self.reference: ReferenceData | None = None
        self.reference_at = 0.0

    def _refresh(self, now: float) -> None:
        live = registry.current(self.lake)
        if live is None:
            self.model = None
        elif self.model is None or self.model.card.version != live.version:
            self.model = registry.load_version(self.lake, live.version)
            log.info("model loaded", version=live.version)
        if self.reference is None or now - self.reference_at > REFERENCE_MAX_AGE_S:
            self.reference = ReferenceData(self.agency, self.lake, self.workdir)  # picks up new schedules and history
            self.reference_at = now

    def _pending(self, after: int, until: int) -> list[tuple[int, str]]:
        """(feed timestamp, UTC day) of every minute with data in (after, until], oldest first."""
        found = set()
        day = datetime.fromtimestamp(after, UTC).date()
        while day <= datetime.fromtimestamp(until, UTC).date():
            for kind in ("events", "predictions"):
                for key in self.lake.list(f"{kind}/agency={self.agency.id}/dt={day}/"):
                    m = re.search(r"/(\d+)\.jsonl\.gz$", key)
                    if m and after < int(m.group(1)) <= until:
                        found.add((int(m.group(1)), day.isoformat()))
            day += timedelta(days=1)
        return sorted(found)

    def _read(self, kind: str, day: str, ts: int) -> list[dict[str, Any]]:
        blob = self.lake.get(f"{kind}/agency={self.agency.id}/dt={day}/{ts}.jsonl.gz")
        return read_lines(blob.data) if blob else []

    def run(self, now: float) -> dict[str, Any]:
        started = time.monotonic()
        self._refresh(now)
        if self.model is None:
            return {"agency": self.agency.id, "outcome": "no_model"}
        assert self.reference is not None
        blob = self.lake.get(live_state_key(self.agency.id))
        state = LiveState.loads(blob.data) if blob else LiveState()
        # Also after a long outage: old forecasts are of no use, but the last 45 minutes of arrivals are.
        after = max(state.cursor, int(now) - WARM_UP_S)
        pending = self._pending(after, int(now) - SETTLE_S)[:MAX_MINUTES_PER_RUN]
        made = 0
        for ts, day in pending:
            state.observe(ts, usable_arrivals(self._read("events", day, ts), self.reference))
            oldest = (datetime.fromtimestamp(ts, UTC) - timedelta(days=2)).date().isoformat()
            state.forget(ts, oldest)
            self.reference.forget(oldest)
            rows = predict(self.model, forecast_rows(self._read("predictions", day, ts), state, self.reference))
            if rows:
                scored_at = int(now + time.monotonic() - started)
                body = "\n".join(json.dumps(r | {"scored_at": scored_at}, separators=(",", ":")) for r in rows)
                self.lake.put(
                    forecasts_key(self.agency.id, day, ts),
                    gzip.compress((body + "\n").encode(), mtime=0),
                    content_type="application/gzip",
                )
            made += len(rows)
            state.cursor = ts
        if pending:
            args: dict[str, Any] = {"if_match": blob.etag} if blob else {"if_none_match": True}
            self.lake.put(live_state_key(self.agency.id), state.dumps(), content_type="application/gzip", **args)
        return {
            "agency": self.agency.id,
            "outcome": "ok",
            "model": self.model.card.version,
            "minutes": len(pending),
            "forecasts": made,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }


_scorers: dict[str, Scorer] = {}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    settings = get_settings()
    lake = open_blobstore(settings.lake_url)
    results = []
    for agency_id in settings.agency_ids:
        if agency_id not in _scorers:
            _scorers[agency_id] = Scorer(lake, agency_id, Path(tempfile.mkdtemp(prefix="forecast-")))
        result = _scorers[agency_id].run(time.time())
        log.info("scored", **result)
        results.append(result)
    return {"results": results}


if __name__ == "__main__":
    print(json.dumps(handler({}, None), indent=2))
    sys.exit(0)
