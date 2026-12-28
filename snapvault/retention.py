"""Which snapshots to keep. Pure: dates in, decisions out."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime


@dataclass(frozen=True)
class Policy:
    """Keep the newest snapshot of each of the last N hours, days, ... that have one."""

    last: int = 0
    hourly: int = 0
    daily: int = 0
    weekly: int = 0
    monthly: int = 0
    yearly: int = 0

    def __post_init__(self) -> None:
        if any(getattr(self, field.name) < 0 for field in fields(self)):
            raise ValueError("a retention policy cannot keep a negative number")

    @property
    def keeps_nothing(self) -> bool:
        return not any(getattr(self, field.name) for field in fields(self))


_PERIODS: dict[str, Callable[[datetime], object]] = {
    "hourly": lambda t: (t.year, t.month, t.day, t.hour),
    "daily": lambda t: (t.year, t.month, t.day),
    "weekly": lambda t: t.isocalendar()[:2],
    "monthly": lambda t: (t.year, t.month),
    "yearly": lambda t: t.year,
}


def to_keep(times_ns: Sequence[int], policy: Policy) -> set[int]:
    """Indexes of the snapshots that stay. Periods are in UTC, weeks are ISO weeks."""
    newest_first = sorted(range(len(times_ns)), key=lambda i: (times_ns[i], i), reverse=True)
    kept = set(newest_first[: policy.last])
    for rule, period in _PERIODS.items():
        seen: set[object] = set()
        for index in newest_first:
            if len(seen) == getattr(policy, rule):
                break
            slot = period(datetime.fromtimestamp(times_ns[index] // 10**9, UTC))
            if slot not in seen:
                seen.add(slot)
                kept.add(index)
    return kept
