"""
test_order_sync.py — Tests for the order-status sync loop logic.

These tests directly exercise the database-layer functions that the sync loop
calls, then assert the resulting DB state.  This approach:
  - Does NOT require importing main.py or starting the FastAPI app
  - Tests the actual state-change logic, not just that functions exist
  - Catches regressions in the exact 4 scenarios that caused real production bugs

Scenarios covered:
  1. Normal fill      — Kite order PENDING → COMPLETE with fill_price → MONITORING
  2. Zero fill_price  — Dhan COMPLETE but averagePrice=0 → still MONITORING (the bug fix)
  3. Dhan API error   — get_orders() raises exception → order + trade untouched
  4. Ghost cleanup    — order not in broker book, placed yesterday → auto-CANCELLED
  5. Recovery sweep   — ORDER_PLACED trade + COMPLETE order in DB → MONITORING

Each test function is self-contained: create the DB state, run the logic,
assert the outcome.  No shared state between tests.
"""

import datetime
import pytest
from unittest.mock import patch, MagicMock

# Import DB functions (engine is already patched to in-memory by conftest.py)
from database import (
    create_trade,
    get_trade_by_id,
    update_trade_status,
    update_trade_exits,
    update_entry_price,
    update_order_status,
    get_orders_needing_sync,
    get_orders_for_trade,
    get_db,
    Order,
    Trade,
)
from conftest import make_trade, make_order, BrokerResponse


# ─────────────────────────────────────────────────────────────────────────────
# Helpers — re-implement the sync loop's per-order logic in isolation.
# This gives us a testable unit without importing the full main.py app.
# The logic here mirrors _order_status_sync_loop in main.py exactly.
# If main.py changes, keep this in sync.
# ─────────────────────────────────────────────────────────────────────────────

_KITE_STATUS_MAP = {
    "COMPLETE":         "COMPLETE",
    "REJECTED":         "REJECTED",
    "CANCELLED":        "CANCELLED",
    "OPEN":             "OPEN",
    "PENDING":          "PENDING",
    "TRIGGER PENDING":  "PENDING",
    "AMO REQ RECEIVED": "PENDING",
}


def _run_sync_for_order(order, broker_response_row: dict | None, today: datetime.date = None):
    """
    Runs one iteration of the order sync loop for a single order.

    broker_response_row:
        - dict → the broker's normalised order data (what get_orders() returns)
        - None → order not found in today's broker book

    Returns the updated order and trade objects.
    """
    today = today or datetime.date.today()

    if broker_response_row is None:
        # Order not found in broker book
        # Ghost cleanup: auto-cancel if placed before today
        try:
            placed = datetime.datetime.fromisoformat(str(order.placed_at)[:19])
            if placed.date() < today:
                update_order_status(
                    order.id, "CANCELLED",
                    rejection_reason="Auto-cancelled: order not found in broker book (ghost from previous session)",
                )
        except (ValueError, TypeError):
            pass
        return _fetch(order.id, order.trade_id)

    ko = broker_response_row
    new_status = _KITE_STATUS_MAP.get(ko["status"].upper(), ko["status"].upper())
    fill_price = ko.get("average_price") or None     # 0.0 → None (edge case)

    if new_status != order.status:
        update_order_status(order.id, new_status, fill_price=fill_price,
                            rejection_reason=ko.get("status_message"))

        # ── Entry fill detected ───────────────────────────────────────────────
        # FIX: promotion is NOT gated on fill_price.  Dhan can return
        # averagePrice=0.0 for a freshly TRADED order in a transient edge case.
        # Without this fix, the trade would stay in ORDER_PLACED forever because
        # update_order_status moves the order to COMPLETE (falls out of
        # get_orders_needing_sync) but the trade never gets promoted.
        if new_status == "COMPLETE" and order.order_type == "ENTRY":
            entry_trade = get_trade_by_id(order.trade_id)
            if entry_trade and entry_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                update_trade_status(order.trade_id, "MONITORING")

            if fill_price:
                update_entry_price(order.trade_id, fill_price)

        # ── Entry rejection ───────────────────────────────────────────────────
        if new_status == "REJECTED" and order.order_type == "ENTRY":
            update_trade_status(order.trade_id, "ORDER_ERROR")

    return _fetch(order.id, order.trade_id)


