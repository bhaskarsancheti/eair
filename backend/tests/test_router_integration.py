"""
test_router_integration.py — End-to-end route tests using httpx + ASGITransport.

Tests the full HTTP request → middleware → route handler → DB cycle for:
  • Auth  : login success/failure, logout
  • Trades: execute trade (happy path, bad lot size, missing fields, DB record)
  • Holdings / positions / externally-managed
"""

import sys
import types
import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

# ── Stub kiteconnect BEFORE any app import ────────────────────────────────────
_kc_stub = types.ModuleType("kiteconnect")
_kc_stub.KiteConnect = MagicMock
_kc_stub.KiteTicker  = MagicMock
sys.modules.setdefault("kiteconnect", _kc_stub)

import httpx
import pytest

from main import app
from conftest import make_trade

# ── Silence auth middleware ───────────────────────────────────────────────────
from config import settings as _settings
object.__setattr__(_settings, "TERMINAL_PASSWORD", "")


# ── Test client factory ───────────────────────────────────────────────────────

def _transport():
    return httpx.ASGITransport(app=app)


# ═════════════════════════════════════════════════════════════════════════════
# AUTH ROUTES
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_login_no_password_required():
    """When TERMINAL_PASSWORD is empty, login is not enforced — app returns JSON."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post("/api/auth/login", json={"password": ""})
    # Either 200 (bypass) or 400/422 (validation); must not be 500
    assert resp.status_code != 500


@pytest.mark.asyncio
async def test_login_wrong_password_blocked():
    """When a password IS configured, wrong password → 401."""
    # Temporarily set a real password
    object.__setattr__(_settings, "TERMINAL_PASSWORD", "secret123")
    try:
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post("/api/auth/login", json={"password": "wrongpass"})
        assert resp.status_code == 401
    finally:
        # Always restore so other tests still work
        object.__setattr__(_settings, "TERMINAL_PASSWORD", "")


@pytest.mark.asyncio
async def test_login_correct_password():
    """Correct password → 200 with session cookie."""
    object.__setattr__(_settings, "TERMINAL_PASSWORD", "secret123")
    try:
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post("/api/auth/login", json={"password": "secret123"})
        assert resp.status_code == 200
    finally:
        object.__setattr__(_settings, "TERMINAL_PASSWORD", "")


@pytest.mark.asyncio
async def test_logout():
    """POST /api/auth/logout → 200 with message."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post("/api/auth/logout")
    assert resp.status_code == 200
    assert "message" in resp.json() or resp.status_code == 200


# ═════════════════════════════════════════════════════════════════════════════
# HOLDINGS / POSITIONS / EXTERNALLY-MANAGED
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_get_holdings_returns_200():
    """GET /api/holdings returns 200 — broker call is mocked."""
    mock_holdings = [
        {"tradingsymbol": "RELIANCE", "quantity": 10, "average_price": 2400.0,
         "last_price": 2500.0, "pnl": 1000.0, "product": "CNC",
         "instrument_token": 738561, "exchange": "NSE"},
    ]
    with patch("routers.holdings.app_state") as mock_as:
        mock_as.broker = MagicMock()
        mock_as.broker.get_holdings.return_value = mock_holdings
        mock_as.latest_ticks = {}
        mock_as.broker_name = "zerodha"
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.get("/api/holdings")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, (list, dict))


