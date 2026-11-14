"""
test_exit_retry_idempotency_20260812.py — Regression tests for C5 (2026-08-12
audit): the SL/Target exit retry path had no idempotency protection.

THE GAP THIS CLOSES:
    _broker_call_with_retry() retried place_exit_order() up to 3x on ANY
    exception. A slow-but-successful broker call and a hard failure raise
    identically from the caller's side (this is explicitly true for Dhan —
    see dhan_client.cancel_order()/modify_to_market() fixes from the same
    audit pass), so a retry after an ambiguous failure could fire a genuine
    duplicate live exit order — on the highest-stakes order path in the app.

THE FIX:
    _broker_call_with_retry() now accepts an optional dedupe_check callable,
    invoked after an exception and before retrying. _exit_order_already_placed()
    is the concrete implementation used by _fire_exit(): it looks at the
    broker's own order book for a fresh, non-rejected order matching this
    exit's symbol/exchange/direction/quantity placed at or after the attempt
    started, and — deliberately conservatively — only short-circuits the
    retry when it finds one.

These tests exercise _broker_call_with_retry() and _exit_order_already_placed()
directly (both are pure async functions taking plain arguments — no DB, no
app_state.rate_limiter, no tick queue needed), not the full _fire_exit()
integration path.
"""
import datetime as _dt

import pytest

from synthetic_engine import _broker_call_with_retry, _exit_order_already_placed


IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))


def _ts(offset_seconds: float) -> _dt.datetime:
    """A timestamp `offset_seconds` after a fixed anchor, IST-aware."""
    anchor = _dt.datetime(2026, 8, 12, 10, 0, 0, tzinfo=IST)
    return anchor + _dt.timedelta(seconds=offset_seconds)


class _FakeBroker:
    """Minimal stand-in exposing only the sync get_orders() the dedupe check calls."""
    def __init__(self, orders):
        self._orders = orders

    def get_orders(self):
        return self._orders


# ─────────────────────────────────────────────────────────────────────────────
# _broker_call_with_retry — retry/dedupe integration
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_retry_succeeds_on_first_attempt_no_dedupe_needed():
    """Baseline: success on attempt 1 must behave exactly as before this fix."""
    calls = {"n": 0}

    async def _ok():
        calls["n"] += 1
        return "ORDER123"

    result = await _broker_call_with_retry(_ok, trade_id=1, symbol="TCS", label="EXIT SL")
    assert result == "ORDER123"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_retry_exhausts_and_raises_when_no_dedupe_configured():
    """No dedupe_check supplied → exact pre-fix behaviour: retries then raises."""
    calls = {"n": 0}

    async def _always_fails():
        calls["n"] += 1
        raise RuntimeError("broker unreachable")

    with pytest.raises(RuntimeError):
        await _broker_call_with_retry(_always_fails, trade_id=1, symbol="TCS", label="EXIT SL", retries=3)
    assert calls["n"] == 3, "must still attempt all 3 tries when nothing suggests it already succeeded"


@pytest.mark.asyncio
async def test_dedupe_short_circuits_and_prevents_a_duplicate_order():
    """
    THE CORE C5 REGRESSION: a call that raises but actually went through
    (dedupe_check finds it) must NOT be retried — retrying here is exactly
    the duplicate-order bug this fix closes.
    """
    calls = {"n": 0}

    async def _raises_but_actually_placed():
        calls["n"] += 1
        raise TimeoutError("timed out waiting for broker response")

    async def _dedupe_finds_it():
        return "EXISTING_ORDER_ID"

    result = await _broker_call_with_retry(
        _raises_but_actually_placed, trade_id=1, symbol="TCS", label="EXIT SL",
        retries=3, dedupe_check=_dedupe_finds_it,
    )
    assert result == "EXISTING_ORDER_ID"
    assert calls["n"] == 1, "must not place a second order once dedupe_check finds the first one"


@pytest.mark.asyncio
async def test_dedupe_returning_none_falls_back_to_normal_retry():
    """dedupe_check runs but finds nothing → must retry exactly as before."""
    calls = {"n": 0}

    async def _fails_twice_then_succeeds():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("transient")
        return "ORDER_AFTER_RETRY"

    async def _dedupe_finds_nothing():
        return None

    result = await _broker_call_with_retry(
        _fails_twice_then_succeeds, trade_id=1, symbol="TCS", label="EXIT SL",
        retries=3, dedupe_check=_dedupe_finds_nothing,
    )
    assert result == "ORDER_AFTER_RETRY"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_dedupe_check_itself_failing_does_not_block_retry():
    """If the dedupe lookup itself errors, that must be swallowed (non-fatal) —
    the caller still gets the normal retry, not a crash."""
    calls = {"n": 0}

    async def _fails_once_then_succeeds():
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("transient")
        return "ORDER_OK"

    async def _dedupe_blows_up():
        raise ConnectionError("get_orders() also down")

    result = await _broker_call_with_retry(
        _fails_once_then_succeeds, trade_id=1, symbol="TCS", label="EXIT SL",
        retries=3, dedupe_check=_dedupe_blows_up,
    )
    assert result == "ORDER_OK"


