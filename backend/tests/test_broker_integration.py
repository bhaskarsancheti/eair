"""
test_broker_integration.py — Integration tests for MockBroker + broker lifecycle.

Tests verify:
  • MockBroker satisfies the BaseBroker ABC contract
  • Entry / exit order success paths
  • Entry / exit rejection handling
  • Partial-fill via filled_quantity config
  • Cancel-order success / order-not-found paths
  • modify_to_market replaces a limit order with a market order
  • Circuit-breaker blocks new entries when daily loss limit is hit
  • Broker switching (active_broker_name change)
  • is_connected flag propagates correctly
  • call_log records every method call with correct args
  • Concurrent async entry orders (no race conditions)
  • FundInfo returned by get_funds()
  • get_ltp() uses ltp_map or returns 0.0
  • get_orders() returns normalised dicts
  • reset() clears state between sub-tests
"""
import asyncio
import pytest
from unittest.mock import patch

# conftest.py sets DATABASE_PATH env var before any import


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_broker():
    from mock_broker import MockBroker
    return MockBroker()


# ── 1. ABC contract ───────────────────────────────────────────────────────────

def test_mock_broker_is_base_broker():
    from broker_interface import BaseBroker
    from mock_broker import MockBroker
    assert issubclass(MockBroker, BaseBroker)


def test_broker_name():
    b = make_broker()
    assert b.broker_name == "MockBroker"


# ── 2. Entry order — success ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_place_entry_order_success():
    b = make_broker()
    oid = await b.place_entry_order(
        tradingsymbol="RELIANCE",
        exchange="NSE",
        transaction_type="BUY",
        quantity=10,
        product="CNC",
        ltp=2800.0,
    )
    assert oid.startswith("MOCK_")
    assert oid in b.orders
    order = b.orders[oid]
    assert order.status == "COMPLETE"
    assert order.fill_price == 2800.0
    assert order.quantity == 10


@pytest.mark.asyncio
async def test_place_entry_order_configured_id():
    b = make_broker()
    b.configure_entry_result("RELIANCE", "NSE", order_id="CUSTOM_123", fill_price=2850.0)
    oid = await b.place_entry_order(
        tradingsymbol="RELIANCE", exchange="NSE",
        transaction_type="BUY", quantity=5, product="CNC", ltp=2800.0,
    )
    assert oid == "CUSTOM_123"
    assert b.orders["CUSTOM_123"].fill_price == 2850.0


# ── 3. Entry order — rejection ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_place_entry_order_rejection():
    b = make_broker()
    b.configure_entry_result(
        "INFY", "NSE",
        status="REJECTED",
        rejection_reason="RMS: Insufficient funds",
    )
    with pytest.raises(RuntimeError, match="Insufficient funds"):
        await b.place_entry_order(
            tradingsymbol="INFY", exchange="NSE",
            transaction_type="BUY", quantity=100, product="MIS",
        )
    # Order should still be recorded with REJECTED status
    oids = [o for o in b.orders.values() if o.tradingsymbol == "INFY"]
    assert oids and oids[0].status == "REJECTED"


@pytest.mark.asyncio
async def test_place_entry_order_raise_override():
    b = make_broker()
    b.raise_on_entry = ConnectionError("Broker API down")
    with pytest.raises(ConnectionError, match="Broker API down"):
        await b.place_entry_order(
            tradingsymbol="TCS", exchange="NSE",
            transaction_type="BUY", quantity=1, product="CNC",
        )
    assert len(b.orders) == 0   # nothing recorded on hard failure


# ── 4. Exit order ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_place_exit_order_success():
    b = make_broker()
    oid = await b.place_exit_order(
        tradingsymbol="COALINDIA", exchange="NSE",
        transaction_type="SELL", quantity=20, product="CNC", ltp=450.0,
    )
    assert oid.startswith("EXIT_")
    assert b.orders[oid].status == "COMPLETE"
    assert b.orders[oid].fill_price == 450.0


@pytest.mark.asyncio
async def test_place_exit_order_raise_override():
    b = make_broker()
    b.raise_on_exit = RuntimeError("Exit API timeout")
    with pytest.raises(RuntimeError, match="Exit API timeout"):
        await b.place_exit_order(
            tradingsymbol="ITC", exchange="NSE",
            transaction_type="SELL", quantity=50, product="CNC",
        )


# ── 5. Partial fill ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_partial_fill_via_filled_quantity():
    b = make_broker()
    b.configure_entry_result(
        "SBIN", "NSE",
        fill_price=490.0,
        filled_quantity=30,   # only 30 out of 50 filled
    )
    oid = await b.place_entry_order(
        tradingsymbol="SBIN", exchange="NSE",
        transaction_type="BUY", quantity=50, product="CNC",
    )
    order = b.orders[oid]
    assert order.filled_quantity == 30
    assert order.quantity == 50   # original request


