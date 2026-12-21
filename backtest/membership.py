"""
Point-in-time S&P 500 membership for backtests, rebuilt from today's list and
Wikipedia's "Selected changes to the list of S&P 500 components" table.

Rolling the changes back from today gives, for any past date, the set of names
that were in the index then. A backtest that only buys those names no longer
picks stocks before they joined the index (the joiners are often the big
winners: they joined *because* they grew), which is the part of survivorship
bias that flatters momentum most. Names that left the index are added back
when their price history is available.

Limits, stated plainly: Wikipedia's change table is not an official record and
can have gaps; names that went bankrupt or were bought out often have no price
history, so some losers are still missing; a reused ticker can point to a
different company. Results are less biased, not unbiased.
"""
from __future__ import annotations

import io
import logging

import pandas as pd

logger = logging.getLogger(__name__)


def _ticker(v) -> str | None:
    return v.strip().upper() if isinstance(v, str) and v.strip() else None


def parse_changes_table(tables: list[pd.DataFrame]) -> pd.DataFrame:
    """Find the changes table among pd.read_html tables and return [date, added, removed]."""
    for tbl in tables:
        cols = [" ".join(str(c) for c in col) if isinstance(col, tuple) else str(col) for col in tbl.columns]
        low = [c.lower() for c in cols]
        date_i = next((i for i, c in enumerate(low) if "date" in c), None)
        add_i = next((i for i, c in enumerate(low) if "added" in c and ("ticker" in c or "symbol" in c)),
                     next((i for i, c in enumerate(low) if "added" in c), None))
        rem_i = next((i for i, c in enumerate(low) if "removed" in c and ("ticker" in c or "symbol" in c)),
                     next((i for i, c in enumerate(low) if "removed" in c), None))
        if None in (date_i, add_i, rem_i):
            continue
        out = pd.DataFrame({
            "date": pd.to_datetime(tbl.iloc[:, date_i], errors="coerce"),
            "added": tbl.iloc[:, add_i],
            "removed": tbl.iloc[:, rem_i],
        }).dropna(subset=["date"])
        for c in ("added", "removed"):
            out[c] = pd.Series([_ticker(v) for v in out[c]], index=out.index, dtype=object)
        return out.sort_values("date").reset_index(drop=True)
    headers = [[" ".join(map(str, c)) if isinstance(c, tuple) else str(c) for c in tbl.columns][:8] for tbl in tables[:6]]
    raise ValueError(f"no S&P 500 changes table found; table headers seen: {headers}")


def fetch_changes() -> pd.DataFrame:
    import requests

    from data.universe import WIKI_URL

    resp = requests.get(WIKI_URL, headers={"User-Agent": "sp500-agent-research/1.0 (educational use)"}, timeout=20)
    resp.raise_for_status()
    return parse_changes_table(pd.read_html(io.StringIO(resp.text)))


class Membership:
    """Callable: Membership(current, changes)(date) -> set of symbols in the index on that date."""

    def __init__(self, current: set[str], changes: pd.DataFrame):
        self.current = {s.upper() for s in current}
        ch = changes.copy()
        for c in ("added", "removed"):
            ch[c] = pd.Series([_ticker(v) for v in ch[c]], index=ch.index, dtype=object)
        self.changes = ch.sort_values("date", ascending=False).reset_index(drop=True)
        self._cache: dict[pd.Timestamp, frozenset[str]] = {}

    def __call__(self, when) -> frozenset[str]:
        when = pd.Timestamp(when).normalize()
        if when in self._cache:
            return self._cache[when]
        members = set(self.current)
        for row in self.changes.itertuples():
            if row.date <= when:
                break
            # undo a change that happened after `when`
            if isinstance(row.added, str):
                members.discard(row.added)
            if isinstance(row.removed, str):
                members.add(row.removed)
        result = frozenset(members)
        self._cache[when] = result
        return result

    def removed_since(self, start) -> set[str]:
        start = pd.Timestamp(start)
        rem = self.changes[self.changes["date"] > start]["removed"]
        return {s for s in rem if isinstance(s, str)} - self.current
