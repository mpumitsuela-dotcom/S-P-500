"""The AM and PM sessions, end to end with a fake broker and synthetic data,
write decision records the reports can use - and never let recording break trading."""
import json
from datetime import date

import pandas as pd
import pytest

import scheduler.run_afternoon as run_afternoon
import scheduler.run_morning as run_morning
from dataclasses import replace

from execution import decisions
from portfolio import cadence, construction
from execution.broker_base import Order, Position
from execution.guards import GuardResult
from scripts.demo_backtest import make_synthetic_universe


class FakeBroker:
    def __init__(self, positions=None):
        self.positions = positions or {}
        self.orders = []

    def get_account_equity(self):
        return 100_000.0

    def get_positions(self):
        return self.positions

    def get_portfolio_history(self, *a, **k):
        return pd.Series([100_000.0, 100_000.0])

    def submit_order(self, symbol, qty, side, limit_price=None):
        self.orders.append((symbol, qty, side))
        self.limits = getattr(self, "limits", []) + [limit_price]
        return Order(symbol, qty, side, status="accepted")

    def fractionable_symbols(self):
        return set()


@pytest.fixture
def market(tmp_path, monkeypatch):
    prices, sector_map, _ = make_synthetic_universe(n_symbols=40, n_days=320)
    shift = pd.Timestamp(date.today()) - prices["date"].max()
    prices["date"] = prices["date"] + shift
    symbols = sorted(sector_map)
    last = prices.sort_values("date").groupby("symbol")["close"].last()
    quotes = pd.DataFrame({"symbol": last.index, "price": last.values})
    research = pd.DataFrame([
        {"symbol": s, "news_sentiment_score": 2, "headline_count": 3,
         "top_headlines": [{"headline": f"{s} wins contract", "source": "Reuters", "url": "", "datetime": None, "score": 2}],
         "analyst_score": 1.0, "total_analysts": 5,
         "analyst_breakdown": {"strongBuy": 2, "buy": 2, "hold": 1, "sell": 0, "strongSell": 0}}
        for s in symbols
    ])
    fundamentals = pd.DataFrame([
        {"symbol": s, "pe": 15 + i % 20, "pb": 2 + i % 5, "roe": 0.1 + (i % 7) / 50,
         "gross_margin": 0.3 + (i % 5) / 20, "debt_to_equity": 0.5 + (i % 4) / 4, "earnings_growth": None}
        for i, s in enumerate(symbols)
    ])

    monkeypatch.setattr(decisions, "DECISIONS_FILE", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(cadence, "LAST_REBALANCE_FILE", tmp_path / "last_rebalance_date.txt")
    for mod in (run_morning, run_afternoon):
        monkeypatch.setattr(mod, "setup_logging", lambda name: __import__("logging").getLogger("test"))
        monkeypatch.setattr(mod, "get_or_init_trial_start", lambda today: today)
        monkeypatch.setattr(mod, "get_or_init_trial_start_equity", lambda eq: eq)
        monkeypatch.setattr(mod, "record_trades", lambda entries: None)  # keep trade_log.csv out of the repo
        monkeypatch.setattr(mod, "check_market_hours", lambda **k: GuardResult("market_hours", True, "test"))
        monkeypatch.setattr(mod, "check_kill_switch", lambda: GuardResult("kill_switch", True, "test"))
        monkeypatch.setattr(mod, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
    monkeypatch.setattr(run_morning, "load_universe", lambda: (pd.DataFrame({"symbol": symbols}), sector_map))
    monkeypatch.setattr(run_morning, "get_daily_bars", lambda syms, s, e: prices)
    monkeypatch.setattr(run_morning, "get_fundamentals", lambda syms, **k: fundamentals)
    monkeypatch.setattr(run_morning, "get_research_frame", lambda syms: research)
    for mod in (run_morning, run_afternoon):
        monkeypatch.setattr(mod, "get_latest_quotes", lambda syms: quotes[quotes["symbol"].isin(syms)])
    return tmp_path, symbols, research, quotes


def _records(tmp_path):
    return [json.loads(l) for l in (tmp_path / "decisions.jsonl").read_text().splitlines()]


def test_morning_session_records_trades_with_research(market, monkeypatch):
    tmp_path, _, _, _ = market
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0
    assert broker.orders, "expected the rebalance to place orders"

    recs = _records(tmp_path)
    trades = [r for r in recs if r["type"] == "trade"]
    assert len(trades) == len(broker.orders)
    t = trades[0]
    assert t["side"] == "buy" and t["price"] > 0
    assert t["research"]["factors"]["rank"] >= 1
    assert "pe" in t["research"]["fundamentals"]
    assert t["research"]["news"]["top_headlines"][0]["source"] == "Reuters"
    assert t["research"]["analysts"]["breakdown"]["strongBuy"] == 2
    session = [r for r in recs if r["type"] == "session"][-1]
    assert session["outcome"] == "completed" and session["target"]


def test_afternoon_trim_records_move_and_news(market, monkeypatch):
    tmp_path, symbols, _, quotes = market
    sym = symbols[0]
    price = float(quotes.set_index("symbol").loc[sym, "price"])
    broker = FakeBroker({sym: Position(sym, 10, price / 0.95, price)})  # down 5% since entry: under the stop-loss
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    sentiment = pd.DataFrame([{"symbol": sym, "headline_count": 4, "sentiment_score": -5, "flagged_negative": True,
                               "top_headlines": [{"headline": "Regulator opens probe", "source": "AP", "score": -3}]}])
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: sentiment)
    assert run_afternoon.main() == 0

    trade = [r for r in _records(tmp_path) if r["type"] == "trade"][0]
    assert trade["session"] == "PM" and trade["side"] == "sell" and trade["qty"] == 5
    assert trade["move_since_entry"] == pytest.approx(-0.05)
    assert trade["research"]["news"]["top_headlines"][0]["headline"] == "Regulator opens probe"
    assert trade["stop_loss"] is False


def test_stop_loss_sells_whole_position_without_bad_news(market, monkeypatch):
    tmp_path, symbols, _, quotes = market
    _strategy(monkeypatch, stop_loss_pct=0.12)  # the stop is off by default since 21 Dec
    sym, ok = symbols[0], symbols[1]
    q = quotes.set_index("symbol")["price"]
    broker = FakeBroker({
        sym: Position(sym, 10, float(q[sym]) / 0.85, float(q[sym])),  # down 15%: past the 12% stop-loss
        ok: Position(ok, 10, float(q[ok]) / 0.95, float(q[ok])),      # down 5%, no bad news
    })
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: pd.DataFrame(
        [{"symbol": s, "headline_count": 0, "sentiment_score": 0, "flagged_negative": False, "top_headlines": []} for s in syms]))
    assert run_afternoon.main() == 0

    trades = [r for r in _records(tmp_path) if r["type"] == "trade"]
    assert [(t["symbol"], t["qty"], t["stop_loss"]) for t in trades] == [(sym, 10, True)]
    assert "stop-loss" in trades[0]["reason"]
    assert decisions.stopped_out_symbols(date.today(), 7) == {sym}


