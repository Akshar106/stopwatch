"""Split service days into train / validation / test by date.

Rows from one day share weather, crowding and incidents. A random split puts near-copies of the same
delay on both sides and makes any model look good, so whole days move together and time only runs forward.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date


class NotEnoughDaysError(ValueError):
    pass


@dataclass(frozen=True)
class DateSplit:
    train: tuple[date, ...]
    valid: tuple[date, ...]  # model choice and early stopping
    test: tuple[date, ...]  # looked at once, at the end


def split_by_date(
    days: Iterable[date], *, valid_days: int = 7, test_days: int = 14, gap_days: int = 1, min_train_days: int = 14
) -> DateSplit:
    """The newest ``test_days`` are the test set, the ``valid_days`` before them validation, the rest train.

    ``gap_days`` are dropped between the parts: a service day's last trips run after midnight, into the
    next calendar day. Counts are days with data, so a collection outage does not shrink a part.
    """
    if min(valid_days, test_days, min_train_days) < 1 or gap_days < 0:
        raise ValueError("valid_days, test_days and min_train_days must be positive; gap_days cannot be negative")
    ordered = sorted(set(days))
    needed = min_train_days + gap_days + valid_days + gap_days + test_days
    if len(ordered) < needed:
        raise NotEnoughDaysError(f"need at least {needed} days of data, have {len(ordered)}")
    test_from = len(ordered) - test_days
    valid_from = test_from - gap_days - valid_days
    return DateSplit(
        train=tuple(ordered[: valid_from - gap_days]),
        valid=tuple(ordered[valid_from : valid_from + valid_days]),
        test=tuple(ordered[test_from:]),
    )
