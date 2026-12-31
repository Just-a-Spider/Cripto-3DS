"""The bot must stay inside the Gemini free tier and never trade on backup rules alone."""
import asyncio
import datetime

import pytest

import engine.ai_quota as quota_mod
from engine import ai_provider
from engine.ai_quota import QuotaExceeded, ai_quota, scout_priority
from engine.state import state

pytestmark = pytest.mark.integration
FLASH, LITE = "gemini-3.8-flash", "gemini-3.5-flash-lite"


@pytest.fixture
def clock(monkeypatch):
    """Movable time, starting at noon Pacific."""
    class Clock:
        now = datetime.datetime(2026, 12, 31, 12, 0, tzinfo=quota_mod.PACIFIC)

        def forward(self, **kwargs):
            self.now += datetime.timedelta(**kwargs)

        def timestamp(self):
            return self.now.timestamp()

    c = Clock()

    class FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return c.now

    monkeypatch.setattr(quota_mod.datetime, "datetime", FakeDatetime)
    monkeypatch.setattr(quota_mod.time, "time", c.timestamp)
    ai_quota.reset()
    return c


def use(model, count, clock):
    for _ in range(count):
        ai_quota.acquire(model)
        clock.forward(seconds=61)


def test_daily_limit_and_reset_at_midnight_pacific(clock):
    with scout_priority():
        use(FLASH, 20, clock)
        with pytest.raises(QuotaExceeded, match="daily"):
            ai_quota.acquire(FLASH)
        ai_quota.acquire(LITE)  # Limits are per model
        clock.forward(hours=12)
        ai_quota.acquire(FLASH)
    assert ai_quota.used[FLASH] == 1


def test_per_minute_limit(clock):
    with scout_priority():
        for _ in range(5):
            ai_quota.acquire(FLASH)
        with pytest.raises(QuotaExceeded, match="per-minute"):
            ai_quota.acquire(FLASH)
        clock.forward(seconds=61)
        ai_quota.acquire(FLASH)


def test_chat_cannot_starve_scheduled_scans(clock):
    ai_quota.scan_interval_hours = ai_quota.min_scan_interval_hours(FLASH)
    used_by_chat = 0
    with pytest.raises(QuotaExceeded, match="reserved"):
        while True:
            use(FLASH, 1, clock)
            used_by_chat += 1
    assert used_by_chat > 0
    with scout_priority():
        ai_quota.acquire(FLASH)


@pytest.mark.parametrize("model", [FLASH, LITE])
def test_a_full_day_of_scans_fits_the_limit(model):
    scans = 24 / ai_quota.min_scan_interval_hours(model)
    assert scans <= ai_quota.limits(model)["rpd"] * 0.7 + 1e-9


def test_daily_429_stops_the_model_and_teaches_the_real_limit(clock):
    err = RuntimeError("429 RESOURCE_EXHAUSTED {'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', 'quotaValue': '250'}")
    ai_quota.acquire(LITE)
    ai_quota.record_error(LITE, err)
    with scout_priority(), pytest.raises(QuotaExceeded):
        ai_quota.acquire(LITE)
    assert ai_quota.limits(LITE)["rpd"] == 250


def test_minute_429_only_pauses_briefly(clock):
    ai_quota.record_error(LITE, RuntimeError("429 GenerateRequestsPerMinutePerProjectPerModel"))
    with pytest.raises(QuotaExceeded):
        ai_quota.acquire(LITE)
    clock.forward(seconds=61)
    ai_quota.acquire(LITE)


def test_only_requests_that_never_left_are_refunded(clock):
    ai_quota.acquire(LITE)
    ai_quota.record_error(LITE, ConnectionRefusedError())
    assert ai_quota.used[LITE] == 0
    ai_quota.acquire(LITE)
    ai_quota.record_error(LITE, TimeoutError())
    assert ai_quota.used[LITE] == 1


async def test_usage_survives_restart():
    ai_quota.acquire(LITE)
    await ai_quota.save()
    ai_quota.reset()
    await ai_quota.load()
    assert ai_quota.used == {LITE: 1}


async def test_total_failure_costs_one_request_per_model(monkeypatch):
    calls = []

    class Failing:
        def __init__(self, name):
            self.name = name

        async def ainvoke(self, messages):
            calls.append(self.name)
            raise RuntimeError("503 high demand")

    monkeypatch.setattr(ai_provider, "get_chat_model", lambda provider, model_name, **kw: Failing(model_name))
    state.ai_provider, state.ai_fallback_provider = "google", "google"
    state.ai_fallback_model, state.ai_fallback_api_key = "gemini-3.1-flash-lite", "AIzaFake"
    from engine.ai_client import call_ai

    assert await call_ai("json?", api_key="AIzaFake", model=LITE, json_mode=True) is None
    assert calls == [LITE, "gemini-3.1-flash-lite"]
    assert ai_quota.used == {LITE: 1, "gemini-3.1-flash-lite": 1}


async def test_no_request_is_sent_once_the_budget_is_spent(monkeypatch):
    class Unreachable:
        async def ainvoke(self, messages):
            raise AssertionError("must not contact Google")

    ai_quota.exhausted.add(LITE)
    with pytest.raises(QuotaExceeded):
        await ai_provider.invoke_in_order([("google", LITE, Unreachable())], [])


def test_gemini_client_options():
    m = ai_provider.get_chat_model("google", model_name=LITE, api_key="AIzaFake", json_mode=True, json_schema={"type": "object"})
    assert m.max_retries == 1
    assert m.temperature is None
    assert m.max_output_tokens == 2048
    assert m.response_mime_type == "application/json" and m.response_schema == {"type": "object"}


async def test_news_summary_is_shared_between_page_loads(monkeypatch):
    import engine.ai_analyst as analyst
    from engine.news_service import news_service

    calls = 0

    async def fake_ai(*args, **kwargs):
        nonlocal calls
        calls += 1
        return '{"bullets": ["a"], "overall_catalyst": "NEUTRAL"}'

    async def no_news(*args, **kwargs):
        return []

    monkeypatch.setattr(analyst, "call_ai", fake_ai)
    monkeypatch.setattr(news_service, "get_latest_news", no_news)
    for _ in range(3):
        await analyst.summarize_news_insights("k", LITE)
    assert calls == 1


@pytest.mark.parametrize("approval,expected", [(False, 0), (True, 1)])
async def test_backup_rules_never_auto_execute(monkeypatch, approval, expected):
    import engine.watchdogs as wd
    from engine.ai_analyst import fallback_scan_market_opportunities
    from engine.db import get_trade_history
    from engine.risk_manager import risk_manager

    risk_manager.require_human_approval = approval
    state.is_active, state.gemini_api_key, state.ai_scout_min_confidence = True, "k", 0.85
    state.prices["BTCUSDT"] = 50000.0
    monkeypatch.setattr(wd, "_last_scout_time", 0.0)
    wd._scout_cooldowns.clear()

    async def ai_down(*args, **kwargs):
        ctx = {"prices": {"BTCUSDT": 50000.0}, "indicators": {"BTCUSDT": {"rsi": 25, "pct_b": 0.1}}, "favorite_pairs": ["BTCUSDT"]}
        result = fallback_scan_market_opportunities(ctx)
        assert result["top_opportunities"][0]["confidence"] >= 0.85
        return result

    monkeypatch.setattr(wd, "scan_market_opportunities", ai_down)
    task = asyncio.create_task(wd.ai_opportunity_scout_watchdog())
    await asyncio.sleep(0.1)
    task.cancel()
    assert len(state.pending_trades) == expected
    assert await get_trade_history() == []
