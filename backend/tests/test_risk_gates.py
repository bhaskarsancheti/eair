"""
test_risk_gates.py — Tests for all risk-management gates.

Covers:
  1. PARTIAL_EXIT counted in active-trade total (the missing-status fix)
  2. Circuit breaker trips at the daily loss limit
  3. Circuit breaker never trips when limit is 0 (disabled)
  4. Circuit breaker does NOT trip on profit
  5. Duplicate-symbol gate: a second open trade for the same symbol is detectable
  6. Position-limit gate: get_all_active_trades() includes all four open statuses

Tests use the DB layer directly — no HTTP client, no broker mock required.
"""

import pytest
from unittest.mock import patch

from database import (
    create_trade,
    get_trade_by_id,
    get_all_active_trades,
    update_trade_status,
    transition_trade_status,
)
import app_state
from conftest import make_trade


# ─────────────────────────────────────────────────────────────────────────────
# 1. PARTIAL_EXIT included in active-trade count (Bug fix verification)
# ─────────────────────────────────────────────────────────────────────────────

def test_partial_exit_included_in_active_trades():
    """
    PARTIAL_EXIT trades must appear in get_all_active_trades().

    Before the fix, PARTIAL_EXIT was missing from the status filter, so a
    trade in that state was invisible to the position-limit gate — meaning
    you could open a new position against a trade that already had one leg on.
    """
    trade = make_trade(status="PARTIAL_EXIT")
    active = get_all_active_trades()
    ids = [t.id for t in active]
    assert trade.id in ids, (
        "PARTIAL_EXIT trade not returned by get_all_active_trades() — "
        "the position-limit gate would under-count open positions."
    )


def test_all_four_open_statuses_counted():
    """All four 'open' statuses must be included in get_all_active_trades()."""
    statuses = ["WAITING_ENTRY", "ORDER_PLACED", "MONITORING", "PARTIAL_EXIT"]
    created = {s: make_trade(tradingsymbol=f"TEST{i}", status=s)
               for i, s in enumerate(statuses)}
    active_ids = {t.id for t in get_all_active_trades()}
    for status, trade in created.items():
        assert trade.id in active_ids, (
            f"Status '{status}' not returned by get_all_active_trades()."
        )


def test_closed_statuses_excluded_from_active_trades():
    """Closed trades must NOT appear in get_all_active_trades()."""
    closed_statuses = ["MANUALLY_EXITED", "SL_TRIGGERED", "TARGET_TRIGGERED", "CANCELLED"]
    for i, status in enumerate(closed_statuses):
        trade = make_trade(tradingsymbol=f"CLOSED{i}", status=status)
        active_ids = {t.id for t in get_all_active_trades()}
        assert trade.id not in active_ids, (
            f"Closed status '{status}' incorrectly appears in get_all_active_trades()."
        )


# ─────────────────────────────────────────────────────────────────────────────
# 2. Circuit breaker trips at the loss limit
# ─────────────────────────────────────────────────────────────────────────────

def test_circuit_breaker_trips_exactly_at_limit():
    """
    Circuit breaker must trip when day P&L reaches exactly the limit.

    Limit = -5000, current P&L = 0. A -5000 loss should trip it.
    """
    # Reset state for this test
    app_state.day_realized_pnl       = 0.0
    app_state.circuit_breaker_tripped = False
    app_state.circuit_breaker_limit   = -5000.0

    app_state.update_day_pnl(-5000.0)

    assert app_state.circuit_breaker_tripped is True
    assert app_state.day_realized_pnl == -5000.0


def test_circuit_breaker_trips_past_limit():
    """P&L below the limit (worse) must also trip the breaker."""
    app_state.day_realized_pnl        = -4000.0
    app_state.circuit_breaker_tripped  = False
    app_state.circuit_breaker_limit    = -5000.0

    app_state.update_day_pnl(-2000.0)   # total = -6000, past -5000 limit

    assert app_state.circuit_breaker_tripped is True
    assert app_state.day_realized_pnl == -6000.0


