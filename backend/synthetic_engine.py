"""
synthetic_engine.py — Core SL/Target evaluation loop.

This is the most critical module. It runs as an asyncio Task,
consuming ticks from app_state.tick_queue and making exit decisions.

Key design rules:
  1. Use >= and <= comparisons so gap-up/gap-down never skips a trigger.
  2. Acquire rate_limiter token before firing ANY order.
       Priority.EMERGENCY — SL/Target exits (_fire_exit)
       Priority.OVERRIDE  — trigger entries (_fire_entry) and manual ops
     burst=1 means only ONE critical section runs at a time, eliminating
     the TOCTOU double-exit race without needing a separate mutex.
  3. Re-read trade status from DB before firing (double-check pattern)
     because another coroutine may have already handled this trade.
  4. All Kite API calls are wrapped in try/except and logged on failure.
  5. Telegram alerts fire after order placement — never before, never blocking.
  6. All broker calls (place_exit_order, place_entry_order, cancel_order)
     are now async (asyncio.to_thread) — must be awaited here.
"""
import asyncio
import datetime as _dt
import logging
import time
from decimal import Decimal, ROUND_HALF_UP

# ── Decimal math helpers — canonical source is utils.py ───────────────────────
# Imported under underscore names used throughout this module; Decimal and
# ROUND_HALF_UP stay imported for inline .quantize() calls.
from utils import to_d as _to_d, round_to_tick as _round_to_tick, ist_now as _ist_now

import app_state
from broker_interface import BrokerIsolationError, token_for
from config import settings
# All broker calls go through the broker registry (BaseBroker interface).
import telegram_alerts
from broadcaster import broadcast, broadcast_log
from database import (
    get_active_trades,
    get_cached_active_trades,
    get_waiting_entry_trades_for_token,
    update_trade_status,           # legacy — kept for reference; use transition_ below
    transition_trade_status,       # validated replacement for update_trade_status
    InvalidTransitionError,
    update_entry_price,
    update_trailing_sl,
    create_order_record,
    create_tif_job,
    log_event,
    get_trade_by_id,
    create_iceberg,
    get_active_iceberg_for_trade,
    get_open_iceberg_for_trade,
    update_iceberg_status,
    compute_and_store_r_multiple,
    record_exit,
    update_trade_exits,
)

logger = logging.getLogger("synthetic_engine")


async def _schedule_tif(job_id: int, order_id: int, fallback_action: str):
    """Thin async wrapper called by call_later so tif_runner can be awaited."""
    from tif_runner import run_tif_job
    await run_tif_job(job_id, order_id, fallback_action)


# ── Public entry point ────────────────────────────────────────────────────────

async def run_tick_consumer():
    """
    Infinite loop. Drains tick_queue and evaluates each tick
    against all active MONITORING trades.
    """
    logger.info("Synthetic engine: started.")
    while True:
        try:
            tick = await app_state.tick_queue.get()
        except asyncio.CancelledError:
            break
        try:
            await _process_tick(tick)
        except asyncio.CancelledError:
            # Mark the dequeued tick as processed before propagating cancel
            # so tick_queue.join() does not hang during graceful shutdown.
            app_state.tick_queue.task_done()
            raise
        except Exception as exc:
            logger.exception(f"Tick consumer error: {exc}")
            app_state.tick_queue.task_done()
        else:
            app_state.tick_queue.task_done()


async def run_dhan_pending_poll_loop():
    """
    REST-polling safety net for Dhan WAITING_ENTRY (pending) trades.

    Trigger evaluation is 100% tick-driven (_process_tick /
    _evaluate_entry_trade), so while the Dhan WS feed is down a pending trigger
    is *silently* dead — price can trade straight through it. This loop is
    always on and closes that gap.

    Scope is deliberately narrow: WAITING_ENTRY Dhan trades ONLY, never
    MONITORING/PARTIAL_EXIT — live SL/Target get sub-second latency from a
    healthy WS, and polling them here would only add REST load.

    Cheap when healthy: DhanBroker.get_ltp() is cache-first (dhan_ltp_by_sid),
    and loops/positions_poller.py::_heal_dhan_pending_ltp() keeps that cache
    fresh every ~2.5 s, so this loop rarely makes its own REST call.

    Dhan-only — reads/writes no Zerodha state (broker isolation: each broker's
    own feed/REST only, never a cross-broker fallback).
    """
    logger.info("Dhan pending-trigger poll loop: started.")
    _POLL_INTERVAL = 3.0  # seconds

    while True:
        try:
            await asyncio.sleep(_POLL_INTERVAL)

            if not _is_market_open():
                continue

            # Only run when Dhan is connected
            dhan_broker = app_state.broker_registry.get("dhan")
            if not dhan_broker or not dhan_broker.is_connected():
                continue

            # Collect only WAITING_ENTRY (pending, not-yet-filled) Dhan trades —
            # in-memory cache, no DB round-trip on every poll.
            pending = [
                t for t in get_cached_active_trades()
                if t.status == "WAITING_ENTRY"
                and (getattr(t, "broker", "zerodha") or "zerodha").lower() == "dhan"
            ]
            if not pending:
                continue

            # Group by (exchange, tradingsymbol) to avoid duplicate LTP calls
            # when multiple pending triggers share the same instrument.
            seen: set = set()
            for trade in pending:
                key = (trade.exchange, trade.tradingsymbol)
                if key in seen:
                    continue
                seen.add(key)

                if not trade.instrument_token:
                    continue

                try:
                    ltp = await asyncio.to_thread(
                        dhan_broker.get_ltp, trade.exchange, trade.tradingsymbol
                    )
                except Exception as ltp_exc:
                    logger.debug(
                        f"Dhan pending poll get_ltp({trade.exchange}:{trade.tradingsymbol}): {ltp_exc}"
                    )
                    continue

                if not ltp:
                    continue

                # Synthesise a tick dict and pass through the normal evaluation
                # path — trade.instrument_token stores the Dhan security_id for
                # Dhan trades (see DhanBroker.get_instrument_token), matching
                # exactly what _on_tick() feeds in from the live WS.
                synthetic_tick = {
                    "instrument_token": trade.instrument_token,
                    "last_price":       ltp,
                    "_received_at":     time.time(),
                    "_source":          "dhan_rest_pending_poll",
                }
                await _process_tick(synthetic_tick)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception(f"Dhan pending-trigger poll loop error: {exc}")


# ── Tick processor ────────────────────────────────────────────────────────────

async def _process_tick(tick: dict):
    token     = tick.get("instrument_token")
    ltp       = tick.get("last_price")
    recv_ts   = tick.get("_received_at") or time.time()
    recv_perf = tick.get("_perf_recv") or time.perf_counter()
    if not token or ltp is None:
        return

    # Broker-scoped matching: Dhan trades are keyed by Dhan security_id, Zerodha
    # trades by Kite instrument_token — two unrelated ID spaces that can collide
    # numerically. A Dhan tick drives ONLY Dhan trades and a Zerodha tick ONLY
    # Zerodha trades, which keeps Dhan SL/Target independent of Zerodha.
    _tick_is_dhan = (tick.get("_source") or "").startswith("dhan")
    def _broker_matches(_t) -> bool:
        return (((getattr(_t, "broker", "zerodha") or "zerodha").lower() == "dhan")
                == _tick_is_dhan)

    # Update the price cache of the tick's OWN broker. tick_queue carries both
    # Zerodha ticks and Dhan ticks (WS + the pending-trigger REST poll), so
    # `token` is a Kite token or a Dhan security_id. Writing a Dhan tick into
    # latest_ticks (Zerodha-only, read by execution paths) could clobber an
    # unrelated Zerodha instrument's price.
    if _tick_is_dhan:
        app_state.dhan_ltp_by_sid[token] = ltp
        app_state.dhan_ltp_ts[token]     = time.monotonic()
    else:
        app_state.latest_ticks[token] = ltp
    # No per-tick broadcast here: frontend LTP delivery is LTP_UPDATE from
    # ticker_supervisor._broadcast_ltp() and the _ltp_poll_loop() fallback.

    # ── 1. Evaluate WAITING_ENTRY trades (synthetic limit entries) ────────────
    # Use in-memory cache to avoid SQLite round-trips on every tick.
    cached = get_cached_active_trades()
    waiting = [t for t in cached
               if t.status == "WAITING_ENTRY" and t.instrument_token == token
               and _broker_matches(t)]
    for trade in waiting:
        await _evaluate_entry_trade(trade, ltp, recv_ts, recv_perf)

    # ── 2. Evaluate MONITORING / PARTIAL_EXIT trades (SL / Target exits) ──────
    # PARTIAL_EXIT trades still have an open remainder that SL/Target must
    # protect.
    monitoring = [t for t in cached
                  if t.status in ("MONITORING", "PARTIAL_EXIT") and t.instrument_token == token
                  and _broker_matches(t)]
    for trade in monitoring:
        await _evaluate_trade(trade, ltp, recv_ts, recv_perf)


# ── Trade evaluation ──────────────────────────────────────────────────────────