# ─────────────────────────────────────────────────────────────────────────────
# _exit_order_already_placed — matching logic
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_matches_a_fresh_order_with_correct_shape():
    broker = _FakeBroker([{
        "order_id": "ABC1", "tradingsymbol": "TCS", "exchange": "NSE",
        "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": "COMPLETE",
        "order_timestamp": _ts(2),
    }])
    result = await _exit_order_already_placed(
        broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result == "ABC1"


@pytest.mark.asyncio
async def test_does_not_match_wrong_quantity():
    broker = _FakeBroker([{
        "order_id": "ABC1", "tradingsymbol": "TCS", "exchange": "NSE",
        "transaction_type": "SELL", "quantity": 999, "product": "MIS", "status": "COMPLETE",
        "order_timestamp": _ts(2),
    }])
    result = await _exit_order_already_placed(
        broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result is None


@pytest.mark.asyncio
async def test_does_not_match_rejected_or_cancelled_orders():
    """A REJECTED/CANCELLED order is evidence the attempt genuinely failed —
    that's exactly when retrying IS correct, so these must never match."""
    for bad_status in ("REJECTED", "CANCELLED"):
        broker = _FakeBroker([{
            "order_id": "ABC1", "tradingsymbol": "TCS", "exchange": "NSE",
            "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": bad_status,
            "order_timestamp": _ts(2),
        }])
        result = await _exit_order_already_placed(
            broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
        )
        assert result is None, f"must not match a {bad_status} order"


@pytest.mark.asyncio
async def test_does_not_match_a_stale_unrelated_order_from_before_this_attempt():
    """
    An old, unrelated order that happens to share symbol/qty/direction (e.g. a
    prior day's exit, or a coincidentally identical manual order) must NOT be
    mistaken for evidence this retry attempt already succeeded — this is the
    false-positive case that's worse than a duplicate order (see module/
    function docstrings): it would make the caller mark a still-open,
    unprotected position as closed.
    """
    broker = _FakeBroker([{
        "order_id": "OLD_ORDER", "tradingsymbol": "TCS", "exchange": "NSE",
        "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": "COMPLETE",
        "order_timestamp": _ts(-60),  # a full minute before this attempt started
    }])
    result = await _exit_order_already_placed(
        broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result is None


@pytest.mark.asyncio
async def test_picks_the_most_recent_match_when_several_qualify():
    broker = _FakeBroker([
        {"order_id": "EARLIER", "tradingsymbol": "TCS", "exchange": "NSE",
         "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": "COMPLETE",
         "order_timestamp": _ts(1)},
        {"order_id": "LATEST", "tradingsymbol": "TCS", "exchange": "NSE",
         "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": "COMPLETE",
         "order_timestamp": _ts(3)},
    ])
    result = await _exit_order_already_placed(
        broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result == "LATEST"


@pytest.mark.asyncio
async def test_dhan_string_timestamp_is_parsed_and_treated_as_ist():
    """Dhan's normalised get_orders() returns placed_at as a raw string
    (createTime), not a datetime object — must still parse and match."""
    broker = _FakeBroker([{
        "order_id": "DHAN1", "tradingsymbol": "TCS", "exchange": "NSE",
        "transaction_type": "SELL", "quantity": 10, "product": "MIS", "status": "TRADED",
        "placed_at": "2026-08-12 10:00:02",
    }])
    result = await _exit_order_already_placed(
        broker, "dhan", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result == "DHAN1"


@pytest.mark.asyncio
async def test_returns_none_when_get_orders_itself_raises():
    """A broken order-book fetch must fail closed to 'not found', not crash
    the retry loop — same behaviour as before this fix existed."""
    class _BrokenBroker:
        def get_orders(self):
            raise ConnectionError("broker API down")

    result = await _exit_order_already_placed(
        _BrokenBroker(), "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result is None


@pytest.mark.asyncio
async def test_returns_none_on_empty_order_book():
    broker = _FakeBroker([])
    result = await _exit_order_already_placed(
        broker, "zerodha", "TCS", "NSE", "SELL", 10, product="MIS", since_ts=_ts(0),
    )
    assert result is None
