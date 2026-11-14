"""
loops/drift.py — Continuous drift detection loop.

Runs every 5 min between 09:15–15:35 IST.  Compares every MONITORING trade
against the live broker state and fires alerts on three types of divergence:

  A. SYMBOL DRIFT   — trade in terminal but absent from broker (externally closed?)
  B. QTY DRIFT      — terminal quantity != broker quantity, BOTH directions:
                        over-count  (terminal > broker) — partial external exit?
                        under-count (terminal < broker) — unprotected shares!
  C. GHOST POSITION — broker has an open position not tracked by the terminal

Alert deduplication:

  • Each detection has a *signature*. Telegram fires on the first sighting,
    when the signature changes, or when an auto-close resolves the drift.
    Repeats still log to the DB and broadcast a WS log, but don't page.
  • Symbols tagged externally_managed never page Telegram (still logged).
  • Symbols recently exited via the terminal are skipped while their
    suppression window lasts, so the CNC T+1 settlement residual isn't
    mistaken for a ghost position.

Policy: this loop NEVER auto-closes trades.  It informs — the trader decides.
The auto-close path lives in loops/reconciliation.py.
"""
from db_models import OPEN_TRADE_STATUSES
import asyncio
import datetime
import logging
from typing import Dict, Optional, Set, Tuple

import app_state
import kite_client
import telegram_alerts
from broadcaster import broadcast_log
from config import settings
from database import (
    get_all_active_trades, get_all_monitor_trades, log_event,
    find_recent_exit,
    is_externally_managed, mark_externally_managed,
)

logger = logging.getLogger("background.drift")


# ── Alert state ───────────────────────────────────────────────────────────────

# Symbol drift: trade_id → consecutive-miss count
_miss_counts: Dict[int, int] = {}

# Last alerted signature per key; a different signature fires a fresh alert.
# Cleared when the symbol reappears in broker state (drift resolved).
#   symbol-drift: ("SYMBOL_ABSENT", broker, direction, terminal_qty)
#   qty-drift:    ("QTY_MISMATCH",  broker, direction, terminal_qty, broker_qty)
#   ghost:        ("GHOST",         broker_qty)
_alerted_signature: Dict[Tuple[str, int], tuple] = {}
# Key: (symbol, trade_id); ghosts have no trade, so key = (symbol, 0).

# Consecutive 5-min misses before a Telegram alert. 1 because dedup is
# signature-based: one alert per signature is the intended behaviour.
_MISS_THRESHOLD = 1


# ── Market-hours guard ────────────────────────────────────────────────────────

def _ist_now() -> datetime.time:
    """
    Return the current time in IST (UTC+5:30).

    Priority:
      1. zoneinfo (stdlib, Python 3.9+) — always available on supported versions.
      2. pytz — fallback if zoneinfo somehow unavailable.
      3. Manual UTC+5:30 offset — absolute last resort, no external dependency.

    Never fails silently — callers get the correct local time in all cases.
    """
    _offset = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    try:
        from zoneinfo import ZoneInfo as _ZI
        return datetime.datetime.now(_ZI("Asia/Kolkata")).time()
    except Exception:
        pass
    try:
        import pytz as _pytz
        return datetime.datetime.now(_pytz.timezone("Asia/Kolkata")).time()
    except Exception:
        pass
    # Manual UTC+5:30 offset — guaranteed to work
    return datetime.datetime.now(tz=_offset).time()


def _is_market_hours() -> bool:
    """Return True if the current IST time is inside 09:15–15:35."""
    return datetime.time(9, 15) <= _ist_now() <= datetime.time(15, 35)


# ── Signature helpers ─────────────────────────────────────────────────────────

def _maybe_alert(key: tuple, signature: tuple, alert_fn) -> bool:
    """
    Fire alert_fn() only when `signature` is new or different from the last
    one stored against `key`.  Returns True if alert_fn was awaited.

    alert_fn must be an async callable returning a coroutine.  It is awaited
    here so the caller can simply do:

        await _maybe_alert(key, sig, lambda: telegram_alerts.send("..."))
    """
    prev = _alerted_signature.get(key)
    if prev == signature:
        return False
    _alerted_signature[key] = signature
    asyncio.create_task(alert_fn())
    return True