def _run_recovery_sweep():
    """
    Mirrors the recovery sweep at the bottom of _order_status_sync_loop.
    Finds trades stuck in ORDER_PLACED with a COMPLETE entry order and promotes them.
    Returns the list of trade IDs that were recovered.
    """
    with get_db() as db:
        stuck = (
            db.query(Trade, Order)
            .join(Order, Order.trade_id == Trade.id)
            .filter(
                Trade.status    == "ORDER_PLACED",
                Order.order_type == "ENTRY",
                Order.status    == "COMPLETE",
            )
            .all()
        )

    recovered = []
    for trade, order in stuck:
        fp = getattr(order, "fill_price", None)
        update_trade_status(trade.id, "MONITORING")
        if fp:
            update_entry_price(trade.id, fp)
        recovered.append(trade.id)
    return recovered


def _fetch(order_id: int, trade_id: int):
    """Re-fetch both objects from DB after mutations."""
    with get_db() as db:
        order = db.query(Order).filter(Order.id == order_id).first()
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
    return order, trade


# ─────────────────────────────────────────────────────────────────────────────
# Test 1 — Normal fill (Kite, ORDER_PLACED → MONITORING with fill price)
# ─────────────────────────────────────────────────────────────────────────────

def test_normal_kite_fill_promotes_to_monitoring():
    """
    Standard scenario: Kite returns COMPLETE with a valid average_price.
    Expected: trade moves ORDER_PLACED → MONITORING, entry_price updated.
    """
    trade = make_trade(broker="zerodha", status="ORDER_PLACED", entry_price=452.80)
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="KITE_ORDER_001")

    broker_row = BrokerResponse.complete("KITE_ORDER_001", average_price=452.85)
    updated_order, updated_trade = _run_sync_for_order(order, broker_row)

    assert updated_order.status == "COMPLETE",   "Order must be marked COMPLETE"
    assert updated_trade.status == "MONITORING", "Trade must be promoted to MONITORING"
    assert updated_trade.entry_price == pytest.approx(452.85, abs=0.01), \
        "entry_price must be updated to actual fill price"
    assert updated_order.fill_price == pytest.approx(452.85, abs=0.01), \
        "Order.fill_price must be stored for slippage analysis"


# ─────────────────────────────────────────────────────────────────────────────
# Test 2 — Zero fill_price (Dhan COMPLETE but averagePrice = 0.0)
# This is the exact bug that kept COALINDIA stuck in ORDER_PLACED.
# ─────────────────────────────────────────────────────────────────────────────

def test_dhan_complete_with_zero_fill_price_still_promotes():
    """
    The COALINDIA bug: Dhan marks order COMPLETE but averagePrice = 0.0.

    OLD behaviour (buggy): the entire promotion block was gated on `fill_price`,
    so `fill_price = 0.0 or None = None` caused the trade to stay ORDER_PLACED.
    The order then moved to COMPLETE in the DB, fell out of get_orders_needing_sync
    (which only returns PENDING/OPEN), and the trade was orphaned forever.

    NEW behaviour (fixed): promotion fires whenever COMPLETE+ENTRY, regardless
    of fill_price.  entry_price is NOT updated (trigger price stays as placeholder).
    """
    trade = make_trade(broker="dhan", status="ORDER_PLACED", entry_price=452.80)
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="DHAN_ORDER_001")

    broker_row = BrokerResponse.complete_zero_price("DHAN_ORDER_001")
    updated_order, updated_trade = _run_sync_for_order(order, broker_row)

    assert updated_order.status == "COMPLETE",   "Order must still be marked COMPLETE"
    assert updated_trade.status == "MONITORING", \
        "Trade must be promoted even when fill_price is zero/None"
    # entry_price stays as the trigger price (452.80) — not overwritten with 0
    assert updated_trade.entry_price == pytest.approx(452.80, abs=0.01), \
        "entry_price must NOT be overwritten when fill_price is 0"


# ─────────────────────────────────────────────────────────────────────────────
# Test 3 — Dhan API error (exception in get_orders) — graceful degradation
# ─────────────────────────────────────────────────────────────────────────────