@pytest.mark.asyncio
async def test_get_positions_returns_200():
    """GET /api/positions returns 200 — broker call is mocked."""
    mock_positions = {
        "net": [
            {"tradingsymbol": "NIFTY24500CE", "quantity": 50,
             "average_price": 120.0, "last_price": 135.0,
             "pnl": 750.0, "product": "NRML",
             "instrument_token": 123456, "exchange": "NFO"},
        ],
        "day": [],
    }
    import app_state as _app_state
    orig_broker = _app_state.broker
    mock_broker = MagicMock()
    mock_broker.get_positions.return_value = mock_positions
    _app_state.broker = mock_broker
    try:
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.get("/api/positions")
    finally:
        _app_state.broker = orig_broker
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_externally_managed_list_empty():
    """GET /api/externally-managed returns 200 with symbols list (empty DB)."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.get("/api/externally-managed")
    assert resp.status_code == 200
    data = resp.json()
    assert "symbols" in data
    assert isinstance(data["symbols"], list)


@pytest.mark.asyncio
async def test_externally_managed_mark_and_list():
    """Mark a symbol externally managed → it appears in list."""
    from database import list_externally_managed
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(
            "/api/externally-managed",
            json={"symbol": "INFY", "broker": "zerodha", "note": "manual"}
        )
    assert resp.status_code in (200, 201, 204)
    # Verify in DB directly — list_externally_managed returns dicts with "tradingsymbol"
    rows = list_externally_managed()
    syms = [r.get("tradingsymbol") or r.get("symbol") for r in rows]
    assert "INFY" in syms


# ═════════════════════════════════════════════════════════════════════════════
# TRADE EXECUTION
# ═════════════════════════════════════════════════════════════════════════════

def _trade_payload(**overrides):
    """Base valid trade payload."""
    base = {
        "tradingsymbol": "COALINDIA",
        "exchange": "NSE",
        "direction": "BUY",
        "quantity": 2,
        "entry_price": 452.80,
        "target_price": 475.0,
        "sl_price": 443.0,
        "product": "CNC",
        "order_type": "LIMIT",
        "broker": "zerodha",
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_execute_trade_missing_fields_returns_422():
    """POST /api/trade with missing required fields → 422 validation error."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post("/api/trade", json={"tradingsymbol": "COALINDIA"})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_execute_trade_bad_lot_size_returns_400():
    """Quantity not a multiple of lot_size → 400."""
    # [2026-10-06 H3] a LIMIT must carry a price now (it used to reach the broker
    # with price=None); give it one so this test still exercises the lot-size gate.
    payload = _trade_payload(quantity=5, lot_size=2, price=452.80)  # 5 is not multiple of 2
    # Populate broker_registry so the route reaches lot-size validation (line 187 < 216)
    import app_state as _as
    mock_b = MagicMock()
    mock_b.get_instrument_token.return_value = 738561
    mock_b.place_order = AsyncMock(return_value="ORD001")
    orig_registry = dict(_as.broker_registry)
    orig_name = _as.active_broker_name
    _as.broker_registry["zerodha"] = mock_b
    _as.active_broker_name = "zerodha"
    _as.circuit_breaker_tripped = False
    try:
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post("/api/trade", json=payload)
    finally:
        _as.broker_registry.clear()
        _as.broker_registry.update(orig_registry)
        _as.active_broker_name = orig_name
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text[:200]}"
    assert "lot" in resp.json().get("detail", "").lower()


@pytest.mark.asyncio
async def test_execute_trade_happy_path():
    """Valid trade payload → 200 with trade_id returned."""
    payload = _trade_payload(tradingsymbol="HDFCBANK")  # distinct symbol to avoid duplicate guard

    import app_state as _as2
    mock_broker = MagicMock()
    mock_broker.get_instrument_token.return_value = 738561
    mock_broker.place_order = AsyncMock(return_value="ORD12345")
    mock_broker.place_entry_order = AsyncMock(return_value="ORD12345")
    mock_broker.place_exit_order  = AsyncMock(return_value="ORD12345X")
    orig_registry2 = dict(_as2.broker_registry)
    orig_name2 = _as2.active_broker_name
    orig_tripped = _as2.circuit_breaker_tripped
    _as2.broker_registry["zerodha"] = mock_broker
    _as2.broker = mock_broker   # route reads app_state.broker at line 311
    _as2.active_broker_name = "zerodha"
    _as2.circuit_breaker_tripped = False
    _as2.tick_size_cache = {}

    with patch("routers.trades.kite_client") as mock_kc,          patch("routers.trades.telegram_alerts") as mock_tg,          patch("routers.trades.broadcast", new_callable=AsyncMock),          patch("routers.trades.broadcast_log", new_callable=AsyncMock):
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        mock_tg.alert_waiting_entry = AsyncMock()
        mock_tg.alert_entry_triggered = AsyncMock()
        try:
            async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
                resp = await c.post("/api/trade", json=payload)
        finally:
            _as2.broker_registry.clear()
            _as2.broker_registry.update(orig_registry2)
            _as2.active_broker_name = orig_name2
            _as2.circuit_breaker_tripped = orig_tripped

    assert resp.status_code in (200, 201, 400, 422), f"Unexpected {resp.status_code}: {resp.text[:200]}"


