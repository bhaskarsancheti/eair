"""
iceberg_executor.py — Background engine that executes iceberg orders.

An iceberg order splits a large quantity into N equal chunks ("legs") placed
sequentially. Each leg is a regular broker order; the next leg only fires once
the previous leg is confirmed COMPLETE (or after the user-specified interval).

Concurrency contract:
  - Acquires app_state.rate_limiter token at Priority.ICEBERG (lowest urgency)
    before every broker call.  Emergency exits (Priority.EMERGENCY) will jump
    ahead in the priority queue if they arrive while a chunk is waiting.
  - place_entry_order is now async (asyncio.to_thread) — must be awaited.
  - All DB writes use database.get_db() context manager (auto-commit, auto-rollback).

State machine per IcebergOrder row:
  ACTIVE    → executor processes this iceberg normally
  PAUSED    → executor skips; user resumes via API
  COMPLETED → all quantity filled; executor ignores
  CANCELLED → user cancelled; executor ignores
  ERROR     → broker rejected a child order; executor stops; operator reviews

Loop cadence: polls every POLL_INTERVAL_SECONDS (3 s).
"""
import asyncio
import datetime
import logging
import math

import app_state
import dhan_quota
import telegram_alerts
# All broker calls go through the broker registry (BaseBroker interface).
from broker_interface import BrokerIsolationError, token_for
from broadcaster import broadcast, broadcast_log
from database import (
    get_active_icebergs,
    get_iceberg_by_id,
    get_trade_by_id,          # broker routing via the trade record
    update_iceberg_chunk_placed,
    update_iceberg_chunk_filled,
    update_iceberg_status,
    log_event,
    create_order_record,      # audit trail for chunk orders
)

logger = logging.getLogger("iceberg_executor")

POLL_INTERVAL_SECONDS = 3   # how often the main loop wakes up


async def _persist_chunk_placed(iceberg_id: int, kite_order_id: str, next_at,
                                 *, attempts: int = 3, base_delay: float = 0.15) -> None:
    """
    Persist the just-placed chunk's order id, retrying briefly on transient
    DB errors (e.g. SQLite lock contention).

    This write must succeed: while current_kite_order_id stays None, the next
    3 s poll's Case A fires the SAME chunk again — a real duplicate live order.
    Raises after the last attempt; the caller then stops the iceberg and
    alerts, as for a broker rejection.
    """
    last_exc = None
    for _attempt in range(attempts):
        try:
            update_iceberg_chunk_placed(iceberg_id, kite_order_id, next_at)
            return
        except Exception as exc:
            last_exc = exc
            if _attempt < attempts - 1:
                await asyncio.sleep(base_delay * (2 ** _attempt))
    raise last_exc


# ── Public entry point ────────────────────────────────────────────────────────

async def run_iceberg_loop():
    """
    Infinite background loop. On each iteration:
      1. Load all ACTIVE icebergs from DB.
      2. For each: check whether the in-flight child order is done.
      3. Fire the next chunk if ready.
    """
    logger.info("Iceberg executor: started.")
    while True:
        try:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            active = get_active_icebergs()
            if not active:
                continue

            # Per-broker order-book map, never the globally active broker's
            # book: a Dhan iceberg polled via Zerodha would never see its chunks
            # fill, quantity_filled would under-report, and an SL/Target fired
            # mid-iceberg would exit too few shares. Mirrors order_sync.py.
            trade_broker_map: dict = {}
            for iceberg in active:
                if iceberg.trade_id not in trade_broker_map:
                    _t = get_trade_by_id(iceberg.trade_id) if iceberg.trade_id else None
                    trade_broker_map[iceberg.trade_id] = (
                        getattr(_t, "broker", None) or "zerodha"
                    ).lower()

            needed_brokers = set(trade_broker_map.values())
            kite_map: dict = {}
            dhan_map: dict = {}

            if "zerodha" in needed_brokers:
                try:
                    zerodha_broker = app_state.broker_registry.get("zerodha", app_state.broker)
                    kite_orders    = zerodha_broker.get_orders()
                    kite_map       = {str(o["order_id"]): o for o in kite_orders}
                except Exception as exc:
                    logger.warning(f"Iceberg: could not fetch Zerodha order book: {exc}")

            if "dhan" in needed_brokers:
                # Polled every 3 s while a Dhan iceberg is active — a heavy user
                # of the shared Dhan 'order' REST bucket. Not execution-critical:
                # a missing order_map entry already means "wait", so skipping a
                # cycle only delays the next chunk. Skip while the bucket is near
                # its cap; full speed resumes once it clears.
                if dhan_quota.order_bucket_near_cap():
                    logger.debug(
                        "Iceberg: order bucket near cap -- skipping this "
                        "cycle's Dhan order-book poll."
                    )
                else:
                    try:
                        dhan_broker = app_state.broker_registry.get("dhan")
                        if dhan_broker and dhan_broker.is_connected():
                            dhan_orders = dhan_broker.get_orders()
                            dhan_map    = {str(o["order_id"]): o for o in dhan_orders}
                    except Exception as exc:
                        logger.warning(f"Iceberg: could not fetch Dhan order book: {exc}")

            for iceberg in active:
                try:
                    broker_name = trade_broker_map.get(iceberg.trade_id, "zerodha")
                    order_map   = dhan_map if broker_name == "dhan" else kite_map
                    await _process_iceberg(iceberg, order_map)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception(f"Iceberg {iceberg.id} unhandled error: {exc}")

        except asyncio.CancelledError:
            logger.info("Iceberg executor: cancelled.")
            break
        except Exception as exc:
            logger.exception(f"Iceberg executor outer error: {exc}")


