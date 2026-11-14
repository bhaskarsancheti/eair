"""
loops/order_sync.py — Order status sync loop + entry-cancel helper.

Polls broker order books every 4 s and syncs any orders still marked
PENDING or OPEN.  Routes each order to its own broker (Zerodha / Dhan).
"""
import asyncio
import datetime
import logging
import time

import app_state
import kite_client
import dhan_client
import dhan_quota
import telegram_alerts
from broadcaster import broadcast, broadcast_log
from config import settings
from database import (
    get_orders_needing_sync,
    get_complete_orders_missing_fill,
    get_trade_by_id,
    get_orders_for_trade,
    update_order_status,
    update_entry_price,
    update_trade_exits,
    log_event,
    transition_trade_status,
    compute_and_store_r_multiple,
)

logger = logging.getLogger("background.order_sync")


# ── Status map (Kite order status → normalised value) ─────────────────────────

# Exit order families
_FULL_EXIT_TYPES = ("EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL")
_ALL_EXIT_TYPES  = _FULL_EXIT_TYPES + ("PARTIAL_EXIT",)


async def _refresh_day_pnl_and_alert(reason: str) -> None:
    """Recompute day P&L from fills; Telegram once on a new circuit-breaker trip."""
    try:
        newly_tripped = app_state.refresh_day_pnl(reason)
        if newly_tripped and not getattr(app_state, "_cb_telegram_sent", False):
            app_state._cb_telegram_sent = True
            asyncio.create_task(telegram_alerts.send(
                f"🔴 <b>CIRCUIT BREAKER ACTIVE</b>\n"
                f"Day realized P&amp;L: <b>₹{app_state.day_realized_pnl:+,.2f}</b> "
                f"≤ limit ₹{app_state.circuit_breaker_limit:+,.2f}\n"
                f"All new entries are blocked until manual reset or the next IST day.\n"
                f"<code>POST /api/risk/circuit-breaker/reset</code>"
            ))
    except Exception as exc:
        logger.warning(f"[OrderSync] day P&L refresh failed ({reason}): {exc}")


_KITE_STATUS_MAP = {
    "COMPLETE":         "COMPLETE",
    "REJECTED":         "REJECTED",
    "CANCELLED":        "CANCELLED",
    "OPEN":             "OPEN",
    "PART_TRADED":      "PART_TRADED",
    "PENDING":          "PENDING",
    "TRIGGER PENDING":  "PENDING",
    "AMO REQ RECEIVED": "PENDING",
}


# ── Helper: cancel a waiting/placed entry ────────────────────────────────────

async def _cancel_waiting_entry(trade_id: int, fallback: str = "CANCEL"):
    """Cancel a WAITING_ENTRY or ORDER_PLACED trade (TIF expiry or user cancel).

    B-3 FIX: The status read and transition must be performed while holding
    the rate_limiter at Priority.OVERRIDE — the same priority level that
    _fire_entry() uses in engine/_impl.py.  Without this lock the following
    TOCTOU race is possible:
        1. order_sync reads trade.status == WAITING_ENTRY
        2. engine fires entry → trade becomes ORDER_PLACED / MONITORING
        3. order_sync calls transition_trade_status("CANCELLED") on a live position
    Holding the rate_limiter serialises cancel against entry, eliminating the race.
    """
    async with app_state.rate_limiter.acquire(app_state.Priority.OVERRIDE):
        trade = get_trade_by_id(trade_id)
        if not trade or trade.status not in ("WAITING_ENTRY", "ORDER_PLACED"):
            return
        # WAITING_ENTRY → CANCELLED or ORDER_PLACED → CANCELLED (TIF expired)
        transition_trade_status(trade_id, "CANCELLED")
        log_event(trade_id, "TIF_CANCELLED", {"symbol": trade.tradingsymbol, "fallback": fallback})

    # Broadcast/alert outside the lock: fire-and-forget I/O needn't hold the rate limiter.
    await broadcast_log(
        "TIF_CANCELLED",
        f"WAITING_ENTRY for {trade.tradingsymbol} expired (TIF) — cancelled.",
        level="INFO", trade_id=trade_id,
    )
    await broadcast({"type": "POSITIONS_REFRESH"})
    asyncio.create_task(telegram_alerts.alert_entry_cancelled(
        symbol=trade.tradingsymbol,
        trigger=trade.entry_price or 0,
        reason="TIF expired",
        trade_ref=trade.trade_ref,
    ))


# ── Order status sync loop ─────────────────────────────────────────────────────

