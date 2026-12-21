#!/usr/bin/env python3
"""
Backtest the agent's settings on real Alpaca history and compare variants.

    python scripts/run_backtest.py --years 6

Each variant sets its own cadence (daily like the live agent, weekly or monthly).

Downloads daily bars for today's S&P 500 constituents plus SPY once, then runs
each variant (a set of SP500_* environment overrides) in its own process so the
frozen STRATEGY config really changes. Writes results/backtest/summary.md,
results.json and one tearsheet per variant.

What this CAN tell you: how the price-based part of the strategy (momentum and
low volatility, re-weighted to sum to 1) behaves across several market regimes,
and how much each variant trades.
What it CANNOT tell you (stated plainly in the output as well):
  - value, quality and research/news factors are not tested: free data has no
    point-in-time history for them;
  - survivorship bias is reduced, not removed: buys are limited to the names that
    were in the index on each date (rebuilt from Wikipedia's change list), but
    names that went bust or were bought out often have no prices;
  - the stop-loss is simulated at the close; the drawdown halt and news trims are not.
A backtest is evidence about the design, never a promise about future returns.
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "results" / "backtest"

# Price-only factors: momentum and low-vol are renormalised to sum to 1, so the
# variants differ in the momentum / low-vol mix, number of names, caps, band,
# weighting, cadence, volatility overlay, stop-loss and the index-fund core.
# Keys starting with "_" are run options, not environment overrides:
#   _freq: D (daily, like the live agent), W or M;  _turnover: cap per rebalance;
#   _stop: simulate the 12% stop-loss and 7-day cooldown.
OFF = "9.99"  # a volatility target this high never scales the book down
_LIVE = {"SP500_NUM_POSITIONS": "20", "SP500_MAX_POSITION_WEIGHT": "0.10", "SP500_WEIGHT_MOMENTUM": "0.35",
         "SP500_WEIGHT_LOW_VOL": "0.05", "SP500_RANK_BUFFER": "10", "SP500_WEIGHTING": "score",
         "SP500_TARGET_VOL": "0.20", "SP500_CORE_WEIGHT": "0", "_freq": "D", "_turnover": "0.35", "_stop": "1"}
_NEW = {"SP500_NUM_POSITIONS": "30", "SP500_MAX_POSITION_WEIGHT": "0.06", "SP500_WEIGHT_MOMENTUM": "0.35",
        "SP500_WEIGHT_LOW_VOL": "0.05", "SP500_RANK_BUFFER": "20", "SP500_WEIGHTING": "inverse_vol",
        "SP500_TARGET_VOL": OFF, "SP500_CORE_WEIGHT": "0", "_freq": "W", "_turnover": "1.0", "_stop": "0"}
VARIANTS: dict[str, dict[str, str]] = {
    "L0_live_today": dict(_LIVE),
    "L1_live_no_vol_overlay": {**_LIVE, "SP500_TARGET_VOL": OFF},
    "L2_live_no_stop_loss": {**_LIVE, "_stop": "0"},
    "N1_weekly_equal_20": {**_NEW, "SP500_NUM_POSITIONS": "20", "SP500_MAX_POSITION_WEIGHT": "0.10",
                           "SP500_WEIGHTING": "equal"},
    "N2_weekly_invvol_30": dict(_NEW),
    "N3_N2_with_stop_loss": {**_NEW, "_stop": "1"},
    "N4_N2_monthly": {**_NEW, "_freq": "M"},
    "N5_core50_plus_N2": {**_NEW, "SP500_CORE_WEIGHT": "0.50"},
    "N6_core70_plus_N2": {**_NEW, "SP500_CORE_WEIGHT": "0.70"},
    "N7_core50_plus_N1": {**_NEW, "SP500_NUM_POSITIONS": "20", "SP500_MAX_POSITION_WEIGHT": "0.10",
                          "SP500_WEIGHTING": "equal", "SP500_CORE_WEIGHT": "0.50"},
    "Z_check_index_fund_only": {**_NEW, "SP500_CORE_WEIGHT": "1.0"},  # sanity check: should track SPY
}
LEFT_INDEX_SECTOR = "Left the index (sector unknown)"


def load_or_fetch(years: int, cache: Path):
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    from data.alpaca_data import get_daily_bars
    from data.universe import get_sector_map

    sector_map = get_sector_map()
    end = date.today()
    start = end - timedelta(days=int(years * 365.25) + 5)
    changes = None
    try:
        from backtest.membership import Membership, fetch_changes

        changes = fetch_changes()
        removed = Membership(set(sector_map), changes).removed_since(pd.Timestamp(start))
        for s in removed:
            sector_map.setdefault(s, LEFT_INDEX_SECTOR)
        print(f"Point-in-time membership from {changes.attrs.get('source', '?')}: {len(changes)} dated changes; "
              f"{len(removed)} names that left the index added back", flush=True)
    except Exception as exc:  # the backtest still runs, with the old survivorship-biased universe
        print(f"WARNING: could not build point-in-time membership ({exc}); using today's members only", flush=True)
    symbols = sorted(sector_map)
    print(f"Downloading {len(symbols)} symbols, {start} -> {end} ...", flush=True)
    prices = get_daily_bars(symbols, start, end)
    spy = get_daily_bars(["SPY"], start, end).set_index("date")["close"]
    data = {"prices": prices, "sector_map": sector_map, "benchmark": spy, "changes": changes}
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps(data))
    return data


def run_one(name: str, data_path: Path, freq: str, max_turnover: float, stop: bool) -> None:
    """Runs inside a subprocess whose environment already holds the variant's overrides."""
    from backtest.engine import run_backtest
    from backtest.membership import Membership
    from backtest.metrics import compute_stats, render_tearsheet_html, significance_verdict

    data = pickle.loads(data_path.read_bytes())
    membership = None
    if data.get("changes") is not None:
        current = {s for s, sec in data["sector_map"].items() if sec != LEFT_INDEX_SECTOR}
        membership = Membership(current, data["changes"])
    result = run_backtest(data["prices"], data["sector_map"], data["benchmark"], starting_cash=100_000,
                          freq=freq, max_turnover=max_turnover, membership=membership, simulate_stop_loss=stop)
    stats = compute_stats(result.equity_curve, result.benchmark_curve)
    years = max(stats.n_days / 252.0, 1e-6)
    traded = sum(r.get("traded_dollars", 0.0) for r in result.rebalance_log)
    avg_equity = float(result.equity_curve.mean())
    invested = [r["invested"] for r in result.rebalance_log if "invested" in r]
    eq = result.equity_curve
    bmc = result.benchmark_curve
    yearly = {}
    for y, grp in eq.groupby(eq.index.year):
        bm = bmc.reindex(grp.index).ffill()
        yearly[str(y)] = {"strategy": float(grp.iloc[-1] / grp.iloc[0] - 1), "spy": float(bm.iloc[-1] / bm.iloc[0] - 1)}
    # How often it was ahead of SPY over rolling 1-year windows (252 trading days)
    rel = (eq / eq.shift(252)) - (bmc / bmc.shift(252))
    rel = rel.dropna()
    out = {
        "variant": name, "from": str(eq.index[0].date()), "to": str(eq.index[-1].date()), "days": stats.n_days,
        "total_return": stats.total_return, "spy_total_return": stats.benchmark_total_return,
        "cagr": stats.annualized_return, "spy_cagr": stats.benchmark_annualized_return,
        "vol": stats.annualized_vol, "sharpe": stats.sharpe, "max_drawdown": stats.max_drawdown,
        "alpha": stats.alpha_annualized, "beta": stats.beta, "t_alpha": stats.t_stat_alpha,
        "annual_turnover": traded / avg_equity / years if avg_equity else 0.0,
        "rebalances": len(result.rebalance_log), "by_year": yearly,
        "avg_invested": float(sum(invested) / len(invested)) if invested else None,
        "stop_losses": len(result.stop_log or []),
        "share_of_1y_windows_ahead": float((rel > 0).mean()) if len(rel) else None,
        "worst_1y_gap": float(rel.min()) if len(rel) else None,
        "settings": {k: v for k, v in VARIANTS.get(name, {}).items()},
        "point_in_time_universe": membership is not None,
        "verdict": significance_verdict(stats),
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / f"{name}.json").write_text(json.dumps(out, indent=2))
    (OUT_DIR / f"{name}_tearsheet.html").write_text(
        render_tearsheet_html(stats, result.equity_curve, result.benchmark_curve, title=f"sp500_agent backtest - {name}"))
    print(f"{name}: total {stats.total_return:+.1%} vs SPY {stats.benchmark_total_return:+.1%}", flush=True)