def test_circuit_breaker_does_not_trip_before_limit():
    """P&L above the limit (still profitable enough) must NOT trip."""
    app_state.day_realized_pnl        = 0.0
    app_state.circuit_breaker_tripped  = False
    app_state.circuit_breaker_limit    = -5000.0

    app_state.update_day_pnl(-4999.99)  # just short of limit

    assert app_state.circuit_breaker_tripped is False


# ─────────────────────────────────────────────────────────────────────────────
# 3. Circuit breaker disabled when limit is 0
# ─────────────────────────────────────────────────────────────────────────────

def test_circuit_breaker_disabled_when_limit_zero():
    """
    DAILY_LOSS_LIMIT = 0 means the circuit breaker is disabled.

    The _evaluate_circuit_breaker() logic skips evaluation when limit >= 0,
    so even a massive loss should not trip it.
    """
    app_state.day_realized_pnl        = 0.0
    app_state.circuit_breaker_tripped  = False
    app_state.circuit_breaker_limit    = 0.0       # ← disabled

    app_state.update_day_pnl(-999_999.0)

    assert app_state.circuit_breaker_tripped is False


def test_circuit_breaker_disabled_for_positive_limit():
    """
    A positive limit value (e.g. someone accidentally set it to +5000)
    must also be treated as disabled (only negative values make sense as
    loss gates).
    """
    app_state.day_realized_pnl        = 0.0
    app_state.circuit_breaker_tripped  = False
    app_state.circuit_breaker_limit    = 5000.0    # positive → disabled

    app_state.update_day_pnl(-99_999.0)

    assert app_state.circuit_breaker_tripped is False


# ─────────────────────────────────────────────────────────────────────────────
# 4. Circuit breaker does not trip on profits
# ─────────────────────────────────────────────────────────────────────────────

def test_circuit_breaker_not_triggered_by_profit():
    """Positive P&L must never trip the circuit breaker."""
    app_state.day_realized_pnl        = 0.0
    app_state.circuit_breaker_tripped  = False
    app_state.circuit_breaker_limit    = -5000.0

    app_state.update_day_pnl(+10_000.0)

    assert app_state.circuit_breaker_tripped is False
    assert app_state.day_realized_pnl == 10_000.0


# ─────────────────────────────────────────────────────────────────────────────
# 5. Duplicate-symbol guard (DB-layer query)
# ─────────────────────────────────────────────────────────────────────────────

_OPEN_STATUSES = {"WAITING_ENTRY", "ORDER_PLACED", "MONITORING", "PARTIAL_EXIT"}


def test_duplicate_symbol_detectable_via_active_trades():
    """
    The duplicate-symbol check in execute_trade() queries get_all_active_trades()
    and filters by tradingsymbol.  This test verifies that an existing MONITORING
    trade for a symbol IS visible when the same symbol would be entered again.
    """
    # Create an existing MONITORING trade for RELIANCE
    existing = make_trade(tradingsymbol="RELIANCE", status="MONITORING")

    # Simulate the check from execute_trade()
    active    = get_all_active_trades()
    conflicts = [
        t for t in active
        if t.tradingsymbol == "RELIANCE" and t.status in _OPEN_STATUSES
    ]

    assert len(conflicts) == 1
    assert conflicts[0].id == existing.id


def test_closed_trade_does_not_block_reentry():
    """
    A MANUALLY_EXITED trade for a symbol must NOT block a new entry.
    Only open statuses should trigger the duplicate gate.
    """
    closed = make_trade(tradingsymbol="INFY", status="MANUALLY_EXITED")

    active    = get_all_active_trades()
    conflicts = [
        t for t in active
        if t.tradingsymbol == "INFY" and t.status in _OPEN_STATUSES
    ]

    assert conflicts == [], (
        "Closed trade should not block re-entry into the same symbol."
    )