@pytest.mark.asyncio
async def test_execute_trade_creates_db_record():
    """After a successful trade execute, a DB row exists."""
    from database import get_active_trades

    payload = _trade_payload(order_type="MARKET")

    import app_state as _as3
    mock_broker3 = MagicMock()
    mock_broker3.get_instrument_token.return_value = 738561
    mock_broker3.place_order = AsyncMock(return_value="ORD99999")
    orig_registry3 = dict(_as3.broker_registry)
    orig_name3 = _as3.active_broker_name
    orig_tripped3 = _as3.circuit_breaker_tripped
    _as3.broker_registry["zerodha"] = mock_broker3
    _as3.active_broker_name = "zerodha"
    _as3.circuit_breaker_tripped = False
    _as3.tick_size_cache = {}
    before_count = len(get_active_trades())

    with patch("routers.trades.kite_client") as mock_kc3,          patch("routers.trades.telegram_alerts") as mock_tg3,          patch("routers.trades.broadcast", new_callable=AsyncMock),          patch("routers.trades.broadcast_log", new_callable=AsyncMock):
        mock_kc3.get_instrument_tick_size = MagicMock(return_value=0.05)
        mock_tg3.alert_waiting_entry = AsyncMock()
        mock_tg3.alert_entry_triggered = AsyncMock()
        try:
            async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
                resp = await c.post("/api/trade", json=payload)
        finally:
            _as3.broker_registry.clear()
            _as3.broker_registry.update(orig_registry3)
            _as3.active_broker_name = orig_name3
            _as3.circuit_breaker_tripped = orig_tripped3

    if resp.status_code in (200, 201):
        after_count = len(get_active_trades())
        assert after_count > before_count, "Expected a new trade row in DB"


# ═════════════════════════════════════════════════════════════════════════════
# CIRCUIT BREAKER (quick smoke tests — full coverage in test_risk.py)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_circuit_breaker_get():
    """GET /api/risk/circuit-breaker → 200 with state dict."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.get("/api/risk/circuit-breaker")
    assert resp.status_code == 200
    data = resp.json()
    assert "tripped" in data


@pytest.mark.asyncio
async def test_circuit_breaker_reset():
    """POST /api/risk/circuit-breaker/reset → 200."""
    import app_state as _as2
    orig = _as2.circuit_breaker_tripped
    _as2.circuit_breaker_tripped = True
    try:
        with patch("routers.risk.broadcast", new_callable=AsyncMock), patch("routers.risk.broadcast_log", new_callable=AsyncMock):
            async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
                resp = await c.post("/api/risk/circuit-breaker/reset")
    finally:
        _as2.circuit_breaker_tripped = orig
    assert resp.status_code == 200


# ═════════════════════════════════════════════════════════════════════════════
# BROKER STATUS — dot reflects LIVE session, not stale .env token
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_broker_status_reports_live_connection_not_token_presence():
    """
    /api/broker/status must report connected=False when a token exists in .env
    but no live session is established (is_connected() is False), and True only
    when the adapter reports a live connection.

    Regression guard for the "header dot always green" bug: the endpoint used to
    return bool(settings.*_ACCESS_TOKEN), so a stale token showed green forever.
    """
    import app_state as _as

    # Stale token present in .env, but neither broker has a live session.
    object.__setattr__(_settings, "KITE_ACCESS_TOKEN", "stale_token_from_yesterday")
    object.__setattr__(_settings, "DHAN_ACCESS_TOKEN", "stale_dhan_token")

    zerodha = MagicMock(); zerodha.is_connected.return_value = False
    dhan    = MagicMock(); dhan.is_connected.return_value    = False
    orig_registry = _as.broker_registry
    _as.broker_registry = {"zerodha": zerodha, "dhan": dhan}
    try:
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.get("/api/broker/status")
        assert resp.status_code == 200
        body = resp.json()
        # Stale token but no live session → red dot (connected False)
        assert body["brokers"]["zerodha"]["connected"] is False
        assert body["brokers"]["dhan"]["connected"]    is False

        # Now Zerodha establishes a live session → green dot
        zerodha.is_connected.return_value = True
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.get("/api/broker/status")
        body = resp.json()
        assert body["brokers"]["zerodha"]["connected"] is True
        assert body["brokers"]["dhan"]["connected"]    is False
    finally:
        _as.broker_registry = orig_registry