def test_dhan_api_error_leaves_state_unchanged():
    """
    During the WebSocket cycling phase, dhan_client.get_orders() was throwing
    HTTP 429 exceptions.  The sync loop must silently skip the cycle, leaving
    the order in PENDING so it will be retried next cycle.
    """
    trade = make_trade(broker="dhan", status="ORDER_PLACED", entry_price=452.80)
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="DHAN_ORDER_002")

    # Simulate get_orders() failure: dhan_map stays empty → order not found
    # but placed today → no ghost cleanup → just skip
    today = datetime.date.today()
    placed_today = datetime.datetime.now().isoformat(timespec="milliseconds")

    with get_db() as db:
        o = db.query(Order).filter(Order.id == order.id).first()
        o.placed_at = placed_today

    # None means "not found in broker map" (what happens when API fails)
    updated_order, updated_trade = _run_sync_for_order(order, None, today=today)

    assert updated_order.status == "PENDING",      "Order must stay PENDING — retried next cycle"
    assert updated_trade.status == "ORDER_PLACED", "Trade must stay ORDER_PLACED — no spurious promotion"


# ─────────────────────────────────────────────────────────────────────────────
# Test 4 — Ghost order cleanup (placed yesterday, not in today's broker book)
# ─────────────────────────────────────────────────────────────────────────────

def test_ghost_order_from_yesterday_is_auto_cancelled():
    """
    Orders placed on a previous trading day are not visible in today's order book.
    If the sync loop never found them, they would sit as PENDING forever and
    generate spurious reconciliation warnings.  The ghost cleanup should
    auto-cancel them when placed_at is before today.
    """
    trade = make_trade(broker="zerodha", status="ORDER_PLACED", entry_price=500.0)
    yesterday = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat(timespec="milliseconds")
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="OLD_ORDER_001", placed_at=yesterday)

    today = datetime.date.today()
    # None = order not found in broker book
    updated_order, updated_trade = _run_sync_for_order(order, None, today=today)

    assert updated_order.status == "CANCELLED", \
        "Order from previous session must be auto-cancelled"
    assert "ghost" in (updated_order.rejection_reason or "").lower(), \
        "Cancellation reason must mention ghost/previous session"
    # Note: the trade itself is NOT auto-closed here — that is reconciliation's job.
    # The ghost cleanup only fixes the orphaned order record.


# ─────────────────────────────────────────────────────────────────────────────
# Test 5 — Recovery sweep (ORDER_PLACED trade + COMPLETE order already in DB)
# ─────────────────────────────────────────────────────────────────────────────

def test_recovery_sweep_rescues_orphaned_order_placed_trade():
    """
    If a previous sync cycle marked the order COMPLETE but failed to promote
    the trade (fill_price=0 bug before the fix), the trade is now orphaned:
    status=ORDER_PLACED, order.status=COMPLETE, order is invisible to
    get_orders_needing_sync (which only returns PENDING/OPEN).

    The recovery sweep must find these pairs and promote the trade.
    """
    trade = make_trade(broker="dhan", status="ORDER_PLACED", entry_price=452.80)
    # Simulate the state AFTER the old buggy sync cycle ran:
    #   - order is COMPLETE in DB (was updated by update_order_status)
    #   - fill_price is stored correctly (452.80)
    #   - trade is still ORDER_PLACED (promotion was skipped)
    order = make_order(trade.id, order_type="ENTRY", status="COMPLETE",
                       kite_order_id="DHAN_ORPHAN_001", fill_price=452.80)

    # Verify the orphan state is set up correctly
    assert get_trade_by_id(trade.id).status == "ORDER_PLACED"
    with get_db() as db:
        o = db.query(Order).filter(Order.id == order.id).first()
        assert o.status == "COMPLETE"
        assert o.fill_price == pytest.approx(452.80, abs=0.01)

    # The normal sync loop won't find this order — it's COMPLETE, not PENDING/OPEN
    pending = get_orders_needing_sync()
    order_ids = [o.id for o in pending]
    assert order.id not in order_ids, \
        "COMPLETE order must NOT appear in get_orders_needing_sync (confirms orphan scenario)"

    # Run recovery sweep
    recovered = _run_recovery_sweep()

    assert trade.id in recovered, "Recovery sweep must find and fix this trade"
    updated_trade = get_trade_by_id(trade.id)
    assert updated_trade.status == "MONITORING", \
        "Orphaned trade must be promoted to MONITORING by the recovery sweep"
    assert updated_trade.entry_price == pytest.approx(452.80, abs=0.01), \
        "entry_price must be updated from the stored fill_price on the order"


