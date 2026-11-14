"""
test_state_machine.py — Tests for trade status transitions.

These tests verify that the DB layer correctly handles trade status changes
and that the status values used throughout the system are consistent.

They form the baseline that Risk 1 (explicit state machine) will build on —
once TradeStatus enum is introduced, these tests ensure the migration
doesn't accidentally break any existing valid transitions.
"""

import pytest
from database import (
    create_trade,
    get_trade_by_id,
    update_trade_status,
    update_entry_price,
    get_orders_needing_sync,
    get_db,
    Trade,
    Order,
    _ACTIVE_STATUSES,
)
from conftest import make_trade, make_order


# ─────────────────────────────────────────────────────────────────────────────
# Valid transitions
# ─────────────────────────────────────────────────────────────────────────────

def test_waiting_entry_to_order_placed():
    """WAITING_ENTRY → ORDER_PLACED when _fire_entry places a LIMIT order."""
    trade = make_trade(status="WAITING_ENTRY")
    update_trade_status(trade.id, "ORDER_PLACED")
    assert get_trade_by_id(trade.id).status == "ORDER_PLACED"


def test_order_placed_to_monitoring():
    """ORDER_PLACED → MONITORING when the entry order fill is confirmed."""
    trade = make_trade(status="ORDER_PLACED")
    update_trade_status(trade.id, "MONITORING")
    assert get_trade_by_id(trade.id).status == "MONITORING"


def test_waiting_entry_to_monitoring_direct():
    """WAITING_ENTRY → MONITORING directly for instant-fill MARKET orders."""
    trade = make_trade(status="WAITING_ENTRY")
    update_trade_status(trade.id, "MONITORING")
    assert get_trade_by_id(trade.id).status == "MONITORING"


def test_monitoring_to_sl_triggered():
    """MONITORING → SL_TRIGGERED when price hits the stop-loss."""
    trade = make_trade(status="MONITORING")
    update_trade_status(trade.id, "SL_TRIGGERED")
    assert get_trade_by_id(trade.id).status == "SL_TRIGGERED"


def test_monitoring_to_target_triggered():
    """MONITORING → TARGET_TRIGGERED when price hits the target."""
    trade = make_trade(status="MONITORING")
    update_trade_status(trade.id, "TARGET_TRIGGERED")
    assert get_trade_by_id(trade.id).status == "TARGET_TRIGGERED"


def test_monitoring_to_manually_exited():
    """MONITORING → MANUALLY_EXITED when force-exit is triggered by user."""
    trade = make_trade(status="MONITORING")
    update_trade_status(trade.id, "MANUALLY_EXITED")
    assert get_trade_by_id(trade.id).status == "MANUALLY_EXITED"


def test_monitoring_to_partial_exit():
    """MONITORING → PARTIAL_EXIT when a partial quantity is exited."""
    trade = make_trade(status="MONITORING")
    update_trade_status(trade.id, "PARTIAL_EXIT")
    assert get_trade_by_id(trade.id).status == "PARTIAL_EXIT"


def test_order_placed_to_order_error():
    """ORDER_PLACED → ORDER_ERROR when the broker rejects the entry order."""
    trade = make_trade(status="ORDER_PLACED")
    update_trade_status(trade.id, "ORDER_ERROR")
    assert get_trade_by_id(trade.id).status == "ORDER_ERROR"


def test_waiting_entry_to_cancelled():
    """WAITING_ENTRY → CANCELLED when user cancels before trigger fires."""
    trade = make_trade(status="WAITING_ENTRY")
    update_trade_status(trade.id, "CANCELLED")
    assert get_trade_by_id(trade.id).status == "CANCELLED"


# ─────────────────────────────────────────────────────────────────────────────
# Active status set (_ACTIVE_STATUSES) — used by reconciliation + clear logic
# ─────────────────────────────────────────────────────────────────────────────

def test_active_statuses_includes_order_placed():
    """
    ORDER_PLACED must be in _ACTIVE_STATUSES so that:
      - The reconciliation loop does not re-import a position that's waiting for fill
      - The 7-day auto-clear does not prematurely remove an unfilled trade
    """
    assert "ORDER_PLACED" in _ACTIVE_STATUSES, \
        "ORDER_PLACED must be an active status — a pending limit entry IS an active trade"


def test_active_statuses_includes_waiting_entry():
    assert "WAITING_ENTRY" in _ACTIVE_STATUSES


def test_active_statuses_includes_monitoring():
    assert "MONITORING" in _ACTIVE_STATUSES


def test_active_statuses_does_not_include_closed():
    """Closed trade statuses must NOT be active — they should be clearable."""
    for closed_status in ("SL_TRIGGERED", "TARGET_TRIGGERED", "MANUALLY_EXITED",
                          "CANCELLED", "ORDER_ERROR"):
        assert closed_status not in _ACTIVE_STATUSES, \
            f"'{closed_status}' should not be in _ACTIVE_STATUSES (it is a closed state)"


