from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from stopwatch.forecast.splits import NotEnoughDaysError, split_by_date

DAYS = [date(2026, 10, 20) + timedelta(days=i) for i in range(60)]


def test_time_only_runs_forward_and_days_are_never_shared() -> None:
    shuffled = random.Random(1).sample(DAYS, len(DAYS))
    s = split_by_date(shuffled + DAYS[:5])
    assert max(s.train) < min(s.valid) <= max(s.valid) < min(s.test)
    assert (len(s.train), len(s.valid), len(s.test)) == (37, 7, 14)
    assert s.test[-1] == DAYS[-1]
    assert min(s.valid) - max(s.train) == timedelta(days=2)  # one whole day dropped between the parts
    assert min(s.test) - max(s.valid) == timedelta(days=2)


def test_refuses_to_split_too_little_data() -> None:
    assert len(split_by_date(DAYS[:37]).train) == 14
    with pytest.raises(NotEnoughDaysError, match="at least 37 days of data, have 36"):
        split_by_date(DAYS[:36])


def test_rejects_nonsense_sizes() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        split_by_date(DAYS, test_days=0)