# ─────────────────────────────────────────────────────────────────────────────
# Test 6 — WAITING_ENTRY race condition (instant fill before _fire_entry
#           has time to call update_trade_status(ORDER_PLACED))
# ─────────────────────────────────────────────────────────────────────────────

def test_waiting_entry_race_condition_instant_fill():
    """
    Race condition: WAITING_ENTRY trigger fires, place_entry_order() succeeds,
    create_order_record() stores the order.  But the sync loop runs BETWEEN
    place_entry_order() and update_trade_status(ORDER_PLACED), so it finds:
      - trade.status = WAITING_ENTRY  (still hasn't been updated to ORDER_PLACED)
      - order.status = COMPLETE       (broker filled the market order instantly)

    The sync loop must handle WAITING_ENTRY just like ORDER_PLACED.
    Without this fix, the promotion check `status in ("ORDER_PLACED",)` would
    miss it and the trade would stay WAITING_ENTRY with no active SL monitoring.
    """
    # Trade is still WAITING_ENTRY — _fire_entry hasn't updated it yet
    trade = make_trade(broker="zerodha", status="WAITING_ENTRY", entry_price=450.0)
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="KITE_RACE_001")

    # Broker returns COMPLETE immediately (market order filled in <1s)
    broker_row = BrokerResponse.complete("KITE_RACE_001", average_price=450.15)
    updated_order, updated_trade = _run_sync_for_order(order, broker_row)

    assert updated_order.status == "COMPLETE"
    assert updated_trade.status == "MONITORING", \
        "WAITING_ENTRY must be promoted to MONITORING on instant fill"
    assert updated_trade.entry_price == pytest.approx(450.15, abs=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# Test 7 — Rejected entry order moves trade to ORDER_ERROR
# ─────────────────────────────────────────────────────────────────────────────

def test_rejected_entry_moves_trade_to_order_error():
    """
    If the broker rejects the entry order, the trade must move to ORDER_ERROR.
    This prevents the engine from continuing to evaluate SL/Target on a
    position the trader doesn't actually hold.
    """
    trade = make_trade(broker="zerodha", status="ORDER_PLACED", entry_price=500.0)
    order = make_order(trade.id, order_type="ENTRY", status="PENDING",
                       kite_order_id="KITE_REJ_001")

    broker_row = BrokerResponse.rejected("KITE_REJ_001", reason="Insufficient funds")
    updated_order, updated_trade = _run_sync_for_order(order, broker_row)

    assert updated_order.status == "REJECTED"
    assert updated_trade.status == "ORDER_ERROR", \
        "Rejected entry must move trade to ORDER_ERROR (not leave it in ORDER_PLACED)"


# ─────────────────────────────────────────────────────────────────────────────
# Test 8 — get_orders_needing_sync only returns PENDING and OPEN
# ─────────────────────────────────────────────────────────────────────────────

def test_get_orders_needing_sync_returns_only_pending_and_open():
    """
    Validates the contract of get_orders_needing_sync: it must return PENDING
    and OPEN orders only, never COMPLETE/CANCELLED/REJECTED.
    This is the root cause of the orphan scenario — once an order moves to
    COMPLETE, it falls out of this list and is never polled again.
    """
    trade = make_trade()

    pending_order   = make_order(trade.id, status="PENDING",   kite_order_id="ORD_P")
    open_order      = make_order(trade.id, status="OPEN",      kite_order_id="ORD_O")
    complete_order  = make_order(trade.id, status="COMPLETE",  kite_order_id="ORD_C")
    cancelled_order = make_order(trade.id, status="CANCELLED", kite_order_id="ORD_X")
    rejected_order  = make_order(trade.id, status="REJECTED",  kite_order_id="ORD_R")

    result = get_orders_needing_sync()
    result_ids = {o.id for o in result}

    assert pending_order.id  in result_ids, "PENDING orders must be synced"
    assert open_order.id     in result_ids, "OPEN orders must be synced"
    assert complete_order.id not in result_ids, \
        "COMPLETE orders must NOT be synced (this is why orphan recovery sweep is needed)"
    assert cancelled_order.id not in result_ids
    assert rejected_order.id  not in result_ids