def _pct(v, signed=False) -> str:
    if v is None:
        return "-"
    return f"{v:+.1%}" if signed else f"{v:.0%}"


def summarize() -> str:
    rows = [json.loads(p.read_text()) for p in sorted(OUT_DIR.glob("*.json")) if p.name != "results.json"]
    if not rows:
        return "No results."
    lines = [
        f"# Backtest summary ({rows[0]['from']} to {rows[0]['to']}, {rows[0]['days']} trading days)",
        "",
        "| Variant | Total return | SPY | CAGR | Vol | Sharpe | Max drawdown | Beta | Alpha/yr | t(alpha) | Turnover/yr | Avg invested | Ahead of SPY (1-yr windows) | Worst 1-yr gap | Stop-losses |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['variant']} | {r['total_return']:+.1%} | {r['spy_total_return']:+.1%} | {r['cagr']:+.1%} | {r['vol']:.1%} | "
            f"{r['sharpe']:.2f} | {r['max_drawdown']:.1%} | {r['beta']:.2f} | {r['alpha']:+.1%} | {r['t_alpha']:.2f} | {r['annual_turnover']:.0%} | "
            f"{_pct(r.get('avg_invested'))} | {_pct(r.get('share_of_1y_windows_ahead'))} | {_pct(r.get('worst_1y_gap'), signed=True)} | "
            f"{r.get('stop_losses', 0)} |")
    years = sorted({y for r in rows for y in r["by_year"]})
    lines += ["", "## Return by calendar year (strategy / SPY)", "", "| Variant | " + " | ".join(years) + " |",
              "|---|" + "---|" * len(years)]
    for r in rows:
        cells = [f"{r['by_year'][y]['strategy']:+.1%} / {r['by_year'][y]['spy']:+.1%}" if y in r["by_year"] else "-" for y in years]
        lines.append(f"| {r['variant']} | " + " | ".join(cells) + " |")
    lines += [
        "", "## Read this before trusting any number", "",
        "- Universe: point-in-time S&P 500 membership rebuilt from Wikipedia's change list when it could be fetched (see each variant's json); names that left the index are included where Alpaca has their prices, bankrupt or bought-out names often are not, so some bias remains.",
        "- Prices are adjusted for splits and dividends (total return), as is SPY.",
        "- Only the price factors (momentum, low volatility) are tested. Value, quality and news/analyst research are NOT: free data has no history for them.",
        "- Survivorship bias: today's S&P 500 members only. Companies that dropped out are missing, so every variant looks better than it really was.",
        "- The stop-loss is simulated at the daily close (live checks at about 3:10 PM); the drawdown halt and news trims are not simulated.",
        "- t(alpha) below about 2 means the outperformance is not distinguishable from luck.",
        "- A backtest is evidence about the design, not a promise about future returns.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=6)
    ap.add_argument("--freq", choices=["D", "W", "M"], default="W",
                    help="default cadence; each variant may set its own (_freq)")
    ap.add_argument("--max-turnover", type=float, default=1.0, help="per-rebalance cap (1.0 = full rebalance)")
    ap.add_argument("--stop", type=int, default=0, help="(internal) simulate the stop-loss")
    ap.add_argument("--variant", help="(internal) run one variant in this process")
    ap.add_argument("--data", default=str(ROOT / ".cache" / "backtest_data.pkl"))
    args = ap.parse_args()
    data_path = Path(args.data)

    if args.variant:
        run_one(args.variant, data_path, args.freq, args.max_turnover, bool(args.stop))
        return 0

    for old in OUT_DIR.glob("*") if OUT_DIR.exists() else []:
        old.unlink()
    load_or_fetch(args.years, data_path)
    failed = []
    for name, overrides in VARIANTS.items():
        env = {**os.environ, **{k: v for k, v in overrides.items() if not k.startswith("_")}}
        cmd = [sys.executable, __file__, "--variant", name, "--freq", overrides.get("_freq", args.freq),
               "--max-turnover", overrides.get("_turnover", str(args.max_turnover)),
               "--stop", overrides.get("_stop", "0"), "--data", str(data_path)]
        if subprocess.run(cmd, env=env).returncode != 0:
            failed.append(name)
    summary = summarize()
    (OUT_DIR / "summary.md").write_text(summary)
    print(summary)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