def test_morning_does_not_buy_back_a_stopped_out_stock(market, monkeypatch):
    tmp_path, symbols, _, _ = market
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(decisions, "stopped_out_symbols", lambda today, days: set(symbols[:15]))
    assert run_morning.main() == 0
    buys = {o[0] for o in broker.orders if o[2] == "buy"}
    assert buys and not buys & set(symbols[:15])


def test_recording_failure_never_breaks_trading(market, monkeypatch):
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(decisions, "_append", boom)
    assert run_morning.main() == 0
    assert broker.orders


def test_every_new_buy_is_researched_first(market, monkeypatch):
    """Names outside the budgeted research batch get researched before buying;
    a name whose research can't be fetched is never newly bought."""
    tmp_path, symbols, research, _ = market
    unresearchable = set(symbols[:10])
    partial = research[~research["symbol"].isin(symbols[:20])]  # budget pass skipped 20 names
    monkeypatch.setattr(run_morning, "get_research_frame", lambda syms, **k: partial)
    fetched = []

    def targeted(syms, max_new_symbols=None):
        fetched.append(set(syms))
        return research[research["symbol"].isin(set(syms) - unresearchable)]

    real = run_morning.get_research_frame
    monkeypatch.setattr(run_morning, "get_research_frame",
                        lambda syms, max_new_symbols=None: partial if max_new_symbols is None else targeted(syms))
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0

    assert fetched, "missing research should have been fetched for target names"
    bought = {sym for sym, _, side in broker.orders if side == "buy"}
    assert bought and not (bought & unresearchable)
    researched = set(partial["symbol"]) | set().union(*fetched) - unresearchable
    assert bought <= researched
    session = [r for r in _records(tmp_path) if r["type"] == "session"][-1]
    assert set(session["excluded_unresearched"]) <= unresearchable