async def _order_status_sync_loop():
    """
    Polls broker order books every 4 seconds and syncs the status of any
    orders we still have marked PENDING or OPEN.

    Routes each order to its own broker's order book:
    Zerodha orders → kite_client.get_orders()
    Dhan orders    → dhan_client.get_orders()
    The broker is resolved via order.trade_id → Trade.broker.
    """
    while True:
        await asyncio.sleep(4)
        # Roll the daily-loss breaker over at the IST date change (cheap date
        # compare; recomputes only on a new day).
        try:
            app_state.maybe_roll_day_pnl()
        except Exception as _roll_exc:
            logger.debug(f"[OrderSync] day P&L rollover check failed: {_roll_exc}")
        # Don't bail on a missing Zerodha token — Dhan orders must still sync.
        # Each broker's fetch below handles its own auth failure.
        try:
            # Don't `continue` when nothing is PENDING/OPEN: the fill-price
            # backfill and orphan-recovery sweeps below must still run. A trade
            # stuck ORDER_PLACED whose entry already went COMPLETE is exactly
            # what leaves pending_orders empty. The loop over [] is a no-op.
            pending_orders = get_orders_needing_sync()

            # ── Build trade_id → broker lookup (one DB call for all pending) ──
            trade_broker_map: dict = {}
            for order in pending_orders:
                if order.trade_id not in trade_broker_map:
                    t = get_trade_by_id(order.trade_id)
                    trade_broker_map[order.trade_id] = (
                        getattr(t, "broker", None) or "zerodha"
                    ).lower() if t else "zerodha"

            has_zerodha = any(v == "zerodha" for v in trade_broker_map.values())
            has_dhan    = any(v == "dhan"    for v in trade_broker_map.values())

            kite_map: dict = {}
            dhan_map: dict = {}

            if has_zerodha:
                try:
                    kite_orders = await asyncio.to_thread(kite_client.get_orders)
                    kite_map    = {str(o["order_id"]): o for o in kite_orders}
                    # Publish the fresh Zerodha order snapshot to app_state so
                    # iceberg_executor needn't call get_orders() itself every 3 s.
                    app_state.latest_orders    = kite_map
                    app_state.latest_orders_ts = time.monotonic()
                except Exception as _kite_err:
                    logger.warning(f"[OrderSync] Kite order fetch failed: {_kite_err}")

            if has_dhan:
                dhan_broker = app_state.broker_registry.get("dhan")
                if dhan_broker and dhan_broker.is_connected():
                    try:
                        dhan_raw  = await asyncio.to_thread(dhan_client.get_orders)
                        dhan_map = {str(o["order_id"]): o for o in dhan_raw}
                    except Exception as _dhan_err:
                        logger.warning(f"[OrderSync] Dhan order fetch failed: {_dhan_err}")

            _chase_candidates = []   # exit orders still working (chased below)
            for order in pending_orders:
                broker     = trade_broker_map.get(order.trade_id, "zerodha")
                broker_map = dhan_map if broker == "dhan" else kite_map
                ko = broker_map.get(str(order.kite_order_id))
                if not ko:
                    if order.kite_order_id:
                        today = datetime.datetime.now().date()
                        try:
                            placed = datetime.datetime.fromisoformat(str(order.placed_at)[:19])
                            if placed.date() < today:
                                broker_label = broker.capitalize()
                                update_order_status(
                                    order.id, "CANCELLED",
                                    rejection_reason=(
                                        f"Auto-cancelled: order not found in {broker_label} order book "
                                        "(ghost from previous session)"
                                    ),
                                )
                                logger.info(
                                    f"[OrderSync] Ghost order #{order.id} "
                                    f"(id={order.kite_order_id}, broker={broker}) auto-cancelled — "
                                    f"placed {placed.date()}, not in today's {broker_label} book."
                                )
                                await broadcast_log(
                                    "ORDER_UPDATE",
                                    f"Ghost order #{order.id} auto-cancelled "
                                    f"(placed {placed.date()}, not in today's {broker_label} book)",
                                    level="WARNING",
                                )
                        except (ValueError, TypeError):
                            pass
                    continue

                new_status = _KITE_STATUS_MAP.get(ko["status"].upper(), ko["status"].upper())
                fill_price = ko.get("average_price") or None
                if (order.order_type in _FULL_EXIT_TYPES
                        and new_status in ("OPEN", "PART_TRADED", "PENDING")):
                    _chase_candidates.append(order)
                if new_status != order.status:
                    update_order_status(order.id, new_status, fill_price=fill_price,
                                        rejection_reason=ko.get("status_message"))
                    await broadcast({
                        "type": "ORDER_UPDATE",
                        "data": {
                            "id":            order.id,
                            "kite_order_id": order.kite_order_id,
                            "trade_id":      order.trade_id,
                            "status":        new_status,
                            "fill_price":    fill_price,
                        },
                    })
                    await broadcast_log(
                        "ORDER_UPDATE",
                        f"Order {order.kite_order_id} → {new_status}"
                        + (f" @ ₹{fill_price}" if fill_price else ""),
                        level="INFO" if new_status == "COMPLETE" else "WARNING",
                    )

                    if new_status == "COMPLETE" and order.order_type == "ENTRY":
                        _entry_trade = get_trade_by_id(order.trade_id)
                        if _entry_trade and _entry_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                            transition_trade_status(order.trade_id, "MONITORING")
                            logger.info(
                                f"[OrderSync] Trade #{order.trade_id} "
                                f"{_entry_trade.status} → MONITORING "
                                f"(entry COMPLETE @ ₹{fill_price or 'n/a'})"
                            )
                            # Tell the frontend so PositionsTab rebuilds its tradeMap
                            # from the now-MONITORING trade; otherwise Target/SL show
                            # "—" until a full page reload.
                            await broadcast({"type": "POSITIONS_REFRESH"})

                        # The quantity true-up for entry orders lives in the
                        # ENTRY_QTY_TRUED_UP block below (COMPLETE, CANCELLED and
                        # REJECTED), which also refuses to raise quantity once any
                        # exit has completed — else a partial exit followed by a
                        # late COMPLETE would resurrect sold shares.

                        if fill_price:
                            update_entry_price(order.trade_id, fill_price)
                            logger.info(
                                f"[OrderSync] Trade #{order.trade_id} entry filled @ ₹{fill_price}"
                            )
                            try:
                                trade = get_trade_by_id(order.trade_id)
                                if trade:
                                    asyncio.create_task(telegram_alerts.alert_entry_filled(
                                        symbol        = trade.tradingsymbol,
                                        direction     = trade.direction,
                                        qty           = trade.quantity,
                                        fill_price    = fill_price,
                                        trigger_price = trade.entry_price or 0,
                                        trade_ref     = trade.trade_ref or "",
                                    ))
                            except Exception as _tg_exc:
                                logger.warning(f"[OrderSync] Telegram entry-filled alert failed: {_tg_exc}")

                    # Partial-fill promotion for ENTRY orders. Dhan reports an
                    # in-progress fill as PART_TRADED, and a market order can sit
                    # there (or its final TRADED update can be lost when the API is
                    # rate-limited), stranding the trade at ORDER_PLACED although
                    # shares were bought. Any ENTRY with filled_quantity > 0 that
                    # isn't terminal is promoted to MONITORING for the filled qty so
                    # the position is shown and protected. Full qty/avg are settled
                    # later by the true-up below, the Dhan position rescue and the
                    # avg-sync pass.
                    if (order.order_type == "ENTRY"
                            and new_status not in ("COMPLETE", "REJECTED", "CANCELLED")):
                        _pt_filled = int(ko.get("filled_quantity") or 0)
                        if _pt_filled > 0:
                            _pt_trade = get_trade_by_id(order.trade_id)
                            if _pt_trade and _pt_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                                if fill_price:
                                    update_entry_price(order.trade_id, fill_price)
                                if _pt_filled < (order.quantity or _pt_filled):
                                    update_trade_exits(order.trade_id, quantity=_pt_filled)
                                transition_trade_status(order.trade_id, "MONITORING")
                                log_event(order.trade_id, "ENTRY_PARTIAL_FILL", {
                                    "filled_quantity":  _pt_filled,
                                    "ordered_quantity": order.quantity,
                                    "fill_price":       fill_price,
                                    "broker_status":    ko.get("status"),
                                    "message": (
                                        f"Entry partially filled {_pt_filled}/{order.quantity} "
                                        f"@ ₹{fill_price or 'n/a'} — monitoring open position."
                                    ),
                                })
                                await broadcast_log(
                                    "ENTRY_PARTIAL_FILL",
                                    f"Trade #{order.trade_id} ({_pt_trade.tradingsymbol}): entry "
                                    f"partially filled {_pt_filled}/{order.quantity} "
                                    f"@ ₹{fill_price or 'n/a'} — now monitoring.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                                await broadcast({"type": "POSITIONS_REFRESH"})

                    _EXIT_ORDER_TYPES = {"EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL"}
                    if new_status == "COMPLETE" and order.order_type in _EXIT_ORDER_TYPES and fill_price:
                        compute_and_store_r_multiple(order.trade_id, fill_price)
                        logger.info(
                            f"[OrderSync] Trade #{order.trade_id} exit filled @ ₹{fill_price} "
                            f"(exit_price + r_multiple updated with actual fill)"
                        )

                    # ── PARTIAL_BUY fill — idempotent qty + avg repair ────────
                    # execute_partial_buy updates qty optimistically at placement;
                    # recompute expected qty from COMPLETE order records and repair
                    # any divergence using the actual fill.
                    if new_status == "COMPLETE" and order.order_type == "PARTIAL_BUY":
                        try:
                            _pb_trade = get_trade_by_id(order.trade_id)
                            if _pb_trade and _pb_trade.status in ("MONITORING", "PARTIAL_EXIT"):
                                _all_orders = get_orders_for_trade(order.trade_id)
                                _exp_qty     = 0
                                _w_price     = 0.0
                                for _o in _all_orders:
                                    if _o.status != "COMPLETE":
                                        continue
                                    _fp = _o.fill_price or _o.price or _pb_trade.entry_price or 0
                                    if _o.order_type in ("ENTRY", "PARTIAL_BUY"):
                                        _exp_qty  += (_o.quantity or 0)
                                        _w_price  += (_o.quantity or 0) * _fp
                                    elif _o.order_type == "PARTIAL_EXIT":
                                        _exp_qty  -= (_o.quantity or 0)
                                if _exp_qty > 0:
                                    _exp_avg = round(_w_price / _exp_qty, 2)
                                    _qty_wrong  = _pb_trade.quantity != _exp_qty
                                    _avg_stale  = fill_price and abs(_exp_avg - (_pb_trade.entry_price or 0)) > 0.01
                                    if _qty_wrong or _avg_stale:
                                        update_trade_exits(
                                            order.trade_id,
                                            quantity=_exp_qty,
                                            entry_price=_exp_avg,
                                        )
                                        logger.info(
                                            f"[OrderSync] PARTIAL_BUY fill repair: "
                                            f"Trade #{order.trade_id} qty "
                                            f"{_pb_trade.quantity}→{_exp_qty} "
                                            f"avg {_pb_trade.entry_price}→{_exp_avg}"
                                        )
                                        await broadcast({"type": "POSITIONS_REFRESH"})
                        except Exception as _pb_exc:
                            logger.warning(f"[OrderSync] PARTIAL_BUY repair error (non-fatal): {_pb_exc}")

                    # ── PARTIAL_EXIT fill — idempotent qty repair ─────────────
                    # execute_manual_exit reduces qty optimistically at placement;
                    # repair any divergence the same way.
                    if new_status == "COMPLETE" and order.order_type == "PARTIAL_EXIT":
                        try:
                            _pe_trade = get_trade_by_id(order.trade_id)
                            if _pe_trade and _pe_trade.status in ("MONITORING", "PARTIAL_EXIT"):
                                _all_orders = get_orders_for_trade(order.trade_id)
                                _exp_qty = 0
                                for _o in _all_orders:
                                    if _o.status != "COMPLETE":
                                        continue
                                    if _o.order_type in ("ENTRY", "PARTIAL_BUY"):
                                        _exp_qty += (_o.quantity or 0)
                                    elif _o.order_type == "PARTIAL_EXIT":
                                        _exp_qty -= (_o.quantity or 0)
                                if _exp_qty > 0 and _pe_trade.quantity != _exp_qty:
                                    update_trade_exits(order.trade_id, quantity=_exp_qty)
                                    logger.info(
                                        f"[OrderSync] PARTIAL_EXIT fill repair: "
                                        f"Trade #{order.trade_id} qty "
                                        f"{_pe_trade.quantity}→{_exp_qty}"
                                    )
                                    await broadcast({"type": "POSITIONS_REFRESH"})
                        except Exception as _pe_exc:
                            logger.warning(f"[OrderSync] PARTIAL_EXIT repair error (non-fatal): {_pe_exc}")

                    # ── Realized P&L is booked on FILL ────────────────────────
                    if new_status == "COMPLETE" and order.order_type in _ALL_EXIT_TYPES:
                        await _refresh_day_pnl_and_alert("exit_fill")

                    # ── Failed PARTIAL exit: give back qty ────────────────────
                    # execute_manual_exit lowers trade.quantity when a partial exit
                    # is PLACED. If rejected/cancelled, the shares are still held:
                    # restore them so SL/Target cover the real position. Runs once
                    # per order, on its transition.
                    if (new_status in ("REJECTED", "CANCELLED")
                            and order.order_type == "PARTIAL_EXIT"):
                        try:
                            _rx_filled = int(ko.get("filled_quantity") or 0)
                            _rx_back   = int(order.quantity or 0) - _rx_filled
                            _rx_trade  = get_trade_by_id(order.trade_id)
                            if (_rx_back > 0 and _rx_trade
                                    and _rx_trade.status in ("MONITORING", "PARTIAL_EXIT")):
                                _rx_before = int(_rx_trade.quantity or 0)
                                update_trade_exits(order.trade_id, quantity=_rx_before + _rx_back)
                                log_event(order.trade_id, "PARTIAL_EXIT_QTY_RESTORED", {
                                    "order_id": order.id, "broker_status": new_status,
                                    "quantity_before": _rx_before,
                                    "quantity_after": _rx_before + _rx_back,
                                    "filled_quantity": _rx_filled,
                                    "broker_message": ko.get("status_message"),
                                })
                                await broadcast_log(
                                    "PARTIAL_EXIT_QTY_RESTORED",
                                    f"Trade #{order.trade_id} ({_rx_trade.tradingsymbol}): partial "
                                    f"exit {new_status} — {_rx_back} shares still held, quantity "
                                    f"restored {_rx_before} -> {_rx_before + _rx_back}.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                                await broadcast({"type": "POSITIONS_REFRESH"})
                        except Exception as _rx_exc:
                            logger.error(f"[OrderSync] partial-exit qty restore failed: {_rx_exc}")

                    # ── Failed ADD: take the unbought shares back ─────────────
                    # execute_partial_buy raises quantity and re-blends the average
                    # at placement. If rejected/cancelled, remove exactly the
                    # unfilled slice at the price it was blended at (stored on the
                    # order row), so SL never tries to sell shares never bought.
                    if (new_status in ("REJECTED", "CANCELLED")
                            and order.order_type == "PARTIAL_BUY"):
                        try:
                            _pb_filled = int(ko.get("filled_quantity") or 0)
                            _pb_back   = int(order.quantity or 0) - _pb_filled
                            _pb_t      = get_trade_by_id(order.trade_id)
                            if (_pb_back > 0 and _pb_t
                                    and _pb_t.status in ("MONITORING", "PARTIAL_EXIT")):
                                _q0 = int(_pb_t.quantity or 0)
                                _q1 = _q0 - _pb_back
                                if _q1 > 0:
                                    _px = order.price or _pb_t.entry_price or 0
                                    _a1 = round(((_pb_t.entry_price or 0) * _q0 - _px * _pb_back) / _q1, 2)
                                    update_trade_exits(order.trade_id, quantity=_q1, entry_price=_a1)
                                    log_event(order.trade_id, "PARTIAL_BUY_REVERSED", {
                                        "order_id": order.id, "broker_status": new_status,
                                        "quantity_before": _q0, "quantity_after": _q1,
                                        "avg_before": _pb_t.entry_price, "avg_after": _a1,
                                        "filled_quantity": _pb_filled,
                                        "broker_message": ko.get("status_message"),
                                    })
                                    await broadcast_log(
                                        "PARTIAL_BUY_REVERSED",
                                        f"Trade #{order.trade_id} ({_pb_t.tradingsymbol}): add "
                                        f"{new_status} — quantity {_q0} -> {_q1}, avg "
                                        f"₹{_pb_t.entry_price} -> ₹{_a1}.",
                                        level="WARNING", trade_id=order.trade_id,
                                    )
                                    await broadcast({"type": "POSITIONS_REFRESH"})
                                else:
                                    logger.error(f"[OrderSync] PARTIAL_BUY reversal would leave "
                                                 f"qty {_q1} on trade #{order.trade_id} — left as is")
                        except Exception as _pbr_exc:
                            logger.error(f"[OrderSync] partial-buy reversal failed: {_pbr_exc}")

                    # ── Failed FULL exit: re-arm the trade (exit supervision) ─
                    if (new_status in ("REJECTED", "CANCELLED")
                            and order.order_type in _FULL_EXIT_TYPES):
                        try:
                            from synthetic_engine import rearm_after_failed_exit
                            await rearm_after_failed_exit(
                                order.trade_id, order.id, order.quantity,
                                int(ko.get("filled_quantity") or 0),
                                new_status, ko.get("status_message") or "",
                            )
                        except Exception as _ra_exc:
                            logger.error(
                                f"[OrderSync] exit re-arm failed for trade "
                                f"#{order.trade_id}: {_ra_exc}", exc_info=True,
                            )
                            asyncio.create_task(telegram_alerts.send(
                                f"🚨 <b>EXIT {new_status} and auto re-arm FAILED</b> — "
                                f"trade #{order.trade_id}. Position may be open and "
                                f"unmonitored. Error: <code>{_ra_exc}</code>"
                            ))

                    if new_status == "CANCELLED" and order.order_type == "ENTRY":
                        # Close the lifecycle of an entry cancelled before/instead of
                        # filling (TIF, user at the broker, auto-cancel), or the trade
                        # lingers in Pending forever. Only touches not-yet-live trades,
                        # so a real position is never affected.
                        _c_trade = get_trade_by_id(order.trade_id)
                        if _c_trade and _c_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                            _c_filled = int(ko.get("filled_quantity") or 0)
                            # Partial fill salvage is UNCONDITIONAL: real bought
                            # shares must never fall into a terminal CANCELLED state
                            # with no SL/target.
                            if _c_filled > 0:
                                update_trade_exits(order.trade_id, quantity=_c_filled)
                                if fill_price:
                                    update_entry_price(order.trade_id, fill_price)
                                transition_trade_status(order.trade_id, "MONITORING")
                                log_event(order.trade_id, "PARTIAL_FILL_RECOVERED", {
                                    "filled_quantity":  _c_filled,
                                    "ordered_quantity": order.quantity,
                                    "fill_price":       fill_price,
                                    "broker_status":    "CANCELLED",
                                    "note": (
                                        f"Partial fill recovery: {_c_filled}/{order.quantity} "
                                        "units before cancel. Monitoring started."
                                    ),
                                })
                                await broadcast_log(
                                    "PARTIAL_FILL_RECOVERED",
                                    f"Trade #{order.trade_id} ({_c_trade.tradingsymbol}): "
                                    f"entry CANCELLED with {_c_filled}/{order.quantity} "
                                    f"unit(s) filled. Monitoring {_c_filled} unit(s).",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                            else:
                                transition_trade_status(order.trade_id, "CANCELLED")
                                log_event(order.trade_id, "ENTRY_CANCELLED", {
                                    "kite_order_id": order.kite_order_id,
                                    "message": (
                                        f"Entry order {order.kite_order_id} cancelled before fill "
                                        f"— trade #{order.trade_id} closed (was {_c_trade.status})."
                                    ),
                                    "level": "WARNING",
                                })
                                await broadcast_log(
                                    "ENTRY_CANCELLED",
                                    f"Entry for trade #{order.trade_id} ({_c_trade.tradingsymbol}) "
                                    f"cancelled before fill — no position opened.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                            await broadcast({"type": "POSITIONS_REFRESH"})

                    # Terminal-status quantity true-up for a LIVE trade.
                    #
                    # Closes this gap: PART_TRADED promotes the trade to MONITORING
                    # at the partial qty, more shares fill quietly, then the order
                    # ends CANCELLED (a DAY order's residual is cancelled at every
                    # close — the common path) carrying a larger filled_quantity.
                    # The CANCELLED/REJECTED handlers below only act on trades still
                    # ORDER_PLACED/WAITING_ENTRY, so without this the extra shares
                    # would sit with no SL or target.
                    #
                    # RAISE-ONLY: lowering would fight a legitimate partial exit.
                    #
                    # AND raise ONLY when nothing has been sold. `quantity < filled`
                    # means either a missed fill (correct it) or a partial exit
                    # (must NOT touch) — indistinguishable from quantity alone, and
                    # raising after an exit would resurrect sold shares. So require
                    # that no exit order has completed for this trade.
                    if (order.order_type == "ENTRY"
                            and new_status in ("COMPLETE", "CANCELLED", "REJECTED")):
                        _tu_filled = int(ko.get("filled_quantity") or 0)
                        if _tu_filled > 0:
                            _tu_trade = get_trade_by_id(order.trade_id)
                            _tu_exited = any(
                                o.order_type in ("EXIT_SL", "EXIT_TARGET",
                                                 "EXIT_MANUAL", "PARTIAL_EXIT")
                                and o.status == "COMPLETE"
                                for o in (get_orders_for_trade(order.trade_id) or [])
                            )
                            if (_tu_trade
                                    and not _tu_exited
                                    and _tu_trade.status == "MONITORING"
                                    and int(_tu_trade.quantity or 0) < _tu_filled):
                                _tu_before = int(_tu_trade.quantity or 0)
                                update_trade_exits(order.trade_id, quantity=_tu_filled)
                                log_event(order.trade_id, "ENTRY_QTY_TRUED_UP", {
                                    "quantity_before":  _tu_before,
                                    "quantity_after":   _tu_filled,
                                    "ordered_quantity": order.quantity,
                                    "broker_status":    new_status,
                                    "kite_order_id":    order.kite_order_id,
                                    "note": (
                                        "Broker filled more than the terminal was "
                                        "monitoring. SL/target now cover the full "
                                        "position."
                                    ),
                                })
                                await broadcast_log(
                                    "ENTRY_QTY_TRUED_UP",
                                    f"Trade #{order.trade_id} ({_tu_trade.tradingsymbol}): "
                                    f"quantity corrected {_tu_before} -> {_tu_filled} "
                                    f"(entry {new_status} with {_tu_filled} filled). "
                                    f"SL/target now cover the whole position.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                                logger.warning(
                                    f"[OrderSync] Trade #{order.trade_id} quantity trued up "
                                    f"{_tu_before} -> {_tu_filled} on {new_status}."
                                )
                                await broadcast({"type": "POSITIONS_REFRESH"})

                    if new_status == "REJECTED" and order.order_type == "ENTRY":
                        # ── Partial fill recovery ────────────────────────────
                        # Rejected after some units filled: salvage the filled
                        # portion into MONITORING.
                        _pf_filled_qty = int(ko.get("filled_quantity") or 0)
                        # Unconditional, as in the CANCELLED handler above.
                        if _pf_filled_qty > 0:
                            _pf_trade = get_trade_by_id(order.trade_id)
                            if _pf_trade and _pf_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                                update_trade_exits(order.trade_id, quantity=_pf_filled_qty)
                                if fill_price:
                                    update_entry_price(order.trade_id, fill_price)
                                transition_trade_status(order.trade_id, "MONITORING")
                                log_event(order.trade_id, "PARTIAL_FILL_RECOVERED", {
                                    "filled_quantity":  _pf_filled_qty,
                                    "ordered_quantity": order.quantity,
                                    "fill_price":       fill_price,
                                    "broker_status":    "REJECTED",
                                    "note": (
                                        f"Partial fill recovery: {_pf_filled_qty}/{order.quantity} "
                                        "units. Monitoring started."
                                    ),
                                })
                                await broadcast_log(
                                    "PARTIAL_FILL_RECOVERED",
                                    f"Trade #{order.trade_id} ({_pf_trade.tradingsymbol}): "
                                    f"entry REJECTED with {_pf_filled_qty}/{order.quantity} "
                                    f"unit(s) filled. Monitoring {_pf_filled_qty} unit(s) "
                                    f"@ ₹{fill_price or _pf_trade.entry_price}.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                                await broadcast({"type": "POSITIONS_REFRESH"})
                                logger.info(
                                    f"[OrderSync] Partial fill recovered: Trade #{order.trade_id} "
                                    f"{_pf_filled_qty}/{order.quantity} units @ "
                                    f"₹{fill_price or 'n/a'} (REJECTED). Monitoring."
                                )
                        else:
                            # Standard REJECTED → ORDER_ERROR path
                            transition_trade_status(order.trade_id, "ORDER_ERROR")
                            rejection_reason = ko.get("status_message", "") or "Unknown reason"
                            _rej_trade_early = get_trade_by_id(order.trade_id)
                            _rej_broker = (
                                getattr(_rej_trade_early, "broker", "zerodha") or "zerodha"
                            ) if _rej_trade_early else "broker"
                            _broker_label = _rej_broker.capitalize()
                            log_event(order.trade_id, "ENTRY_REJECTED", {
                                "kite_order_id": order.kite_order_id,
                                "broker":        _rej_broker,
                                "reason":        rejection_reason,
                                "message":       f"Entry order rejected by {_broker_label}: {rejection_reason}",
                                "level":         "ERROR",
                            })
                            await broadcast_log(
                                "ENTRY_REJECTED",
                                f"[{_broker_label}] Entry order for trade #{order.trade_id} REJECTED: {rejection_reason}",
                                level="ERROR", trade_id=order.trade_id,
                            )
                            await broadcast({"type": "POSITIONS_REFRESH"})
                            try:
                                _sym = _rej_trade_early.tradingsymbol if _rej_trade_early else f"Trade#{order.trade_id}"
                                _qty = _rej_trade_early.quantity if _rej_trade_early else 0
                                _ref = _rej_trade_early.trade_ref if _rej_trade_early else ""
                                asyncio.create_task(telegram_alerts.alert_order_rejected(
                                    symbol=_sym,
                                    side=order.direction or "ENTRY",
                                    qty=_qty,
                                    reason=f"[{_broker_label}] {rejection_reason}",
                                    trade_ref=_ref,
                                ))
                            except Exception as _tg_exc:
                                logger.debug(f"[OrderSync] Telegram rejection alert failed: {_tg_exc}")

                    elif new_status == "REJECTED" and order.order_type in ("EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL"):
                        rejection_reason = ko.get("status_message", "Unknown reason")
                        try:
                            _rej_trade = get_trade_by_id(order.trade_id)
                            _sym = _rej_trade.tradingsymbol if _rej_trade else f"Trade#{order.trade_id}"
                            _qty = order.quantity or (_rej_trade.quantity if _rej_trade else 0)
                            _ref = _rej_trade.trade_ref if _rej_trade else ""
                            asyncio.create_task(telegram_alerts.alert_order_rejected(
                                symbol=_sym,
                                side=f"EXIT ({order.order_type})",
                                qty=_qty,
                                reason=rejection_reason,
                                trade_ref=_ref,
                            ))
                        except Exception as _tg_exc:
                            logger.debug(f"[OrderSync] Telegram exit-rejection alert failed: {_tg_exc}")

                    # ── CANCELLED entry with partial fill (opt-in) ────────────
                    # Some brokers CANCEL a partially-filled limit order instead
                    # of REJECTING it. Salvage the filled portion the same way.
                    if (new_status == "CANCELLED"
                            and order.order_type == "ENTRY"
                            and settings.PARTIAL_FILL_REFIRE_ENABLED):
                        _can_filled_qty = int(ko.get("filled_quantity") or 0)
                        if _can_filled_qty > 0:
                            _can_trade = get_trade_by_id(order.trade_id)
                            if _can_trade and _can_trade.status in ("ORDER_PLACED", "WAITING_ENTRY"):
                                update_trade_exits(order.trade_id, quantity=_can_filled_qty)
                                if fill_price:
                                    update_entry_price(order.trade_id, fill_price)
                                transition_trade_status(order.trade_id, "MONITORING")
                                log_event(order.trade_id, "PARTIAL_FILL_RECOVERED", {
                                    "filled_quantity":  _can_filled_qty,
                                    "ordered_quantity": order.quantity,
                                    "fill_price":       fill_price,
                                    "broker_status":    "CANCELLED",
                                    "note": (
                                        f"Partial fill recovery: {_can_filled_qty}/{order.quantity} "
                                        "units (CANCELLED). Monitoring started."
                                    ),
                                })
                                await broadcast_log(
                                    "PARTIAL_FILL_RECOVERED",
                                    f"Trade #{order.trade_id} ({_can_trade.tradingsymbol}): "
                                    f"entry CANCELLED with {_can_filled_qty}/{order.quantity} "
                                    f"unit(s) filled. Monitoring {_can_filled_qty} unit(s) "
                                    f"@ ₹{fill_price or _can_trade.entry_price}.",
                                    level="WARNING", trade_id=order.trade_id,
                                )
                                await broadcast({"type": "POSITIONS_REFRESH"})
                                logger.info(
                                    f"[OrderSync] Partial fill recovered: Trade #{order.trade_id} "
                                    f"{_can_filled_qty}/{order.quantity} units @ "
                                    f"₹{fill_price or 'n/a'} (CANCELLED). Monitoring."
                                )

            # ── Chase exit orders that are not filling (exit supervision) ─
            for _co in _chase_candidates:
                try:
                    _ct = get_trade_by_id(_co.trade_id)
                    if _ct:
                        from synthetic_engine import chase_working_exit
                        await chase_working_exit(_co, _ct)
                except Exception as _ch_exc:
                    logger.warning(f"[OrderSync] exit chase error for order #{_co.id}: {_ch_exc}")

        except Exception as exc:
            logger.warning(f"Order sync error: {exc}")
            asyncio.create_task(telegram_alerts.alert_sync_error(str(exc)))

        # ── Fill-price backfill sweep ─────────────────────────────────────────
        # Dhan fills averagePrice with a short lag after exchange confirmation.
        # If it was 0 at the PENDING→COMPLETE transition, fill_price=NULL was
        # written and the order left get_orders_needing_sync(). Retry recent
        # COMPLETE orders missing a fill_price until Dhan returns a value.
        try:
            missing_fill = get_complete_orders_missing_fill(hours=24)
            if missing_fill:
                # Build broker maps only for the brokers actually needed
                _bf_trade_broker: dict = {}
                for _bfo in missing_fill:
                    if _bfo.trade_id not in _bf_trade_broker:
                        _t = get_trade_by_id(_bfo.trade_id)
                        _bf_trade_broker[_bfo.trade_id] = (
                            getattr(_t, "broker", None) or "zerodha"
                        ).lower() if _t else "zerodha"

                _bf_has_zerodha = any(v == "zerodha" for v in _bf_trade_broker.values())
                _bf_has_dhan    = any(v == "dhan"    for v in _bf_trade_broker.values())

                _bf_kite_map: dict = {}
                _bf_dhan_map: dict = {}

                if _bf_has_zerodha and not _bf_kite_map:
                    # Reuse already-fetched kite_map if available from main loop above
                    _bf_kite_map = kite_map  # type: ignore[name-defined]  # may be {} if fetch failed

                if _bf_has_dhan:
                    # Display-only backfill on ALREADY-COMPLETE orders (trade
                    # state was set above), and a heavy user of the shared Dhan
                    # 'order' REST bucket. Skip while the bucket is near its cap;
                    # a missing fill_price just retries next cycle.
                    if dhan_quota.order_bucket_near_cap():
                        logger.debug(
                            "[OrderSync] Fill backfill: order bucket near cap "
                            "-- skipping this cycle's Dhan order-book poll."
                        )
                    else:
                        _dhan_broker = app_state.broker_registry.get("dhan")
                        if _dhan_broker and _dhan_broker.is_connected():
                            try:
                                _bf_dhan_raw = await asyncio.to_thread(dhan_client.get_orders)
                                _bf_dhan_map = {str(o["order_id"]): o for o in _bf_dhan_raw}
                            except Exception as _bf_dhan_err:
                                logger.debug(f"[OrderSync] Fill backfill: Dhan fetch failed: {_bf_dhan_err}")

                for _bfo in missing_fill:
                    _bf_broker = _bf_trade_broker.get(_bfo.trade_id, "zerodha")
                    _bf_map    = _bf_dhan_map if _bf_broker == "dhan" else _bf_kite_map
                    _bf_ko     = _bf_map.get(str(_bfo.kite_order_id))
                    if not _bf_ko:
                        continue
                    _bf_fill = _bf_ko.get("average_price") or None
                    if not _bf_fill:
                        continue  # still zero — will retry next cycle

                    # Write the now-available fill price
                    update_order_status(_bfo.id, "COMPLETE", fill_price=_bf_fill)
                    logger.info(
                        f"[OrderSync] Fill backfill: order #{_bfo.id} "
                        f"(broker_id={_bfo.kite_order_id}) fill_price={_bf_fill} "
                        f"written (was NULL at transition time)."
                    )

                    # If this is an ENTRY order, update the trade's entry price too
                    if _bfo.order_type == "ENTRY":
                        update_entry_price(_bfo.trade_id, _bf_fill)
                        logger.info(
                            f"[OrderSync] Fill backfill: Trade #{_bfo.trade_id} "
                            f"entry_price updated to ₹{_bf_fill} (backfilled)."
                        )

                    # A late fill price changes realized P&L
                    if _bfo.order_type in _ALL_EXIT_TYPES:
                        await _refresh_day_pnl_and_alert("fill_backfill")

                    # If this is an EXIT order, recompute R-multiple with correct fill
                    _EXIT_TYPES = {"EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL"}
                    if _bfo.order_type in _EXIT_TYPES:
                        compute_and_store_r_multiple(_bfo.trade_id, _bf_fill)
                        logger.info(
                            f"[OrderSync] Fill backfill: Trade #{_bfo.trade_id} "
                            f"R-multiple recomputed with fill ₹{_bf_fill}."
                        )

                    await broadcast({
                        "type": "ORDER_UPDATE",
                        "data": {
                            "id":            _bfo.id,
                            "kite_order_id": _bfo.kite_order_id,
                            "trade_id":      _bfo.trade_id,
                            "status":        "COMPLETE",
                            "fill_price":    _bf_fill,
                        },
                    })
        except Exception as _bf_exc:
            logger.debug(f"[OrderSync] Fill backfill sweep error (non-fatal): {_bf_exc}")

        # ── Recovery sweep — rescue orphaned ORDER_PLACED trades ─────────────
        try:
            from database import get_db, Trade as _Trade, Order as _Order
            with get_db() as _rdb:
                _stuck = (
                    _rdb.query(_Trade, _Order)
                    .join(_Order, _Order.trade_id == _Trade.id)
                    .filter(
                        _Trade.status     == "ORDER_PLACED",
                        _Order.order_type == "ENTRY",
                        _Order.status     == "COMPLETE",
                    )
                    .all()
                )
            for _strade, _sorder in _stuck:
                _fp = getattr(_sorder, "fill_price", None)
                transition_trade_status(_strade.id, "MONITORING")
                logger.info(
                    f"[OrderSync] Recovery: Trade #{_strade.id} ({_strade.tradingsymbol}) "
                    f"ORDER_PLACED → MONITORING (entry order was COMPLETE, fill_price={_fp or 'n/a'})"
                )
                if _fp:
                    update_entry_price(_strade.id, _fp)
                await broadcast({
                    "type": "ORDER_UPDATE",
                    "data": {
                        "id":            _sorder.id,
                        "kite_order_id": _sorder.kite_order_id,
                        "trade_id":      _strade.id,
                        "status":        "COMPLETE",
                        "fill_price":    _fp,
                    },
                })
                await broadcast({"type": "POSITIONS_REFRESH"})
        except Exception as _rec_exc:
            logger.debug(f"[OrderSync] Recovery sweep error (non-fatal): {_rec_exc}")
