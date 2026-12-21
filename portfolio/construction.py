"""
Turns combined factor scores into a risk-constrained target portfolio.

Approach: pick the top N names by combined_score, weight them
proportional to (score - min_score) so higher-conviction names get more
weight, then iteratively cap any position or sector that breaches its
limit and redistribute the excess to uncapped names. This iterative
capping is the same style of hard-constraint approach used in the prior
build - it's simple, deterministic, and easy to unit test, as opposed to
a full mean-variance optimizer (which would need a covariance estimate
and a solver dependency this build deliberately avoids for transparency).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from config import STRATEGY


def select_top_names(
    scores: pd.DataFrame, num_positions: int | None = None, held: set[str] | None = None, rank_buffer: int | None = None
) -> pd.DataFrame:
    """Top N by combined_score, with a rebalance band: names already held that
    still rank within N + rank_buffer keep their place (best-ranked first), and
    the remaining slots are filled from the top of the ranking. `scores` must be
    sorted best-first (compute_combined_scores does that)."""
    n = num_positions or STRATEGY.num_positions
    buffer = STRATEGY.rank_buffer if rank_buffer is None else rank_buffer
    if not held or buffer <= 0:
        return scores.head(n).copy()
    in_band = scores.head(n + buffer).index
    keep = [s for s in in_band if s in held][:n]
    fill = [s for s in scores.index if s not in keep][: n - len(keep)]
    chosen = set(keep) | set(fill)
    return scores.loc[[s for s in scores.index if s in chosen]].copy()


def annualized_vols(prices: pd.DataFrame, lookback_days: int = 126) -> pd.Series:
    """Annualized daily-return volatility per symbol over the trailing window (for inverse-vol weights)."""
    pivot = prices.pivot(index="date", columns="symbol", values="close").sort_index().tail(lookback_days + 1)
    vol = pivot.pct_change().std() * np.sqrt(252)
    return vol.replace([np.inf, -np.inf], np.nan).dropna()


def _initial_weights(selected: pd.DataFrame, scheme: str | None = None, vols: pd.Series | None = None) -> pd.Series:
    scheme = (scheme or STRATEGY.weighting_scheme).lower()
    if scheme == "equal":
        return pd.Series(1.0 / len(selected), index=selected.index)
    if scheme == "inverse_vol" and vols is not None:
        v = vols.reindex(selected.index)
        v = v.fillna(v.median() if v.notna().any() else 1.0).clip(lower=0.05)
        raw = 1.0 / v
        return raw / raw.sum()
    # "score" (original): proportional to score above the lowest chosen score
    raw = selected["combined_score"] - selected["combined_score"].min() + 0.01  # keep strictly positive
    return raw / raw.sum()


def cap_and_redistribute(
    weights: pd.Series,
    sector_map: dict[str, str],
    max_position_weight: float | None = None,
    max_sector_weight: float | None = None,
    max_iterations: int = 50,
) -> pd.Series:
    """
    Iteratively enforce per-position and per-sector caps, redistributing
    any excess weight pro-rata across uncapped names, until stable or
    max_iterations is hit (guards against pathological inputs where caps
    can't all be satisfied, e.g. one sector with too few eligible names -
    in that case the loop exits and the (still-capped-at-position-level)
    result is returned rather than looping forever).
    """
    max_pos = max_position_weight if max_position_weight is not None else STRATEGY.max_position_weight
    max_sec = max_sector_weight if max_sector_weight is not None else STRATEGY.max_sector_weight

    w = weights.copy()
    sectors = pd.Series({s: sector_map.get(s) for s in w.index})

    for _ in range(max_iterations):
        changed = False

        over_position = w[w > max_pos]
        if not over_position.empty:
            excess = (over_position - max_pos).sum()
            w.loc[over_position.index] = max_pos
            uncapped = w.index.difference(over_position.index)
            if len(uncapped) > 0 and excess > 1e-9:
                w.loc[uncapped] += excess * (w.loc[uncapped] / w.loc[uncapped].sum())
            changed = True

        sector_totals = w.groupby(sectors).sum()
        over_sectors = sector_totals[sector_totals > max_sec]
        if not over_sectors.empty:
            for sector, total in over_sectors.items():
                members = sectors[sectors == sector].index
                scale = max_sec / total
                excess = (w.loc[members] * (1 - scale)).sum()
                w.loc[members] *= scale
                other = w.index.difference(members)
                if len(other) > 0 and excess > 1e-9:
                    w.loc[other] += excess * (w.loc[other] / w.loc[other].sum())
            changed = True

        if not changed:
            break

    return w / w.sum()  # renormalize for float drift


def build_target_portfolio(
    scores: pd.DataFrame,
    sector_map: dict[str, str],
    num_positions: int | None = None,
    held: set[str] | None = None,
    vols: pd.Series | None = None,
) -> pd.DataFrame:
    """
    Returns a DataFrame [symbol, sector, combined_score, target_weight]
    for the selected names, respecting position/sector caps and leaving
    STRATEGY.cash_buffer uninvested.
    """
    selected = select_top_names(scores, num_positions, held)
    raw_weights = _initial_weights(selected, vols=vols)
    capped = cap_and_redistribute(raw_weights, sector_map)
    investable = 1.0 - STRATEGY.cash_buffer
    final_weights = capped * investable

    out = selected.copy()
    out.index = out.index.rename("symbol")  # scores may arrive with an unnamed or differently-named index
    out["target_weight"] = final_weights
    return out.reset_index()[["symbol", "sector", "combined_score", "target_weight"]]


CORE_SECTOR = "Index fund (core)"


def add_core_holding(target: pd.DataFrame, symbol: str | None = None, weight: float | None = None) -> pd.DataFrame:
    """Core-satellite: scale the stock weights by (1 - weight) and add one index-fund row
    holding `weight` of the investable money. weight <= 0 returns the target unchanged.
    Call it after any volatility scaling of the stock book, so the core is never scaled."""
    symbol = (symbol or STRATEGY.core_etf_symbol).upper()
    weight = STRATEGY.core_etf_weight if weight is None else weight
    if weight <= 0:
        return target
    weight = min(weight, 1.0)
    out = target[target["symbol"] != symbol].copy()
    out["target_weight"] = out["target_weight"] * (1.0 - weight)
    core = pd.DataFrame([{
        "symbol": symbol, "sector": CORE_SECTOR, "combined_score": float("nan"),
        "target_weight": weight * (1.0 - STRATEGY.cash_buffer),
    }])
    return pd.concat([out, core], ignore_index=True)