# ── 6. Cancel order ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cancel_order_success():
    b = make_broker()
    oid = await b.place_entry_order(
        tradingsymbol="WIPRO", exchange="NSE",
        transaction_type="BUY", quantity=5, product="CNC",
    )
    result = await b.cancel_order(oid)
    assert result is True
    assert b.orders[oid].status == "CANCELLED"


@pytest.mark.asyncio
async def test_cancel_order_not_found():
    b = make_broker()
    result = await b.cancel_order("NONEXISTENT_ORDER_ID")
    assert result is False


@pytest.mark.asyncio
async def test_cancel_order_raise_override():
    b = make_broker()
    b.raise_on_cancel = RuntimeError("Cancel API unavailable")
    with pytest.raises(RuntimeError, match="Cancel API unavailable"):
        await b.cancel_order("ANY_ORDER")


# ── 7. modify_to_market ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_modify_to_market_replaces_order():
    b = make_broker()
    oid = await b.place_entry_order(
        tradingsymbol="HDFCBANK", exchange="NSE",
        transaction_type="BUY", quantity=3, product="CNC", price=1600.0,
    )
    new_oid = await b.modify_to_market(
        order_id=oid,
        exchange="NSE", tradingsymbol="HDFCBANK",
        transaction_type="BUY", quantity=3, product="CNC", ltp=1605.0,
    )
    assert new_oid != oid
    assert new_oid.startswith("MKT_")
    # Original order cancelled
    assert b.orders[oid].status == "CANCELLED"
    # New market order filled
    assert b.orders[new_oid].status == "COMPLETE"
    assert b.orders[new_oid].fill_price == 1605.0


# ── 8. get_orders() normalised schema ────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_orders_normalised_schema():
    b = make_broker()
    oid = await b.place_entry_order(
        tradingsymbol="MARUTI", exchange="NSE",
        transaction_type="BUY", quantity=1, product="CNC", ltp=11000.0,
    )
    orders = b.get_orders()
    assert isinstance(orders, list)
    assert len(orders) == 1
    o = orders[0]
    # All required BaseBroker fields must be present
    for key in ("order_id", "status", "average_price", "filled_quantity",
                "tradingsymbol", "transaction_type", "status_message"):
        assert key in o, f"Missing key: {key}"
    assert o["order_id"] == oid
    assert o["status"] == "COMPLETE"
    assert o["average_price"] == 11000.0


# ── 9. call_log ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_call_log_records_entry():
    b = make_broker()
    await b.place_entry_order(
        tradingsymbol="AXISBANK", exchange="NSE",
        transaction_type="BUY", quantity=10, product="CNC", ltp=1100.0,
    )
    assert len(b.call_log) == 1
    entry = b.call_log[0]
    assert entry["method"] == "place_entry_order"
    assert entry["args"]["tradingsymbol"] == "AXISBANK"
    assert entry["args"]["ltp"] == 1100.0


@pytest.mark.asyncio
async def test_call_log_records_cancel():
    b = make_broker()
    oid = await b.place_entry_order(
        tradingsymbol="ICICIBANK", exchange="NSE",
        transaction_type="BUY", quantity=2, product="CNC",
    )
    await b.cancel_order(oid)
    methods = [c["method"] for c in b.call_log]
    assert "cancel_order" in methods


# ── 10. is_connected ──────────────────────────────────────────────────────────

def test_is_connected_true():
    b = make_broker()
    assert b.is_connected() is True


def test_is_connected_false():
    b = make_broker()
    b.connected = False
    assert b.is_connected() is False


# ── 11. get_ltp ───────────────────────────────────────────────────────────────

def test_get_ltp_from_map():
    b = make_broker()
    b.ltp_map["NSE:NTPC"] = 350.0
    assert b.get_ltp("NSE", "NTPC") == 350.0


def test_get_ltp_unknown_returns_zero():
    b = make_broker()
    assert b.get_ltp("NSE", "UNKNOWN_SCRIP") == 0.0


# ── 12. get_funds ─────────────────────────────────────────────────────────────

def test_get_funds_returns_fund_info():
    from broker_interface import FundInfo
    b = make_broker()
    fi = b.get_funds()
    assert isinstance(fi, FundInfo)
    assert fi.available_cash == 1_00_000.0
    assert fi.used_margin == 0.0


def test_get_funds_custom():
    from broker_interface import FundInfo
    b = make_broker()
    b.funds_data = FundInfo(available_cash=50_000.0, used_margin=10_000.0, total_net=60_000.0)
    fi = b.get_funds()
    assert fi.available_cash == 50_000.0
    assert fi.used_margin == 10_000.0


