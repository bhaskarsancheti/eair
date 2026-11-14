"""
tif_runner.py — Time-In-Force job executor.

Extracted from main.py so it can be imported by both:
  • main.py            → _restore_tif_jobs() schedules on server restart
  • synthetic_engine.py → _fire_entry() schedules after broker LMT order placed

No imports from main.py — avoids circular dependency.
"""
import asyncio
import logging

import app_state
import telegram_alerts
# kite_client is no longer imported here — all broker calls go through
# app_state.broker (BaseBroker interface).  Phase 1 multi-broker refactor.
from broker_interface import BrokerIsolationError, token_for
from broadcaster import broadcast_log
from database import get_trade_by_id, log_event, mark_tif_executed
from order_actions import resolve_pending_for_tif

logger = logging.getLogger("tif_runner")


def _persist_order_broker_id(order_id: int, new_kite_order_id: str, attempts: int = 3) -> None:
    """[2026-10-06 H7] Write the replacement broker order id in its OWN short
    DB session, immediately after the broker call returns, with a small retry.

    It used to be a mutation on an ORM object whose session was held open
    across every broker await; any later exception rolled it back, leaving the
    DB pointing at the cancelled order while the live replacement went
    untracked. Raises if every attempt fails (caller alerts)."""
    import time as _time
    from database import get_db, Order as OrderModel
    last = None
    for i in range(attempts):
        try:
            with get_db() as db:
                o = db.query(OrderModel).filter(OrderModel.id == order_id).first()
                if o:
                    o.kite_order_id = new_kite_order_id
                    o.status = "PENDING"
            return
        except Exception as exc:
            last = exc
            _time.sleep(0.15 * (2 ** i))
    raise last


