"""
Central configuration for the sp500_agent package.

All secrets are read from environment variables (or a local .env file loaded
via python-dotenv). Nothing here should ever contain a real API key.

Free-tier data sources used by this build:
  - Alpaca Market Data API   : OHLCV bars + latest quotes (free with any Alpaca account)
  - Alpaca Trading API       : paper-trading order execution
  - Financial Modeling Prep  : fundamentals (P/E, P/B, ROE, margins, growth) - free tier
  - Finnhub                  : company news + basic financials / sentiment  - free tier
  - Wikipedia                : current S&P 500 constituent list (no key required)

See SETUP_GUIDE.md for where to get each free key and the free-tier limits
that shape the rate-limiting choices made in data/cache.py.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    # python-dotenv is optional; env vars can be set directly instead.
    pass

PROJECT_ROOT = Path(__file__).resolve().parent
CACHE_DIR = Path(os.environ.get("SP500_AGENT_CACHE_DIR", PROJECT_ROOT / ".cache"))
STATE_DIR = Path(os.environ.get("SP500_AGENT_STATE_DIR", PROJECT_ROOT / ".state"))
LOG_DIR = Path(os.environ.get("SP500_AGENT_LOG_DIR", PROJECT_ROOT / "logs"))
for _d in (CACHE_DIR, STATE_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class APIKeys:
    alpaca_key_id: str = field(default_factory=lambda: os.environ.get("ALPACA_API_KEY_ID", ""))
    alpaca_secret_key: str = field(default_factory=lambda: os.environ.get("ALPACA_API_SECRET_KEY", ""))
    # Alpaca has two base URLs: paper and live. This build refuses to run
    # against anything but the paper URL unless LIVE_TRADING_CONFIRMED=YES_I_UNDERSTAND
    # is also set (see execution/guards.py: triple-gated live trading).
    alpaca_base_url: str = field(
        default_factory=lambda: os.environ.get("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
    )
    alpaca_data_url: str = field(
        default_factory=lambda: os.environ.get("ALPACA_DATA_URL", "https://data.alpaca.markets")
    )
    fmp_key: str = field(default_factory=lambda: os.environ.get("FMP_API_KEY", ""))
    finnhub_key: str = field(default_factory=lambda: os.environ.get("FINNHUB_API_KEY", ""))

    def missing(self) -> list[str]:
        missing = []
        if not self.alpaca_key_id or not self.alpaca_secret_key:
            missing.append("ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY")
        if not self.fmp_key:
            missing.append("FMP_API_KEY")
        if not self.finnhub_key:
            missing.append("FINNHUB_API_KEY")
        return missing


@dataclass(frozen=True)
class StrategyConfig:
    # Universe
    universe_size: int = int(os.environ.get("SP500_UNIVERSE_SIZE", "500"))

    # Factor weights (must sum to 1.0) - see research/factors.py for definitions.
    # weight_research (news sentiment + analyst consensus, data/finnhub_data.py
    # get_research_frame) was added so live decisions are explicitly driven in
    # part by current research, not just price/fundamentals history - see
    # research/signals.py for how it's renormalized away in the backtester,
    # where no point-in-time historical research data is available.
    weight_value: float = float(os.environ.get("SP500_WEIGHT_VALUE", "0.20"))
    weight_quality: float = float(os.environ.get("SP500_WEIGHT_QUALITY", "0.15"))
    # 17 Oct (owner asked for more risk): low_vol cut from 0.15 to 0.05 and
    # quality from 0.20 to 0.15, moved to momentum (0.25 -> 0.35) and research
    # (0.20 -> 0.25). Momentum crash risk is managed by the volatility overlay
    # below (Barroso & Santa-Clara 2015; Daniel & Moskowitz 2016). Through day 15 the book
    # ran at beta 0.39 and 6% volatility against a 20% target; the low-vol
    # factor is what holds beta down (the vol overlay never adds leverage).
    weight_momentum: float = float(os.environ.get("SP500_WEIGHT_MOMENTUM", "0.35"))
    weight_low_vol: float = float(os.environ.get("SP500_WEIGHT_LOW_VOL", "0.05"))
    weight_research: float = float(os.environ.get("SP500_WEIGHT_RESEARCH", "0.25"))

    # Portfolio construction
    # 17 Oct: 20 positions (was 30) and a 10% cap (was 6%) for a more
    # concentrated, higher-risk book. 20 names is above the ~15 that classic
    # diversification studies call the minimum; the 25% sector cap below
    # matters as much as the count (correlated names are not diversified).
    num_positions: int = int(os.environ.get("SP500_NUM_POSITIONS", "20"))
    max_position_weight: float = float(os.environ.get("SP500_MAX_POSITION_WEIGHT", "0.10"))
    max_sector_weight: float = float(os.environ.get("SP500_MAX_SECTOR_WEIGHT", "0.25"))
    # Rebalance band (22 Oct): a stock already held stays in the target while it
    # ranks within num_positions + rank_buffer. Cuts the one-to-three-day round
    # trips seen in the trial (UNP, SPG, WELL, TRV...). 0 = off (old behaviour).
    rank_buffer: int = int(os.environ.get("SP500_RANK_BUFFER", "20"))
    cash_buffer: float = float(os.environ.get("SP500_CASH_BUFFER", "0.02"))
    # How the chosen names are weighted (21 Dec review). "score" (the original):
    # weight = score minus the lowest chosen score, so the 20th name gets almost
    # nothing and every small score change trims or tops up the top names, which
    # drove much of the daily churn. "equal": 1/N each. "inverse_vol": steadier
    # names get more, so a few 60-100%/yr volatility names can't dominate the book.
    weighting_scheme: str = os.environ.get("SP500_WEIGHTING", "equal").strip().lower()
    # How often the morning session does a full research-ranked rebalance.
    # "daily" (the original) or "weekly" (first session of each week; the other
    # mornings, and every afternoon risk check, still run). Trading costs and
    # one-day round trips scale with how often the book is re-ranked.
    rebalance_cadence: str = os.environ.get("SP500_REBALANCE_CADENCE", "weekly").strip().lower()
    # Core-satellite: hold this share of the invested money in one S&P 500 index
    # fund (core_etf_symbol) and run the stock picker on the rest. 0 = off (the
    # original all-stock book). The core is never stop-lossed, news-trimmed or
    # vol-scaled; it only moves at the morning rebalance.
    core_etf_symbol: str = os.environ.get("SP500_CORE_ETF", "SPY").strip().upper()
    core_etf_weight: float = float(os.environ.get("SP500_CORE_WEIGHT", "0.50"))

    # Risk
    # Halts the sessions when equity is this far below its recent peak. 7 Nov: the
    # owner raised it from 6% to 12% after the 6 Nov halt (account 8.6% below its high).
    max_daily_drawdown_halt: float = float(os.environ.get("SP500_MAX_DAILY_DD_HALT", "0.12"))
    max_position_daily_move_sanity: float = float(os.environ.get("SP500_PRICE_SANITY_PCT", "0.35"))
    # 21 Dec review: 0 = off (default). The 20% target held the book 55-65% invested from
    # 9 Dec on, and volatility-managed portfolios don't beat unmanaged ones out of sample
    # (Cederburg et al. 2020); the index-fund core now does the risk-damping instead.
    target_annual_vol: float = float(os.environ.get("SP500_TARGET_VOL", "0"))
    # Stop-loss (owner's choice, 28 Sep): the PM check sells the whole position
    # once it is this far below its purchase price, whatever the news says, and
    # the AM rebalance won't buy it back for stop_loss_cooldown_days.
    # 17 Oct: widened from 10% to 12% - five stop-outs in the first 15 days
    # (one inside 3 days of the buy) look like whipsaw for a momentum-tilted book.
    # 21 Dec review: 0 = off (default). In the point-in-time backtest the stop lowered
    # returns (live settings +94% with it vs +102% without; N2 +64% vs +59%), and 16 live
    # stop sales re-bought several names higher (MU, LITE, BE). Set e.g. 0.12 to restore.
    stop_loss_pct: float = float(os.environ.get("SP500_STOP_LOSS", "0"))
    stop_loss_cooldown_days: int = int(os.environ.get("SP500_STOP_LOSS_COOLDOWN_DAYS", "7"))
    # Holdings worth less than this are not stop-loss checked: the trial sold
    # $7-$40 leftovers (BE, VRT, ECHO), which adds orders and no protection.
    min_stop_check_dollars: float = float(os.environ.get("SP500_MIN_STOP_CHECK_DOLLARS", "100"))
    # Orders are marketable limits this far through the quote (0.5%): they fill
    # like a market order in normal conditions but can't fill far away from
    # the price the agent planned on. 0 = plain market orders.
    limit_order_buffer: float = float(os.environ.get("SP500_LIMIT_BUFFER", "0.005"))

    # Turnover control - the PM session should NOT re-trade the full book;
    # it only acts on guard breaches or material overnight news, to avoid
    # bleeding out edge in transaction costs. See scheduler/run_afternoon.py.
    min_rebalance_drift: float = float(os.environ.get("SP500_MIN_REBALANCE_DRIFT", "0.015"))
    # 21 Dec review: with one rebalance a week the cap is 100% (a full weekly rebalance, as
    # backtested); the 35% cap was for daily rebalancing.
    max_turnover_per_rebalance: float = float(os.environ.get("SP500_MAX_TURNOVER", "1.0"))

    # Costs assumed in backtests (Alpaca is commission-free, but spread/slippage are not)
    assumed_slippage_bps: float = float(os.environ.get("SP500_SLIPPAGE_BPS", "5"))

    account_equity_fallback: float = float(os.environ.get("SP500_PAPER_EQUITY_FALLBACK", "100000"))

    # Most money the agent will put to work, in dollars. Positions are sized on
    # min(account equity, this). 0 means "use the whole account". Set the Alpaca
    # paper account's balance to the same amount so the trial report's return
    # (measured on account equity) reflects what was actually traded.
    capital_budget: float = float(os.environ.get("SP500_CAPITAL_BUDGET", "0"))


API_KEYS = APIKeys()
STRATEGY = StrategyConfig()

KILL_SWITCH_FILE = STATE_DIR / "KILL_SWITCH"
LIVE_TRADING_ENV_FLAG = "LIVE_TRADING_CONFIRMED"
LIVE_TRADING_CONFIRM_VALUE = "YES_I_UNDERSTAND"

# Bounded trial: run for a fixed number of days, then stop automatically and
# wait for a human decision, rather than trading on indefinitely by default.
# See execution/trial.py and execution/guards.py check_trial_period.
# 22 Oct: the owner extended the run to 6 months after the first 30 days (24 Oct):
# 24 Sep 2026 -> 24 Apr 2027 = 212 calendar days.
TRIAL_LENGTH_DAYS = int(os.environ.get("SP500_TRIAL_DAYS", "212"))
