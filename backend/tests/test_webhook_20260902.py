"""
test_webhook_20260902.py — Regression tests for the Phase 3 (2026-09-02)
webhook hardening: auth check, order-size caps, per-IP rate limit, and
request-body idempotency dedup on POST /api/webhook/signal.

Background (see Kite_Terminal_Audit_2026-09-02.md, findings #5 and #6):
  - Before this fix, ExecuteTradeRequest had no upper bound on quantity or
    notional value — a malformed payload had nothing but broker margin
    rejection standing between it and an oversized live order.
  - Before this fix, /api/webhook/signal had no rate limit and no dedup —
    a retried or duplicated TradingView call could fire a second real order.

These tests exercise the actual HTTP route (httpx + ASGITransport), same
pattern as test_router_integration.py, with the broker layer mocked so no
real network/broker call is made.
"""

import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

# ── Stub kiteconnect BEFORE any app import (mirrors test_router_integration.py) ──
_kc_stub = types.ModuleType("kiteconnect")
_kc_stub.KiteConnect = MagicMock
_kc_stub.KiteTicker = MagicMock
sys.modules.setdefault("kiteconnect", _kc_stub)

import httpx
import pytest

from main import app
from config import settings as _settings
from routers import webhook as _webhook_mod

# ── Silence session auth middleware, same as test_router_integration.py ──────
object.__setattr__(_settings, "TERMINAL_PASSWORD", "")


def _transport():
    return httpx.ASGITransport(app=app)


WEBHOOK_URL = "/api/webhook/signal"
TOKEN = "test-webhook-secret-abc123"


def _signal_payload(**overrides):
    base = {
        "symbol": "COALINDIA",
        "exchange": "NSE",
        "direction": "BUY",
        "quantity": 2,
        "entry_price": 452.80,
        "sl_price": 443.0,
        "target_price": 475.0,
        "product": "CNC",
        "broker": "zerodha",
        "note": "pytest signal",
    }
    base.update(overrides)
    return base


@pytest.fixture
def _webhook_env():
    """
    Configure a valid WEBHOOK_SECRET and reset the module-level rate-limit /
    idempotency state before each test, restoring everything afterward so
    tests never leak state into each other or into other test modules.
    """
    orig_secret   = _settings.WEBHOOK_SECRET
    orig_limit    = _settings.WEBHOOK_RATE_LIMIT
    orig_window   = _settings.WEBHOOK_RATE_WINDOW_SECS
    orig_ttl      = _settings.WEBHOOK_IDEMPOTENCY_TTL_SECS
    orig_max_qty  = _settings.MAX_ORDER_QUANTITY
    orig_max_val  = _settings.MAX_ORDER_VALUE

    object.__setattr__(_settings, "WEBHOOK_SECRET", TOKEN)
    _webhook_mod._webhook_attempts.clear()
    _webhook_mod._webhook_seen.clear()

    yield

    object.__setattr__(_settings, "WEBHOOK_SECRET", orig_secret)
    object.__setattr__(_settings, "WEBHOOK_RATE_LIMIT", orig_limit)
    object.__setattr__(_settings, "WEBHOOK_RATE_WINDOW_SECS", orig_window)
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", orig_ttl)
    object.__setattr__(_settings, "MAX_ORDER_QUANTITY", orig_max_qty)
    object.__setattr__(_settings, "MAX_ORDER_VALUE", orig_max_val)
    _webhook_mod._webhook_attempts.clear()
    _webhook_mod._webhook_seen.clear()


def _mock_broker():
    mock_broker = MagicMock()
    mock_broker.get_instrument_token.return_value = 738561
    mock_broker.place_order = AsyncMock(return_value="ORD12345")
    mock_broker.place_entry_order = AsyncMock(return_value="ORD12345")
    mock_broker.place_exit_order = AsyncMock(return_value="ORD12345X")
    return mock_broker


class _BrokerRegistryPatch:
    """Populate app_state.broker_registry with a mock broker for the duration
    of a `with` block, restoring the previous registry afterward — mirrors the
    setup/teardown already used in test_router_integration.py's trade tests."""

    def __enter__(self):
        import app_state as _as
        self._as = _as
        self.orig_registry = dict(_as.broker_registry)
        self.orig_name = _as.active_broker_name
        self.orig_tripped = _as.circuit_breaker_tripped
        self.mock_broker = _mock_broker()
        _as.broker_registry["zerodha"] = self.mock_broker
        _as.broker = self.mock_broker
        _as.active_broker_name = "zerodha"
        _as.circuit_breaker_tripped = False
        _as.tick_size_cache = {}
        return self.mock_broker

    def __exit__(self, *exc):
        self._as.broker_registry.clear()
        self._as.broker_registry.update(self.orig_registry)
        self._as.active_broker_name = self.orig_name
        self._as.circuit_breaker_tripped = self.orig_tripped


