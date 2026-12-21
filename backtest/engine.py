"""
Walk-forward backtest engine.

No-lookahead enforcement: at each rebalance date T, the factor engine only
ever sees price rows with date <= T (enforced by slicing prices before
calling compute_combined_scores - see _prices_as_of). Fundamentals are
deliberately excluded from the backtest (see research/signals.py docstring)
because free-tier point-in-time fundamentals aren't available.

Rebalance cadence: monthly by default (SP500_REBALANCE_FREQ env var can
change this), which is standard for a factor strategy - the twice-daily
cadence the user asked for is a LIVE-TRADING operational cadence (checking
guards / reacting to news twice a day), not a backtestable "alpha refresh
twice a day" claim, because there's no reason to think re-scoring value/
momentum/quality factors intraday produces new information. This
distinction is called out explicitly in the guide.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

from config import STRATEGY
from execution.paper_broker import SimulationBroker
from execution.rebalancer import compute_rebalance_orders, execute_orders
from portfolio.construction import add_core_holding, annualized_vols, build_target_portfolio
from portfolio.risk import apply_vol_target, estimate_portfolio_volatility
from research.signals import compute_combined_scores

logger = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    equity_curve: pd.Series
    benchmark_curve: pd.Series
    rebalance_log: list[dict]
    stop_log: list[dict] | None = None


def _prices_as_of(prices: pd.DataFrame, as_of: pd.Timestamp, min_history_days: int = 260,
                  max_calendar_days: int = 460) -> pd.DataFrame:
    """Rows up to and including `as_of` (no look-ahead). Only the last ~15 months are kept:
    the factors use at most 12-1 month momentum (about 273 trading days), so older rows
    change nothing and only slow a daily-cadence backtest down."""
    lo = as_of - pd.Timedelta(days=max_calendar_days)
    return prices[(prices["date"] <= as_of) & (prices["date"] > lo)]


def _month_end_dates(all_dates: pd.DatetimeIndex) -> list[pd.Timestamp]:
    s = pd.Series(all_dates, index=all_dates)
    return list(s.groupby([all_dates.year, all_dates.month]).max())


def _week_end_dates(all_dates: pd.DatetimeIndex) -> list[pd.Timestamp]:
    s = pd.Series(all_dates, index=all_dates)
    iso = all_dates.isocalendar()
    return list(s.groupby([iso["year"].to_numpy(), iso["week"].to_numpy()]).max())


def _day_ends(all_dates: pd.DatetimeIndex) -> list[pd.Timestamp]:
    return list(all_dates)


def run_backtest(
    prices: pd.DataFrame,
    sector_map: dict[str, str],
    benchmark_prices: pd.Series,
    starting_cash: float = 100_000.0,
    warmup_days: int = 260,
    freq: str = "M",
    max_turnover: float | None = None,
    membership=None,
    simulate_stop_loss: bool = False,
) -> BacktestResult:
    """
    prices: long frame [symbol, date, open, high, low, close, volume] for the whole backtest period
    benchmark_prices: Series indexed by date, e.g. SPY close, for comparison. When
        STRATEGY.core_etf_weight > 0 it is also the price of the core index fund.
    freq: "M" = rebalance on the last trading day of each month, "W" = each week,
        "D" = every trading day (the live agent's daily morning rebalance).
    max_turnover: cap per rebalance as a share of equity (None = the live default, 35%;
        use 1.0 for a full rebalance on a slow cadence).
    membership: optional callable (timestamp) -> set of symbols that were in the index
        on that date. Only those are eligible to be bought (point-in-time universe,
        removes the "future winners joined later" part of survivorship bias).
    simulate_stop_loss: sell a whole position at the close once it is STRATEGY.stop_loss_pct
        below its average cost, and don't buy it back for STRATEGY.stop_loss_cooldown_days
        (the live afternoon check runs at about 3:10 PM, so this is an approximation).
    """
    all_dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    if len(all_dates) <= warmup_days:
        raise ValueError(f"Not enough price history ({len(all_dates)} days) for a {warmup_days}-day warmup")

    tradeable_dates = all_dates[warmup_days:]
    if freq == "D":
        period_ends = _day_ends(all_dates)
    else:
        period_ends = _week_end_dates(all_dates) if freq == "W" else _month_end_dates(all_dates)
    tradeable_set = set(tradeable_dates)
    rebalance_dates = {d for d in period_ends if d in tradeable_set}

    core_symbol = STRATEGY.core_etf_symbol
    core_weight = STRATEGY.core_etf_weight
    stop_pct = STRATEGY.stop_loss_pct if simulate_stop_loss else 0.0
    cooldown_days = STRATEGY.stop_loss_cooldown_days

    broker = SimulationBroker(starting_cash)
    equity_points: dict[pd.Timestamp, float] = {}
    rebalance_log: list[dict] = []
    stop_log: list[dict] = []
    cooldown_until: dict[str, pd.Timestamp] = {}

    daily_close = prices.pivot(index="date", columns="symbol", values="close").sort_index()
    bench = benchmark_prices.sort_index()

    for current_date in tradeable_dates:
        day_prices = daily_close.loc[current_date].dropna()
        if core_weight > 0 and current_date in bench.index and pd.notna(bench.loc[current_date]):
            day_prices = day_prices.copy()
            day_prices[core_symbol] = float(bench.loc[current_date])
        broker.mark_to_market(day_prices.to_dict())

        if stop_pct > 0:
            for sym, pos in list(broker.get_positions().items()):
                if sym == core_symbol or sym not in day_prices.index or pos.qty <= 0:
                    continue
                move = float(day_prices[sym]) / pos.avg_entry_price - 1.0
                if move <= -stop_pct and pos.market_value >= STRATEGY.min_stop_check_dollars:
                    broker.submit_order(sym, pos.qty, "sell", price=float(day_prices[sym]))
                    cooldown_until[sym] = current_date + pd.Timedelta(days=cooldown_days)
                    stop_log.append({"date": str(current_date.date()), "symbol": sym, "move": move})

        if current_date in rebalance_dates:
            hist = _prices_as_of(prices, current_date)
            scores = compute_combined_scores(hist, sector_map, fundamentals=None)
            held = set(broker.get_positions()) - {core_symbol}
            eligible = set(day_prices.index)
            if membership is not None:
                eligible &= set(membership(current_date)) | held
            blocked = {s for s, until in cooldown_until.items() if until >= current_date} - held  # live: day 7 included
            scores = scores[scores.index.isin(eligible) & ~scores.index.isin(blocked)]
            vols = annualized_vols(hist) if STRATEGY.weighting_scheme == "inverse_vol" else None
            target = build_target_portfolio(scores, sector_map, held=held, vols=vols)

            weights_series = target.set_index("symbol")["target_weight"]
            realized_vol = estimate_portfolio_volatility(hist, weights_series)
            scaled_weights = apply_vol_target(weights_series, realized_vol)
            target = target.assign(target_weight=target["symbol"].map(scaled_weights))
            target = add_core_holding(target, core_symbol, core_weight)

            equity = broker.get_account_equity()
            orders = compute_rebalance_orders(target, broker.get_positions(), equity, day_prices, max_turnover=max_turnover)
            results = execute_orders(broker, orders, latest_prices=day_prices)
            traded = sum(abs(r["qty"]) * float(day_prices.get(r["symbol"], 0.0)) for r in results if r.get("status") == "filled")
            invested = sum(p.market_value for p in broker.get_positions().values()) / max(broker.get_account_equity(), 1e-9)
            rebalance_log.append({"date": str(current_date.date()), "orders": results, "realized_vol": realized_vol,
                                  "traded_dollars": traded, "equity": equity, "invested": invested})
            logger.info("Rebalanced on %s: %d orders", current_date.date(), len(orders))

        equity_points[current_date] = broker.get_account_equity()

    equity_curve = pd.Series(equity_points).sort_index()
    benchmark_curve = benchmark_prices.reindex(equity_curve.index).ffill()
    return BacktestResult(equity_curve=equity_curve, benchmark_curve=benchmark_curve, rebalance_log=rebalance_log,
                          stop_log=stop_log)
