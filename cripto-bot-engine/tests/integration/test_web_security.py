"""PIN handling, WebSocket auth and web endpoints."""
import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from engine.db import load_config_item, save_config_item
from engine.state import ConfigModel, get_cipher, state
from main import app

pytestmark = pytest.mark.integration


def test_websocket_authenticates_by_first_message():
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "pin": state.auth_pin})
        assert "prices" in ws.receive_json()


@pytest.mark.parametrize("message", ['{"pin": "wrong"}', "not json", "[]", "{}"])
def test_websocket_rejects_bad_auth(message):
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(message)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 1008


def test_websocket_no_longer_accepts_pin_in_url():
    with TestClient(app).websocket_connect(f"/ws?pin={state.auth_pin}") as ws:
        ws.send_json({})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_pin_in_url_is_redacted_from_logs():
    from engine.security import RedactPinFilter

    record = logging.LogRecord("uvicorn.error", 20, "", 0, '%s - "WebSocket %s" [accepted]', ("1.2.3.4:5", "/ws?pin=9876"), None)
    RedactPinFilter().filter(record)
    assert "9876" not in record.getMessage()
    assert "pin=***" in record.getMessage()


async def test_wrong_pins_lock_the_client_out(async_client, auth_headers):
    bad = {"X-Auth-PIN": "0000"}
    codes = [(await async_client.get("/api/state", headers=bad)).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert (await async_client.get("/api/state", headers=auth_headers)).status_code == 429
    # Every PIN entry point shares the lockout
    body = {"asset": "BTC", "percent": 100, "pin": state.auth_pin}
    assert (await async_client.post("/api/manual_sell", json=body)).status_code == 429
    assert (await async_client.post("/api/trade/force", headers=auth_headers)).status_code == 429


async def test_correct_pin_clears_failures(async_client, auth_headers):
    for _ in range(3):
        for _ in range(4):
            await async_client.get("/api/state", headers={"X-Auth-PIN": b"\xe9"})
        assert (await async_client.get("/api/state", headers=auth_headers)).status_code == 200


def config(pin):
    return ConfigModel(
        max_trade_usdt=10, max_daily_spend_usdt=50, require_human_approval=True, auth_pin=pin, favorite_pairs=""
    ).model_dump()


async def test_changing_pin_keeps_stored_keys_readable(async_client, auth_headers):
    old = get_cipher(state.auth_pin)
    stored = {k: old.encrypt(k.encode()).decode() for k in ("api_key", "secret_key", "ai_api_key")}
    await save_config_item("risk_config", stored)

    res = await async_client.post("/api/config", json=config("9999"), headers=auth_headers)

    assert res.status_code == 200
    saved = await load_config_item("risk_config")
    new = get_cipher("9999")
    for field in stored:
        assert new.decrypt(saved[field].encode()).decode() == field
    assert saved["auth_pin"] == state.auth_pin == "9999"


async def test_pin_change_refused_when_keys_would_be_lost(async_client, auth_headers):
    await save_config_item("risk_config", {"api_key": get_cipher("other").encrypt(b"k").decode()})
    before = state.auth_pin
    assert (await async_client.post("/api/config", json=config("9999"), headers=auth_headers)).status_code == 409
    assert state.auth_pin == before
    assert (await async_client.post("/api/config", json=config(" "), headers=auth_headers)).status_code == 400


async def test_symbols_served_from_loaded_filters(async_client, auth_headers):
    state.exchange_filters.update({"ETHUSDT": {}, "BTCUSDT": {}, "ETHBTC": {}})
    res = await async_client.get("/api/symbols", headers=auth_headers)
    assert res.json() == {"symbols": ["BTCUSDT", "ETHUSDT"]}


def test_static_files_are_revalidated():
    assert TestClient(app).get("/static/js/app.js").headers["cache-control"] == "no-cache"


async def test_run_tests_endpoint_uses_real_suite_without_credentials(async_client, auth_headers, monkeypatch):
    import engine.api_routes as routes

    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"12 passed in 1.0s", None

    async def spawn(*args, **kwargs):
        seen.update(args=args, **kwargs)
        return Proc()

    monkeypatch.setenv("BINANCE_API_KEY", "secret")
    monkeypatch.setattr(routes.asyncio, "create_subprocess_exec", spawn)
    data = (await async_client.post("/api/test/run", headers=auth_headers)).json()
    assert data["status"] == "success" and data["passed"] == 12
    assert "tests" in seen["args"]
    assert "BINANCE_API_KEY" not in seen["env"] and seen["env"]["CRIPTO_SKIP_DOTENV"] == "1"