async def run_tif_job(job_id: int, order_id: int, fallback_action: str):
    """
    Execute a TIF job whose timer has fired.

    Fallback actions:
      CANCEL             → cancel the still-open broker limit order
      CONVERT_TO_MARKET  → cancel + re-place as a market-protection order

    Idempotent: marks the job executed first so double-scheduling on restart
    is harmless.  Exits silently if the order already filled or was cancelled.

    [2026-10-06 H7] This function no longer writes order.status itself. It
    used to stamp "CANCELLED" regardless of whether the broker cancel actually
    worked — an order that FILLED in the 4 s order-sync gap was recorded as
    cancelled, dropped out of order sync, and its trade sat in ORDER_PLACED
    forever with no SL on shares you owned. Now the order stays PENDING/OPEN
    in the DB and loops/order_sync.py — which polls it every 4 s — observes
    the broker's REAL outcome and runs the existing handlers: COMPLETE →
    MONITORING, CANCELLED → trade CANCELLED (B27) or partial-fill salvage.
    """
    from database import get_db, Order as OrderModel

    mark_tif_executed(job_id)

    # Short read-only session: snapshot what we need, then release it before
    # any broker await (a session held across awaits is the H7 bug class).
    with get_db() as db:
        order = db.query(OrderModel).filter(OrderModel.id == order_id).first()
        if not order or order.status not in ("PENDING", "OPEN"):
            logger.info(
                f"TIF job {job_id}: order #{order_id} already settled "
                f"(status={order and order.status}) — no action needed."
            )
            return
        o_id, o_kid, o_trade_id = order.id, order.kite_order_id, order.trade_id
        o_dir, o_qty = order.direction, order.quantity

    ltp = None
    trade = None
    try:
        trade = get_trade_by_id(o_trade_id)
        if trade:
            try:
                ltp = app_state.ltp_for_trade(token_for(trade.instrument_token, trade.broker))
            except BrokerIsolationError:
                ltp = None
    except Exception:
        trade = None

    # [B18 FIX] the broker that placed this order, not the current global one.
    _trade_broker_name = (getattr(trade, "broker", None) or "zerodha").lower() if trade else "zerodha"
    _order_broker = app_state.broker_registry.get(_trade_broker_name, app_state.broker)
    _sym = trade.tradingsymbol if trade else "?"

    async def _cancel_and_verify(context: str) -> str:
        """Cancel, and if the broker says no, find out why. Returns one of
        'cancelled', 'filled', 'still_open', 'unknown'. Never writes status."""
        ok, err = False, None
        try:
            ok = bool(await _order_broker.cancel_order(o_kid))
        except Exception as exc:
            err = exc
        if ok:
            return "cancelled"
        _pend, _bk = await resolve_pending_for_tif(_order_broker, o_kid)
        bk_status = str((_bk or {}).get("status") or "").upper()
        if bk_status == "COMPLETE":
            outcome = "filled"
        elif bk_status in ("CANCELLED", "REJECTED"):
            outcome = "cancelled"
        elif bk_status in ("OPEN", "PENDING", "TRIGGER PENDING", "PART_TRADED"):
            # One retry, then hand it to a human.
            try:
                ok2 = bool(await _order_broker.cancel_order(o_kid))
            except Exception as exc:
                err, ok2 = exc, False
            outcome = "cancelled" if ok2 else "still_open"
        else:
            outcome = "unknown"
        log_event(o_trade_id, "TIF_CANCEL_UNCONFIRMED", {
            "kite_order_id": o_kid, "context": context, "outcome": outcome,
            "broker_status": bk_status or None, "error": str(err) if err else None,
        })
        if outcome in ("still_open", "unknown"):
            await broadcast_log(
                "TIF_CANCEL_UNCONFIRMED",
                f"{_sym}: TIF cancel of order {o_kid} not confirmed "
                f"(broker status {bk_status or 'unknown'}). Order sync will keep "
                f"tracking it — check the broker.",
                level="ERROR", trade_id=o_trade_id,
            )
            asyncio.create_task(telegram_alerts.send(
                f"⚠️ <b>TIF cancel not confirmed</b> — {_sym}\n"
                f"Order <code>{o_kid}</code> broker status: {bk_status or 'unknown'}.\n"
                f"It may still fill. Check the broker."
            ))
        elif outcome == "filled":
            await broadcast_log(
                "TIF_TOO_LATE",
                f"{_sym}: TIF expired but order {o_kid} had already filled — "
                f"position is live; order sync will start monitoring it.",
                level="WARNING", trade_id=o_trade_id,
            )
        return outcome

    if fallback_action == "CANCEL":
        outcome = await _cancel_and_verify("CANCEL")
        if outcome == "cancelled":
            log_event(o_trade_id, "TIF_CANCELLED", {
                "kite_order_id": o_kid,
                "fallback":      "CANCEL",
            })
            await broadcast_log(
                "TIF_CANCELLED",
                f"TIF expired: order {o_kid} cancelled ({_sym}).",
                level="INFO",
            )
        return

    if fallback_action == "CONVERT_TO_MARKET":
        if not trade:
            logger.error(f"TIF convert: trade not found for order #{order_id}")
            return

        # [D5 FIX] Size the replacement off the PENDING quantity, not
        # order.quantity.
        _pending, _bk_order = await resolve_pending_for_tif(_order_broker, o_kid)
        if not _pending or _pending <= 0:
            logger.warning(
                f"TIF convert: could not resolve pending qty for order "
                f"{o_kid} ({_sym}) — downgrading CONVERT_TO_MARKET to CANCEL."
            )
            await _cancel_and_verify("CONVERT_DOWNGRADED")
            log_event(o_trade_id, "TIF_CANCELLED", {
                "kite_order_id": o_kid,
                "fallback":      "CONVERT_TO_MARKET_DOWNGRADED_TO_CANCEL",
                "reason":        "pending quantity unresolvable",
            })
            await broadcast_log(
                "TIF_CANCELLED",
                f"TIF expired: {_sym} could not be converted "
                f"(pending qty unknown) — cancel requested instead.",
                level="WARNING",
            )
            return

        # [2026-08-27 FIX / audit 2.1] modify_to_market raises if the cancel of
        # the stale order succeeded but the replacement was rejected.
        try:
            new_id = await _order_broker.modify_to_market(
                o_kid,
                trade.exchange,
                trade.tradingsymbol,
                o_dir,
                _pending,
                trade.product,
                ltp=ltp,
            )
        except Exception as exc:
            # The old order is cancelled at the broker; order sync will see
            # that on its next poll and close/salvage the trade (B27 / partial
            # fill). We no longer stamp CANCELLED ourselves.
            log_event(o_trade_id, "TIF_CONVERT_FAILED", {
                "prev_order_id": o_kid,
                "fallback":      "CONVERT_TO_MARKET",
                "ltp":           ltp,
                "error":         str(exc),
            })
            await broadcast_log(
                "TIF_CONVERT_FAILED",
                f"{_sym}: TIF conversion failed after cancelling the "
                f"stale order — no replacement exists. {exc}",
                level="ERROR", trade_id=o_trade_id,
            )
            asyncio.create_task(telegram_alerts.alert_tif_conversion_failed(
                symbol=_sym, qty=_pending, order_id=o_kid,
                reason=str(exc), trade_ref=getattr(trade, "trade_ref", "") or "",
                broker=_trade_broker_name,
            ))
            return

        # Persist the replacement id FIRST, in its own session — nothing that
        # happens after this line can roll it back any more.
        try:
            _persist_order_broker_id(o_id, new_id)
        except Exception as exc:
            log_event(o_trade_id, "TIF_CONVERT_BOOKKEEPING_FAILED", {
                "prev_order_id": o_kid, "new_order_id": new_id, "error": str(exc),
            })
            asyncio.create_task(telegram_alerts.send(
                f"🚨 <b>TIF convert: new order NOT recorded</b> — {_sym}\n"
                f"Replacement order <code>{new_id}</code> is LIVE at the broker but the "
                f"terminal failed to record it ({exc}). Verify manually."
            ))
            return

        log_event(o_trade_id, "TIF_CONVERTED", {
            "new_order_id":      new_id,
            "fallback":          "CONVERT_TO_MARKET",
            "ltp":               ltp,
            "converted_quantity": _pending,
            "ordered_quantity":   o_qty,
        })
        await broadcast_log(
            "TIF_CONVERTED",
            f"TIF expired: {_sym} LIMIT → MARKET for "
            f"{_pending} of {o_qty} qty (new order {new_id}).",
            level="INFO",
        )