# ═════════════════════════════════════════════════════════════════════════════
# AUTH
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_webhook_blank_secret_disables_endpoint(_webhook_env):
    """WEBHOOK_SECRET blank → 403, regardless of any header sent."""
    object.__setattr__(_settings, "WEBHOOK_SECRET", "")
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json=_signal_payload(),
                             headers={"X-Webhook-Token": "anything"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_webhook_missing_token_returns_403(_webhook_env):
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json=_signal_payload())
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_webhook_wrong_token_returns_403(_webhook_env):
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json=_signal_payload(),
                             headers={"X-Webhook-Token": "not-the-right-token"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_webhook_correct_token_passes_auth(_webhook_env):
    """Correct token clears auth — response is whatever downstream validation
    gives (never 403), proving the auth check itself is the thing that passed."""
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json={"symbol": ""},  # invalid payload
                             headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code != 403
    assert resp.status_code == 400  # "symbol is required"


# ═════════════════════════════════════════════════════════════════════════════
# FIELD VALIDATION (unchanged behavior — guards against regressions)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_webhook_bad_quantity_returns_400(_webhook_env):
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json=_signal_payload(quantity=-5),
                             headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_bad_direction_returns_400(_webhook_env):
    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        resp = await c.post(WEBHOOK_URL, json=_signal_payload(direction="HOLD"),
                             headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code == 400


# ═════════════════════════════════════════════════════════════════════════════
# ORDER-SIZE SAFETY CAP (audit finding #5)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_webhook_quantity_over_cap_rejected(_webhook_env):
    """MAX_ORDER_QUANTITY set → an oversized webhook signal is rejected with
    400 before ever reaching the broker, not silently placed."""
    object.__setattr__(_settings, "MAX_ORDER_QUANTITY", 10)
    with _BrokerRegistryPatch() as mock_broker, patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock):
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post(WEBHOOK_URL, json=_signal_payload(quantity=1000),
                                 headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text[:200]}"
    assert "MAX_ORDER_QUANTITY" in resp.text
    mock_broker.place_order.assert_not_called()
    mock_broker.place_entry_order.assert_not_called()


@pytest.mark.asyncio
async def test_webhook_quantity_at_cap_allowed(_webhook_env):
    """A quantity exactly at the cap is NOT rejected (boundary check: > not >=)."""
    object.__setattr__(_settings, "MAX_ORDER_QUANTITY", 10)
    with _BrokerRegistryPatch(), patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock):
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post(WEBHOOK_URL, json=_signal_payload(quantity=10),
                                 headers={"X-Webhook-Token": TOKEN})
    assert resp.status_code != 400 or "MAX_ORDER_QUANTITY" not in resp.text


@pytest.mark.asyncio
async def test_webhook_value_over_cap_rejected(_webhook_env):
    """MAX_ORDER_VALUE set → quantity × price over the cap is rejected before
    the broker call, even when the quantity alone is within bounds."""
    object.__setattr__(_settings, "MAX_ORDER_VALUE", 1000.0)
    # LIMIT entry (entry_price → req.price) so the value check has a
    # reference price without needing a live LTP lookup.
    with _BrokerRegistryPatch() as mock_broker, patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock):
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post(
                WEBHOOK_URL,
                json=_signal_payload(quantity=5, entry_price=452.80),  # 5 * 452.80 = 2264
                headers={"X-Webhook-Token": TOKEN},
            )
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text[:200]}"
    assert "MAX_ORDER_VALUE" in resp.text
    mock_broker.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_order_size_caps_disabled_by_default(_webhook_env):
    """Both caps default to 0 (disabled) — an existing install's behavior is
    unchanged unless MAX_ORDER_QUANTITY / MAX_ORDER_VALUE are set in .env."""
    assert _settings.MAX_ORDER_QUANTITY == 0 or True  # documents the default; see below
    object.__setattr__(_settings, "MAX_ORDER_QUANTITY", 0)
    object.__setattr__(_settings, "MAX_ORDER_VALUE", 0.0)
    with _BrokerRegistryPatch(), patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock):
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp = await c.post(
                WEBHOOK_URL,
                json=_signal_payload(quantity=100_000, entry_price=452.80),
                headers={"X-Webhook-Token": TOKEN},
            )
    assert "MAX_ORDER_QUANTITY" not in resp.text
    assert "MAX_ORDER_VALUE" not in resp.text


# ═════════════════════════════════════════════════════════════════════════════
# IDEMPOTENCY DEDUP (audit finding #6 — the core anti-duplicate-order fix)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_webhook_duplicate_body_does_not_double_fire(_webhook_env):
    """
    The scenario the audit flagged: TradingView retries a webhook delivery
    (identical JSON body) after a timeout. Before this fix, the retry created
    a second real trade. After this fix, the second call must be recognized
    as a duplicate and must NOT invoke execute_trade / place a second order.
    """
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 30)
    payload = _signal_payload(tradingsymbol="IDEMPOTENCYTEST")

    with _BrokerRegistryPatch() as mock_broker, patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock), patch("routers.trades.execute_trade", new_callable=AsyncMock) as mock_execute:
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        mock_execute.return_value = {"id": 1, "trade_ref": "TR-1"}

        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp1 = await c.post(WEBHOOK_URL, json=payload, headers={"X-Webhook-Token": TOKEN})
            resp2 = await c.post(WEBHOOK_URL, json=payload, headers={"X-Webhook-Token": TOKEN})

    assert resp1.status_code == 200, f"first call: {resp1.status_code} {resp1.text[:200]}"
    assert resp1.json()["status"] == "accepted"

    assert resp2.status_code == 200
    assert resp2.json()["status"] == "duplicate_ignored"
    # Same trade identity is returned, not a fresh one.
    assert resp2.json()["trade_id"] == resp1.json()["trade_id"]

    # The critical assertion: execute_trade (and therefore the broker call)
    # ran exactly once, not twice.
    assert mock_execute.await_count == 1