async def _evaluate_trade(trade, ltp: float, recv_ts: float = 0.0, recv_perf: float = 0.0):
    """Evaluates a single trade against the current LTP."""

    # ── Guard: skip if LIMIT entry order not yet filled ───────────────────────
    # A trade is ORDER_PLACED until order sync confirms the entry fill and
    # promotes it to MONITORING. Evaluating it earlier would fire phantom exits
    # against a position the trader doesn't yet hold.
    if trade.status == "ORDER_PLACED":
        return
    # Legacy safety net: also skip if entry_price is somehow None.
    if trade.entry_price is None:
        return

    # ── Guard: skip SL/Target evaluation outside market hours ─────────────────
    # Some feeds tick pre-open and on weekends. Exit orders are always rejected
    # while the market is closed, so without this guard the engine would retry
    # on every tick. _is_market_open(): NSE/BSE regular session 09:15–15:30 IST.
    if not _is_market_open():
        return

    # ── Update trailing SL ────────────────────────────────────────────────────
    if trade.trailing_sl_offset is not None:
        new_tsl = _compute_new_tsl(trade, ltp)
        if new_tsl is not None:
            update_trailing_sl(trade.id, new_tsl)
            trade.trailing_sl_price = new_tsl
            trade.sl_price          = new_tsl   # Effective SL

    effective_sl     = trade.trailing_sl_price or trade.sl_price
    effective_target = trade.target_price

    # ── EOD Check (Day Close SL) bypass ──────────────────────────────────────
    # With day_close_sl_enabled the SL is NOT evaluated tick-by-tick:
    # loops/day_close_sl.py checks it once at the configured time (e.g. 15:20
    # IST). TARGET still fires normally.
    #
    # _eod_active_trades is authoritative: it is updated synchronously in
    # update_day_close_sl(), whereas the ORM attribute can be stale (cached
    # objects held across awaits, lagging SQLite WAL snapshots). The attribute
    # is only a fallback (e.g. first tick after restart, before the set warms).
    import app_state as _app_state
    _day_close_active = (
        trade.id in _app_state._eod_active_trades
        or bool(getattr(trade, "day_close_sl_enabled", 0))
    )

    # ── Check exit triggers ───────────────────────────────────────────────────
    if trade.direction == "BUY":
        if not _day_close_active and effective_sl is not None and ltp <= effective_sl:
            await _fire_exit(trade, ltp, "SL_TRIGGERED", "SELL", recv_ts, recv_perf)
            return
        if effective_target is not None and ltp >= effective_target:
            await _fire_exit(trade, ltp, "TARGET_TRIGGERED", "SELL", recv_ts, recv_perf)
            return
    else:  # SHORT / SELL direction
        if not _day_close_active and effective_sl is not None and ltp >= effective_sl:
            await _fire_exit(trade, ltp, "SL_TRIGGERED", "BUY", recv_ts, recv_perf)
            return
        if effective_target is not None and ltp <= effective_target:
            await _fire_exit(trade, ltp, "TARGET_TRIGGERED", "BUY", recv_ts, recv_perf)
            return