# ─────────────────────────────────────────────────────────────────────────────
# 6. Position-limit gate integrity
# ─────────────────────────────────────────────────────────────────────────────

def test_position_count_matches_all_open_statuses():
    """
    When MAX_CONCURRENT_TRADES is checked, the count must include every
    trade in an open state.  Create one trade per open status and verify
    the count equals 4.
    """
    open_statuses = ["WAITING_ENTRY", "ORDER_PLACED", "MONITORING", "PARTIAL_EXIT"]
    for i, s in enumerate(open_statuses):
        make_trade(tradingsymbol=f"POS{i}", status=s)

    active = [t for t in get_all_active_trades() if t.status in _OPEN_STATUSES]
    assert len(active) >= 4, (
        f"Expected at least 4 open trades (one per status), got {len(active)}. "
        "Position-limit gate will under-block when PARTIAL_EXIT is excluded."
    )


# ─────────────────────────────────────────────────────────────────────────────
# 7. Manual exits must feed the circuit breaker (#1 regression guard)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_manual_exit_books_pnl_and_trips_breaker():
    """
    A losing Force/Panic/Partial exit must update day P&L and trip the breaker.

    Before the #1 fix, execute_manual_exit() never called update_day_pnl(), so
    closing losers manually bypassed the daily-loss circuit breaker entirely.
    This drives the real async exit path with a mock broker and asserts the
    breaker trips once the manual exit books its loss.
    """
    from unittest.mock import AsyncMock, MagicMock
    import synthetic_engine

    # ── Reset breaker state: limit -5000, nothing booked yet ─────────────────
    app_state.day_realized_pnl        = 0.0
    app_state.circuit_breaker_tripped = False
    app_state.circuit_breaker_limit   = -5000.0
    app_state._cb_telegram_sent       = False

    # ── Real rate limiter (needs the running event loop) ─────────────────────
    app_state.rate_limiter = app_state.TokenBucketQueue(rate=100.0, burst=1)
    app_state.rate_limiter._start()

    # ── Mock broker that "fills" the exit ────────────────────────────────────
    mock = MagicMock()
    mock.place_exit_order = AsyncMock(return_value="EXIT_OID_1")
    app_state.broker_registry = {"zerodha": mock}
    app_state.active_broker_name = "zerodha"

    # ── BUY 100 @ 500, exit LTP 440 → realized P&L = -6000 (past -5000) ──────
    trade = make_trade(
        tradingsymbol="TESTLOSS", status="MONITORING",
        direction="BUY", quantity=100, entry_price=500.0,
        sl_price=480.0, target_price=560.0,
    )
    app_state.latest_ticks[trade.instrument_token] = 440.0

    result = await synthetic_engine.execute_manual_exit(
        trade.id, reason="MANUALLY_EXITED",
    )

    assert "kite_order_id" in result, f"exit did not place: {result}"

    # [2026-10-06 H1] P&L is booked on FILL, not at placement: nothing yet.
    assert app_state.day_realized_pnl == 0.0, (
        f"manual exit booked P&L before any fill (got {app_state.day_realized_pnl})"
    )
    assert app_state.circuit_breaker_tripped is False

    # The exit order fills at 440 → order_sync marks it COMPLETE and refreshes.
    from database import get_orders_for_trade, update_order_status
    exit_order = [o for o in get_orders_for_trade(trade.id) if o.order_type == "EXIT_MANUAL"][0]
    update_order_status(exit_order.id, "COMPLETE", fill_price=440.0)
    newly_tripped = app_state.refresh_day_pnl("test_fill")

    assert app_state.day_realized_pnl == -6000.0, (
        f"manual exit P&L not booked on fill (got {app_state.day_realized_pnl})"
    )
    assert newly_tripped is True
    assert app_state.circuit_breaker_tripped is True, (
        "circuit breaker did not trip after a manual loss past the limit"
    )