def test_no_new_buy_without_company_financials(market, monkeypatch):
    """A stock with no financials from FMP or Finnhub would score exactly average
    on value and quality without its numbers being looked at - so it isn't newly bought."""
    tmp_path, symbols, research, _ = market
    base = run_morning.get_fundamentals
    no_numbers = set(symbols[:20])

    def partial(syms, **k):
        f = base(syms, **k)
        return f[f["symbol"].isin(set(syms)) & ~f["symbol"].isin(no_numbers)]

    monkeypatch.setattr(run_morning, "get_fundamentals", partial)
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0
    buys = {o[0] for o in broker.orders if o[2] == "buy"}
    assert buys and not buys & no_numbers
    session = [r for r in _records(tmp_path) if r["type"] == "session"][-1]
    assert set(session["excluded_unresearched"]) <= no_numbers and session["excluded_unresearched"]


def test_orders_are_marketable_limits(market, monkeypatch):
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0
    assert broker.orders and all(lp is not None for lp in broker.limits)


def test_afternoon_sanity_check_uses_yesterdays_close_not_the_purchase_price(market, monkeypatch):
    """A holding up 40% since it was bought must not halt the risk check (21 Oct, MRNA)."""
    tmp_path, symbols, _, quotes = market
    sym = symbols[0]
    q = quotes.set_index("symbol")["price"]
    price = float(q[sym])
    broker = FakeBroker({sym: Position(sym, 10, price / 1.4, price, lastday_price=price * 0.99)})  # +40% since entry, +1% today
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: pd.DataFrame(
        [{"symbol": s, "headline_count": 0, "sentiment_score": 0, "flagged_negative": False, "top_headlines": []} for s in syms]))
    assert run_afternoon.main() == 0
    sessions = [r for r in _records(tmp_path) if r["type"] == "session"]
    assert sessions and sessions[-1]["outcome"] != "halted"


def test_stop_loss_ignores_dust_positions(market, monkeypatch):
    """A $7 leftover at -15% must not be sold by the stop-loss (BE/VRT/ECHO on 14-16 Oct)."""
    tmp_path, symbols, _, quotes = market
    sym = symbols[0]
    q = quotes.set_index("symbol")["price"]
    price = float(q[sym])
    broker = FakeBroker({sym: Position(sym, 7 / price, price / 0.85, price)})  # worth $7, down 15%
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: pd.DataFrame(
        [{"symbol": s, "headline_count": 0, "sentiment_score": 0, "flagged_negative": False, "top_headlines": []} for s in syms]))
    assert run_afternoon.main() == 0
    trades = [r for r in _records(tmp_path) if r["type"] == "trade"]
    assert trades == []