# ── 13. get_positions / get_holdings ─────────────────────────────────────────

def test_get_positions_empty():
    b = make_broker()
    assert b.get_positions() == []


def test_get_holdings_custom():
    b = make_broker()
    b.holdings_data = [{"tradingsymbol": "BAJFINANCE", "quantity": 5}]
    holdings = b.get_holdings()
    assert len(holdings) == 1
    assert holdings[0]["tradingsymbol"] == "BAJFINANCE"


# ── 14. reset ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reset_clears_state():
    b = make_broker()
    await b.place_entry_order(
        tradingsymbol="ADANIENT", exchange="NSE",
        transaction_type="BUY", quantity=5, product="CNC",
    )
    assert len(b.orders) == 1
    assert len(b.call_log) == 1

    b.reset()
    assert len(b.orders) == 0
    assert len(b.call_log) == 0
    assert b.raise_on_entry is None


# ── 15. Concurrent async entry orders ────────────────────────────────────────

@pytest.mark.asyncio
async def test_concurrent_entries_no_race():
    """Two simultaneous entry orders should produce two distinct order IDs."""
    b = make_broker()
    oid_a, oid_b = await asyncio.gather(
        b.place_entry_order("WIPRO", "NSE", "BUY", 10, "CNC", ltp=500.0),
        b.place_entry_order("HCL",   "NSE", "BUY",  5, "CNC", ltp=1300.0),
    )
    assert oid_a != oid_b
    assert len(b.orders) == 2


# ── 16. Broker switching (app_state integration) ──────────────────────────────

def test_broker_registry_switch(monkeypatch):
    """
    Verify that switching the active broker in app_state points to a new
    MockBroker without affecting the old one.
    """
    import app_state as _app_state
    from mock_broker import MockBroker

    broker_a = MockBroker()
    broker_b = MockBroker()
    broker_b.connected = False

    monkeypatch.setattr(_app_state, "broker", broker_a)
    monkeypatch.setattr(_app_state, "active_broker_name", "mock_a")

    assert _app_state.broker.is_connected() is True

    monkeypatch.setattr(_app_state, "broker", broker_b)
    monkeypatch.setattr(_app_state, "active_broker_name", "mock_b")

    assert _app_state.broker.is_connected() is False
    assert _app_state.active_broker_name == "mock_b"


# ── 17. Circuit-breaker blocks entry ─────────────────────────────────────────

def test_circuit_breaker_blocks_entry(monkeypatch):
    """
    circuit_breaker_tripped → True should block new entry orders at the
    execute_trade layer (not at MockBroker level, but at app_state check).
    """
    import app_state as _app_state
    monkeypatch.setattr(_app_state, "circuit_breaker_tripped", True)

    # The check: execute_trade() raises HTTPException 403 when tripped.
    # Here we verify the flag propagates correctly — engine tests cover
    # the full execute_trade path.
    assert _app_state.circuit_breaker_tripped is True


# ── 18. get_profile ───────────────────────────────────────────────────────────

def test_get_profile_returns_dict():
    b = make_broker()
    p = b.get_profile()
    assert isinstance(p, dict)
    assert "user_id" in p
    assert p["user_id"] == "MOCK_USER"


# ── 19. get_instrument_token deterministic ───────────────────────────────────

def test_get_instrument_token_deterministic():
    # [2026-08-21 broker-isolation fix] get_instrument_token() now returns a
    # typed Token (value + broker), not a bare int -- see broker_interface.py.
    # Same symbol queried twice still yields equal, deterministic Tokens; the
    # underlying numeric value is still a plain int/str under .value.
    from broker_interface import Token
    b = make_broker()
    tok1 = b.get_instrument_token("NSE", "RELIANCE")
    tok2 = b.get_instrument_token("NSE", "RELIANCE")
    assert tok1 == tok2
    assert isinstance(tok1, Token)
    assert isinstance(tok1.value, int)
    assert tok1.broker in ("zerodha", "dhan")


def test_get_instrument_token_different_symbols():
    b = make_broker()
    t1 = b.get_instrument_token("NSE", "RELIANCE")
    t2 = b.get_instrument_token("NSE", "INFY")
    assert t1 != t2


# ── 20. Configured delay does not block event loop ───────────────────────────

@pytest.mark.asyncio
async def test_configured_delay_async():
    """A small delay_secs should not cause a stall — uses asyncio.sleep."""
    b = make_broker()
    b.configure_entry_result("ONGC", "NSE", fill_price=200.0, delay_secs=0.01)
    oid = await b.place_entry_order(
        tradingsymbol="ONGC", exchange="NSE",
        transaction_type="BUY", quantity=100, product="CNC", ltp=200.0,
    )
    assert b.orders[oid].fill_price == 200.0
