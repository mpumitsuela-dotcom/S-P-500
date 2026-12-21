"""
How often the morning session re-ranks and rebalances the whole book.

"daily" (the original behaviour) rebalances every morning. "weekly" rebalances
on the first morning session of each ISO week (Monday, or Tuesday after a Monday
holiday); the other mornings place no rebalance orders. The afternoon risk check
is not affected and still runs every day.

The date of the last full rebalance is kept in .state/, which is shared between
runners on the agent-state branch, so the cloud and the PC agree on it.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from config import STATE_DIR, STRATEGY

LAST_REBALANCE_FILE = STATE_DIR / "last_rebalance_date.txt"


def is_rebalance_day(today: date, last_rebalance: date | None, cadence: str | None = None) -> bool:
    cadence = (cadence or STRATEGY.rebalance_cadence).lower()
    if cadence != "weekly":
        return True
    if last_rebalance is None or last_rebalance > today:
        return True
    return last_rebalance.isocalendar()[:2] != today.isocalendar()[:2]


def read_last_rebalance(path: Path | None = None) -> date | None:
    path = path or LAST_REBALANCE_FILE
    try:
        return date.fromisoformat(path.read_text().strip())
    except (OSError, ValueError):
        return None


def write_last_rebalance(day: date, path: Path | None = None) -> None:
    path = path or LAST_REBALANCE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(day.isoformat() + "\n")