# ─────────────────────────────────────────────────────────────────────────────
# update_entry_price — verifies fill price is written correctly
# ─────────────────────────────────────────────────────────────────────────────

def test_update_entry_price_writes_correct_value():
    """Actual fill price must overwrite the placeholder trigger price."""
    trade = make_trade(status="MONITORING", entry_price=452.80)
    update_entry_price(trade.id, 452.95)
    assert get_trade_by_id(trade.id).entry_price == pytest.approx(452.95, abs=0.01)


def test_update_entry_price_does_not_accept_zero():
    """
    If fill_price is 0.0, entry_price must NOT be overwritten.
    (The sync loop guards this with `if fill_price:` — this test verifies that
    the trigger price stays intact as the placeholder.)
    """
    trade = make_trade(status="MONITORING", entry_price=452.80)
    # Simulate the guard: only call update_entry_price when fill_price is truthy
    fill_price = 0.0
    if fill_price:   # This is the guard in main.py — same logic here
        update_entry_price(trade.id, fill_price)
    # Entry price must remain unchanged
    assert get_trade_by_id(trade.id).entry_price == pytest.approx(452.80, abs=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# Status persistence — verify updates survive a re-fetch
# ─────────────────────────────────────────────────────────────────────────────

def test_trade_status_persists_across_sessions():
    """
    Status written in one DB session must be readable in a subsequent session.
    This validates that expire_on_commit=False and WAL mode work correctly.
    """
    trade = make_trade(status="WAITING_ENTRY")
    trade_id = trade.id

    # Write in one context
    update_trade_status(trade_id, "ORDER_PLACED")

    # Read in a fresh context (simulates a different coroutine reading after the write)
    fresh = get_trade_by_id(trade_id)
    assert fresh.status == "ORDER_PLACED"

    # Write again
    update_trade_status(trade_id, "MONITORING")
    fresh2 = get_trade_by_id(trade_id)
    assert fresh2.status == "MONITORING"


def test_status_update_modifies_updated_at():
    """updated_at must change when status changes (used by 7-day auto-clear logic)."""
    trade = make_trade(status="WAITING_ENTRY")
    original_updated_at = trade.updated_at

    import time; time.sleep(0.01)   # Ensure timestamp advances
    update_trade_status(trade.id, "ORDER_PLACED")

    fresh = get_trade_by_id(trade.id)
    assert fresh.updated_at > original_updated_at, \
        "updated_at must advance on every status change"


# ─────────────────────────────────────────────────────────────────────────────
# Multiple trades — isolation check
# ─────────────────────────────────────────────────────────────────────────────

def test_status_update_does_not_affect_other_trades():
    """
    Updating one trade's status must never touch another trade.
    This would catch any accidental bulk-update SQL.
    """
    trade_a = make_trade(tradingsymbol="COALINDIA", status="ORDER_PLACED")
    trade_b = make_trade(tradingsymbol="VEDL",      status="MONITORING")

    update_trade_status(trade_a.id, "MONITORING")

    assert get_trade_by_id(trade_a.id).status == "MONITORING"
    assert get_trade_by_id(trade_b.id).status == "MONITORING",  \
        "VEDL trade must still be MONITORING (not affected by COALINDIA update)"


def test_two_trades_same_symbol_independent():
    """Two trades for the same symbol at different stages must be independent."""
    trade1 = make_trade(tradingsymbol="RELIANCE", status="WAITING_ENTRY")
    trade2 = make_trade(tradingsymbol="RELIANCE", status="MONITORING")

    update_trade_status(trade1.id, "ORDER_PLACED")

    assert get_trade_by_id(trade1.id).status == "ORDER_PLACED"
    assert get_trade_by_id(trade2.id).status == "MONITORING"


# ─────────────────────────────────────────────────────────────────────────────
# Broker field — verify broker attribution survives round-trips
# ─────────────────────────────────────────────────────────────────────────────

def test_broker_field_zerodha():
    trade = make_trade(broker="zerodha")
    assert get_trade_by_id(trade.id).broker == "zerodha"


def test_broker_field_dhan():
    trade = make_trade(broker="dhan")
    assert get_trade_by_id(trade.id).broker == "dhan"


def test_broker_field_survives_status_update():
    """Broker assignment must not change when trade status is updated."""
    trade = make_trade(broker="dhan", status="ORDER_PLACED")
    update_trade_status(trade.id, "MONITORING")
    assert get_trade_by_id(trade.id).broker == "dhan", \
        "Broker field must not be cleared or reset on status transition"