def _clear_signature_for_trade(sym: str, trade_id: int) -> None:
    """Drop any stored signatures for a trade that has resolved (reappeared)."""
    _alerted_signature.pop((sym.upper(), trade_id), None)


def _clear_signature_for_ghost(sym: str) -> None:
    _alerted_signature.pop((sym.upper(), 0), None)


def report_auto_close(sym: str, trade_id: Optional[int]) -> None:
    """
    Called by loops/reconciliation when a drift is resolved via auto-close.
    Releases the in-memory dedup so a future re-appearance can re-alert if it
    crosses the threshold again.  Safe to call from any thread/event loop.
    """
    s = (sym or "").upper()
    if trade_id is not None:
        _miss_counts.pop(trade_id, None)
        _alerted_signature.pop((s, trade_id), None)
    _alerted_signature.pop((s, 0), None)


# ── Live broker state helpers ─────────────────────────────────────────────────

async def _fetch_live_state(broker_name: str) -> Optional[Dict[str, int]]:
    """
    Returns {tradingsymbol_upper: net_qty} for all open broker positions
    and CNC/MTF holdings.  Returns None if the API call fails.

    Zerodha: kite_client.get_positions() already returns the normalised list
    (it calls kite.positions().get("net", []) internally) — do NOT call .get()
    again on the result.

    Dhan: dhan_client returns normalised rows with tradingsymbol + quantity.

    IMPORTANT — position quantities are SIGNED (negative = intraday sell /
    short). Use the raw signed value and add holdings to it, so a CNC holding
    sold intraday nets to zero (position -N + holding +N settling = 0).
    Applying abs() here doubles the count and raises false ghost alerts
    right after a manual exit.
    """
    live: Dict[str, int] = {}

    if broker_name == "zerodha":
        if not settings.KITE_ACCESS_TOKEN:
            return None

        # ── Positions (signed — do NOT use abs()) ────────────────────────────
        # Blocking broker calls run in an executor (same as the Dhan branch).
        try:
            positions = await asyncio.get_running_loop().run_in_executor(
                None, kite_client.get_positions
            )
            for pos in positions:
                qty = int(pos.get("quantity") or 0)
                if qty != 0:
                    sym = (pos.get("tradingsymbol") or "").upper()
                    if sym:
                        live[sym] = live.get(sym, 0) + qty
        except Exception as exc:
            logger.debug(f"[DriftDetect] Zerodha positions error: {exc}")
            return None

        await asyncio.sleep(0.5)  # gentle pacing between broker API calls

        # ── Holdings ──────────────────────────────────────────────────────────
        try:
            holdings = await asyncio.get_running_loop().run_in_executor(
                None, kite_client.get_holdings
            )
            for hld in holdings:
                qty = (hld.get("quantity") or 0) + (hld.get("t1_quantity") or 0)
                if qty > 0:
                    sym = (hld.get("tradingsymbol") or "").upper()
                    if sym:
                        live[sym] = live.get(sym, 0) + qty
        except Exception as exc:
            logger.debug(f"[DriftDetect] Zerodha holdings error: {exc}")
            # Holdings error is non-fatal — we already have positions data

    else:  # dhan
        if not settings.DHAN_ACCESS_TOKEN:
            return None

        try:
            dhan_broker = app_state.broker_registry.get("dhan")
            if dhan_broker is None:
                return None

            # Run blocking Dhan REST calls in a thread pool
            pos_list = await asyncio.get_running_loop().run_in_executor(
                None, dhan_broker.get_positions
            )
            for pos in (pos_list or []):
                qty = int(pos.get("quantity") or pos.get("netQty") or 0)
                if qty != 0:
                    sym = (pos.get("tradingsymbol") or pos.get("tradingSymbol") or "").upper()
                    if sym:
                        live[sym] = live.get(sym, 0) + qty

            await asyncio.sleep(0.5)

            hld_list = await asyncio.get_running_loop().run_in_executor(
                None, dhan_broker.get_holdings
            )
            for hld in (hld_list or []):
                qty = (hld.get("quantity") or 0) + (hld.get("t1_quantity") or 0)
                if qty > 0:
                    sym = (hld.get("tradingsymbol") or hld.get("tradingSymbol") or "").upper()
                    if sym:
                        live[sym] = live.get(sym, 0) + qty

        except Exception as exc:
            logger.debug(f"[DriftDetect] Dhan state error: {exc}")
            return None

    return live


