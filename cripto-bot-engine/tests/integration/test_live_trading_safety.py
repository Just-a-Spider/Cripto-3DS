"""Regression tests for bugs found while the bot was trading real funds."""
import asyncio
import time

import pytest

from engine.db import get_trade_history, log_trade
from engine.state import state
from engine.strategies import TPSLStrategy

pytestmark = pytest.mark.integration


class BinanceError(Exception):
    def __init__(self, code, message="rejected"):
        super().__init__(message)
        self.code = code


class FakeBinance:
    """Exchange stub. `server_ahead_ms` is how far its clock is from ours."""

    def __init__(self, server_ahead_ms=0, trades=None, balances=None, order_error=None):
        self.server_ahead_ms = server_ahead_ms
        self.timestamp_offset = server_ahead_ms
        self.trades = trades or []
        self.balances = balances or {"USDT": 500.0}
        self.order_error = order_error
        self.orders = []

    def _check_clock(self):
        if abs(self.timestamp_offset - self.server_ahead_ms) > 500:
            raise BinanceError(-1021, "Timestamp for this request was 1000ms ahead of the server's time.")

    async def get_server_time(self):
        return {"serverTime": int(time.time() * 1000) + self.server_ahead_ms}

    async def create_order(self, **kwargs):
        self._check_clock()
        if self.order_error:
            raise self.order_error
        self.orders.append(kwargs)
        return {"orderId": len(self.orders), "executedQty": "0", "cummulativeQuoteQty": "0"}

    async def get_account(self):
        self._check_clock()
        return {"balances": [{"asset": a, "free": str(q), "locked": "0"} for a, q in self.balances.items()]}

    async def get_my_trades(self, symbol, **kwargs):
        self._check_clock()
        return [dict(t) for t in self.trades]


def pending(action="BUY", **extra):
    trade = {"id": 1, "action": action, "pair": "BTCUSDT", "amount_usdt": 10.0, "amount_asset": 0.0002, "price": 50000.0}
    trade.update(extra)
    state.add_pending_trade(trade)
    return trade


# --- 1. Phantom trades ---------------------------------------------------------------


@pytest.mark.parametrize("situation", ["reconnecting", "paused", "no_keys_live"])
async def test_approval_without_exchange_never_records_execution(situation):
    from engine.trades import decide_trade

    state.is_active = situation != "paused"
    state.testnet = False
    state.api_key = "" if situation == "no_keys_live" else "key"
    client = state.binance_client = FakeBinance() if situation == "paused" else None
    pending()

    result = await decide_trade(approved=True, trade_id=1)

    assert result["status"] == "blocked"
    assert 1 in state.pending_trades, "trade must stay available for approval"
    assert await get_trade_history(is_testnet=False) == []
    assert not client or client.orders == []


async def test_manual_orders_refused_while_paused():
    from engine.trades import execute_manual_buy, execute_manual_sell

    state.is_active, state.api_key, state.testnet = False, "key", False
    client = state.binance_client = FakeBinance()
    state.portfolio_balances["BTC"] = 1.0
    state.prices["BTCUSDT"] = 50000.0

    assert (await execute_manual_sell("BTC", 100.0, state.auth_pin))["status"] == "error"
    assert (await execute_manual_buy("BTC", 10.0, state.auth_pin))["status"] == "error"
    assert client.orders == []
    assert await get_trade_history(is_testnet=False) == []


# --- 2. Stale clock offset -----------------------------------------------------------


async def test_order_survives_stale_clock_offset():
    from engine.trades import decide_trade

    state.is_active, state.api_key, state.testnet = True, "key", False
    state.usdt_balance = 500.0
    client = state.binance_client = FakeBinance()
    client.timestamp_offset = 90_000  # measured before NTP corrected the clock
    pending()

    result = await decide_trade(approved=True, trade_id=1)

    assert result["status"] == "approved"
    assert len(client.orders) == 1, "exactly one order: the retry must not duplicate it"
    assert abs(client.timestamp_offset) < 500


async def test_other_order_errors_are_not_retried():
    from engine.exchange_time import signed_call

    calls = 0

    class Client(FakeBinance):
        async def create_order(self, **kwargs):
            nonlocal calls
            calls += 1
            raise BinanceError(-1007, "Timeout waiting for response from backend server.")

    with pytest.raises(BinanceError):
        await signed_call(Client(), "create_order", symbol="BTCUSDT")
    assert calls == 1


