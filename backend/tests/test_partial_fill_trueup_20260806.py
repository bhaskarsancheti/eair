"""
test_partial_fill_trueup_20260806.py — Regression tests for the SAMPLEPWR #281
under-count.

THE INCIDENT (2026-08-05/06, Dhan, SAMPLEPWR):
    15:08:16  entry order placed, 4387 @ Rs.115
    15:08:17  PART_TRADED 1519/4387 -> trade set to qty=1519, status MONITORING
       ...    100 more shares fill quietly
    15:27:26  order CANCELLED carrying filled_quantity=1619

    Broker held 1619. The terminal monitored 1519. 100 shares carried no SL and
    no target for ~19 hours, surfacing only via the drift loop the next morning.

Nothing corrected it because:
  a) the quantity true-up fired only on COMPLETE, and a partially-filled order
     that is later cancelled never reaches COMPLETE;
  b) the CANCELLED / REJECTED handlers act only on ORDER_PLACED / WAITING_ENTRY
     trades, and this one was already MONITORING;
  c) their salvage path sits behind PARTIAL_FILL_REFIRE_ENABLED (False default).

A DAY order's unfilled residual is CANCELLED at every market close, so this was
the ordinary path rather than an exotic one.

These tests exercise the REAL loop body in loops/order_sync.py — not a
re-implementation — by driving one iteration with a mocked broker order book.
"""
import asyncio
import datetime
from unittest.mock import patch

import pytest

from database import get_trade_by_id, get_db, Order
from conftest import make_trade, make_order


def _dhan_row(order_id: str, status: str, qty: int, filled: int, avg: float = 115.0) -> dict:
    """One normalised row as dhan_client.get_orders() would return it."""
    return {
        "order_id":         order_id,
        "status":           status,
        "quantity":         qty,
        "filled_quantity":  filled,
        "pending_quantity": max(0, qty - filled),
        "average_price":    avg,
        "tradingsymbol":    "SAMPLEPWR",
        "transaction_type": "BUY",
        "status_message":   "",
    }


async def _run_one_sync_iteration(broker_rows: list):
    """
    Run exactly one pass of the real _order_status_sync_loop.

    The loop is `while True: await asyncio.sleep(4); ...`, so we let the first
    sleep through and abort on the second — giving precisely one full body pass
    against the real code.
    """
    from loops import order_sync
    import app_state

    class _ConnectedDhan:
        """The loop refuses to read the Dhan book unless a connected adapter is
        registered — without this the registry is empty under test and every
        order is silently skipped."""
        def is_connected(self):
            return True

    app_state.broker_registry.setdefault("dhan", _ConnectedDhan())

    calls = {"n": 0}

    async def _fake_sleep(_seconds):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise asyncio.CancelledError
        return None

    async def _noop(*_a, **_k):
        # Must be a real coroutine, NOT `lambda: asyncio.sleep(0)` — asyncio.sleep
        # is patched above, so a sleep-based stub would burn the abort counter on
        # every broadcast and cut the iteration short before the true-up ran.
        return None

    with patch.object(order_sync.asyncio, "sleep", _fake_sleep), \
         patch.object(order_sync.dhan_client, "get_orders", lambda: broker_rows), \
         patch.object(order_sync.kite_client, "get_orders", lambda: []), \
         patch.object(order_sync, "broadcast", _noop), \
         patch.object(order_sync, "broadcast_log", _noop):
        try:
            await order_sync._order_status_sync_loop()
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_part_traded_then_cancelled_trues_up_a_monitoring_trade():
    """The exact SAMPLEPWR #281 sequence: 1519 monitored, 1619 actually filled."""
    trade = make_trade(tradingsymbol="SAMPLEPWR", broker="dhan",
                       status="MONITORING", quantity=1519)
    order = make_order(trade.id, order_type="ENTRY", status="PART_TRADED",
                       kite_order_id="221260805713301")
    with get_db() as db:
        db.query(Order).filter(Order.id == order.id).first().quantity = 4387

    await _run_one_sync_iteration(
        [_dhan_row("221260805713301", "CANCELLED", 4387, 1619)]
    )

    assert get_trade_by_id(trade.id).quantity == 1619, \
        "quantity must be raised to the broker's filled_quantity on CANCELLED"


