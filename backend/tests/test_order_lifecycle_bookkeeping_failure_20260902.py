"""
test_order_lifecycle_bookkeeping_failure_20260902.py — Failure-injection tests
for the "broker call succeeds, DB write fails" bug-class fix (Phase 5, task 22
of the 2026-09-02 roadmap).

Background:
  The retry + bookkeeping-guard + loud-alert pattern (_persist_post_order_state /
  _set_bookkeeping_guard / _bookkeeping_guard_active in synthetic_engine.py) was
  applied to _fire_exit and execute_partial_buy in the 2026-08-27 audit, then to
  _fire_entry and execute_manual_exit in this session's Phase 1 (2026-09-02).
  Until this file, NONE of those code paths had a single test that actually
  injected a DB-write failure after a successful broker call — the exact
  scenario the pattern exists to handle. For a live-money trading terminal,
  an untested safety net is not a safety net.

These tests drive the real async engine functions (not the DB layer in
isolation) with a mocked broker, exactly mirroring the pattern already
established in test_risk_gates.py::test_manual_exit_books_pnl_and_trips_breaker
(real app_state.TokenBucketQueue, real app_state.broker_registry, a MagicMock
broker with AsyncMock order-placement methods).

Covers:
  1. _fire_entry: DB write fails on every retry attempt → broker order stays
     live and untracked, but the bookkeeping guard is set and NO order record
     is created (silent duplicate-order risk is what the guard exists to stop).
  2. _fire_entry: a TRANSIENT DB failure (fails twice, then succeeds) recovers
     via _persist_post_order_state's retry — no guard set, order record exists.
  3. execute_manual_exit: DB write fails on every retry attempt → broker exit
     is real and live, guard is set, caller gets an {"error": ...} dict instead
     of a crash or a silently wrong trade.status/quantity.
  4. _fire_exit: an already-active bookkeeping guard for a trade suppresses a
     second fire attempt entirely — the broker is never called a second time.
     This is the "second line of defense" described in the guard's module
     docstring, and until this test it had zero coverage.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app_state
import synthetic_engine
from database import get_db, Order, get_trade_by_id
from conftest import make_trade


def _setup_rate_limiter_and_broker(*, entry_return="ENTRY_OID_1", exit_return="EXIT_OID_1"):
    """
    Real TokenBucketQueue (needs the running event loop) + a mock broker
    registered under "zerodha", mirroring test_risk_gates.py's pattern.
    """
    app_state.rate_limiter = app_state.TokenBucketQueue(rate=100.0, burst=1)
    app_state.rate_limiter._start()

    mock = MagicMock()
    mock.place_entry_order = AsyncMock(return_value=entry_return)
    mock.place_exit_order  = AsyncMock(return_value=exit_return)
    app_state.broker_registry    = {"zerodha": mock}
    app_state.active_broker_name = "zerodha"
    app_state.circuit_breaker_tripped = False
    return mock


def _order_count_for_trade(trade_id: int) -> int:
    with get_db() as db:
        return db.query(Order).filter(Order.trade_id == trade_id).count()


# ─────────────────────────────────────────────────────────────────────────────
# 1. _fire_entry — persistent DB failure → guard set, no order record
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fire_entry_bookkeeping_failure_sets_guard_no_order_record():
    """
    Broker entry order succeeds; create_order_record() fails on every retry
    attempt. The broker order is now live and completely untracked — the
    guard must be set so a subsequent tick can't fire a SECOND entry for the
    same WAITING_ENTRY-turned-live position, and no partial/corrupt Order row
    should exist.
    """
    mock = _setup_rate_limiter_and_broker(entry_return="ENTRY_OID_BK_FAIL")

    trade = make_trade(
        tradingsymbol="BKFAIL1", status="WAITING_ENTRY",
        direction="BUY", quantity=2, entry_price=452.80,
        sl_price=443.0, target_price=475.0,
        broker_limit_price=None,  # MARKET_PROTECTION path
    )

    with patch("synthetic_engine.create_order_record",
               side_effect=RuntimeError("simulated DB lock — every attempt fails")):
        await synthetic_engine._fire_entry(trade, ltp=452.80)

    mock.place_entry_order.assert_called_once()
    assert synthetic_engine._bookkeeping_guard_active(trade.id) is True, (
        "bookkeeping guard must be active after a persistent DB failure "
        "following a successful broker entry order"
    )
    assert _order_count_for_trade(trade.id) == 0, (
        "no Order row should exist — create_order_record failed on every attempt"
    )
    # Status was already advanced WAITING_ENTRY -> ORDER_PLACED BEFORE the
    # broker call (see synthetic_engine._fire_entry) — that transition is not
    # part of the failed _persist() closure, so it must survive unchanged.
    # It must NOT have been downgraded to ORDER_ERROR — that would mean the
    # generic top-level except (not the guarded bookkeeping path) handled it,
    # which is exactly the bug this pattern was written to prevent.
    refreshed = get_trade_by_id(trade.id)
    assert refreshed.status == "ORDER_PLACED", (
        f"expected status to remain ORDER_PLACED (guard path), got {refreshed.status}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 2. _fire_entry — transient DB failure recovers via retry, no guard set
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fire_entry_transient_failure_recovers_via_retry():
    """
    create_order_record() fails twice (simulating transient SQLite lock
    contention) then succeeds on the 3rd attempt. _persist_post_order_state
    retries up to 3 times, so this must succeed cleanly: no bookkeeping guard,
    a real Order row exists.
    """
    from db_orders import create_order_record as _real_create_order_record

    mock = _setup_rate_limiter_and_broker(entry_return="ENTRY_OID_RETRY_OK")

    trade = make_trade(
        tradingsymbol="RETRYOK1", status="WAITING_ENTRY",
        direction="BUY", quantity=2, entry_price=452.80,
        sl_price=443.0, target_price=475.0,
        broker_limit_price=None,
    )

    _calls = {"n": 0}

    def _flaky_then_ok(*args, **kwargs):
        _calls["n"] += 1
        if _calls["n"] < 3:
            raise RuntimeError("transient DB lock contention")
        return _real_create_order_record(*args, **kwargs)

    with patch("synthetic_engine.create_order_record", side_effect=_flaky_then_ok):
        await synthetic_engine._fire_entry(trade, ltp=452.80)

    assert _calls["n"] == 3, f"expected exactly 3 attempts, got {_calls['n']}"
    mock.place_entry_order.assert_called_once()
    assert synthetic_engine._bookkeeping_guard_active(trade.id) is False, (
        "guard must NOT be set — the retry ultimately succeeded"
    )
    assert _order_count_for_trade(trade.id) == 1, (
        "a real Order row must exist after the retry recovers"
    )
    refreshed = get_trade_by_id(trade.id)
    assert refreshed.status == "ORDER_PLACED"


# ─────────────────────────────────────────────────────────────────────────────
# 3. execute_manual_exit — persistent DB failure → guard set, error dict
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_execute_manual_exit_bookkeeping_failure_sets_guard_and_returns_error():
    """
    Broker exit order succeeds; create_order_record() fails on every retry
    attempt. The position is actually flat at the broker now, but the
    terminal's own state must NOT silently pretend nothing happened: the
    guard must be set (so a retried Force/Panic Exit doesn't fire a SECOND,
    duplicate exit order), trade.status/quantity must be left exactly as
    they were (no partial, half-applied optimistic update), and the caller
    must get an explicit error dict rather than an exception or a bare None.
    """
    mock = _setup_rate_limiter_and_broker(exit_return="EXIT_OID_BK_FAIL")

    trade = make_trade(
        tradingsymbol="BKFAIL2", status="MONITORING",
        direction="BUY", quantity=2, entry_price=500.0,
        sl_price=480.0, target_price=560.0,
    )
    app_state.latest_ticks[trade.instrument_token] = 510.0

    with patch("synthetic_engine.create_order_record",
               side_effect=RuntimeError("simulated DB lock — every attempt fails")):
        result = await synthetic_engine.execute_manual_exit(trade.id, reason="MANUALLY_EXITED")

    mock.place_exit_order.assert_called_once()
    assert synthetic_engine._bookkeeping_guard_active(trade.id) is True, (
        "bookkeeping guard must be active after a persistent DB failure "
        "following a successful broker exit order"
    )
    assert isinstance(result, dict) and "error" in result, (
        f"expected an error dict, got {result!r}"
    )
    assert result.get("kite_order_id") == "EXIT_OID_BK_FAIL", (
        "the error dict must still surface the live broker order id for manual verification"
    )
    assert _order_count_for_trade(trade.id) == 0, (
        "no Order row should exist — create_order_record failed on every attempt"
    )
    refreshed = get_trade_by_id(trade.id)
    assert refreshed.status == "MONITORING", (
        f"status must be left unchanged (still real/live at broker), got {refreshed.status}"
    )
    assert refreshed.quantity == 2, (
        "quantity must NOT be optimistically reduced when bookkeeping never committed"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 4. _fire_exit — an active guard suppresses a second fire attempt entirely
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fire_exit_skips_when_bookkeeping_guard_active():
    """
    Once _set_bookkeeping_guard(trade_id) has been set (by ANY prior fire
    attempt for that trade — entry or exit), _fire_exit must refuse to place
    a second exit order for that trade until the guard's cooldown clears,
    even though trade.status still reads MONITORING (that's exactly the
    stale-status scenario the guard exists to catch — see the guard's module
    docstring in synthetic_engine.py).
    """
    mock = _setup_rate_limiter_and_broker(exit_return="EXIT_OID_SHOULD_NOT_FIRE")

    trade = make_trade(
        tradingsymbol="GUARDED1", status="MONITORING",
        direction="BUY", quantity=2, entry_price=500.0,
        sl_price=480.0, target_price=560.0,
    )
    synthetic_engine._set_bookkeeping_guard(trade.id)
    assert synthetic_engine._bookkeeping_guard_active(trade.id) is True  # sanity

    await synthetic_engine._fire_exit(
        trade, ltp=475.0, reason="SL_TRIGGERED", transaction_type="SELL",
    )

    mock.place_exit_order.assert_not_called()
    refreshed = get_trade_by_id(trade.id)
    assert refreshed.status == "MONITORING", (
        "trade must stay untouched while the guard is active — no exit fired"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 5. Guard isolation — a guard set for one trade must not block another
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_bookkeeping_guard_is_per_trade_not_global():
    """
    _bookkeeping_uncertain_until is keyed by trade_id. A guard set for trade A
    must have zero effect on an unrelated trade B — otherwise one bookkeeping
    hiccup would silently freeze exits across the entire book.
    """
    mock = _setup_rate_limiter_and_broker(exit_return="EXIT_OID_TRADE_B")

    trade_a = make_trade(tradingsymbol="GUARDA", status="MONITORING",
                          direction="BUY", quantity=2, entry_price=500.0,
                          sl_price=480.0, target_price=560.0)
    trade_b = make_trade(tradingsymbol="GUARDB", status="MONITORING",
                          direction="BUY", quantity=3, entry_price=200.0,
                          sl_price=190.0, target_price=230.0)

    synthetic_engine._set_bookkeeping_guard(trade_a.id)
    assert synthetic_engine._bookkeeping_guard_active(trade_a.id) is True
    assert synthetic_engine._bookkeeping_guard_active(trade_b.id) is False

    await synthetic_engine._fire_exit(
        trade_b, ltp=195.0, reason="SL_TRIGGERED", transaction_type="SELL",
    )

    mock.place_exit_order.assert_called_once()
    refreshed_b = get_trade_by_id(trade_b.id)
    assert refreshed_b.status == "SL_TRIGGERED", (
        "trade B must fire normally — trade A's guard must not leak across trades"
    )
