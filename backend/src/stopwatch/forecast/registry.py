"""Model versions in the lake, and the pointer to the one that is live.

A version's files never change. Going live is a single small write (``current.json``), so switching and
rolling back take one request and can never leave a half-updated model.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from stopwatch.platform.blobstore import BlobStore

from .card import ModelCard

if TYPE_CHECKING:
    from .model import DelayModel

ROOT = "models/delay"
CURRENT_KEY = f"{ROOT}/current.json"


class NoModelError(RuntimeError):
    pass


@dataclass(frozen=True)
class Current:
    version: str
    promoted_at: str
    previous: str | None
    reason: str


def _key(version: str, name: str) -> str:
    return f"{ROOT}/versions/{version}/{name}"


def save_version(lake: BlobStore, model: DelayModel, report: dict[str, Any]) -> None:
    version = model.card.version
    # The card goes last: a version without one is an interrupted upload and is never loaded.
    lake.put(_key(version, "weights"), model.predictor.payload(), content_type="application/octet-stream")
    lake.put(_key(version, "report.json"), json.dumps(report, indent=2).encode(), content_type="application/json")
    lake.put(_key(version, "card.json"), model.card_json(), content_type="application/json")


def load_card(lake: BlobStore, version: str) -> ModelCard:
    blob = lake.get(_key(version, "card.json"))
    if blob is None:
        raise NoModelError(f"model version {version!r} not found")
    return ModelCard(**json.loads(blob.data))


def load_version(lake: BlobStore, version: str) -> DelayModel:
    from .model import DelayModel, load_predictor  # NumPy: only where a model is actually used

    card = load_card(lake, version)
    weights = lake.get(_key(version, "weights"))
    if weights is None:
        raise NoModelError(f"model version {version!r} has no weights")
    return DelayModel(card, load_predictor(card.kind, weights.data))


def current(lake: BlobStore) -> Current | None:
    blob = lake.get(CURRENT_KEY)
    return Current(**json.loads(blob.data)) if blob else None


def promote(lake: BlobStore, version: str, reason: str) -> Current:
    """Make ``version`` live. Compare-and-swap, so two training runs cannot overwrite each other."""
    if lake.get(_key(version, "card.json")) is None:
        raise NoModelError(f"model version {version!r} not found")
    blob = lake.get(CURRENT_KEY)
    previous = json.loads(blob.data)["version"] if blob else None
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    new = Current(version=version, promoted_at=now, previous=previous, reason=reason)
    body = json.dumps(asdict(new), indent=2).encode()
    if blob is None:
        lake.put(CURRENT_KEY, body, content_type="application/json", if_none_match=True)
    else:
        lake.put(CURRENT_KEY, body, content_type="application/json", if_match=blob.etag)
    return new


def rollback(lake: BlobStore) -> Current:
    live = current(lake)
    if live is None or live.previous is None:
        raise NoModelError("no previous model to roll back to")
    return promote(lake, live.previous, reason=f"rollback from {live.version}")