@pytest.mark.asyncio
async def test_true_up_is_raise_only_and_never_shrinks_a_partial_exit():
    """
    A trade part-exited down to 500 of an 1800-share fill must NOT be pushed
    back up to 1800 — that would resurrect quantity the trader deliberately sold.
    Raise-only is the whole safety property; this guards it.
    """
    trade = make_trade(tradingsymbol="SAMPLEPWR", broker="dhan",
                       status="MONITORING", quantity=500)
    order = make_order(trade.id, order_type="ENTRY", status="PART_TRADED",
                       kite_order_id="ORD_SHRINK")
    # The trader sold 1300 of the 1800 filled — a COMPLETE exit order is the
    # only thing that distinguishes "already sold" from "we missed a fill",
    # since both leave quantity below filled_quantity.
    exit_order = make_order(trade.id, order_type="PARTIAL_EXIT", status="COMPLETE",
                            kite_order_id="ORD_SHRINK_EXIT")
    with get_db() as db:
        db.query(Order).filter(Order.id == order.id).first().quantity = 1800
        db.query(Order).filter(Order.id == exit_order.id).first().quantity = 1300

    await _run_one_sync_iteration([_dhan_row("ORD_SHRINK", "COMPLETE", 1800, 1800)])

    q = get_trade_by_id(trade.id).quantity
    assert q == 500, (
        f"a completed partial exit must never be undone — quantity was raised "
        f"to {q}, resurrecting 1300 shares that were already sold"
    )


@pytest.mark.asyncio
async def test_rejected_order_with_partial_fill_also_trues_up():
    """REJECTED after a partial fill leaves real shares too — same treatment."""
    trade = make_trade(tradingsymbol="SAMPLEPWR", broker="dhan",
                       status="MONITORING", quantity=200)
    order = make_order(trade.id, order_type="ENTRY", status="PART_TRADED",
                       kite_order_id="ORD_REJ")
    with get_db() as db:
        db.query(Order).filter(Order.id == order.id).first().quantity = 1000

    await _run_one_sync_iteration([_dhan_row("ORD_REJ", "REJECTED", 1000, 350)])

    assert get_trade_by_id(trade.id).quantity == 350


@pytest.mark.asyncio
async def test_no_change_when_broker_and_terminal_already_agree():
    """No spurious writes or events when the two sides match."""
    trade = make_trade(tradingsymbol="SAMPLEPWR", broker="dhan",
                       status="MONITORING", quantity=1619)
    order = make_order(trade.id, order_type="ENTRY", status="PART_TRADED",
                       kite_order_id="ORD_SAME")
    with get_db() as db:
        db.query(Order).filter(Order.id == order.id).first().quantity = 4387

    await _run_one_sync_iteration([_dhan_row("ORD_SAME", "CANCELLED", 4387, 1619)])

    assert get_trade_by_id(trade.id).quantity == 1619


@pytest.mark.asyncio
async def test_cancelled_with_zero_fills_does_not_create_a_position():
    """A genuinely unfilled cancel must not invent quantity."""
    trade = make_trade(tradingsymbol="SAMPLEPWR", broker="dhan",
                       status="MONITORING", quantity=1519)
    order = make_order(trade.id, order_type="ENTRY", status="OPEN",
                       kite_order_id="ORD_ZERO")
    with get_db() as db:
        db.query(Order).filter(Order.id == order.id).first().quantity = 4387

    await _run_one_sync_iteration([_dhan_row("ORD_ZERO", "CANCELLED", 4387, 0)])

    assert get_trade_by_id(trade.id).quantity == 1519
