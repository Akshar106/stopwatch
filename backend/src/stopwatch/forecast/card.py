"""What the model needs as input, and the description stored with every trained version.

No NumPy here: the nightly check runs from the small jobs package, which does not ship it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Variant = Literal["independent", "with_agency"]

NUMERIC: tuple[str, ...] = (
    "horizon_s",
    "route_type",
    "direction_id",
    "sched_hour",
    "iso_dow",
    "sched_remaining_s",
    "stop_sequence",
    "trip_last_delay_s",
    "trip_last_obs_age_s",
    "trip_stops_to_go",
    "route_recent_delay_s",
    "route_recent_n",
    "prev_vehicle_delay_s",
    "prev_vehicle_age_s",
    "hist_delay_s",
    "hist_stop_n",
)
AGENCY_NUMERIC: tuple[str, ...] = ("agency_delay_s", "has_vehicle")
CATEGORY = "route_id"


def numeric_features(variant: Variant) -> tuple[str, ...]:
    return NUMERIC + AGENCY_NUMERIC if variant == "with_agency" else NUMERIC


@dataclass
class ModelCard:
    """Everything about a trained model except its weights."""

    version: str
    kind: str
    variant: Variant
    source: str  # which training rows: logged | backfill
    categories: list[str]
    train_days: list[str]
    valid_days: list[str]
    test_days: list[str]
    test_mae_s: float | None = None
    code_version: str = "dev"
    params: dict[str, Any] = field(default_factory=dict)
    # Training distribution of each input, for drift monitoring: {feature: {edges, shares, null_share}}
    reference: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def needs_trip_state(self) -> bool:
        """Backfill rows only cover trips under way, so such a model has never seen a trip yet to leave."""
        return self.source == "backfill"