# ── Per-iceberg processor ─────────────────────────────────────────────────────

async def _process_iceberg(iceberg, order_map: dict):
    """
    Decides what to do for one ACTIVE iceberg on this poll cycle.

    Cases:
      A. No child order in flight yet → place first chunk immediately.
      B. Child order in flight        → check its status:
           - COMPLETE  → record fill, check if interval elapsed, fire next chunk.
           - REJECTED  → set iceberg to ERROR; stop.
           - CANCELLED → set iceberg to CANCELLED; stop.
           - still open → wait.
      C. All quantity placed (legs_placed == legs_total) → wait for last fill.
      D. All quantity filled (caught in update_iceberg_chunk_filled) → COMPLETED.
    """
    iceberg_id = iceberg.id
    rt = app_state.iceberg_runtime.setdefault(iceberg_id, {})

    # ── Case A: nothing placed yet → fire first chunk ─────────────────────────
    # No trigger evaluation here: icebergs are created by
    # synthetic_engine._fire_entry() only after WAITING_ENTRY fired. This loop
    # just fires chunks sequentially while status=ACTIVE.
    if iceberg.current_kite_order_id is None:
        if iceberg.legs_placed < iceberg.legs_total:
            await _fire_next_chunk(iceberg)
        return

    # ── Case B: child order in flight → inspect its broker status ────────────
    ko = order_map.get(str(iceberg.current_kite_order_id))
    if ko is None:
        # Order not in today's book yet (very fresh) — wait
        return

    broker_status = ko.get("status", "").upper()

    if broker_status in ("REJECTED",):
        reason = ko.get("status_message") or "Rejected by broker"
        logger.error(f"Iceberg {iceberg_id}: child order {iceberg.current_kite_order_id} "
                     f"REJECTED — {reason}")
        update_iceberg_status(iceberg_id, "ERROR", error_reason=reason)
        log_event(None, "ICEBERG_ERROR", {
            "iceberg_id": iceberg_id,
            "kite_order_id": iceberg.current_kite_order_id,
            "reason": reason,
        })
        await broadcast({
            "type": "ICEBERG_UPDATE",
            "data": {"id": iceberg_id, "status": "ERROR", "error_reason": reason},
        })
        await broadcast_log(
            "ICEBERG_ERROR",
            f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): "
            f"chunk {iceberg.legs_placed}/{iceberg.legs_total} REJECTED — {reason}",
            level="ERROR",
        )
        app_state.iceberg_runtime.pop(iceberg_id, None)
        return

    if broker_status in ("CANCELLED",):
        logger.warning(f"Iceberg {iceberg_id}: child order cancelled externally.")
        update_iceberg_status(iceberg_id, "CANCELLED", error_reason="Child order cancelled externally")
        await broadcast({
            "type": "ICEBERG_UPDATE",
            "data": {"id": iceberg_id, "status": "CANCELLED"},
        })
        app_state.iceberg_runtime.pop(iceberg_id, None)
        return

    if broker_status not in ("COMPLETE",):
        # Still OPEN / PENDING / TRIGGER PENDING — keep waiting
        return

    # ── Chunk is COMPLETE ─────────────────────────────────────────────────────
    fill_price = float(ko.get("average_price") or ko.get("price") or 0)
    fill_qty   = int(ko.get("filled_quantity") or iceberg.chunk_size)

    # Record each fill exactly once. The in-process rt dict is only a fast path;
    # it resets on restart while the DB's current_kite_order_id can still point
    # at this filled order until _fire_next_chunk advances it (after the
    # inter-chunk interval). update_iceberg_chunk_filled() does the
    # authoritative, DB-persisted idempotency check (returns False on a
    # duplicate), which is what prevents double-crediting after a restart.
    last_recorded = rt.get("last_filled_order_id")
    if last_recorded == iceberg.current_kite_order_id:
        credited = False  # already handled earlier in this same process
    else:
        credited = update_iceberg_chunk_filled(
            iceberg_id, fill_qty, fill_price, kite_order_id=iceberg.current_kite_order_id,
        )
        rt["last_filled_order_id"] = iceberg.current_kite_order_id
        rt["filled_at"]            = datetime.datetime.now()
        if not credited:
            logger.info(
                f"Iceberg {iceberg_id}: order {iceberg.current_kite_order_id} fill "
                f"already recorded (DB-persisted guard) — skipping re-credit, "
                f"likely a restart during the inter-chunk interval."
            )

    if credited:
        log_event(None, "ICEBERG_CHUNK_FILLED", {
            "iceberg_id":   iceberg_id,
            "leg":          iceberg.legs_filled + 1,
            "fill_qty":     fill_qty,
            "fill_price":   fill_price,
        })
        await broadcast({
            "type": "ICEBERG_UPDATE",
            "data": {
                "id":            iceberg_id,
                "legs_filled":   iceberg.legs_filled + 1,
                "quantity_filled": (iceberg.quantity_filled or 0) + fill_qty,
                "avg_fill_price": fill_price,
                "status":         "ACTIVE",
            },
        })
        await broadcast_log(
            "ICEBERG_CHUNK_FILLED",
            f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): "
            f"chunk {iceberg.legs_placed}/{iceberg.legs_total} filled @ ₹{fill_price}",
            level="INFO",
        )

    # Re-read fresh row to check if auto-completed
    fresh = get_iceberg_by_id(iceberg_id)
    if not fresh or fresh.status != "ACTIVE":
        if fresh and fresh.status == "COMPLETED":
            await broadcast({
                "type": "ICEBERG_UPDATE",
                "data": {"id": iceberg_id, "status": "COMPLETED"},
            })
            await broadcast_log(
                "ICEBERG_COMPLETED",
                f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): "
                f"all {iceberg.legs_total} chunks filled. "
                f"Avg fill ₹{fresh.avg_fill_price}",
                level="INFO",
            )
            app_state.iceberg_runtime.pop(iceberg_id, None)
        return

    # ── Still more chunks to fire ─────────────────────────────────────────────
    if fresh.legs_placed >= fresh.legs_total:
        # All chunks placed, waiting for last fill (handled above on next cycle)
        return

    # Enforce interval between chunks
    if fresh.interval_seconds and fresh.interval_seconds > 0:
        filled_at = rt.get("filled_at")
        if filled_at:
            elapsed = (datetime.datetime.now() - filled_at).total_seconds()
            if elapsed < fresh.interval_seconds:
                return   # interval not elapsed yet; wait

    await _fire_next_chunk(fresh)


