"""Tests for the 21 Dec strategy review: split-adjusted prices, weighting schemes,
the index-fund core, the weekly cadence, point-in-time membership and the
backtest's stop-loss / core simulation. No network calls."""
from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest

import config
import data.cache as cache
from backtest import engine
from backtest.membership import Membership, parse_changes_table
from data import alpaca_data
from portfolio import cadence, construction


# ---------- split / dividend adjustment ----------

def test_daily_bars_ask_alpaca_for_adjusted_prices(monkeypatch, tmp_path):
    """Alpaca's default is raw prices: a 10-for-1 split looks like a 90% crash in the
    momentum and volatility scores. The request must ask for adjusted bars."""
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(alpaca_data, "API_KEYS", replace(alpaca_data.API_KEYS, alpaca_key_id="k", alpaca_secret_key="s"))
    seen = []

    def fake_get(url, params):
        seen.append(params)
        return {"bars": {"AAA": [{"t": "2026-12-01T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]}}

    monkeypatch.setattr(alpaca_data, "_get", fake_get)
    alpaca_data.get_daily_bars(["AAA"], date(2026, 11, 1), date(2026, 12, 2))
    assert seen and seen[0]["adjustment"] == "all"


# ---------- weighting ----------

def _scores(n=5):
    idx = [f"S{i}" for i in range(n)]
    return pd.DataFrame({"combined_score": np.linspace(1.0, 0.2, n), "sector": ["Tech"] * n}, index=idx)


def test_equal_weighting_gives_every_name_the_same_weight():
    w = construction._initial_weights(_scores(), scheme="equal")
    assert np.allclose(w.values, 0.2)


def test_score_weighting_keeps_original_behaviour():
    s = _scores()
    w = construction._initial_weights(s, scheme="score")
    assert w.iloc[0] > w.iloc[-1] and w.iloc[-1] < 0.01  # lowest chosen name gets almost nothing


def test_inverse_vol_weighting_gives_steadier_names_more():
    s = _scores(3)
    vols = pd.Series({"S0": 0.90, "S1": 0.30, "S2": 0.15})
    w = construction._initial_weights(s, scheme="inverse_vol", vols=vols)
    assert w["S2"] > w["S1"] > w["S0"]
    assert w.sum() == pytest.approx(1.0)


def test_inverse_vol_falls_back_to_median_for_missing_vol():
    s = _scores(3)
    w = construction._initial_weights(s, scheme="inverse_vol", vols=pd.Series({"S0": 0.2, "S1": 0.4}))
    assert w.notna().all() and w.sum() == pytest.approx(1.0)


# ---------- index-fund core ----------

def test_add_core_holding_scales_stocks_and_adds_the_fund():
    target = pd.DataFrame({"symbol": ["A", "B"], "sector": ["X", "Y"], "combined_score": [1.0, 0.5],
                           "target_weight": [0.49, 0.49]})
    out = construction.add_core_holding(target, "SPY", 0.5).set_index("symbol")
    assert out.loc["A", "target_weight"] == pytest.approx(0.245)
    assert out.loc["SPY", "target_weight"] == pytest.approx(0.5 * (1 - config.STRATEGY.cash_buffer))
    assert out["target_weight"].sum() <= 1.0


def test_core_weight_zero_changes_nothing():
    target = pd.DataFrame({"symbol": ["A"], "sector": ["X"], "combined_score": [1.0], "target_weight": [0.98]})
    assert construction.add_core_holding(target, "SPY", 0.0) is target


# ---------- weekly cadence ----------

def test_weekly_cadence_rebalances_once_per_week():
    mon, tue, next_mon = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 21)
    assert cadence.is_rebalance_day(mon, None, "weekly")
    assert not cadence.is_rebalance_day(tue, mon, "weekly")
    assert cadence.is_rebalance_day(next_mon, mon, "weekly")
    # Monday holiday: Tuesday is the first session of the week
    assert cadence.is_rebalance_day(date(2026, 12, 22), date(2026, 12, 17), "weekly")


def test_daily_cadence_always_rebalances():
    assert cadence.is_rebalance_day(date(2026, 12, 15), date(2026, 12, 15), "daily")


def test_last_rebalance_round_trip(tmp_path):
    p = tmp_path / "last.txt"
    assert cadence.read_last_rebalance(p) is None
    cadence.write_last_rebalance(date(2026, 12, 21), p)
    assert cadence.read_last_rebalance(p) == date(2026, 12, 21)


# ---------- point-in-time membership ----------

def test_membership_rolls_changes_back():
    changes = pd.DataFrame({
        "date": pd.to_datetime(["2024-06-24", "2025-03-24"]),
        "added": ["NEW1", "NEW2"],
        "removed": ["OLD1", None],
    })
    m = Membership({"AAA", "NEW1", "NEW2"}, changes)
    assert m("2026-01-01") == {"AAA", "NEW1", "NEW2"}
    assert m("2025-01-01") == {"AAA", "NEW1"}
    assert m("2024-01-01") == {"AAA", "OLD1"}
    assert m.removed_since("2023-01-01") == {"OLD1"}


def test_parse_changes_table_with_wikipedia_layout():
    cols = pd.MultiIndex.from_tuples([("Effective Date", "Effective Date"), ("Added", "Ticker"), ("Added", "Security"),
                                      ("Removed", "Ticker"), ("Removed", "Security"), ("Reason", "Reason")])
    tbl = pd.DataFrame([["March 24, 2025", "dash", "DoorDash", "bwa", "BorgWarner", "x"],
                        ["June 24, 2024", None, None, "ILMN", "Illumina", "y"]], columns=cols)
    other = pd.DataFrame({"Symbol": ["AAPL"], "Security": ["Apple"]})
    out = parse_changes_table([other, tbl])
    assert list(out["added"]) == [None, "DASH"]
    assert list(out["removed"]) == ["ILMN", "BWA"]


# ---------- backtest engine ----------

def _synthetic(n_sym=30, n_days=330, seed=1):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-01", periods=n_days)
    rows = []
    for i in range(n_sym):
        drift = 0.0006 * (i % 5 - 2)
        path = 100 * np.cumprod(1 + rng.normal(drift, 0.015 + 0.002 * (i % 4), n_days))
        if i == 0:  # one name collapses late, to trigger the stop-loss
            path[-30:] = path[-31] * np.linspace(0.95, 0.6, 30)
        rows += [{"symbol": f"S{i}", "date": d, "open": p, "high": p, "low": p, "close": p, "volume": 1e6}
                 for d, p in zip(dates, path)]
    prices = pd.DataFrame(rows)
    sector_map = {f"S{i}": ["Tech", "Health", "Energy"][i % 3] for i in range(n_sym)}
    spy = pd.Series(100 * np.cumprod(1 + rng.normal(0.0004, 0.01, n_days)), index=dates)
    return prices, sector_map, spy


def _with(monkeypatch, **kw):
    s = replace(config.STRATEGY, **kw)
    for mod in (engine, construction, cadence):
        monkeypatch.setattr(mod, "STRATEGY", s, raising=False)
    import execution.rebalancer as reb
    import execution.paper_broker as pb
    import portfolio.risk as risk
    import research.signals as sig
    for mod in (reb, pb, risk, sig):
        monkeypatch.setattr(mod, "STRATEGY", s, raising=False)
    return s


def test_backtest_holds_the_core_fund(monkeypatch):
    prices, sm, spy = _synthetic()
    _with(monkeypatch, core_etf_weight=0.5, num_positions=10, target_annual_vol=9.0, weighting_scheme="equal")
    res = engine.run_backtest(prices, sm, spy, warmup_days=260, freq="W", max_turnover=1.0)
    assert res.rebalance_log
    last_orders = [o for r in res.rebalance_log for o in r["orders"] if o["symbol"] == "SPY"]
    assert last_orders, "the core fund should be bought"
    assert all(r["invested"] > 0.9 for r in res.rebalance_log[1:])


def test_backtest_stop_loss_sells_and_blocks_rebuy(monkeypatch):
    prices, sm, spy = _synthetic()
    _with(monkeypatch, num_positions=30, max_position_weight=0.10, target_annual_vol=9.0, core_etf_weight=0.0,
          weighting_scheme="equal", stop_loss_pct=0.12, stop_loss_cooldown_days=7, rank_buffer=0)
    res = engine.run_backtest(prices, sm, spy, warmup_days=260, freq="D", max_turnover=1.0, simulate_stop_loss=True)
    stops = [s for s in res.stop_log if s["symbol"] == "S0"]
    assert stops
    first = pd.Timestamp(stops[0]["date"])
    rebuys = [o for r in res.rebalance_log if first < pd.Timestamp(r["date"]) <= first + pd.Timedelta(days=7)
              for o in r["orders"] if o["symbol"] == "S0" and o["side"] == "buy"]
    assert not rebuys


def test_backtest_membership_limits_buys(monkeypatch):
    prices, sm, spy = _synthetic()
    _with(monkeypatch, num_positions=5, target_annual_vol=9.0, weighting_scheme="equal", core_etf_weight=0.0)
    allowed = {"S1", "S2", "S3", "S4", "S5", "S6"}
    res = engine.run_backtest(prices, sm, spy, warmup_days=260, freq="W", max_turnover=1.0,
                              membership=lambda d: allowed)
    bought = {o["symbol"] for r in res.rebalance_log for o in r["orders"] if o["side"] == "buy"}
    assert bought and bought <= allowed


def test_small_positions_still_open_and_close():
    """With a 70% index-fund core each stock is about 1% of the account, under the 1.5%
    minimum drift; new and dropped names must still trade, small resizes must not."""
    from execution.broker_base import Position
    from execution.rebalancer import compute_rebalance_orders
    target = pd.DataFrame({"symbol": ["NEW", "HELD"], "target_weight": [0.01, 0.011]})
    positions = {"HELD": Position("HELD", 10, 100.0, 100.0), "GONE": Position("GONE", 10, 100.0, 100.0)}
    prices = pd.Series({"NEW": 100.0, "HELD": 100.0, "GONE": 100.0})
    orders = {o.symbol: o.side for o in compute_rebalance_orders(target, positions, 100_000, prices, max_turnover=1.0)}
    assert orders == {"NEW": "buy", "GONE": "sell"}


def test_date_added_fallback_excludes_later_joiners():
    from backtest.membership import changes_from_date_added
    tbl = pd.DataFrame({"Symbol": ["OLD", "NEWER"], "Security": ["a", "b"], "Date added": ["1990-01-01", "2024-12-23"]})
    ch = changes_from_date_added([tbl])
    m = Membership({"OLD", "NEWER"}, ch)
    assert m("2024-06-01") == {"OLD"} and m("2025-01-01") == {"OLD", "NEWER"}


def test_defaults_are_the_reviewed_settings():
    s = config.StrategyConfig()
    assert (s.weighting_scheme, s.rebalance_cadence, s.core_etf_symbol) == ("equal", "weekly", "SPY")
    assert s.core_etf_weight == 0.5 and s.target_annual_vol == 0 and s.stop_loss_pct == 0
    assert s.num_positions == 20 and s.rank_buffer == 20 and s.max_turnover_per_rebalance == 1.0


def test_vol_target_zero_means_off(monkeypatch):
    import portfolio.risk as risk
    monkeypatch.setattr(risk, "STRATEGY", replace(config.STRATEGY, target_annual_vol=0.0))
    w = pd.Series({"A": 0.5, "B": 0.48})
    assert risk.apply_vol_target(w, 0.40).equals(w)