async def test_watchdog_resyncs_after_clock_step(monkeypatch):
    import engine.exchange_time as et
    from engine.watchdogs import binance_connection_watchdog

    client = state.binance_client = FakeBinance()
    client.timestamp_offset = 90_000
    monkeypatch.setattr(et.ClockStepDetector, "stepped", lambda self: True)
    task = asyncio.create_task(binance_connection_watchdog(initial_delay=0))
    await asyncio.sleep(0.05)
    task.cancel()
    assert abs(client.timestamp_offset) < 500


def test_clock_step_detector(monkeypatch):
    import engine.exchange_time as et

    detector = et.ClockStepDetector()
    assert detector.stepped() is False
    real = time.time
    monkeypatch.setattr(et.time, "time", lambda: real() + 60)
    assert detector.stepped() is True
    assert detector.stepped() is False, "one step is reported once"


# --- 3, 6, 7. AI Scout ---------------------------------------------------------------


async def run_scout(monkeypatch, setup_type, confidence, hour=20):
    import engine.watchdogs as wd

    state.is_active, state.gemini_api_key = True, "k"
    state.ai_scout_enabled, state.ai_scout_min_confidence = True, 0.85
    monkeypatch.setattr(wd, "_last_scout_time", 0.0)
    wd._scout_cooldowns.clear()

    async def scan(*args, **kwargs):
        return {"top_opportunities": [{"pair": "BTCUSDT", "setup_type": setup_type, "confidence": confidence}]}

    monkeypatch.setattr(wd, "scan_market_opportunities", scan)
    day = time.time() // 86400 * 86400
    offset = day + hour * 3600 - time.time()
    real = time.time
    monkeypatch.setattr(wd.time, "time", lambda: real() + offset)
    task = asyncio.create_task(wd.ai_opportunity_scout_watchdog())
    await asyncio.sleep(0.1)
    task.cancel()
    return list(state.pending_trades.values())


@pytest.mark.parametrize("hour", [3, 12, 20])
async def test_scout_respects_configured_confidence_at_any_hour(monkeypatch, hour):
    state.prices["BTCUSDT"] = 50000.0
    assert await run_scout(monkeypatch, "DIP_BUY", 0.82, hour) == []
    assert len(await run_scout(monkeypatch, "DIP_BUY", 0.85, hour)) == 1


@pytest.mark.parametrize("enabled,ratio,expected", [(False, 0.5, 0.001), (True, 0.4, 0.0004)])
async def test_scout_sell_size_follows_partial_tp_setting(monkeypatch, enabled, ratio, expected):
    state.prices["BTCUSDT"] = 50000.0
    state.cost_bases["BTCUSDT"] = 45000.0
    state.portfolio_balances["BTC"] = 0.001
    state.tpsl_strategy.partial_tp_enabled = enabled
    state.tpsl_strategy.partial_tp_ratio = ratio
    trades = await run_scout(monkeypatch, "TAKE_PROFIT", 0.95)
    assert trades[0]["amount_asset"] == pytest.approx(expected)


def test_scout_interval_ignores_price_scale():
    from engine.watchdogs import scout_interval_factor

    shape = [100 + (i % 2) * 0.1 for i in range(60)]
    cheap = [p / 1000 for p in shape]
    expensive = [p * 1000 for p in shape]
    assert scout_interval_factor({"A": cheap}, ["A"]) == scout_interval_factor({"A": expensive}, ["A"]) == 0.8
    crash = shape[:55] + [100 - 3 * i for i in range(1, 6)]
    assert scout_interval_factor({"A": crash}, ["A"]) == 1.3


# --- 4. Cooldown must not silence stops ----------------------------------------------


def test_stop_loss_fires_after_partial_take_profit():
    tpsl = TPSLStrategy(partial_tp_enabled=True, trailing_enabled=False, tp_percent=10.0, sl_percent=3.0)
    assert tpsl.evaluate_tpsl({"BTCUSDT": 104.5}, {"BTC": 1.0}, {"BTCUSDT": 100.0}, 6.0)["is_partial_tp"]
    crash = tpsl.evaluate_tpsl({"BTCUSDT": 80.0}, {"BTC": 0.5}, {"BTCUSDT": 100.0}, 6.0)
    assert crash is not None and crash["action"] == "SELL"
    # A stop the user rejects must not come back on the very next tick
    assert tpsl.evaluate_tpsl({"BTCUSDT": 80.0}, {"BTC": 0.5}, {"BTCUSDT": 100.0}, 6.0) is None


