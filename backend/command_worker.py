"""
command_worker.py — Serialised command queue for manual overrides.

All frontend actions (Force Exit, Modify SL, Trailing SL, Partial Exit)
are enqueued here and processed one at a time, then delegated to
synthetic_engine.execute_manual_exit() / execute_partial_buy(), which
internally acquire the rate limiter at Priority.OVERRIDE.

Concurrency model:
  This worker does NOT acquire the rate limiter directly.  Broker calls
  happen inside synthetic_engine functions which already acquire the
  rate limiter at Priority.OVERRIDE (1), ensuring they preempt iceberg
  chunks (Priority.ICEBERG = 2) but yield to emergency exits
  (Priority.EMERGENCY = 0).

Usage:
    await app_state.command_queue.put({
        "type": "FORCE_EXIT",
        "trade_id": 7,
    })
"""
import asyncio
import logging

import app_state
from broadcaster import broadcast, broadcast_log
from database import (
    update_trade_exits,
    set_trailing_sl_offset,
    get_trade_by_id,
    log_event,
    invalidate_trade_cache,
)
from synthetic_engine import execute_manual_exit, execute_partial_buy  # noqa: E402

logger = logging.getLogger("command_worker")

# Command type constants
CMD_FORCE_EXIT    = "FORCE_EXIT"
CMD_PANIC_EXIT    = "PANIC_EXIT"
CMD_PARTIAL_EXIT  = "PARTIAL_EXIT"
CMD_PARTIAL_BUY   = "PARTIAL_BUY"
CMD_MODIFY        = "MODIFY"
CMD_TRAILING_SL   = "TRAILING_SL"


async def run():
    """Infinite loop that drains the command queue sequentially."""
    logger.info("Command worker: started.")
    while True:
        try:
            cmd = await app_state.command_queue.get()
            await _dispatch(cmd)
            app_state.command_queue.task_done()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception(f"Command worker error: {exc}")


async def _dispatch(cmd: dict):
    cmd_type = cmd.get("type")
    trade_id = cmd.get("trade_id")

    logger.info(f"Command: {cmd_type} for trade_id={trade_id}")
    log_event(trade_id, f"CMD_{cmd_type}", cmd)

    if cmd_type == CMD_PANIC_EXIT:
        # PANIC_EXIT bypasses the iceberg queue — use Priority.EMERGENCY so it
        # fires ahead of any queued iceberg chunks and other OVERRIDE operations.
        result = await execute_manual_exit(
            trade_id,
            reason="MANUALLY_EXITED",
            priority=app_state.Priority.EMERGENCY,
        )
        if "error" in result:
            await broadcast_log("CMD_ERROR", f"Panic exit failed: {result['error']}", level="ERROR", trade_id=trade_id)

    elif cmd_type == CMD_FORCE_EXIT:
        result = await execute_manual_exit(trade_id, reason="MANUALLY_EXITED")
        if "error" in result:
            await broadcast_log("CMD_ERROR", f"Exit failed: {result['error']}", level="ERROR", trade_id=trade_id)

    elif cmd_type == CMD_PARTIAL_EXIT:
        qty        = cmd.get("quantity")
        order_type = cmd.get("order_type", "MARKET_PROTECTION")
        price      = cmd.get("price")
        if not qty:
            await broadcast_log("CMD_ERROR", "Partial exit missing quantity", level="ERROR", trade_id=trade_id)
            return
        result = await execute_manual_exit(trade_id, quantity=qty, reason="PARTIAL_EXIT",
                                           order_type=order_type, price=price)
        if "error" in result:
            await broadcast_log("CMD_ERROR", f"Partial exit failed: {result['error']}", level="ERROR", trade_id=trade_id)

    elif cmd_type == CMD_PARTIAL_BUY:
        qty        = cmd.get("quantity")
        order_type = cmd.get("order_type", "MARKET_PROTECTION")
        price      = cmd.get("price")
        if not qty:
            await broadcast_log("CMD_ERROR", "Partial buy missing quantity", level="ERROR", trade_id=trade_id)
            return
        result = await execute_partial_buy(trade_id, quantity=qty, order_type=order_type, price=price)
        if "error" in result:
            await broadcast_log("CMD_ERROR", f"Partial buy failed: {result['error']}", level="ERROR", trade_id=trade_id)

    elif cmd_type == CMD_MODIFY:
        target               = cmd.get("target_price")
        sl                   = cmd.get("sl_price")
        day_close_enabled    = cmd.get("day_close_sl_enabled")   # None = untouched
        day_close_time       = cmd.get("day_close_sl_time")

        # F2: Apply EOD flag FIRST so the cache is correct before SL/target
        # land.  update_day_close_sl() calls invalidate_trade_cache() internally,
        # meaning the very next tick evaluation will see the updated EOD bypass
        # flag — closing the race window between "command queued" and "command
        # processed" that could fire the intraday SL erroneously.
        if day_close_enabled is not None:
            from database import update_day_close_sl
            update_day_close_sl(
                trade_id,
                enabled=bool(day_close_enabled),
                check_time=day_close_time,
            )
            # update_day_close_sl() already calls invalidate_trade_cache()
            # RC4: clear the per-trade "already checked today" entry so that a
            # time change (e.g. 15:20 → 15:29) isn't silently skipped because the
            # earlier catch-up already marked today's check as done.
            # Wrapped in try/except so an ImportError (e.g. old day_close_sl.py
            # on VPS before restart) never aborts CMD_MODIFY and silently discards
            # the SL/target update and cache flush that follow.
            try:
                from loops.day_close_sl import clear_eod_checked
                clear_eod_checked(trade_id)
            except Exception as _ce:
                logger.warning(f"[DayCloseSL] clear_eod_checked skipped: {_ce}")

        update_trade_exits(trade_id, target_price=target, sl_price=sl)

        # ── Critical: flush the in-memory cache so the synthetic engine
        # evaluates the next tick against the UPDATED prices, not the
        # stale cached trade object.  Without this, a modified target/SL
        # is invisible to the tick loop until the cache expires on its own.
        invalidate_trade_cache()

        # F1: Push trades refresh to the frontend immediately after the DB writes
        # and cache flush are done.  Previously only broadcast_log() was called
        # here, which only reaches the Logs tab.  Without this POSITIONS_REFRESH
        # the trades table never received a WS push after a T/SL modal update,
        # causing the EOD tag to vanish and only reappear on the 30 s REST poll.
        await broadcast({"type": "POSITIONS_REFRESH"})

        trade = get_trade_by_id(trade_id)
        eod_note = (f" | EOD={day_close_time}" if day_close_enabled else "") if day_close_enabled is not None else ""
        await broadcast_log(
            "MODIFIED",
            f"{trade.tradingsymbol if trade else trade_id}: Target={target} SL={sl}{eod_note}",
            level="INFO",
            trade_id=trade_id,
        )

    elif cmd_type == CMD_TRAILING_SL:
        offset = cmd.get("offset_points")
        if not offset:
            await broadcast_log("CMD_ERROR", "Trailing SL missing offset", level="ERROR", trade_id=trade_id)
            return
        set_trailing_sl_offset(trade_id, offset)
        trade = get_trade_by_id(trade_id)
        await broadcast_log(
            "TRAILING_SL_SET",
            f"{trade.tradingsymbol if trade else trade_id}: TSL offset={offset} pts",
            level="INFO",
            trade_id=trade_id,
        )

    else:
        logger.warning(f"Unknown command type: {cmd_type}")