def _compute_new_tsl(trade, ltp: float):
    """
    Returns the new trailing SL level if it should be moved, else None.
    For BUY trades: trail below the rising LTP.
    For SELL trades: trail above the falling LTP.
    """
    offset = trade.trailing_sl_offset
    # ── Decimal arithmetic for exact TSL levels ───────────────────────────────
    d_ltp    = _to_d(ltp)
    d_offset = _to_d(offset)
    if trade.direction == "BUY":
        d_candidate = d_ltp - d_offset
        candidate   = float(d_candidate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        current     = trade.trailing_sl_price or 0.0
        if candidate > current:
            return candidate
    else:
        d_candidate = d_ltp + d_offset
        candidate   = float(d_candidate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        current     = trade.trailing_sl_price or float("inf")
        if candidate < current:
            return candidate
    return None


# ── Broker call retry helper ─────────────────────────────────────────────────

_EXIT_ORDER_TZ = _dt.timezone(_dt.timedelta(hours=5, minutes=30))  # IST, matches utils.ist_now()


async def _exit_order_already_placed(
    broker, broker_name: str, tradingsymbol: str, exchange: str,
    transaction_type: str, quantity: int, product: str, since_ts: "_dt.datetime",
) -> "str | None":
    """
    Best-effort check for whether an exit that appeared to fail locally (an
    exception from _broker_call_with_retry) actually reached the broker — a
    slow-but-successful call and a hard failure raise identically, and blindly
    retrying would place a duplicate live exit order.

    Deliberately CONSERVATIVE: a false match is worse than a duplicate. If this
    returns an order_id the caller treats the exit as done and stops
    monitoring, so a wrong match would leave a real open position with no exit
    and no protection. Only match orders with the same symbol / exchange /
    direction / quantity / product (product matters: an MIS and a CNC position
    in the same stock can hit SL together), a non-REJECTED/CANCELLED status,
    AND a broker timestamp at or after this attempt started (small clock-skew
    allowance).

    Any lookup or parsing failure returns None, i.e. normal retry behaviour.
    """
    try:
        if broker_name == "dhan":
            import dhan_client as _dhan_mod
            _dhan_mod.invalidate_orders_cache("exit_retry_dedupe_check")
        orders = await asyncio.to_thread(broker.get_orders)
    except Exception as exc:
        logger.debug(f"[C5 dedupe] get_orders() failed, cannot check for a prior fill: {exc}")
        return None

    import dateutil.parser as _dateutil_parser

    best_id, best_ts = None, None
    for o in (orders or []):
        try:
            if str(o.get("tradingsymbol") or "").upper() != tradingsymbol.upper():
                continue
            if str(o.get("exchange") or "").upper() != exchange.upper():
                continue
            if str(o.get("transaction_type") or "").upper() != transaction_type.upper():
                continue
            if int(o.get("quantity") or 0) != int(quantity):
                continue
            if str(o.get("product") or "").upper() != product.upper():
                continue
            status = str(o.get("status") or "").upper()
            if status in ("REJECTED", "CANCELLED"):
                continue
            order_id = o.get("order_id")
            if not order_id:
                continue
            ts_raw = o.get("order_timestamp") or o.get("placed_at")
            if not ts_raw:
                continue
            ts = ts_raw if isinstance(ts_raw, _dt.datetime) else _dateutil_parser.parse(str(ts_raw))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=_EXIT_ORDER_TZ)  # broker timestamps are naive IST wall-clock
            if ts < since_ts - _dt.timedelta(seconds=5):
                continue  # too old to be this attempt — don't match a coincidental unrelated order
            if best_ts is None or ts > best_ts:
                best_id, best_ts = str(order_id), ts
        except Exception:
            continue
    return best_id


async def _broker_call_with_retry(coro_factory, trade_id: int, symbol: str, label: str, retries: int = 3,
                                   dedupe_check=None):
    """
    Calls an async broker coroutine with exponential-backoff retry.

    Parameters
    ----------
    coro_factory : callable → coroutine
        Zero-argument callable that returns a fresh coroutine on each attempt.
        Use a lambda so the coroutine is not started before this function runs.
        Example: lambda: broker.place_exit_order(...)
    trade_id     : int   — for log context
    symbol       : str   — for log context
    label        : str   — short description, e.g. "EXIT SL" or "EXIT TARGET"
    retries      : int   — total attempts (default 3)
    dedupe_check : optional callable → coroutine returning Optional[str]
        Called after a broker call raises and BEFORE retrying. If it returns
        an order_id, that is treated as success and no further attempt is
        made — see _exit_order_already_placed() for why it is conservative.

    Returns
    -------
    The return value of the broker call on success (or the dedupe_check's
    order_id, if it finds evidence a prior attempt already succeeded).

    Raises
    ------
    The last exception if all attempts fail and dedupe_check never matches.

    Retry schedule (delays BETWEEN attempts, in seconds):
      attempt 1 → attempt 2 : 0.20 s
      attempt 2 → attempt 3 : 0.50 s
    """
    _DELAYS = [0.20, 0.50]   # one delay between each consecutive attempt
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return await coro_factory()
        except Exception as exc:
            last_exc = exc
            if dedupe_check is not None:
                try:
                    existing_order_id = await dedupe_check()
                except Exception as dd_exc:
                    existing_order_id = None
                    logger.warning(
                        f"[{label}] {symbol} (trade {trade_id}) — dedupe check itself "
                        f"failed (non-fatal, proceeding as if not found): {dd_exc}"
                    )
                if existing_order_id:
                    logger.warning(
                        f"[{label}] {symbol} (trade {trade_id}) — broker call raised "
                        f"({exc}) but order {existing_order_id} matching this exit was "
                        f"already found on the broker's book. Treating as SUCCESS — "
                        f"NOT retrying (a retry here would duplicate a live order)."
                    )
                    return existing_order_id
            if attempt < retries:
                delay = _DELAYS[min(attempt - 1, len(_DELAYS) - 1)]
                logger.warning(
                    f"[{label}] {symbol} (trade {trade_id}) — broker call failed "
                    f"(attempt {attempt}/{retries}): {exc}. Retrying in {delay}s…"
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    f"[{label}] {symbol} (trade {trade_id}) — all {retries} attempts failed: {exc}"
                )
    raise last_exc


# ── Exit execution ────────────────────────────────────────────────────────────

# Post-order DB-bookkeeping failure guard.
#
# If a broker order succeeds but the DB bookkeeping after it fails (SQLite lock,
# a concurrent InvalidTransitionError, disk I/O), trade.status stays stale — for
# an exit, still MONITORING — so the DB double-check at the top of _fire_exit
# can't see the order and would fire a duplicate. This in-memory guard is an
# independent second line of defence: after a bookkeeping failure, further fire
# attempts for that trade are suppressed for a cooldown (whatever the DB says)
# while a human is alerted. The broker order already exists, so suppressing
# re-fire cannot leave the position unprotected; it prevents a duplicate.
_BOOKKEEPING_GUARD_COOLDOWN_S = 900  # 15 min — long enough for a human to see the alert
_bookkeeping_uncertain_until: dict = {}  # trade_id -> monotonic-ish time.time() deadline


def _bookkeeping_guard_active(trade_id: int) -> bool:
    deadline = _bookkeeping_uncertain_until.get(trade_id)
    return bool(deadline and time.time() < deadline)


def _set_bookkeeping_guard(trade_id: int) -> None:
    _bookkeeping_uncertain_until[trade_id] = time.time() + _BOOKKEEPING_GUARD_COOLDOWN_S


async def _persist_post_order_state(fn, *, attempts: int = 3, base_delay: float = 0.15):
    """
    Runs a synchronous DB-bookkeeping callable with a few short retries —
    covers transient SQLite lock contention, the most likely real-world
    cause of a DB write failing immediately after a successful broker call.
    Re-raises the last exception if every attempt fails; callers decide
    what "the DB write for an already-placed order never landed" means for
    their specific flow (see _fire_exit for the pattern).
    """
    last_exc = None
    for _attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if _attempt < attempts - 1:
                await asyncio.sleep(base_delay * (2 ** _attempt))
    raise last_exc


async def _settle_open_iceberg(trade, iceberg, reason: str) -> int:
    """Shared by _fire_exit and execute_manual_exit. Cancels the iceberg in the
    DB first (the executor skips non-ACTIVE rows), cancels any in-flight child
    order at the trade's own broker, sets trade.quantity to the quantity
    actually filled, and returns it — the only quantity that may be exited."""
    iceberg_id = iceberg.id
    filled = int(iceberg.quantity_filled or 0)
    logger.info(
        f"Trade {trade.id} has open iceberg {iceberg_id} (status={iceberg.status}, "
        f"{iceberg.legs_filled}/{iceberg.legs_total} chunks, qty_filled={filled}). "
        f"Cancelling iceberg before exit ({reason})."
    )
    update_iceberg_status(iceberg_id, "CANCELLED", error_reason=f"Cancelled by {reason}")
    app_state.iceberg_runtime.pop(iceberg_id, None)
    if iceberg.current_kite_order_id:
        try:
            _bn = getattr(trade, "broker", None) or app_state.active_broker_name
            _b = app_state.broker_registry.get(_bn, app_state.broker)
            await _b.cancel_order(iceberg.current_kite_order_id)
            logger.info(f"Cancelled iceberg child order {iceberg.current_kite_order_id}")
        except Exception as cancel_exc:
            logger.warning(
                f"Could not cancel iceberg child order "
                f"{iceberg.current_kite_order_id}: {cancel_exc}"
            )
    if filled > 0 and int(getattr(trade, "quantity", 0) or 0) != filled:
        update_trade_exits(trade.id, quantity=filled)
    log_event(trade.id, "ICEBERG_SETTLED_FOR_EXIT", {
        "iceberg_id": iceberg_id, "reason": reason, "quantity_filled": filled,
        "planned_quantity": iceberg.total_quantity, "previous_status": iceberg.status,
    })
    await broadcast({
        "type": "ICEBERG_UPDATE",
        "data": {"id": iceberg_id, "status": "CANCELLED",
                 "error_reason": f"Cancelled by {reason}"},
    })
    await broadcast_log(
        "ICEBERG_CANCELLED",
        f"Iceberg {iceberg.iceberg_ref} ({iceberg.tradingsymbol}) cancelled — "
        f"{reason}. Filled {filled}/{iceberg.total_quantity} shares; only those are exited.",
        level="WARNING",
    )
    return filled


def _tick_of(trade):
    """The trade's stored exchange tick, or None if unknown/invalid."""
    try:
        t = float(getattr(trade, "tick_size", None) or 0)
    except (TypeError, ValueError):
        return None
    return t if t > 0 else None


async def _fire_exit(trade, ltp: float, reason: str, transaction_type: str, recv_ts: float = 0.0, recv_perf: float = 0.0):
    """
    Fires a market exit order under the global execution lock.
    Double-checks trade status before acting to prevent duplicate exits.

    ICEBERG EMERGENCY EXIT:
    If a MONITORING trade has an active iceberg (entry was in progress via chunks),
    we must:
      1. Cancel the iceberg immediately (no more chunks should fire).
      2. Cancel any in-flight child order at the broker.
      3. Exit only the quantity already filled (iceberg.quantity_filled).
      4. If nothing filled yet, just cancel the iceberg and close the trade — no exit order.
    """
    async with app_state.rate_limiter.acquire(app_state.Priority.EMERGENCY):
        # Double-check: another coroutine may have already handled this
        fresh = get_trade_by_id(trade.id)
        if not fresh or fresh.status not in ("MONITORING", "PARTIAL_EXIT"):
            logger.debug(f"Trade {trade.id} already handled (status={fresh and fresh.status}). Skipping.")
            return
        if _bookkeeping_guard_active(trade.id):
            # A prior attempt placed a broker order but failed to record it, so
            # fresh.status is stale. Refuse to fire again until a human clears
            # it (see the bookkeeping guard above).
            logger.warning(
                f"Trade {trade.id}: skipping exit fire — a prior attempt's order "
                f"bookkeeping is unconfirmed. Verify manually (see TIF_CONVERT_FAILED-"
                f"style alert) before this guard expires."
            )
            return

        # Measure tick-to-trigger latency
        latency_ms = round((time.perf_counter() - recv_perf) * 1000, 2) if recv_perf else None
        if latency_ms is not None:
            logger.info(
                f"TRIGGER [{reason}] {trade.tradingsymbol} — LTP={ltp}, SL={trade.sl_price}, "
                f"Target={trade.target_price} | tick→trigger latency={latency_ms}ms"
            )
        else:
            logger.info(f"TRIGGER [{reason}] {trade.tradingsymbol} — LTP={ltp}, SL={trade.sl_price}, "
                        f"Target={trade.target_price}")

        # ── Iceberg emergency-exit check ──────────────────────────────────────
        # If SL/Target fires mid-iceberg, cancel the iceberg and exit only the
        # filled quantity. Applies to ANY open iceberg (ACTIVE / PAUSED / ERROR):
        # a paused one must not make this exit sell the PLANNED quantity.
        active_iceberg = get_open_iceberg_for_trade(trade.id)
        if active_iceberg:
            exit_qty = await _settle_open_iceberg(trade, active_iceberg, reason)
            # 3. If nothing was filled yet, just close the trade — no exit order needed
            if exit_qty <= 0:
                transition_trade_status(trade.id, reason)
                log_event(trade.id, reason, {
                    "ltp": ltp, "iceberg_cancelled": True,
                    "exit_qty": 0, "reason": "no_chunks_filled",
                })
                await broadcast({
                    "type": "TRADE_TRIGGERED",
                    "data": {"trade_id": trade.id, "symbol": trade.tradingsymbol,
                             "reason": reason, "ltp": ltp, "kite_order_id": None,
                             "note": "Iceberg cancelled — 0 qty filled, no exit order needed"},
                })
                await broadcast_log(
                    reason,
                    f"{trade.tradingsymbol}: {reason} — iceberg cancelled with 0 fills. No exit order.",
                    level="WARNING", trade_id=trade.id,
                )
                return
        else:
            # No active iceberg — normal single-order trade
            exit_qty = fresh.quantity

        # ── Fire exit order — route to trade's broker, not global active ────────
        _exit_broker_name = getattr(trade, "broker", None) or app_state.active_broker_name
        _exit_broker = app_state.broker_registry.get(_exit_broker_name, app_state.broker)
        logger.info(f"_fire_exit {trade.tradingsymbol}: using broker={_exit_broker_name}")

        exit_label = "EXIT SL" if reason == "SL_TRIGGERED" else "EXIT TARGET"
        # Captured BEFORE the first attempt so the dedupe check can tell an
        # order that pre-existed from one this retry loop just placed.
        _exit_attempt_started = _ist_now()
        try:
            kite_order_id = await _broker_call_with_retry(
                lambda: _exit_broker.place_exit_order(
                    tradingsymbol=trade.tradingsymbol,
                    exchange=trade.exchange,
                    transaction_type=transaction_type,
                    quantity=exit_qty,
                    product=trade.product,
                    order_type="MARKET_PROTECTION",
                    ltp=ltp,
                    tick_size=_tick_of(fresh),
                ),
                trade_id=trade.id,
                symbol=trade.tradingsymbol,
                label=exit_label,
                dedupe_check=lambda: _exit_order_already_placed(
                    _exit_broker, _exit_broker_name, trade.tradingsymbol,
                    trade.exchange, transaction_type, exit_qty, trade.product,
                    _exit_attempt_started,
                ),
            )

            # ── Persist order record + transition status ───────────────────
            # These two writes are what stop the trade being re-fired next tick.
            # Kept out of the broker-call try and retried (SQLite lock
            # contention), because if they still fail the order is live but the
            # terminal doesn't know it — which the top-level except below can't
            # tell apart from "the order never went through".
            try:
                def _persist():
                    create_order_record(
                        trade_id=trade.id,
                        order_type="EXIT_SL" if reason == "SL_TRIGGERED" else "EXIT_TARGET",
                        direction=transaction_type,
                        quantity=exit_qty,
                        order_variety="regular",
                        kite_order_id=kite_order_id,
                    )
                    transition_trade_status(trade.id, reason)
                await _persist_post_order_state(_persist)
            except Exception as _bk_exc:
                _set_bookkeeping_guard(trade.id)
                logger.error(
                    f"_fire_exit: broker order {kite_order_id} placed for trade "
                    f"{trade.id} ({trade.tradingsymbol}) but DB bookkeeping failed "
                    f"after retries: {_bk_exc}. Suppressing re-fire for "
                    f"{_BOOKKEEPING_GUARD_COOLDOWN_S}s — verify the order/position "
                    f"manually."
                )
                log_event(trade.id, "EXIT_BOOKKEEPING_FAILED", {
                    "kite_order_id": kite_order_id, "reason": reason,
                    "exit_qty": exit_qty, "error": str(_bk_exc),
                })
                await broadcast_log(
                    "EXIT_BOOKKEEPING_FAILED",
                    f"{trade.tradingsymbol}: {reason} order {kite_order_id} was placed "
                    f"at the broker, but the terminal failed to record it ({_bk_exc}). "
                    f"Re-fire is suppressed — verify manually.",
                    level="ERROR", trade_id=trade.id,
                )
                asyncio.create_task(telegram_alerts.alert_order_bookkeeping_failed(
                    symbol=trade.tradingsymbol, qty=exit_qty, order_id=str(kite_order_id),
                    context=reason, reason=str(_bk_exc),
                    trade_ref=trade.trade_ref, broker=getattr(trade, "broker", "zerodha") or "zerodha",
                ))
                return

            # ── Settlement-aware exit registry ─────────────────────────────
            # Record the terminal-originated exit so the drift watcher doesn't
            # treat the lingering CNC holding (until T+1) as a ghost, and
            # Reconcile doesn't re-import it.
            record_exit(
                tradingsymbol = trade.tradingsymbol,
                broker        = getattr(trade, "broker", "zerodha") or "zerodha",
                product       = trade.product,
                quantity      = int(exit_qty or 0),
                source        = reason,                # SL_TRIGGERED | TARGET_TRIGGERED
                trade_id      = trade.id,
                trade_ref     = trade.trade_ref,
            )

            # Log event (include tick-to-trigger latency for performance analysis)
            log_event(trade.id, reason, {
                "ltp": ltp,
                "kite_order_id": kite_order_id,
                "exit_qty": exit_qty,
                "sl_price": trade.sl_price,
                "target_price": trade.target_price,
                "iceberg_exit": active_iceberg is not None,
                "latency_ms": latency_ms,
            })

            # ── Slippage alert ────────────────────────────────────────────────
            # Informational only (the exit is already placed): when LTP at
            # trigger gapped past SL/target by more than SLIPPAGE_ALERT_PCT %,
            # log SLIPPAGE_ALERT and broadcast a warning.
            _slip_threshold = settings.SLIPPAGE_ALERT_PCT
            if _slip_threshold > 0 and reason in ("SL_TRIGGERED", "TARGET_TRIGGERED"):
                _expected_px = trade.sl_price if reason == "SL_TRIGGERED" else trade.target_price
                if _expected_px:
                    _d_exp = _to_d(_expected_px)
                    if _d_exp > 0:
                        _d_ltp = _to_d(ltp)
                        _slip_pct = float(
                            abs(_d_ltp - _d_exp) / _d_exp * 100
                        )
                        if _slip_pct > _slip_threshold:
                            _slip_direction = "gap-through" if (
                                (reason == "SL_TRIGGERED" and trade.direction == "BUY" and ltp < _expected_px) or
                                (reason == "SL_TRIGGERED" and trade.direction == "SELL" and ltp > _expected_px) or
                                (reason == "TARGET_TRIGGERED" and trade.direction == "BUY" and ltp > _expected_px) or
                                (reason == "TARGET_TRIGGERED" and trade.direction == "SELL" and ltp < _expected_px)
                            ) else "adverse-fill"
                            log_event(trade.id, "SLIPPAGE_ALERT", {
                                "reason": reason,
                                "expected_price": _expected_px,
                                "trigger_ltp": ltp,
                                "slippage_pct": round(_slip_pct, 3),
                                "threshold_pct": _slip_threshold,
                                "type": _slip_direction,
                            })
                            asyncio.create_task(broadcast_log(
                                "SLIPPAGE_ALERT",
                                f"⚠ {trade.tradingsymbol}: {reason} slippage "
                                f"{_slip_pct:.2f}% ({_slip_direction}) — "
                                f"expected ₹{_expected_px}, triggered at ₹{ltp}",
                                level="WARNING",
                                trade_id=trade.id,
                            ))

            # Notify frontend
            await broadcast({
                "type": "TRADE_TRIGGERED",
                "data": {
                    "trade_id": trade.id,
                    "symbol":   trade.tradingsymbol,
                    "reason":   reason,
                    "ltp":      ltp,
                    "kite_order_id": kite_order_id,
                },
            })
            exit_note = f" (iceberg partial: {exit_qty} of {trade.quantity})" if active_iceberg else ""
            await broadcast_log(
                reason,
                f"{trade.tradingsymbol}: {reason} at ₹{ltp} → EXIT {exit_qty} shares{exit_note} → {kite_order_id}",
                level="WARNING",
                trade_id=trade.id,
            )

            # Telegram alert (fire-and-forget, after order is safely placed)
            pnl = None
            if trade.entry_price and exit_qty:
                # ── Decimal P&L to eliminate float accumulation ───────────────
                d_ltp   = _to_d(ltp)
                d_entry = _to_d(trade.entry_price)
                d_qty   = _to_d(exit_qty)
                if trade.direction == "BUY":
                    d_pnl = (d_ltp - d_entry) * d_qty
                else:
                    d_pnl = (d_entry - d_ltp) * d_qty
                pnl = float(d_pnl.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

            # ── Circuit breaker day P&L ───────────────────────────────────────
            # Not booked here at the TRIGGER price: day P&L is derived from
            # FILLED exit orders (order_sync -> app_state.refresh_day_pnl), so a
            # rejected/cancelled exit never counts. `pnl` is only the estimate
            # shown in the Telegram alert.

            # Compute and persist R-multiple before alerting
            r_mult = compute_and_store_r_multiple(trade.id, ltp)

            trade_broker = getattr(trade, "broker", "zerodha") or "zerodha"
            if reason == "TARGET_TRIGGERED":
                asyncio.create_task(telegram_alerts.alert_target_hit(
                    symbol=trade.tradingsymbol, qty=exit_qty,
                    entry=trade.entry_price or 0, ltp=ltp,
                    pnl=pnl, trade_ref=trade.trade_ref, r_multiple=r_mult,
                    broker=trade_broker,
                ))
            elif reason == "SL_TRIGGERED":
                asyncio.create_task(telegram_alerts.alert_sl_hit(
                    symbol=trade.tradingsymbol, qty=exit_qty,
                    entry=trade.entry_price or 0, ltp=ltp,
                    pnl=pnl, trade_ref=trade.trade_ref, r_multiple=r_mult,
                    broker=trade_broker,
                ))

        except Exception as exc:
            # All 3 retry attempts failed — position still open, needs user action.
            logger.error(f"_fire_exit FINAL FAILURE for trade {trade.id} after retries: {exc}")
            log_event(trade.id, "ORDER_ERROR", {
                "error": str(exc), "reason": reason, "ltp": ltp, "retries_exhausted": True,
            })
            await broadcast_log(
                "ORDER_ERROR",
                f"{trade.tradingsymbol}: EXIT failed after 3 attempts — {exc}. Position still open.",
                level="ERROR",
                trade_id=trade.id,
            )
            # Fire Telegram so the trader knows immediately — they must act manually.
            asyncio.create_task(telegram_alerts.send(
                f"🚨 <b>EXIT ORDER FAILED</b> — {trade.tradingsymbol}\n"
                f"Reason: <code>{reason}</code>  LTP: <b>₹{ltp}</b>\n"
                f"3 broker attempts exhausted. <b>Position still open — manual action required.</b>\n"
                f"Error: <code>{exc}</code>"
            ))


# ── Synthetic limit entry logic ───────────────────────────────────────────────
# Canonical implementation is utils.is_market_open(); alias kept for call-sites.
from utils import is_market_open as _is_market_open


async def _evaluate_entry_trade(trade, ltp: float, recv_ts: float = 0.0, recv_perf: float = 0.0):
    """
    For WAITING_ENTRY trades: fire the broker order when LTP reaches
    the stored entry_price (the user's trigger price).

    Trigger direction is determined ONCE at order-creation time by comparing
    the trigger price against the live LTP at that moment, and stored in
    entry_trigger_direction:

      "ABOVE" — trigger was set above market price at order time.
                Fire when LTP RISES to or past the trigger (breakout).
                Example: stock at ₹1400, trigger at ₹1500 → enter on breakout.

      "BELOW" — trigger was set below market price at order time.
                Fire when LTP FALLS to or below the trigger (dip/pullback).
                Example: stock at ₹1500, trigger at ₹1411 → enter on dip.

    Legacy fallback (trades created before this field existed): use the old
    logic based on trade.direction so old rows keep working.
    """
    if trade.entry_price is None:
        return

    # Never fire trigger orders outside market hours (pre-open, post-close, weekends).
    # Ticks arrive from 09:00 pre-open auction — wait until 09:15 regular session.
    if not _is_market_open():
        return

    trigger_dir = getattr(trade, "entry_trigger_direction", None)

    if trigger_dir == "ABOVE":
        triggered = ltp >= trade.entry_price
    elif trigger_dir == "BELOW":
        triggered = ltp <= trade.entry_price
    elif trigger_dir == "EXACT":
        # Fire only when LTP is within ±0.01 of the trigger (sub-tick tolerance for float safety).
        # NSE tick size is 0.05, so ±0.01 means "strictly at this price tick and no other".
        triggered = abs(ltp - trade.entry_price) <= 0.01
    else:
        # Legacy fallback for trades without entry_trigger_direction stored
        if trade.direction == "BUY":
            triggered = ltp <= trade.entry_price
        else:
            triggered = ltp >= trade.entry_price

    if triggered:
        await _fire_entry(trade, ltp, recv_ts, recv_perf)


async def _fire_entry(trade, ltp: float, recv_ts: float = 0.0, recv_perf: float = 0.0):
    """
    Places the actual broker order once the WAITING_ENTRY condition is met.
    Transitions trade status to MONITORING so the SL/Target engine takes over.

    ICEBERG HANDOFF:
    If the Trade has iceberg_chunk_size set, instead of placing a single broker
    order we create an IcebergOrder linked to this trade (trade_id FK) and let
    iceberg_executor.py handle the sequential chunk placement.
    The trigger has already fired here — iceberg_executor is a dumb executor,
    it never checks trigger conditions on its own.
    """
    # ── Circuit breaker gate ──────────────────────────────────────────────────
    # Check BEFORE acquiring the rate limiter so blocked entries don't consume
    # a token slot and delay genuine emergency exits behind them.
    if app_state.circuit_breaker_tripped:
        logger.warning(
            f"CIRCUIT BREAKER: blocked entry for {trade.tradingsymbol} [{trade.trade_ref}] "
            f"— day P&L ₹{app_state.day_realized_pnl:+.2f} at/below limit "
            f"₹{app_state.circuit_breaker_limit:+.2f}"
        )
        log_event(trade.id, "ENTRY_BLOCKED_CIRCUIT_BREAKER", {
            "symbol": trade.tradingsymbol,
            "day_pnl": app_state.day_realized_pnl,
            "limit": app_state.circuit_breaker_limit,
        })
        from broadcaster import broadcast_log as _bl
        import asyncio as _asyncio
        _asyncio.create_task(_bl(
            "CIRCUIT_BREAKER",
            f"Entry BLOCKED: {trade.tradingsymbol} — circuit breaker active "
            f"(day P&L ₹{app_state.day_realized_pnl:+.2f}, limit ₹{app_state.circuit_breaker_limit:+.2f})",
            level="WARNING", trade_id=trade.id,
        ))
        return

    async with app_state.rate_limiter.acquire(app_state.Priority.OVERRIDE):
        # Double-check: another coroutine might have already handled this
        fresh = get_trade_by_id(trade.id)
        if not fresh or fresh.status != "WAITING_ENTRY":
            return

        # Measure tick-to-trigger latency
        latency_ms = round((time.perf_counter() - recv_perf) * 1000, 2) if recv_perf else None
        if latency_ms is not None:
            logger.info(
                f"ENTRY TRIGGERED {trade.tradingsymbol} — limit=₹{trade.entry_price}, LTP=₹{ltp} "
                f"| tick→trigger latency={latency_ms}ms"
            )
        else:
            logger.info(f"ENTRY TRIGGERED {trade.tradingsymbol} — limit=₹{trade.entry_price}, LTP=₹{ltp}")

        # ── Determine order type and price ────────────────────────────────────
        # Same logic for a single order or an iceberg. Contract set at trade
        # creation (routers/trades.py):
        #   LIMIT             → broker_limit_price = trigger price (always set)
        #   MARKET_PROTECTION → broker_limit_price = NULL
        # The user's order type is honoured for every trigger direction:
        #   LIMIT             → LIMIT at broker_limit_price
        #   MARKET_PROTECTION → LIMIT at LTP ± pct% (broker MPP)
        trigger_dir = getattr(trade, "entry_trigger_direction", None)
        direction   = trade.direction  # "BUY" or "SELL"

        # Tick size stored at trade creation; default 0.05 for old rows.
        _tick = float(getattr(trade, "tick_size", None) or 0.05)

        if bool(getattr(trade, "broker_limit_price", None)):
            # LIMIT: round to a valid tick — the broker rejects non-multiples.
            fire_order_type = "LIMIT"
            fire_price      = _round_to_tick(trade.broker_limit_price, _tick)
            fire_ltp        = None
        else:
            # MARKET_PROTECTION: fire at LTP ± protection% regardless of direction.
            fire_order_type = "MARKET_PROTECTION"
            fire_price      = None
            fire_ltp        = ltp

        # ── Set intermediate status before placing the order ─────────────────
        #
        # Single order (LIMIT, or MARKET/MPP) → ORDER_PLACED.
        #   A LIMIT may sit unfilled for a long time, and MARKET/MPP is sent as a
        #   marketable LIMIT (Dhan always routes "MARKET" as a protection LIMIT;
        #   Zerodha's band can miss in a fast market), so neither is guaranteed
        #   to fill instantly. SL/Target must not run until order sync confirms
        #   ENTRY → COMPLETE, writes the real fill price and promotes the trade
        #   to MONITORING (the _evaluate_trade() guard skips ORDER_PLACED).
        #   This avoids a phantom Active position for a still-pending order.
        #
        # ICEBERG MARKET/MPP → MONITORING immediately: its executor manages
        # incremental chunk fills against a live position.
        _is_iceberg = bool(getattr(fresh, "iceberg_chunk_size", None))
        if fire_order_type == "LIMIT" or not _is_iceberg:
            # entry_price stays the trigger price; order sync sets the real fill
            # price when ENTRY → COMPLETE.
            transition_trade_status(trade.id, "ORDER_PLACED")
        else:
            # WAITING_ENTRY → MONITORING (ICEBERG MARKET/MARKET_PROTECTION only)
            transition_trade_status(trade.id, "MONITORING")
            update_entry_price(trade.id, ltp)   # placeholder; corrected by order sync on fill

        try:
            chunk_size = getattr(fresh, "iceberg_chunk_size", None)

            # ── ICEBERG PATH ─────────────────────────────────────────────────
            if chunk_size:
                interval_secs = getattr(fresh, "iceberg_interval_secs", None) or 0
                iceberg = create_iceberg(
                    tradingsymbol    = trade.tradingsymbol,
                    exchange         = trade.exchange,
                    product          = trade.product,
                    direction        = trade.direction,
                    total_quantity   = trade.quantity,
                    chunk_size       = chunk_size,
                    order_type       = fire_order_type,
                    price            = fire_price,
                    interval_seconds = interval_secs,
                    instrument_token = trade.instrument_token,
                    trade_id         = trade.id,
                    # No trigger_price — trigger already fired via WAITING_ENTRY
                )

                log_event(trade.id, "ENTRY_TRIGGERED_ICEBERG", {
                    "trigger_price": trade.entry_price,
                    "ltp":           ltp,
                    "iceberg_id":    iceberg.id,
                    "chunk_size":    chunk_size,
                    "legs_total":    iceberg.legs_total,
                    "order_type":    fire_order_type,
                    "fire_price":    fire_price,
                    "trigger_dir":   trigger_dir,
                    "latency_ms":    latency_ms,
                })
                await broadcast({
                    "type": "ENTRY_TRIGGERED",
                    "data": {
                        "trade_id":    trade.id,
                        "symbol":      trade.tradingsymbol,
                        "limit_price": trade.entry_price,
                        "ltp":         ltp,
                        "iceberg_id":  iceberg.id,
                        "iceberg_ref": iceberg.iceberg_ref,
                        "legs_total":  iceberg.legs_total,
                    },
                })
                await broadcast_log(
                    "ENTRY_TRIGGERED",
                    f"{trade.tradingsymbol}: Trigger hit at ₹{ltp} → ICEBERG {iceberg.iceberg_ref} "
                    f"started ({iceberg.legs_total} chunks of {chunk_size} [{fire_order_type}])",
                    level="INFO",
                    trade_id=trade.id,
                )
                asyncio.create_task(telegram_alerts.alert_entry_triggered(
                    symbol=trade.tradingsymbol,
                    direction=trade.direction,
                    qty=trade.quantity,
                    trigger=trade.entry_price,
                    ltp=ltp,
                    order_id=f"ICEBERG-{iceberg.iceberg_ref}",
                    trade_ref=trade.trade_ref,
                    broker=getattr(trade, "broker", "zerodha") or "zerodha",
                ))
                return

            # ── SINGLE-ORDER PATH ────────────────────────────────────────────
            # Route via the trade's own broker, never the global active broker
            # (the user may have switched it since placing this trade).
            _fire_broker_name = getattr(trade, "broker", None) or app_state.active_broker_name
            _fire_broker = app_state.broker_registry.get(_fire_broker_name, app_state.broker)
            logger.info(f"_fire_entry {trade.tradingsymbol}: using broker={_fire_broker_name}")
            kite_order_id = await _fire_broker.place_entry_order(
                tradingsymbol=trade.tradingsymbol,
                exchange=trade.exchange,
                transaction_type=trade.direction,
                quantity=trade.quantity,
                product=trade.product,
                order_type=fire_order_type,
                price=fire_price,
                ltp=fire_ltp,
            )

            # The broker order is live, so this write must not fall into the
            # outer except (which would mark ORDER_ERROR and leave a live order
            # with no order_record row — invisible to TIF, order sync and, once
            # filled, SL/Target: an unmonitored naked position). Same retry +
            # bookkeeping-guard + loud-alert pattern as _fire_exit.
            try:
                def _persist():
                    return create_order_record(
                        trade_id=trade.id,
                        order_type="ENTRY",
                        direction=trade.direction,
                        quantity=trade.quantity,
                        order_variety="regular",
                        kite_order_id=kite_order_id,
                    )
                order_record_id = await _persist_post_order_state(_persist)
            except Exception as _bk_exc:
                _set_bookkeeping_guard(trade.id)
                logger.error(
                    f"_fire_entry: broker order {kite_order_id} placed for trade "
                    f"{trade.id} ({trade.tradingsymbol}) but DB bookkeeping failed "
                    f"after retries: {_bk_exc}. The order is live at the broker but "
                    f"has no order record — TIF scheduling and order-sync "
                    f"reconciliation cannot see it. Verify manually."
                )
                log_event(trade.id, "ENTRY_BOOKKEEPING_FAILED", {
                    "kite_order_id": kite_order_id,
                    "quantity": trade.quantity,
                    "error": str(_bk_exc),
                })
                await broadcast_log(
                    "ENTRY_BOOKKEEPING_FAILED",
                    f"{trade.tradingsymbol}: ENTRY order {kite_order_id} was placed "
                    f"at the broker, but the terminal failed to record it "
                    f"({_bk_exc}). Verify manually — TIF and order-sync cannot "
                    f"track this order yet.",
                    level="ERROR", trade_id=trade.id,
                )
                asyncio.create_task(telegram_alerts.alert_order_bookkeeping_failed(
                    symbol=trade.tradingsymbol, qty=trade.quantity,
                    order_id=str(kite_order_id), context="ENTRY", reason=str(_bk_exc),
                    trade_ref=trade.trade_ref,
                    broker=getattr(trade, "broker", "zerodha") or "zerodha",
                ))
                return

            # ── TIF scheduling (starts NOW — broker order just placed) ────────
            # Started only now, once the order is live at the broker.
            tif_secs = getattr(fresh, "tif_seconds", None)
            if tif_secs and tif_secs > 0:
                tif_fallback = getattr(fresh, "tif_fallback", None) or "CANCEL"
                expiry_dt  = _dt.datetime.now() + _dt.timedelta(seconds=tif_secs)
                expiry_iso = expiry_dt.isoformat()
                tif_job_id = create_tif_job(order_record_id, expiry_iso, tif_fallback)
                asyncio.get_running_loop().call_later(
                    tif_secs,
                    lambda jid=tif_job_id, oid=order_record_id, fa=tif_fallback:
                        asyncio.create_task(_schedule_tif(jid, oid, fa))
                )
                logger.info(
                    f"TIF armed for {trade.tradingsymbol}: {tif_secs}s → "
                    f"{tif_fallback} (job #{tif_job_id}, order #{order_record_id})"
                )

            log_event(trade.id, "ENTRY_TRIGGERED", {
                "trigger_price":   trade.entry_price,
                "ltp":             ltp,
                "fire_order_type": fire_order_type,
                "fire_price":      fire_price,
                "trigger_dir":     trigger_dir,
                "kite_order_id":   kite_order_id,
                "latency_ms":      latency_ms,
            })
            await broadcast({
                "type": "ENTRY_TRIGGERED",
                "data": {
                    "trade_id":    trade.id,
                    "symbol":      trade.tradingsymbol,
                    "limit_price": trade.entry_price,
                    "ltp":         ltp,
                    "kite_order_id": kite_order_id,
                },
            })
            await broadcast_log(
                "ENTRY_TRIGGERED",
                f"{trade.tradingsymbol}: Limit entry hit at ₹{ltp} (trigger ₹{trade.entry_price}) → order {kite_order_id}",
                level="INFO",
                trade_id=trade.id,
            )

            asyncio.create_task(telegram_alerts.alert_entry_triggered(
                symbol=trade.tradingsymbol,
                direction=trade.direction,
                qty=trade.quantity,
                trigger=trade.entry_price,
                ltp=ltp,
                order_id=kite_order_id,
                trade_ref=trade.trade_ref,
                broker=getattr(trade, "broker", "zerodha") or "zerodha",
            ))

        except Exception as exc:
            logger.error(f"Entry fire failed for trade {trade.id}: {exc}")
            # CRITICAL: move to ORDER_ERROR so the tick handler doesn't retry on
            # every tick. ORDER_PLACED and MONITORING both allow → ORDER_ERROR.
            transition_trade_status(trade.id, "ORDER_ERROR")
            log_event(trade.id, "ORDER_ERROR", {"error": str(exc), "ltp": ltp})
            await broadcast_log(
                "ORDER_ERROR",
                f"{trade.tradingsymbol}: ENTRY order failed — {exc}",
                level="ERROR",
                trade_id=trade.id,
            )


# ── Manual exit (called by command_worker) ────────────────────────────────────

async def execute_manual_exit(
    trade_id: int,
    quantity: int = None,
    reason: str = "MANUALLY_EXITED",
    order_type: str = "MARKET_PROTECTION",
    price: float = None,
    priority: int = None,   # defaults to Priority.OVERRIDE; pass Priority.EMERGENCY for PANIC_EXIT
):
    """
    Fires an exit order for a manual override (Force Exit, Panic Exit, Partial Exit).
    order_type: "MARKET_PROTECTION" (default) or "LIMIT" (requires price).
    priority: rate-limiter priority. Use Priority.EMERGENCY for PANIC_EXIT so it
              preempts queued iceberg chunks and other OVERRIDE operations.
              Defaults to Priority.OVERRIDE for Force Exit and Partial Exit.
    """
    _priority = priority if priority is not None else app_state.Priority.OVERRIDE
    async with app_state.rate_limiter.acquire(_priority):
        trade = get_trade_by_id(trade_id)
        if not trade or trade.status not in ("MONITORING", "PARTIAL_EXIT"):
            return {"error": "Trade not in MONITORING/PARTIAL_EXIT state"}

        exit_qty = quantity or trade.quantity
        tx_type  = "SELL" if trade.direction == "BUY" else "BUY"

        # Settle any open iceberg first: never exit more than actually filled,
        # and don't leave it buying onto a closed trade.
        _open_ig = get_open_iceberg_for_trade(trade.id)
        if _open_ig:
            _filled = await _settle_open_iceberg(trade, _open_ig, reason)
            if _filled <= 0:
                transition_trade_status(trade.id, "MANUALLY_EXITED")
                log_event(trade.id, reason, {"iceberg_cancelled": True, "exit_qty": 0,
                                             "reason": "no_chunks_filled"})
                await broadcast_log(
                    reason,
                    f"{trade.tradingsymbol}: exit — iceberg cancelled with 0 fills. No exit order.",
                    level="WARNING", trade_id=trade.id,
                )
                return {"status": "closed_no_fill", "exit_qty": 0}
            exit_qty = min(int(quantity or _filled), _filled)
            trade = get_trade_by_id(trade.id)   # quantity now == filled
        # Broker-scoped LTP (never a raw latest_ticks read: a Dhan trade could
        # get an unrelated Zerodha price on a token collision, corrupting the
        # market-protection band). Defaults to 0 on a miss or isolation error.
        try:
            ltp = app_state.ltp_for_trade(token_for(trade.instrument_token, trade.broker)) or 0
        except BrokerIsolationError:
            ltp = 0

        _manual_broker_name = getattr(trade, "broker", None) or app_state.active_broker_name
        _manual_broker = app_state.broker_registry.get(_manual_broker_name, app_state.broker)
        logger.info(f"execute_manual_exit {trade.tradingsymbol}: using broker={_manual_broker_name}")
        try:
            kite_order_id = await _manual_broker.place_exit_order(
                tradingsymbol=trade.tradingsymbol,
                exchange=trade.exchange,
                transaction_type=tx_type,
                quantity=exit_qty,
                product=trade.product,
                order_type=order_type,
                price=price if order_type == "LIMIT" else None,
                ltp=ltp if ltp and order_type != "LIMIT" else None,
                tick_size=_tick_of(trade),
            )

            # The exit order is placed, so these writes must not fall into the
            # outer except. A failed write is "succeeded exit the terminal didn't
            # record" (do NOT retry — a second exit would hit a flat position),
            # not "failed exit"; and for a partial exit it would leave the full
            # original quantity showing. Same retry + bookkeeping-guard +
            # loud-alert pattern as _fire_exit.
            try:
                def _persist():
                    create_order_record(
                        trade_id=trade.id,
                        order_type="EXIT_MANUAL" if reason == "MANUALLY_EXITED" else "PARTIAL_EXIT",
                        direction=tx_type,
                        quantity=exit_qty,
                        order_variety="regular",
                        # Record a user-chosen LIMIT price so the exit chaser never
                        # re-prices a deliberate limit exit.
                        price=price if order_type == "LIMIT" else None,
                        kite_order_id=kite_order_id,
                    )
                    # Status depends only on whether the exit covers the whole
                    # position, NOT the caller's `reason` (command_worker passes
                    # "PARTIAL_EXIT" for every Partial Exit, which would leave a
                    # fully-exited trade stuck as PARTIAL_EXIT with quantity=0).
                    _status = "MANUALLY_EXITED" if exit_qty >= trade.quantity else "PARTIAL_EXIT"
                    # MONITORING → MANUALLY_EXITED / PARTIAL_EXIT
                    # PARTIAL_EXIT → MANUALLY_EXITED / PARTIAL_EXIT
                    transition_trade_status(trade.id, _status)
                    # ── Optimistic quantity update for partial exits ─────────
                    # Reduce trade.quantity now so Monitor shows the remainder
                    # without waiting for the fill (full exits close the trade).
                    if _status == "PARTIAL_EXIT":
                        _remaining_qty = trade.quantity - exit_qty
                        update_trade_exits(trade.id, quantity=max(0, _remaining_qty))
                    return _status
                new_status = await _persist_post_order_state(_persist)
            except Exception as _bk_exc:
                _set_bookkeeping_guard(trade.id)
                logger.error(
                    f"execute_manual_exit: broker order {kite_order_id} placed "
                    f"for trade {trade.id} ({trade.tradingsymbol}) but DB "
                    f"bookkeeping failed after retries: {_bk_exc}. The exit is "
                    f"real and live at the broker — do NOT re-fire Force/Panic "
                    f"Exit on this trade until verified manually, it may already "
                    f"be flat."
                )
                log_event(trade.id, "EXIT_BOOKKEEPING_FAILED", {
                    "kite_order_id": kite_order_id, "reason": reason,
                    "exit_qty": exit_qty, "error": str(_bk_exc),
                })
                await broadcast_log(
                    "EXIT_BOOKKEEPING_FAILED",
                    f"{trade.tradingsymbol}: manual exit order {kite_order_id} "
                    f"was placed at the broker, but the terminal failed to "
                    f"record it ({_bk_exc}). Trade status was left unchanged — "
                    f"the exit is real. Verify manually before retrying.",
                    level="ERROR", trade_id=trade.id,
                )
                asyncio.create_task(telegram_alerts.alert_order_bookkeeping_failed(
                    symbol=trade.tradingsymbol, qty=exit_qty,
                    order_id=str(kite_order_id), context=reason, reason=str(_bk_exc),
                    trade_ref=trade.trade_ref,
                    broker=getattr(trade, "broker", "zerodha") or "zerodha",
                ))
                return {"error": f"order placed but bookkeeping failed: {_bk_exc}",
                        "kite_order_id": kite_order_id}

            # ── Settlement-aware exit registry ─────────────────────────────
            # Record full and partial exits so the drift watcher suppresses ghost
            # alerts and Reconcile won't re-import during CNC T+1 settlement.
            # For partials the suppression covers exit_qty only.
            record_exit(
                tradingsymbol = trade.tradingsymbol,
                broker        = getattr(trade, "broker", "zerodha") or "zerodha",
                product       = trade.product,
                quantity      = int(exit_qty or 0),
                source        = new_status,            # MANUALLY_EXITED | PARTIAL_EXIT
                trade_id      = trade.id,
                trade_ref     = trade.trade_ref,
            )
            exec_price = price if order_type == "LIMIT" else ltp

            # ── Circuit-breaker day P&L ───────────────────────────────────
            # Counted when the order FILLS (order_sync -> app_state.refresh_day_pnl).

            log_event(trade.id, reason, {"exit_qty": exit_qty, "ltp": exec_price, "order_type": order_type, "kite_order_id": kite_order_id})

            # Compute R-multiple for full exits (partial exits don't close the trade)
            r_mult = None
            if new_status == "MANUALLY_EXITED" and exec_price:
                r_mult = compute_and_store_r_multiple(trade.id, exec_price)

            await broadcast({
                "type": "TRADE_TRIGGERED",
                "data": {
                    "trade_id": trade.id,
                    "symbol":   trade.tradingsymbol,
                    "reason":   reason,
                    "ltp":      exec_price,
                    "kite_order_id": kite_order_id,
                },
            })
            await broadcast_log(
                reason,
                f"{trade.tradingsymbol}: Exit {exit_qty} shares @ ₹{exec_price} [{order_type}] → {kite_order_id}",
                level="WARNING",
            )

            asyncio.create_task(telegram_alerts.alert_manual_exit(
                symbol=trade.tradingsymbol, qty=exit_qty,
                ltp=exec_price, trade_ref=trade.trade_ref, r_multiple=r_mult,
                broker=getattr(trade, "broker", "zerodha") or "zerodha",
            ))

            return {"kite_order_id": kite_order_id}

        except Exception as exc:
            logger.error(f"Manual exit failed for trade {trade_id}: {exc}")
            log_event(trade_id, "ORDER_ERROR", {"error": str(exc)})
            # A failed full exit (FORCE_EXIT / PANIC_EXIT) means the position
            # couldn't be closed: mark ORDER_ERROR so the card turns red and the
            # user stops retrying on a ghost. Partial exits are NOT escalated —
            # the position is live and SL/Target must keep protecting it.
            if reason == "MANUALLY_EXITED":
                transition_trade_status(trade_id, "ORDER_ERROR")
            await broadcast_log(
                "ORDER_ERROR",
                f"Exit failed for trade #{trade_id}: {exc}",
                level="ERROR",
                trade_id=trade_id,
            )
            return {"error": str(exc)}


async def execute_partial_buy(
    trade_id: int,
    quantity: int,
    order_type: str = "MARKET_PROTECTION",
    price: float = None,
):
    """
    Adds to an existing MONITORING position by placing an additional BUY order.
    Updates the trade's quantity and blended average price on success.
    """
    async with app_state.rate_limiter.acquire(app_state.Priority.OVERRIDE):
        trade = get_trade_by_id(trade_id)
        if not trade or trade.status not in ("MONITORING", "PARTIAL_EXIT"):
            return {"error": "Trade not in MONITORING/PARTIAL_EXIT state"}

        # Adding to a position IS new exposure: same circuit breaker and
        # fat-finger caps as a new entry. The HTTP endpoint checks first for a
        # synchronous error; this is the backstop for other command-queue callers.
        try:
            import risk_checks
            _ref = price
            if not _ref:
                try:
                    _ref = app_state.ltp_for_trade(token_for(trade.instrument_token, trade.broker))
                except BrokerIsolationError:
                    _ref = None
            risk_checks.check_new_exposure(trade.tradingsymbol, quantity, _ref)
        except Exception as _risk_exc:
            _detail = getattr(_risk_exc, "detail", str(_risk_exc))
            log_event(trade.id, "PARTIAL_BUY_BLOCKED", {"add_qty": quantity, "reason": _detail})
            await broadcast_log("PARTIAL_BUY_BLOCKED",
                                f"{trade.tradingsymbol}: add {quantity} blocked — {_detail}",
                                level="WARNING", trade_id=trade.id)
            return {"error": _detail}

        # Broker-scoped LTP — see execute_manual_exit() above.
        try:
            ltp = app_state.ltp_for_trade(token_for(trade.instrument_token, trade.broker)) or 0
        except BrokerIsolationError:
            ltp = 0

        _pbuy_broker_name = getattr(trade, "broker", None) or app_state.active_broker_name
        _pbuy_broker = app_state.broker_registry.get(_pbuy_broker_name, app_state.broker)
        logger.info(f"execute_partial_buy {trade.tradingsymbol}: using broker={_pbuy_broker_name}")
        try:
            kite_order_id = await _pbuy_broker.place_entry_order(
                tradingsymbol=trade.tradingsymbol,
                exchange=trade.exchange,
                transaction_type=trade.direction,   # same direction as original trade
                quantity=quantity,
                product=trade.product,
                order_type=order_type,
                price=price if order_type == "LIMIT" else None,
                ltp=ltp if ltp and order_type != "LIMIT" else None,
            )

            # Blend average price and update quantity optimistically (Decimal for accuracy)
            fill_px  = price if order_type == "LIMIT" else (ltp or trade.entry_price)
            new_qty  = trade.quantity + quantity
            d_new_avg = (
                (_to_d(trade.entry_price) * _to_d(trade.quantity)) +
                (_to_d(fill_px) * _to_d(quantity))
            ) / _to_d(new_qty)
            new_avg  = float(d_new_avg.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

            # If these writes fail after the BUY succeeded, the added shares would
            # be untracked and unprotected (quantity still the old size). Retry
            # (SQLite lock), and alert loudly rather than report success.
            try:
                def _persist():
                    create_order_record(
                        trade_id=trade.id,
                        order_type="PARTIAL_BUY",
                        direction=trade.direction,
                        quantity=quantity,
                        order_variety="regular",
                        # Price the optimistic average was blended at, so order_sync
                        # can reverse it EXACTLY if the add is rejected/cancelled.
                        price=float(fill_px) if fill_px else None,
                        kite_order_id=kite_order_id,
                    )
                    update_trade_exits(trade.id, quantity=new_qty, entry_price=new_avg)
                await _persist_post_order_state(_persist)
            except Exception as _bk_exc:
                logger.error(
                    f"execute_partial_buy: broker order {kite_order_id} placed "
                    f"({quantity} {trade.tradingsymbol}) but DB bookkeeping failed "
                    f"after retries: {_bk_exc}. trade.quantity was NOT updated — "
                    f"the added shares are unprotected by SL/Target until fixed."
                )
                log_event(trade.id, "PARTIAL_BUY_BOOKKEEPING_FAILED", {
                    "kite_order_id": kite_order_id, "add_qty": quantity,
                    "intended_new_qty": new_qty, "error": str(_bk_exc),
                })
                await broadcast_log(
                    "PARTIAL_BUY_BOOKKEEPING_FAILED",
                    f"{trade.tradingsymbol}: bought {quantity} more @ ₹{fill_px} "
                    f"(order {kite_order_id}) but the terminal failed to record it "
                    f"({_bk_exc}). These shares are UNPROTECTED — verify manually.",
                    level="ERROR", trade_id=trade.id,
                )
                asyncio.create_task(telegram_alerts.alert_order_bookkeeping_failed(
                    symbol=trade.tradingsymbol, qty=quantity, order_id=str(kite_order_id),
                    context="PARTIAL_BUY (shares now unprotected by SL/Target)",
                    reason=str(_bk_exc), trade_ref=trade.trade_ref,
                    broker=getattr(trade, "broker", "zerodha") or "zerodha",
                ))
                return {"kite_order_id": kite_order_id, "warning": "bookkeeping_failed"}

            log_event(trade.id, "PARTIAL_BUY", {
                "add_qty": quantity, "ltp": fill_px,
                "new_qty": new_qty, "new_avg": new_avg,
                "order_type": order_type, "kite_order_id": kite_order_id,
            })
            await broadcast_log(
                "PARTIAL_BUY",
                f"{trade.tradingsymbol}: Added {quantity} @ ₹{fill_px} [{order_type}] → {kite_order_id}. New qty={new_qty}, avg=₹{new_avg}",
                level="INFO",
            )
            await broadcast({"type": "POSITIONS_REFRESH"})

            return {"kite_order_id": kite_order_id}

        except Exception as exc:
            logger.error(f"Partial buy failed for trade {trade_id}: {exc}")
            log_event(trade_id, "ORDER_ERROR", {"error": str(exc)})
            # Do NOT change trade status to ORDER_ERROR here — the original position
            # is still open and SL/Target evaluation must continue protecting it.
            # The error is surfaced to the UI via broadcast_log only.
            await broadcast_log(
                "ORDER_ERROR",
                f"Partial buy failed for trade #{trade_id}: {exc}",
                level="ERROR",
                trade_id=trade_id,
            )
            return {"error": str(exc)}


# ══════════════════════════════════════════════════════════════════════════════
# EXIT SUPERVISOR — an exit is not done until it FILLS.
#
# _fire_exit / execute_manual_exit move a trade to SL_TRIGGERED /
# TARGET_TRIGGERED / MANUALLY_EXITED when the exit order is PLACED. Without
# supervision a REJECTED/CANCELLED exit leaves the position open at the broker
# while the terminal shows it closed with no SL, and a protected-market LIMIT
# the market ran away from sits OPEN forever. loops/order_sync.py polls every
# exit order every 4 s until it is terminal and calls:
#
#   rearm_after_failed_exit()  REJECTED / CANCELLED with unfilled qty
#                              -> reopen the trade (MONITORING / PARTIAL_EXIT)
#                                 with the still-open quantity; the engine
#                                 re-decides on the next tick.
#                                 Capped per trade per IST day -> ORDER_ERROR.
#   chase_working_exit()       exit still OPEN / PART_TRADED after N seconds
#                              -> modify its limit price IN PLACE to fresh LTP
#                                 ∓ escalating band, tick-rounded, circuit-clamped.
# ══════════════════════════════════════════════════════════════════════════════

_FULL_EXIT_ORDER_TYPES = ("EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL")
_LIVE_ORDER_STATUSES   = ("PENDING", "OPEN", "PART_TRADED")

# (trade_id, IST date) -> number of re-arms today
_exit_rearm_counts: dict = {}
# order DB id -> {"n": chases done, "last": monotonic ts of last chase, "alerted": bool}
_exit_chase_state: dict = {}


def _rearm_key(trade_id: int) -> tuple:
    return (trade_id, _ist_now().date().isoformat())


async def rearm_after_failed_exit(
    trade_id: int,
    order_db_id: int,
    order_quantity: int,
    filled_quantity: int,
    broker_status: str,
    broker_message: str = "",
):
    """
    Reopen a trade whose exit order the broker REJECTED or CANCELLED while
    shares are still open. Returns the new status, or None if nothing was done.

    Safety rails (all must hold, or this does nothing):
      * the trade is in an exit status (SL_TRIGGERED / TARGET_TRIGGERED /
        MANUALLY_EXITED) — anything else means it was already handled;
      * this order left some quantity unfilled;
      * no OTHER full-exit order for the trade is still live or COMPLETE —
        never reopen against an exit that is still working or already closed it;
      * fewer than EXIT_REARM_MAX re-arms for this trade today. On the next
        failure the trade is reopened with the correct quantity and then parked
        in ORDER_ERROR with a loud alert, instead of looping fire -> reject on a
        position the broker will not let us close (circuit lock, RMS block).

    Runs under the same EMERGENCY execution lock as _fire_exit so it can never
    interleave with an exit being fired for the same trade.
    """
    from db_models import REARM_TRANSITIONS
    from database import (
        get_orders_for_trade, reopen_trade_after_failed_exit,
        clear_exit_registry_for_trade,
    )

    async with app_state.rate_limiter.acquire(app_state.Priority.EMERGENCY):
        trade = get_trade_by_id(trade_id)
        if not trade or trade.status not in REARM_TRANSITIONS:
            return None
        remaining = int(order_quantity or 0) - int(filled_quantity or 0)
        if remaining <= 0:
            return None

        all_orders = get_orders_for_trade(trade_id) or []
        others = [o for o in all_orders
                  if o.id != order_db_id and o.order_type in _FULL_EXIT_ORDER_TYPES]
        if any(o.status in _LIVE_ORDER_STATUSES or o.status == "COMPLETE" for o in others):
            logger.warning(
                f"[ExitSupervisor] Trade #{trade_id}: exit order #{order_db_id} "
                f"{broker_status}, but another exit order is live/complete — not re-arming."
            )
            log_event(trade_id, "EXIT_REARM_SKIPPED", {
                "order_id": order_db_id, "broker_status": broker_status,
                "reason": "other_exit_live_or_complete",
            })
            return None

        had_partial = filled_quantity and int(filled_quantity) > 0 or any(
            o.order_type == "PARTIAL_EXIT" and o.status == "COMPLETE" for o in all_orders
        )
        new_status = "PARTIAL_EXIT" if had_partial else "MONITORING"
        exit_reason = trade.status
        key = _rearm_key(trade_id)
        n = _exit_rearm_counts.get(key, 0) + 1
        _exit_rearm_counts[key] = n

        prev = reopen_trade_after_failed_exit(trade_id, new_status, remaining)
        cleared = clear_exit_registry_for_trade(trade_id, (exit_reason,))
        _exit_chase_state.pop(order_db_id, None)

        broker_name = getattr(trade, "broker", "zerodha") or "zerodha"
        payload = {
            "order_id": order_db_id, "broker_status": broker_status,
            "broker_message": broker_message, "previous_status": prev,
            "new_status": new_status, "open_quantity": remaining,
            "filled_quantity": int(filled_quantity or 0),
            "rearm_count_today": n, "rearm_max": settings.EXIT_REARM_MAX,
            "exit_registry_rows_cleared": cleared,
        }

        if n > max(0, int(settings.EXIT_REARM_MAX)):
            # Cap reached: park it. ORDER_ERROR is the existing "needs action"
            # state; the quantity on the trade is now the real open quantity.
            try:
                transition_trade_status(trade_id, "ORDER_ERROR")
            except Exception as exc:
                logger.error(f"[ExitSupervisor] Trade #{trade_id}: ORDER_ERROR transition failed: {exc}")
            log_event(trade_id, "EXIT_REARM_EXHAUSTED", payload)
            await broadcast_log(
                "EXIT_REARM_EXHAUSTED",
                f"{trade.tradingsymbol}: exit {broker_status} {n} times today "
                f"({broker_message or 'no reason given'}). {remaining} shares still OPEN "
                f"and NOT monitored — act at the broker now.",
                level="ERROR", trade_id=trade_id,
            )
            asyncio.create_task(telegram_alerts.send(
                f"🚨 <b>EXIT FAILED {n}× — POSITION OPEN, UNPROTECTED</b>\n"
                f"{trade.tradingsymbol} ({broker_name}) — {remaining} shares still open.\n"
                f"Last broker status: <code>{broker_status}</code> {broker_message or ''}\n"
                f"Auto-retry has stopped. <b>Exit manually at the broker.</b>"
            ))
            await broadcast({"type": "POSITIONS_REFRESH"})
            return "ORDER_ERROR"

        log_event(trade_id, "EXIT_REARMED", payload)
        await broadcast_log(
            "EXIT_REARMED",
            f"{trade.tradingsymbol}: {exit_reason} exit order {broker_status} "
            f"({broker_message or 'no reason given'}) — {remaining} shares still open. "
            f"Re-armed as {new_status}; SL/Target live again "
            f"(attempt {n}/{settings.EXIT_REARM_MAX}).",
            level="ERROR", trade_id=trade_id,
        )
        asyncio.create_task(telegram_alerts.send(
            f"⚠️ <b>EXIT {broker_status}</b> — {trade.tradingsymbol} ({broker_name})\n"
            f"{remaining} shares still open. Re-armed: SL/Target are being "
            f"watched again (re-arm {n}/{settings.EXIT_REARM_MAX}).\n"
            f"Broker: <code>{broker_message or 'n/a'}</code>"
        ))
        await broadcast({"type": "POSITIONS_REFRESH"})
        return new_status


async def _circuit_clamp(trade, price: float, tx: str) -> float:
    """Clamp a marketable exit price inside the day's circuit band (Zerodha
    quote only; Dhan / no data -> unchanged). Never raises."""
    if (getattr(trade, "broker", "zerodha") or "zerodha") != "zerodha":
        return price
    try:
        import kite_client
        q = await asyncio.to_thread(kite_client.get_quote, trade.exchange, trade.tradingsymbol)
        lo = float(q.get("lower_circuit_limit") or 0)
        hi = float(q.get("upper_circuit_limit") or 0)
        if tx.upper() == "SELL" and lo > 0:
            return max(price, lo)
        if tx.upper() == "BUY" and hi > 0:
            return min(price, hi)
    except Exception as exc:
        logger.debug(f"[ExitSupervisor] circuit lookup failed for {trade.tradingsymbol}: {exc}")
    return price


async def chase_working_exit(order, trade, now: float = None) -> bool:
    """
    Re-price an exit order that is still OPEN / PART_TRADED after
    EXIT_CHASE_AFTER_S. Modifies the existing order's limit price IN PLACE (no
    cancel + re-place, so there is no "cancel failed but it filled" race) to
    fresh LTP ∓ (MARKET_PROTECTION_PCT + n × EXIT_CHASE_BAND_STEP_PCT)%,
    rounded away from the market onto the trade's tick and clamped to the
    circuit band. At most EXIT_CHASE_MAX modifies, then one loud alert and the
    order is left working. Market hours only. Returns True if it modified.

    Deliberately NOT gated by dhan_quota.order_bucket_near_cap(): getting out
    of a live position is exit-critical, same reasoning as the primary sync.
    """
    import time as _time
    from utils import round_to_tick_away
    now = now if now is not None else _time.monotonic()

    if not _is_market_open():
        return False
    # A user-chosen LIMIT exit (Force Exit at ₹X) records its price on the
    # order row — never second-guess a deliberate limit. Protected-market
    # exits carry no price there and are the only ones chased.
    if getattr(order, "price", None):
        return False
    try:
        placed = _dt.datetime.fromisoformat(str(order.placed_at)[:23])
        age_s = (_dt.datetime.now() - placed).total_seconds()
    except Exception:
        return False
    wait = float(settings.EXIT_CHASE_AFTER_S)
    if age_s < wait:
        return False
    st = _exit_chase_state.setdefault(order.id, {"n": 0, "last": 0.0, "alerted": False})
    if st["last"] and (now - st["last"]) < wait:
        return False
    if st["n"] >= int(settings.EXIT_CHASE_MAX):
        if not st["alerted"]:
            st["alerted"] = True
            log_event(trade.id, "EXIT_CHASE_EXHAUSTED", {
                "order_id": order.id, "kite_order_id": order.kite_order_id, "chases": st["n"],
            })
            await broadcast_log(
                "EXIT_CHASE_EXHAUSTED",
                f"{trade.tradingsymbol}: exit order {order.kite_order_id} still unfilled after "
                f"{st['n']} re-prices — left working. Check the broker.",
                level="ERROR", trade_id=trade.id,
            )
            asyncio.create_task(telegram_alerts.send(
                f"🚨 <b>EXIT NOT FILLING</b> — {trade.tradingsymbol}\n"
                f"Order <code>{order.kite_order_id}</code> still open after {st['n']} re-prices. "
                f"<b>Check the broker / exit manually.</b>"
            ))
        return False

    try:
        ltp = app_state.ltp_for_trade(
            token_for(trade.instrument_token, getattr(trade, "broker", "zerodha") or "zerodha"),
            trade.exchange, trade.tradingsymbol,
        )
    except BrokerIsolationError:
        ltp = None
    if not ltp:
        return False

    tx = (order.direction or ("SELL" if trade.direction == "BUY" else "BUY")).upper()
    pct = float(settings.MARKET_PROTECTION_PCT) + st["n"] * float(settings.EXIT_CHASE_BAND_STEP_PCT)
    raw = ltp * (1 + pct / 100) if tx == "BUY" else ltp * (1 - pct / 100)
    new_px = round_to_tick_away(raw, _tick_of(trade) or 0.05, tx)
    new_px = await _circuit_clamp(trade, new_px, tx)

    broker_name = getattr(trade, "broker", None) or app_state.active_broker_name
    broker = app_state.broker_registry.get(broker_name, app_state.broker)
    async with app_state.rate_limiter.acquire(app_state.Priority.EMERGENCY):
        st["last"] = now
        st["n"] += 1
        try:
            await broker.modify_order(order.kite_order_id, price=new_px)
        except Exception as exc:
            logger.warning(f"[ExitSupervisor] chase modify failed for {order.kite_order_id}: {exc}")
            log_event(trade.id, "EXIT_CHASE_FAILED", {
                "order_id": order.id, "kite_order_id": order.kite_order_id,
                "attempt": st["n"], "new_price": new_px, "error": str(exc),
            })
            return False
    log_event(trade.id, "EXIT_CHASED", {
        "order_id": order.id, "kite_order_id": order.kite_order_id, "attempt": st["n"],
        "ltp": ltp, "band_pct": round(pct, 3), "new_price": new_px, "age_s": round(age_s, 1),
    })
    await broadcast_log(
        "EXIT_CHASED",
        f"{trade.tradingsymbol}: exit {order.kite_order_id} unfilled for {age_s:.0f}s — "
        f"re-priced to ₹{new_px} (LTP ₹{ltp}, band {pct:.1f}%, attempt {st['n']}/"
        f"{settings.EXIT_CHASE_MAX}).",
        level="WARNING", trade_id=trade.id,
    )
    return True