async def test_failed_stop_loss_is_retried_with_backoff():
    from engine.trades import decide_trade

    state.is_active, state.api_key, state.testnet = True, "key", False
    state.binance_client = FakeBinance(order_error=BinanceError(-2010))
    tpsl = state.tpsl_strategy = TPSLStrategy(trailing_enabled=False, sl_percent=3.0)
    args = ({"BTCUSDT": 45000.0}, {"BTC": 0.001}, {"BTCUSDT": 50000.0}, 6.0)

    for expected_wait in (60, 120, 240):
        sig = tpsl.evaluate_tpsl(*args)
        assert sig is not None
        pending("SELL", amount_asset=0.001, price=45000.0, source=sig["strategy"])
        assert (await decide_trade(approved=True, trade_id=1))["status"] == "error"
        assert tpsl.evaluate_tpsl(*args) is None, "must back off, not hammer the exchange"
        assert tpsl.retry_at["BTCUSDT"] - time.time() == pytest.approx(expected_wait, abs=2)
        tpsl.retry_at["BTCUSDT"] = 0.0


async def test_partial_tp_with_unknown_outcome_is_not_sold_twice():
    from engine.trades import decide_trade

    state.is_active, state.api_key, state.testnet = True, "key", False
    state.binance_client = FakeBinance(order_error=asyncio.TimeoutError())
    tpsl = state.tpsl_strategy = TPSLStrategy(partial_tp_enabled=True, trailing_enabled=False, tp_percent=10.0)
    args = ({"BTCUSDT": 52500.0}, {"BTC": 0.001}, {"BTCUSDT": 50000.0}, 6.0)
    sig = tpsl.evaluate_tpsl(*args)
    pending("SELL", amount_asset=0.0005, price=52500.0, source=sig["strategy"], is_partial_tp=True)
    await decide_trade(approved=True, trade_id=1)
    assert "BTCUSDT" in tpsl.tp_staged_positions
    assert tpsl.evaluate_tpsl(*args) is None


def test_pairs_with_pending_trades_are_skipped():
    tpsl = TPSLStrategy(trailing_enabled=False, sl_percent=3.0)
    args = ({"BTCUSDT": 80.0}, {"BTC": 1.0}, {"BTCUSDT": 100.0}, 0.0)
    assert tpsl.evaluate_tpsl(*args, skip_pairs={"BTCUSDT"}) is None
    assert tpsl.evaluate_tpsl(*args) is not None


# --- 5. One source of truth for cost basis -------------------------------------------


async def test_exchange_cost_basis_wins_over_ledger():
    from engine.trades import refresh_asset_performance, refresh_cost_bases

    state.api_key, state.is_active = "key", True
    # Ledger still holds an old lot that was sold outside the bot
    await log_trade("BTCUSDT", "BUY", 80.0, 80000.0, "EXECUTED", "1", timestamp=1.0)
    await log_trade("BTCUSDT", "BUY", 50.0, 50000.0, "EXECUTED", "2", timestamp=2.0)
    state.portfolio_balances = {"BTC": 0.001}
    client = state.binance_client = FakeBinance(trades=[{"isBuyer": True, "qty": "0.001", "price": "50000"}])

    await refresh_cost_bases()
    await refresh_asset_performance()
    assert state.cost_bases["BTCUSDT"] == 50000.0

    # An API failure keeps the known basis instead of averaging unrelated old buys
    client.get_my_trades = None
    await refresh_cost_bases()
    assert state.cost_bases["BTCUSDT"] == 50000.0


async def test_closed_position_drops_its_cost_basis():
    from engine.trades import refresh_cost_bases

    state.portfolio_balances = {"USDT": 100.0}
    state.cost_bases["BTCUSDT"] = 40000.0
    await refresh_cost_bases()
    assert "BTCUSDT" not in state.cost_bases


async def test_reconcile_keeps_pnl_recorded_at_execution():
    from engine.history_analyzer import analyze_and_reconcile_history

    await log_trade("BTCUSDT", "BUY", 80.0, 80000.0, "EXECUTED", "1", timestamp=1.0)
    await log_trade("BTCUSDT", "SELL", 51.0, 51000.0, "EXECUTED", "2", timestamp=2.0,
                    realized_pnl_usdt=1.0, realized_pnl_percent=2.0)
    analysis = await analyze_and_reconcile_history(is_testnet=True, update_db=True)
    assert analysis["assets"]["BTCUSDT"]["net_realized_pnl_usdt"] == 1.0
    assert (await get_trade_history())[0]["realized_pnl_usdt"] == 1.0