# ── Chunk placement ───────────────────────────────────────────────────────────

async def _fire_next_chunk(iceberg):
    """
    Places the next chunk order under the global execution lock.
    On any broker error: immediately sets iceberg status to ERROR
    (prevents the "retry bomb" — the loop only processes ACTIVE rows).
    """
    iceberg_id = iceberg.id

    # Circuit breaker checked per chunk, so a breaker tripped mid-iceberg stops
    # further capital going in. Checked before acquiring the rate limiter (same
    # as _fire_entry) so a blocked chunk doesn't take a slot ahead of an
    # emergency exit. Left ACTIVE (not ERROR) so it resumes by itself once the
    # breaker resets, like a blocked WAITING_ENTRY trade.
    if app_state.circuit_breaker_tripped:
        logger.warning(
            f"CIRCUIT BREAKER: blocked iceberg chunk for {iceberg.tradingsymbol} "
            f"[{iceberg.iceberg_ref}] — day P&L ₹{app_state.day_realized_pnl:+.2f} "
            f"at/below limit ₹{app_state.circuit_breaker_limit:+.2f}"
        )
        log_event(None, "ICEBERG_CHUNK_BLOCKED_CIRCUIT_BREAKER", {
            "iceberg_id": iceberg_id,
            "day_pnl": app_state.day_realized_pnl,
            "limit": app_state.circuit_breaker_limit,
        })
        await broadcast_log(
            "CIRCUIT_BREAKER",
            f"Iceberg chunk BLOCKED: {iceberg.tradingsymbol} — circuit breaker active "
            f"(day P&L ₹{app_state.day_realized_pnl:+.2f}, limit ₹{app_state.circuit_breaker_limit:+.2f})",
            level="WARNING",
        )
        return

    # Compute this chunk's quantity (last chunk may be smaller than chunk_size)
    remaining      = iceberg.total_quantity - (iceberg.quantity_filled or 0)
    this_chunk_qty = min(iceberg.chunk_size, remaining)
    if this_chunk_qty <= 0:
        update_iceberg_status(iceberg_id, "COMPLETED")
        return

    async with app_state.rate_limiter.acquire(app_state.Priority.ICEBERG):
        # Double-check status under rate limiter (user may have paused/cancelled,
        # or synthetic_engine may have cancelled this iceberg for an emergency exit)
        fresh = get_iceberg_by_id(iceberg_id)
        if not fresh or fresh.status != "ACTIVE":
            return

        # Route via the broker on the trade record, never the globally active
        # broker (which may have been switched since the first chunk).
        _iceberg_trade = get_trade_by_id(iceberg.trade_id) if iceberg.trade_id else None
        # Never buy another chunk onto a trade that is no longer open — those
        # shares would have no SL/Target. Cancel the iceberg instead.
        if _iceberg_trade is not None and _iceberg_trade.status not in (
                "MONITORING", "PARTIAL_EXIT", "ORDER_PLACED", "WAITING_ENTRY"):
            update_iceberg_status(iceberg_id, "CANCELLED",
                                  error_reason=f"Trade is {_iceberg_trade.status} — no further chunks")
            log_event(iceberg.trade_id, "ICEBERG_CANCELLED_TRADE_CLOSED", {
                "iceberg_id": iceberg_id, "trade_status": _iceberg_trade.status,
            })
            return
        _broker_name = (getattr(_iceberg_trade, "broker", None) or "zerodha").lower()
        _exec_broker = app_state.broker_registry.get(_broker_name, app_state.broker)

        ltp = None
        if iceberg.order_type in ("MARKET", "MARKET_PROTECTION"):
            # Best-effort LTP from the broker-scoped tick cache (no API call),
            # falling back to a REST quote on a miss. Must be broker-scoped:
            # a raw latest_ticks lookup could hand a Dhan chunk an unrelated
            # Zerodha instrument's price on a numeric token collision.
            # IcebergOrder has no broker column, so use the trade's broker.
            if iceberg.instrument_token:
                try:
                    ltp = app_state.ltp_for_trade(token_for(iceberg.instrument_token, _broker_name))
                except BrokerIsolationError:
                    ltp = None
            if ltp is None:
                try:
                    ltp = _exec_broker.get_ltp(iceberg.exchange, iceberg.tradingsymbol)
                except Exception:
                    pass

        logger.info(
            f"Iceberg {iceberg_id}: firing chunk "
            f"{fresh.legs_placed + 1}/{fresh.legs_total} "
            f"qty={this_chunk_qty} "
            f"{'@ ₹' + str(fresh.price) if fresh.price else 'MARKET_PROTECTION'}"
        )

        try:
            kite_order_id = await _exec_broker.place_entry_order(
                tradingsymbol=iceberg.tradingsymbol,
                exchange=iceberg.exchange,
                transaction_type=iceberg.direction,
                quantity=this_chunk_qty,
                product=iceberg.product,
                order_type=iceberg.order_type,
                price=iceberg.price,
                ltp=ltp,
            )
        except Exception as exc:
            logger.error(f"Iceberg {iceberg_id}: chunk placement failed — {exc}")
            update_iceberg_status(iceberg_id, "ERROR", error_reason=str(exc))
            log_event(None, "ICEBERG_ERROR", {"iceberg_id": iceberg_id, "error": str(exc)})
            await broadcast({
                "type": "ICEBERG_UPDATE",
                "data": {"id": iceberg_id, "status": "ERROR", "error_reason": str(exc)},
            })
            await broadcast_log(
                "ICEBERG_ERROR",
                f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): "
                f"chunk {fresh.legs_placed + 1} placement failed — {exc}",
                level="ERROR",
            )
            app_state.iceberg_runtime.pop(iceberg_id, None)
            return

        # Calculate next_chunk_at (informational; actual timing enforced by interval check above)
        next_at = (
            datetime.datetime.now() + datetime.timedelta(seconds=iceberg.interval_seconds)
        ).isoformat(timespec="seconds") if iceberg.interval_seconds else None

        try:
            await _persist_chunk_placed(iceberg_id, kite_order_id, next_at)
        except Exception as _bk_exc:
            # The chunk is live at the broker but its id couldn't be persisted;
            # leaving it None would re-fire this chunk next cycle. Stop the
            # iceberg and alert loudly — an operator must reconcile it.
            logger.error(
                f"Iceberg {iceberg_id}: chunk order {kite_order_id} placed at "
                f"the broker but current_kite_order_id could not be recorded "
                f"after retries ({_bk_exc}). Stopping iceberg to prevent a "
                f"duplicate re-fire — verify the chunk manually."
            )
            update_iceberg_status(iceberg_id, "ERROR", error_reason=(
                f"chunk {kite_order_id} placed but bookkeeping failed: {_bk_exc}"
            ))
            log_event(None, "ICEBERG_CHUNK_BOOKKEEPING_FAILED", {
                "iceberg_id": iceberg_id, "kite_order_id": kite_order_id,
                "error": str(_bk_exc),
            })
            await broadcast({
                "type": "ICEBERG_UPDATE",
                "data": {"id": iceberg_id, "status": "ERROR",
                          "error_reason": f"chunk {kite_order_id} bookkeeping failed"},
            })
            await broadcast_log(
                "ICEBERG_ERROR",
                f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): chunk "
                f"order {kite_order_id} was placed at the broker, but the "
                f"terminal failed to record it ({_bk_exc}). Iceberg stopped — "
                f"verify manually before resuming.",
                level="ERROR",
            )
            asyncio.create_task(telegram_alerts.alert_order_bookkeeping_failed(
                symbol=iceberg.tradingsymbol, qty=this_chunk_qty,
                order_id=str(kite_order_id), context="ICEBERG_CHUNK",
                reason=str(_bk_exc), trade_ref=getattr(iceberg, "iceberg_ref", ""),
                broker=_broker_name,
            ))
            app_state.iceberg_runtime.pop(iceberg_id, None)
            return

        # Best-effort audit record so chunk orders appear in the Orders tab,
        # slippage analytics and reconciliation sweeps.
        try:
            create_order_record(
                trade_id=iceberg.trade_id,
                order_type="ICEBERG_CHUNK",
                direction=iceberg.direction,
                quantity=this_chunk_qty,
                order_variety="regular",
                kite_order_id=kite_order_id,
            )
        except Exception as _rec_exc:
            logger.warning(
                f"[B20] create_order_record failed for iceberg {iceberg_id} "
                f"chunk order {kite_order_id}: {_rec_exc} — reconciliation will recover."
            )

        log_event(None, "ICEBERG_CHUNK_PLACED", {
            "iceberg_id":   iceberg_id,
            "leg":          fresh.legs_placed + 1,
            "kite_order_id": kite_order_id,
            "qty":          this_chunk_qty,
        })
        await broadcast({
            "type": "ICEBERG_UPDATE",
            "data": {
                "id":          iceberg_id,
                "legs_placed": fresh.legs_placed + 1,
                "current_kite_order_id": kite_order_id,
                "status":      "ACTIVE",
            },
        })
        await broadcast_log(
            "ICEBERG_CHUNK_PLACED",
            f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}): "
            f"chunk {fresh.legs_placed + 1}/{fresh.legs_total} placed → {kite_order_id}",
            level="INFO",
        )