# ── Main loop ─────────────────────────────────────────────────────────────────

async def _drift_detection_loop():
    """
    Background task started by main.py.  Runs continuously; checks broker
    state every 5 minutes during market hours.
    """
    global _miss_counts, _alerted_signature

    await asyncio.sleep(60)   # give the server a minute to fully start up
    logger.info("Drift detection loop started (5-min sampling, market hours only).")

    while True:
        await asyncio.sleep(300)   # 5-minute interval

        if not _is_market_hours():
            # Outside market hours: clear ghost-alert dedup so fresh checks run
            # next session.  Miss counts persist so we don't lose streak context
            # around the open.
            _alerted_signature.clear()
            continue

        # Fetch every connected broker in parallel, so Dhan trades are checked
        # even when Zerodha is also active.
        candidate_brokers = []
        if settings.KITE_ACCESS_TOKEN:
            candidate_brokers.append("zerodha")
        if settings.DHAN_ACCESS_TOKEN and app_state.broker_registry.get("dhan"):
            candidate_brokers.append("dhan")
        if not candidate_brokers:
            logger.debug("[DriftDetect] No broker connected — skipping cycle.")
            continue

        try:
            results = await asyncio.gather(
                *[_fetch_live_state(b) for b in candidate_brokers],
                return_exceptions=True,
            )
        except Exception as exc:
            logger.debug(f"[DriftDetect] gather error: {exc}")
            continue

        # Build { broker_name: live_state_dict } — skip any broker that errored
        live_states: Dict[str, Dict[str, int]] = {}
        for broker_name, result in zip(candidate_brokers, results):
            if isinstance(result, Exception) or result is None:
                logger.debug(f"[DriftDetect] {broker_name} state unavailable: {result}")
            else:
                live_states[broker_name] = result

        if not live_states:
            logger.debug("[DriftDetect] All broker APIs unavailable — skipping cycle.")
            continue

        # Use first available broker_name for legacy variable (ghost-check loop uses it)
        broker_name = next(iter(live_states))

        try:
            monitoring_trades = [
                t for t in get_all_monitor_trades()
                if t.status in OPEN_TRADE_STATUSES
            ]
        except Exception as exc:
            logger.debug(f"[DriftDetect] DB query error: {exc}")
            continue

        checked_ids: Set[int] = set()

        # ── Check A & B: per-trade drift ──────────────────────────────────────
        for trade in monitoring_trades:
            try:
                sym = (trade.tradingsymbol or "").upper()
                if not sym:
                    continue

                trade_broker = (getattr(trade, "broker", None) or "zerodha").lower()
                # Skip if we don't have live state for this trade's broker.
                if trade_broker not in live_states:
                    continue
                live_state = live_states[trade_broker]
                # Report against THIS trade's broker (broker isolation), never
                # whichever broker happened to be first in live_states.
                broker_name = trade_broker

                # Skip options/futures: managed by external systems and display-only
                # here, so drift monitoring would just be noise.
                trade_exchange = (getattr(trade, "exchange", None) or "NSE").upper()
                if trade_exchange in ("NFO", "BFO", "CDS", "MCX"):
                    continue

                checked_ids.add(trade.id)
                broker_qty = live_state.get(sym, 0)

                if broker_qty == 0:
                    # ── Check A: Symbol drift ────────────────────────────────────
                    _miss_counts[trade.id] = _miss_counts.get(trade.id, 0) + 1
                    miss = _miss_counts[trade.id]

                    # Recently exited via the terminal: the broker may not reflect
                    # it yet (CNC T+1, or racing a fresh fill). Skip; DEBUG only.
                    recent = find_recent_exit(sym, trade_broker)
                    if recent:
                        logger.debug(
                            f"[DriftDetect] {sym} #{trade.id}: drift suppressed by "
                            f"recent exit (source={recent['source']}, "
                            f"suppress_until={recent['suppress_until']})."
                        )
                        log_event(trade.id, "DRIFT_SUPPRESSED_RECENT_EXIT", {
                            "tradingsymbol": sym,
                            "exit_source":   recent["source"],
                            "exit_ts":       recent["exit_ts"],
                            "suppress_until": recent["suppress_until"],
                        })
                        continue

                    # Externally-managed: log at INFO, never page Telegram.
                    ext_managed = is_externally_managed(sym, trade_broker)

                    log_event(trade.id, "DRIFT_DETECTED", {
                        "tradingsymbol":   sym,
                        "direction":       trade.direction,
                        "terminal_qty":    trade.quantity,
                        "broker_qty":      0,
                        "consecutive_miss": miss,
                        "broker":          broker_name,
                        "externally_managed": ext_managed,
                        "note": "Symbol absent from live broker positions/holdings",
                    })
                    await broadcast_log(
                        "DRIFT_DETECTED",
                        f"{sym}: absent from live {broker_name} state "
                        f"(miss #{miss}) — may have been closed externally.",
                        level="WARNING",
                        trade_id=trade.id,
                    )

                    if miss < _MISS_THRESHOLD:
                        continue

                    if ext_managed:
                        # Already known to be managed elsewhere — log but no Telegram.
                        logger.info(
                            f"[DriftDetect] {sym} #{trade.id}: drift on externally-"
                            f"managed symbol — Telegram suppressed."
                        )
                        continue

                    signature = ("SYMBOL_ABSENT", trade_broker, trade.direction, int(trade.quantity or 0))
                    key       = (sym, trade.id)

                    def _make_alert(sym=sym, trade=trade, miss=miss, broker_name=broker_name):
                        async def _send():
                            await telegram_alerts.send(
                                f"⚠️ DRIFT ALERT — {broker_name.title()}\n"
                                f"Trade #{trade.id} {sym} ({trade.direction.upper()}) "
                                f"not found in live {broker_name.title()} positions/holdings.\n"
                                f"Position may have been closed externally.\n"
                                f"Review and manually exit in the terminal if needed.\n"
                                f"(One alert per drift — re-fires only if state changes.)"
                            )
                        return _send

                    fired = _maybe_alert(key, signature, _make_alert())
                    if fired:
                        logger.warning(
                            f"[DriftDetect] SYMBOL DRIFT #{trade.id} {sym} — "
                            f"alerted (sig={signature})."
                        )
                    else:
                        logger.debug(
                            f"[DriftDetect] {sym} #{trade.id}: miss #{miss} "
                            f"— signature unchanged, no re-alert."
                        )

                else:
                    # Symbol IS in broker — clear the miss streak and dedup signature.
                    if _miss_counts.pop(trade.id, 0) > 0:
                        logger.info(
                            f"[DriftDetect] {sym} #{trade.id}: reappeared in broker "
                            "state — miss count reset."
                        )
                    _clear_signature_for_trade(sym, trade.id)

                    # ── Check B: Quantity drift ───────────────────────────────────
                    terminal_qty = int(trade.quantity or 0)
                    if terminal_qty > broker_qty:
                        # Suppress if a recent partial/full exit explains the gap.
                        recent = find_recent_exit(sym, trade_broker)
                        if recent:
                            logger.debug(
                                f"[DriftDetect] {sym} #{trade.id}: qty drift suppressed "
                                f"by recent exit (source={recent['source']})."
                            )
                            continue

                        gap = terminal_qty - broker_qty
                        ext_managed = is_externally_managed(sym, trade_broker)
                        log_event(trade.id, "DRIFT_QTY_MISMATCH", {
                            "tradingsymbol":  sym,
                            "terminal_qty":   terminal_qty,
                            "broker_qty":     broker_qty,
                            "gap":            gap,
                            "broker":         broker_name,
                            "externally_managed": ext_managed,
                            "note": "Terminal quantity exceeds broker quantity",
                        })
                        await broadcast_log(
                            "DRIFT_QTY_MISMATCH",
                            f"{sym}: terminal qty {terminal_qty} > broker qty {broker_qty} "
                            f"(gap={gap}) — partial external exit likely.",
                            level="WARNING",
                            trade_id=trade.id,
                        )

                        if ext_managed:
                            continue

                        signature = ("QTY_MISMATCH", trade_broker, trade.direction, terminal_qty, broker_qty)
                        key       = (sym, trade.id)

                        def _make_qty_alert(sym=sym, trade=trade, terminal_qty=terminal_qty,
                                            broker_qty=broker_qty, gap=gap,
                                            broker_name=broker_name):
                            async def _send():
                                await telegram_alerts.send(
                                    f"⚠️ QTY DRIFT — {broker_name.title()}\n"
                                    f"Trade #{trade.id} {sym} ({trade.direction.upper()})\n"
                                    f"Terminal: {terminal_qty} shares\n"
                                    f"Broker:   {broker_qty} shares\n"
                                    f"Gap:      {gap} shares\n"
                                    f"A partial external exit may have occurred. "
                                    f"Run Reconcile or manually adjust the trade.\n"
                                    f"(One alert per qty signature — re-fires only on change.)"
                                )
                            return _send

                        _maybe_alert(key, signature, _make_qty_alert())

                    elif abs(broker_qty) > terminal_qty:
                        # ── Under-count: the broker holds MORE than the terminal
                        # manages — the dangerous direction (unprotected shares).
                        #
                        # Typical cause: a partial entry fill whose residual filled
                        # later unnoticed. order_sync shrinks trade.quantity to the
                        # filled size on a partial fill and trues it up only when the
                        # entry reports COMPLETE; if that is missed, SL/target stay
                        # sized for the smaller quantity.
                        #
                        # abs(): positions are signed, trade.quantity is a magnitude.
                        # No recent-exit suppression: an exit only makes the broker
                        # quantity SMALLER, so it can't explain this gap.
                        _under_gap  = abs(broker_qty) - terminal_qty
                        ext_managed = is_externally_managed(sym, trade_broker)
                        log_event(trade.id, "DRIFT_QTY_UNDERCOUNT", {
                            "tradingsymbol":  sym,
                            "terminal_qty":   terminal_qty,
                            "broker_qty":     broker_qty,
                            "gap":            _under_gap,
                            "broker":         broker_name,
                            "externally_managed": ext_managed,
                            "note": ("Broker quantity exceeds terminal quantity — "
                                     "unprotected shares (residual fill?)"),
                        })
                        await broadcast_log(
                            "DRIFT_QTY_UNDERCOUNT",
                            f"{sym}: broker qty {abs(broker_qty)} > terminal qty "
                            f"{terminal_qty} (gap={_under_gap}) — {_under_gap} shares "
                            f"are NOT covered by the terminal's SL/target. "
                            f"Residual entry fill is the likely cause.",
                            level="ERROR",
                            trade_id=trade.id,
                        )

                        if ext_managed:
                            continue

                        signature = ("QTY_UNDERCOUNT", trade_broker, trade.direction,
                                     terminal_qty, broker_qty)
                        key       = (sym, trade.id)

                        def _make_undercount_alert(sym=sym, trade=trade,
                                                   terminal_qty=terminal_qty,
                                                   broker_qty=broker_qty,
                                                   gap=_under_gap,
                                                   broker_name=broker_name):
                            async def _send():
                                await telegram_alerts.send(
                                    f"\U0001F6A8 UNPROTECTED QTY — {broker_name.title()}\n"
                                    f"Trade #{trade.id} {sym} ({trade.direction.upper()})\n"
                                    f"Terminal: {terminal_qty} shares\n"
                                    f"Broker:   {abs(broker_qty)} shares\n"
                                    f"Gap:      {gap} shares with NO SL / target\n"
                                    f"Most likely a residual entry fill the terminal "
                                    f"did not pick up. Run Reconcile, or exit the "
                                    f"excess manually.\n"
                                    f"(One alert per signature — re-fires only on change.)"
                                )
                            return _send

                        _maybe_alert(key, signature, _make_undercount_alert())

            except Exception as _trade_exc:
                logger.error(
                    f"[DriftDetect] per-trade check failed for trade "
                    f"{getattr(trade, 'id', '?')} ({getattr(trade, 'tradingsymbol', '?')}): "
                    f"{_trade_exc} — skipping this trade, continuing with the rest."
                )
                continue
        # ── Check C: Ghost positions (per broker) ────────────────────────────
        # For each broker we have live state for, check for positions present
        # in the broker but not tracked by the terminal.
        try:
            tracked_symbols: Set[str] = {
                (t.tradingsymbol or "").upper()
                for t in get_all_monitor_trades()
                if t.status in OPEN_TRADE_STATUSES
            }
            for broker_name, live_state in live_states.items():
                for sym, qty in live_state.items():
                    if qty <= 0 or sym in tracked_symbols:
                        continue

                    # Suppression: was this symbol recently exited via the terminal?
                    recent = find_recent_exit(sym, broker_name)
                    if recent:
                        logger.debug(
                            f"[DriftDetect] GHOST suppressed for {sym} "
                            f"(recent exit source={recent['source']}, "
                            f"suppress_until={recent['suppress_until']})."
                        )
                        log_event(None, "DRIFT_GHOST_SUPPRESSED", {
                            "tradingsymbol":   sym,
                            "broker_qty":      qty,
                            "exit_source":    recent["source"],
                            "exit_ts":        recent["exit_ts"],
                            "suppress_until": recent["suppress_until"],
                            "note": "Ghost suppressed by recent terminal exit (T+1 settlement)",
                        })
                        continue

                    ext_managed = is_externally_managed(sym, broker_name)

                    # Already tagged external: skip silently. The first sighting
                    # already logged and alerted.
                    if ext_managed:
                        continue

                    # First sighting: auto-tag as externally managed — the terminal
                    # didn't originate it and has no recent exit on record.
                    mark_externally_managed(
                        tradingsymbol = sym,
                        broker        = broker_name,
                        source        = "GHOST_DETECT",
                        note          = f"Auto-tagged on first ghost detection (qty={qty})",
                    )

                    # Log and broadcast ONLY on the first detection cycle.
                    log_event(None, "DRIFT_GHOST_POSITION", {
                        "tradingsymbol":   sym,
                        "broker_qty":      qty,
                        "broker":          broker_name,
                        "externally_managed": True,
                        "note": "Position present in broker but not tracked by terminal",
                    })
                    await broadcast_log(
                        "DRIFT_GHOST_POSITION",
                        f"{sym}: qty {qty} open in {broker_name} but not tracked — "
                        f"auto-tagged externally-managed. Future detections will be silent.",
                        level="INFO",
                    )

                    signature = ("GHOST", int(qty))
                    key       = (sym, 0)

                    def _make_ghost_alert(sym=sym, qty=qty, broker_name=broker_name):
                        async def _send():
                            await telegram_alerts.send(
                                f"📌 GHOST POSITION — {broker_name.title()}\n"
                                f"{sym}: qty {qty} is open in your {broker_name.title()} "
                                f"account but not tracked by the terminal.\n"
                                f"Click Reconcile to import it, or exit it manually.\n"
                                f"(One alert per ghost — auto-tagged externally-managed; "
                                f"future detections will be silent.)"
                            )
                        return _send

                    _maybe_alert(key, signature, _make_ghost_alert())

        except Exception as exc:
            logger.debug(f"[DriftDetect] Ghost-check error: {exc}")

        # ── Age out stale dedup entries ───────────────────────────────────────
        active_ids: Set[int] = {t.id for t in monitoring_trades}
        for stale_id in list(_miss_counts):
            if stale_id not in active_ids:
                del _miss_counts[stale_id]
        # Drop signatures referencing closed trades.
        for key in list(_alerted_signature):
            _sym, tid = key
            if tid and tid not in active_ids:
                del _alerted_signature[key]
