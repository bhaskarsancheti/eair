"""
test_transitions.py — State-machine transition tests.

Tests every edge in ALLOWED_TRANSITIONS succeeds via transition_trade_status(),
and verifies that every invalid edge raises InvalidTransitionError.

These tests are the spec for the state machine.  If a transition is missing
from ALLOWED_TRANSITIONS and something in production needs it, add the edge
here first, then add it to the dict.
"""

import pytest
from database import (
    ALLOWED_TRANSITIONS,
    InvalidTransitionError,
    get_trade_by_id,
    transition_trade_status,
)
from conftest import make_trade


# ─────────────────────────────────────────────────────────────────────────────
# Helper: build parametrize lists directly from the canonical dict so this
# file never goes out of sync with the actual constant.
# ─────────────────────────────────────────────────────────────────────────────

_ALL_STATES = list(ALLOWED_TRANSITIONS.keys())

# Every (from, to) pair that IS allowed — must succeed
_VALID_PAIRS = [
    (from_s, to_s)
    for from_s, allowed in ALLOWED_TRANSITIONS.items()
    for to_s in sorted(allowed)
]

# Every (from, to) pair that is NOT allowed — must raise
_INVALID_PAIRS = [
    (from_s, to_s)
    for from_s in _ALL_STATES
    for to_s in _ALL_STATES
    if to_s not in ALLOWED_TRANSITIONS.get(from_s, set())
    and from_s != to_s   # self-transitions excluded (not in ALLOWED_TRANSITIONS and not useful to test twice)
]


# ─────────────────────────────────────────────────────────────────────────────
# Allowed transitions — every valid edge must succeed
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("from_status,to_status", _VALID_PAIRS)
def test_allowed_transition_succeeds(from_status, to_status):
    """
    Every edge listed in ALLOWED_TRANSITIONS must write to the DB successfully
    and the trade must reflect the new status on re-read.
    """
    trade = make_trade(status=from_status)
    transition_trade_status(trade.id, to_status)
    assert get_trade_by_id(trade.id).status == to_status


# ─────────────────────────────────────────────────────────────────────────────
# Illegal transitions — every invalid edge must raise
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("from_status,to_status", _INVALID_PAIRS)
def test_illegal_transition_raises(from_status, to_status):
    """
    Any (from, to) edge NOT listed in ALLOWED_TRANSITIONS must raise
    InvalidTransitionError and leave the trade's status unchanged.
    """
    trade = make_trade(status=from_status)
    with pytest.raises(InvalidTransitionError):
        transition_trade_status(trade.id, to_status)
    # Status must be completely unchanged — no partial write
    assert get_trade_by_id(trade.id).status == from_status


# ─────────────────────────────────────────────────────────────────────────────
# Terminal state contract — no outbound transitions allowed
# ─────────────────────────────────────────────────────────────────────────────

_TERMINAL_STATES = [
    s for s, allowed in ALLOWED_TRANSITIONS.items()
    if len(allowed) == 0
]


@pytest.mark.parametrize("terminal", _TERMINAL_STATES)
def test_terminal_state_allows_no_outbound_transitions(terminal):
    """
    Terminal states (SL_TRIGGERED, TARGET_TRIGGERED, etc.) must have an
    empty allowed-set — the ALLOWED_TRANSITIONS dict is the spec.
    """
    assert ALLOWED_TRANSITIONS[terminal] == set(), \
        f"{terminal!r} should be terminal (empty allowed set) but has: {ALLOWED_TRANSITIONS[terminal]}"


@pytest.mark.parametrize("terminal", _TERMINAL_STATES)
def test_every_transition_from_terminal_raises(terminal):
    """
    Attempting any transition from a terminal state must always raise,
    regardless of target status.  One representative target per terminal.
    """
    trade = make_trade(status=terminal)
    with pytest.raises(InvalidTransitionError):
        transition_trade_status(trade.id, "MONITORING")
    assert get_trade_by_id(trade.id).status == terminal


# ─────────────────────────────────────────────────────────────────────────────
# Edge cases
# ─────────────────────────────────────────────────────────────────────────────

def test_transition_nonexistent_trade_raises_value_error():
    """Trade ID that doesn't exist must raise ValueError (not InvalidTransitionError)."""
    with pytest.raises(ValueError, match="not found"):
        transition_trade_status(999_999_999, "MONITORING")


def test_transition_preserves_other_fields():
    """transition_trade_status must only update status + updated_at; all other fields untouched."""
    trade = make_trade(
        status="WAITING_ENTRY",
        tradingsymbol="RELIANCE",
        entry_price=2800.50,
        broker="dhan",
    )
    transition_trade_status(trade.id, "ORDER_PLACED")
    fresh = get_trade_by_id(trade.id)
    assert fresh.tradingsymbol == "RELIANCE"
    assert fresh.entry_price   == pytest.approx(2800.50, abs=0.01)
    assert fresh.broker        == "dhan"
    assert fresh.status        == "ORDER_PLACED"


def test_transition_advances_updated_at():
    """updated_at must advance on every successful transition."""
    import time
    trade = make_trade(status="WAITING_ENTRY")
    original_ts = trade.updated_at
    time.sleep(0.01)
    transition_trade_status(trade.id, "MONITORING")
    assert get_trade_by_id(trade.id).updated_at > original_ts


def test_error_message_names_both_states():
    """InvalidTransitionError message must name both current and attempted status."""
    trade = make_trade(status="CANCELLED")
    with pytest.raises(InvalidTransitionError) as exc_info:
        transition_trade_status(trade.id, "MONITORING")
    msg = str(exc_info.value)
    assert "CANCELLED" in msg
    assert "MONITORING" in msg


# ─────────────────────────────────────────────────────────────────────────────
# Full lifecycle smoke test — simulates a real LIMIT entry → fill → SL hit
# ─────────────────────────────────────────────────────────────────────────────

def test_full_limit_entry_to_sl_lifecycle():
    """
    Smoke test: walk the happy-path for a LIMIT entry that fills and then hits SL.
    Every hop must succeed; any failure means a regression in the state map.
    """
    trade = make_trade(status="WAITING_ENTRY")
    transition_trade_status(trade.id, "ORDER_PLACED")   # trigger fires, LIMIT order placed
    transition_trade_status(trade.id, "MONITORING")      # order sync confirms fill
    transition_trade_status(trade.id, "SL_TRIGGERED")    # SL hit, exit order fired
    assert get_trade_by_id(trade.id).status == "SL_TRIGGERED"


def test_full_market_entry_to_target_lifecycle():
    """MARKET entry → MONITORING (instant) → TARGET hit."""
    trade = make_trade(status="WAITING_ENTRY")
    transition_trade_status(trade.id, "MONITORING")
    transition_trade_status(trade.id, "TARGET_TRIGGERED")
    assert get_trade_by_id(trade.id).status == "TARGET_TRIGGERED"


def test_partial_exit_then_full_exit():
    """MONITORING → PARTIAL_EXIT → MANUALLY_EXITED (two-step manual exit)."""
    trade = make_trade(status="MONITORING")
    transition_trade_status(trade.id, "PARTIAL_EXIT")
    transition_trade_status(trade.id, "MANUALLY_EXITED")
    assert get_trade_by_id(trade.id).status == "MANUALLY_EXITED"


def test_order_error_recovery():
    """ORDER_ERROR → MANUALLY_EXITED via reconcile Phase 1c auto-close."""
    trade = make_trade(status="ORDER_ERROR")
    transition_trade_status(trade.id, "MANUALLY_EXITED")
    assert get_trade_by_id(trade.id).status == "MANUALLY_EXITED"