def test_news_trim_ignores_dust_positions(market, monkeypatch):
    """A $5 leftover with bad news and a 25% drop must not be trimmed (NVDA $3 order on 9 Nov)."""
    tmp_path, symbols, _, quotes = market
    sym = symbols[0]
    q = quotes.set_index("symbol")["price"]
    price = float(q[sym])
    broker = FakeBroker({sym: Position(sym, 5 / price, price / 0.75, price)})  # worth $5, down 25%
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: pd.DataFrame(
        [{"symbol": s, "headline_count": 9, "sentiment_score": -9, "flagged_negative": True, "top_headlines": []} for s in syms]))
    assert run_afternoon.main() == 0
    trades = [r for r in _records(tmp_path) if r["type"] == "trade"]
    assert trades == []


def _strategy(monkeypatch, **kw):
    s = replace(run_morning.STRATEGY, **kw)
    import execution.rebalancer as rebalancer
    import portfolio.risk as risk
    for mod in (run_morning, run_afternoon, cadence, construction, rebalancer, risk):
        monkeypatch.setattr(mod, "STRATEGY", s)
    return s


def test_weekly_cadence_skips_the_second_morning_of_the_week(market, monkeypatch):
    tmp_path, _, _, _ = market
    _strategy(monkeypatch, rebalance_cadence="weekly")
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0  # first session of the week: full rebalance
    first = len(broker.orders)
    assert first and cadence.read_last_rebalance() == date.today()
    monkeypatch.setattr(run_morning, "load_universe", lambda: pytest.fail("should not fetch data on a skip day"))
    assert run_morning.main() == 0  # same week again: no rebalance
    assert len(broker.orders) == first
    session = [r for r in _records(tmp_path) if r["type"] == "session"][-1]
    assert session["outcome"] == "no_trades" and "Weekly rebalance" in session["detail"]


def test_core_fund_is_bought_and_explained(market, monkeypatch):
    tmp_path, symbols, _, quotes = market
    _strategy(monkeypatch, core_etf_weight=0.5, core_etf_symbol="SPY", weighting_scheme="inverse_vol",
              target_annual_vol=9.0, max_turnover_per_rebalance=1.0)
    spy_quote = pd.DataFrame({"symbol": ["SPY"], "price": [600.0]})
    allq = pd.concat([quotes, spy_quote], ignore_index=True)
    monkeypatch.setattr(run_morning, "get_latest_quotes", lambda syms: allq[allq["symbol"].isin(syms)])
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)
    assert run_morning.main() == 0
    spy = [o for o in broker.orders if o[0] == "SPY"]
    assert spy and spy[0][2] == "buy"
    assert spy[0][1] * 600.0 == pytest.approx(100_000 * 0.5 * 0.98, rel=0.02)
    rec = [r for r in _records(tmp_path) if r["type"] == "trade" and r["symbol"] == "SPY"][0]
    assert "core index fund" in rec["reason"]


def test_afternoon_never_stop_losses_the_core_fund(market, monkeypatch):
    tmp_path, symbols, _, quotes = market
    _strategy(monkeypatch, core_etf_weight=0.5, core_etf_symbol="SPY")
    broker = FakeBroker({"SPY": Position("SPY", 10, 700.0, 600.0)})  # 14% below cost
    monkeypatch.setattr(run_afternoon, "AlpacaBroker", lambda: broker)
    monkeypatch.setattr(run_afternoon, "get_latest_quotes", lambda syms: pd.DataFrame({"symbol": ["SPY"], "price": [600.0]}))
    monkeypatch.setattr(run_afternoon, "get_news_sentiment_frame", lambda syms: pd.DataFrame(
        [{"symbol": "SPY", "headline_count": 9, "sentiment_score": -9, "flagged_negative": True, "top_headlines": []}]))
    assert run_afternoon.main() == 0
    assert not broker.orders


def test_failed_rebalance_date_write_does_not_crash_the_session(market, monkeypatch):
    _strategy(monkeypatch, rebalance_cadence="weekly")
    broker = FakeBroker()
    monkeypatch.setattr(run_morning, "AlpacaBroker", lambda: broker)

    def boom(day):
        raise OSError("disk full")

    monkeypatch.setattr(cadence, "write_last_rebalance", boom)
    assert run_morning.main() == 0
    assert broker.orders
    assert not run_morning.KILL_SWITCH_FILE.exists()