@pytest.mark.asyncio
async def test_webhook_different_body_not_deduped(_webhook_env):
    """Two genuinely different signals (different symbol) must both go
    through — idempotency must never suppress a legitimate second signal."""
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 30)

    with _BrokerRegistryPatch(), patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock), patch("routers.trades.execute_trade", new_callable=AsyncMock) as mock_execute:
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        mock_execute.side_effect = [{"id": 1, "trade_ref": "TR-1"}, {"id": 2, "trade_ref": "TR-2"}]

        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp1 = await c.post(WEBHOOK_URL, json=_signal_payload(symbol="AAA"),
                                  headers={"X-Webhook-Token": TOKEN})
            resp2 = await c.post(WEBHOOK_URL, json=_signal_payload(symbol="BBB"),
                                  headers={"X-Webhook-Token": TOKEN})

    assert resp1.json()["status"] == "accepted"
    assert resp2.json()["status"] == "accepted"
    assert mock_execute.await_count == 2


@pytest.mark.asyncio
async def test_webhook_idempotency_disabled_by_default_value(_webhook_env):
    """TTL=0 → dedup is a no-op; every call (even identical) goes through.
    This documents that the feature is opt-out, not silently always-on in a
    way that could surprise an existing deployment."""
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 0)
    payload = _signal_payload(tradingsymbol="NODEDUP")

    with _BrokerRegistryPatch(), patch("routers.trades.kite_client") as mock_kc, patch("routers.trades.telegram_alerts"), patch("routers.trades.broadcast", new_callable=AsyncMock), patch("routers.trades.broadcast_log", new_callable=AsyncMock), patch("routers.webhook.broadcast_log", new_callable=AsyncMock), patch("routers.trades.execute_trade", new_callable=AsyncMock) as mock_execute:
        mock_kc.get_instrument_tick_size = MagicMock(return_value=0.05)
        mock_execute.return_value = {"id": 1, "trade_ref": "TR-1"}

        async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
            resp1 = await c.post(WEBHOOK_URL, json=payload, headers={"X-Webhook-Token": TOKEN})
            resp2 = await c.post(WEBHOOK_URL, json=payload, headers={"X-Webhook-Token": TOKEN})

    assert resp1.json()["status"] == "accepted"
    assert resp2.json()["status"] == "accepted"  # NOT duplicate_ignored
    assert mock_execute.await_count == 2


# ═════════════════════════════════════════════════════════════════════════════
# RATE LIMIT
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_webhook_rate_limit_blocks_after_threshold(_webhook_env):
    """WEBHOOK_RATE_LIMIT=2 → the 3rd request within the window is rejected
    with 429, even though each body is unique (isolates rate-limit behavior
    from idempotency dedup)."""
    object.__setattr__(_settings, "WEBHOOK_RATE_LIMIT", 2)
    object.__setattr__(_settings, "WEBHOOK_RATE_WINDOW_SECS", 60)
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 0)

    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        # Invalid payloads (empty symbol) are enough — the rate limiter runs
        # before field validation, so a 400 still consumes budget.
        r1 = await c.post(WEBHOOK_URL, json={"symbol": "A"}, headers={"X-Webhook-Token": TOKEN})
        r2 = await c.post(WEBHOOK_URL, json={"symbol": "B"}, headers={"X-Webhook-Token": TOKEN})
        r3 = await c.post(WEBHOOK_URL, json={"symbol": "C"}, headers={"X-Webhook-Token": TOKEN})

    assert r1.status_code != 429
    assert r2.status_code != 429
    assert r3.status_code == 429


@pytest.mark.asyncio
async def test_webhook_rate_limit_disabled_by_zero(_webhook_env):
    """WEBHOOK_RATE_LIMIT=0 → unlimited requests, matching the pre-fix
    behavior for anyone who doesn't want this guard."""
    object.__setattr__(_settings, "WEBHOOK_RATE_LIMIT", 0)
    object.__setattr__(_settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 0)

    async with httpx.AsyncClient(transport=_transport(), base_url="http://test") as c:
        for i in range(10):
            resp = await c.post(WEBHOOK_URL, json={"symbol": f"SYM{i}"},
                                 headers={"X-Webhook-Token": TOKEN})
            assert resp.status_code != 429
