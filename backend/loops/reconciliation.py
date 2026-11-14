"""
loops/reconciliation.py — Startup reconciliation + SL recovery loop.

_startup_reconciliation  — runs once ~12 s after boot (or on demand via /api/reconcile).
_sl_recovery_loop        — imports Kite native SL orders every 60 s.
"""
from db_models import OPEN_TRADE_STATUSES
import asyncio
from typing import Optional
import logging
from collections import defaultdict

import app_state
import kite_client
import dhan_client
import telegram_alerts
from broadcaster import broadcast, broadcast_log
from config import settings
from database import (
    get_active_trades,
    get_all_active_trades,
    get_all_monitor_trades,
    get_all_tracked_symbols,
    get_orders_for_trade,
    get_order_error_trades,
    get_trade_by_id,
    has_moved_to_holdings_log,
    log_event,
    update_entry_price,
    update_trade_exits,
    create_trade,
    set_holding_tokens,
    set_position_tokens,
    transition_trade_status,
    # Settlement-aware suppression + external tagging
    find_recent_exit,
    clear_exit_registry_row,
    prune_old_exit_registry,
    mark_externally_managed,
)
from ticker_supervisor import supervisor
from dhan_ticker_supervisor import dhan_supervisor

logger = logging.getLogger("background.reconciliation")


# ── Re-entrance guard for reconciliation ─────────────────────────────────────

_reconciliation_running: bool = False


# ── SL recovery loop ──────────────────────────────────────────────────────────

async def _sl_recovery_loop():
    """
    Runs every 60 s. For any MONITORING trade that has no sl_price set, scans
    Kite's open order book for a native SL order and imports its trigger price.
    """
    await asyncio.sleep(20)
    while True:
        await asyncio.sleep(60)
        if not settings.KITE_ACCESS_TOKEN:
            continue
        try:
            trades_without_sl = [
                t for t in get_all_active_trades()
                if t.status in OPEN_TRADE_STATUSES and not t.sl_price
            ]
            if not trades_without_sl:
                continue

            try:
                kite_orders = kite_client.get_orders()
            except Exception as kite_exc:
                logger.debug(f"[SLRecovery] Could not fetch Kite orders: {kite_exc}")
                continue

            sl_orders_by_symbol: dict = {}
            for ko in kite_orders:
                ko_status  = (ko.get("status") or "").upper()
                ko_variety = (ko.get("order_type") or "").upper()
                ko_sym     = ko.get("tradingsymbol", "")
                ko_trigger = ko.get("trigger_price") or 0
                if ko_status in ("OPEN", "TRIGGER PENDING") and ko_variety in ("SL", "SL-M") and ko_trigger > 0:
                    sl_orders_by_symbol.setdefault(ko_sym, []).append(ko)

            for trade in trades_without_sl:
                matching = sl_orders_by_symbol.get(trade.tradingsymbol, [])
                if not matching:
                    continue

                expected_side = "SELL" if trade.direction == "BUY" else "BUY"
                candidates = [
                    ko for ko in matching
                    if (ko.get("transaction_type") or "").upper() == expected_side
                ]
                if not candidates:
                    candidates = matching

                if trade.direction == "BUY":
                    best = max(candidates, key=lambda ko: ko.get("trigger_price") or 0)
                else:
                    best = min(candidates, key=lambda ko: ko.get("trigger_price") or float("inf"))

                imported_sl = best.get("trigger_price")
                if not imported_sl or imported_sl <= 0:
                    continue

                update_trade_exits(trade.id, sl_price=imported_sl)

                kite_order_id = best.get("order_id", "?")
                logger.info(
                    f"[SLRecovery] Imported Kite SL for trade #{trade.id} "
                    f"({trade.tradingsymbol}): sl_price=₹{imported_sl} "
                    f"from Kite order {kite_order_id}"
                )
                log_event(trade.id, "SL_IMPORTED_FROM_KITE", {
                    "sl_price":        imported_sl,
                    "kite_order_id":   kite_order_id,
                    "kite_order_type": best.get("order_type"),
                    "note": "Auto-imported from open Kite SL order (reconcile-imported trade)",
                })
                await broadcast_log(
                    "SL_IMPORTED_FROM_KITE",
                    f"{trade.tradingsymbol}: SL ₹{imported_sl} imported from Kite order "
                    f"{kite_order_id} — terminal now monitoring this level.",
                    level="INFO",
                    trade_id=trade.id,
                )
                await broadcast({"type": "POSITIONS_REFRESH"})

        except Exception as exc:
            logger.debug(f"[SLRecovery] Loop error (non-fatal): {exc}")

        # ── Dhan SL recovery branch ───────────────────────────────────────────
        # Mirrors the Kite branch using Dhan's order book. Raw fields (in _raw):
        # orderType (SL/SL_M), triggerPrice, transactionType, tradingSymbol.
        if not settings.DHAN_CLIENT_ID or not settings.DHAN_ACCESS_TOKEN:
            continue
        try:
            trades_without_sl_dhan = [
                t for t in get_all_active_trades()
                if t.status in OPEN_TRADE_STATUSES
                and not t.sl_price
                and (getattr(t, "broker", None) or "zerodha").lower() == "dhan"
            ]
            if not trades_without_sl_dhan:
                continue

            try:
                dhan_orders = dhan_client.get_orders()
            except Exception as _dhan_exc:
                logger.debug(f"[SLRecovery] Could not fetch Dhan orders: {_dhan_exc}")
                continue

            # tradingsymbol → matching SL orders ("TRIGGER PENDING" = armed).
            dhan_sl_by_symbol: dict = {}
            for _do in dhan_orders:
                _norm_status = (_do.get("status") or "").upper()
                _raw         = _do.get("_raw") or {}
                # Dhan uses "SL" (stop-loss limit) and "SL_M" (stop-loss market)
                _order_type  = (_raw.get("orderType") or _raw.get("order_type") or "").upper()
                _sym         = _raw.get("tradingSymbol") or _raw.get("tradingsymbol") or ""
                _trigger     = float(_raw.get("triggerPrice") or _raw.get("trigger_price") or 0)
                if _norm_status in ("OPEN", "TRIGGER PENDING") and _order_type in ("SL", "SL_M") and _trigger > 0:
                    dhan_sl_by_symbol.setdefault(_sym, []).append(_do)

            for trade in trades_without_sl_dhan:
                _matching = dhan_sl_by_symbol.get(trade.tradingsymbol, [])
                if not _matching:
                    continue

                # Prefer orders on the correct exit side (opposite to entry direction)
                _expected_side = "SELL" if trade.direction == "BUY" else "BUY"
                _raw_candidates = [
                    _do for _do in _matching
                    if ((_do.get("_raw") or {}).get("transactionType") or "").upper() == _expected_side
                ]
                if not _raw_candidates:
                    _raw_candidates = _matching

                # For BUY trades: highest trigger = tightest SL; for SELL: lowest
                if trade.direction == "BUY":
                    _best = max(_raw_candidates,
                                key=lambda _do: float((_do.get("_raw") or {}).get("triggerPrice") or 0))
                else:
                    _best = min(_raw_candidates,
                                key=lambda _do: float((_do.get("_raw") or {}).get("triggerPrice") or float("inf")))

                _raw_best     = _best.get("_raw") or {}
                _imported_sl  = float(_raw_best.get("triggerPrice") or _raw_best.get("trigger_price") or 0)
                if not _imported_sl or _imported_sl <= 0:
                    continue

                update_trade_exits(trade.id, sl_price=_imported_sl)

                _dhan_order_id = _raw_best.get("orderId") or _raw_best.get("order_id") or _best.get("order_id") or "?"
                logger.info(
                    f"[SLRecovery] Imported Dhan SL for trade #{trade.id} "
                    f"({trade.tradingsymbol}): sl_price=₹{_imported_sl} "
                    f"from Dhan order {_dhan_order_id}"
                )
                log_event(trade.id, "SL_IMPORTED_FROM_DHAN", {
                    "sl_price":         _imported_sl,
                    "dhan_order_id":    _dhan_order_id,
                    "dhan_order_type":  _raw_best.get("orderType"),
                    "note": "Auto-imported from open Dhan SL order (reconcile-imported trade)",
                })
                await broadcast_log(
                    "SL_IMPORTED_FROM_DHAN",
                    f"{trade.tradingsymbol}: SL ₹{_imported_sl} imported from Dhan order "
                    f"{_dhan_order_id} — terminal now monitoring this level.",
                    level="INFO",
                    trade_id=trade.id,
                )
                await broadcast({"type": "POSITIONS_REFRESH"})

        except Exception as _dhan_exc2:
            logger.debug(f"[SLRecovery] Dhan branch error (non-fatal): {_dhan_exc2}")


# ── Startup reconciliation ────────────────────────────────────────────────────

async def rescue_stuck_dhan_entries() -> int:
    """Promote stuck ORDER_PLACED Dhan trades to MONITORING when a matching live
    Dhan position exists at the broker.

    Dhan reports in-progress fills as PART_TRADED and the final TRADED update can
    be lost when the Dhan API is rate-limited / disconnected — leaving a trade
    stranded at ORDER_PLACED even though the broker filled it. This cross-checks
    the authoritative Dhan positions and promotes such trades, syncing both the
    quantity (handles partial fills) and the average price to the real position.

    Used by startup reconciliation AND the periodic _dhan_entry_rescue_loop().
    Idempotent (transition is a no-op on already-MONITORING trades) and never
    raises. Returns the number of trades promoted.
    """
    if not (settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN):
        return 0
    _promoted = 0
    try:
        from database import get_db as _get_db, Trade as _TradeModel
        with _get_db() as _rdb:
            _op_dhan_trades = _rdb.query(_TradeModel).filter(
                _TradeModel.status == "ORDER_PLACED",
                _TradeModel.broker == "dhan",
            ).all()
        if not _op_dhan_trades:
            return 0
        try:
            _dhan_positions = dhan_client.get_positions()
        except Exception as _dp_exc:
            logger.warning(f"Dhan entry rescue: could not fetch Dhan positions — {_dp_exc}")
            return 0

        _dhan_pos_map: dict = {}
        for _dp in _dhan_positions:
            _sym = (_dp.get("tradingsymbol") or "").upper()
            _qty = int(_dp.get("quantity") or 0)
            if _sym and _qty != 0:
                _dhan_pos_map[_sym] = _dp

        for _op_trade in _op_dhan_trades:
            _key = (_op_trade.tradingsymbol or "").upper()
            if _key not in _dhan_pos_map:
                continue  # position not at broker — leave for order_sync / user

            _pos   = _dhan_pos_map[_key]
            _avg   = float(_pos.get("average_price") or _pos.get("buy_avg") or 0.0)
            _p_qty = abs(int(_pos.get("quantity") or 0))

            try:
                transition_trade_status(_op_trade.id, "MONITORING")
            except Exception as _tr_exc:
                logger.warning(
                    f"Dhan entry rescue: could not promote trade "
                    f"#{_op_trade.id} ({_op_trade.tradingsymbol}): {_tr_exc}"
                )
                continue

            if _avg > 0:
                update_entry_price(_op_trade.id, _avg)
            # Sync monitored quantity to the real broker position (partial fills).
            if _p_qty > 0 and _p_qty != (_op_trade.quantity or 0):
                update_trade_exits(_op_trade.id, quantity=_p_qty)

            _promoted += 1
            _promo_msg = (
                f"{_op_trade.tradingsymbol} [{_op_trade.trade_ref}] recovered: "
                f"ORDER_PLACED → MONITORING (Dhan position found, "
                f"qty={_p_qty}, avg=₹{_avg:.2f})."
            )
            log_event(_op_trade.id, "RECONCILE_DHAN_RECOVERY", {
                "status":    "promoted",
                "message":   _promo_msg,
                "avg_price": _avg,
                "qty":       _p_qty,
            })
            await broadcast_log("RECONCILE_DHAN_RECOVERY", _promo_msg, level="INFO")
            logger.info(f"Dhan entry rescue: {_promo_msg}")
            asyncio.create_task(telegram_alerts.alert_entry_filled(
                symbol        = _op_trade.tradingsymbol,
                direction     = _op_trade.direction,
                qty           = _p_qty or _op_trade.quantity,
                fill_price    = _avg or _op_trade.entry_price,
                trigger_price = float(_op_trade.entry_price or 0),
                trade_ref     = _op_trade.trade_ref or "",
            ))
            await broadcast({"type": "POSITIONS_REFRESH"})
    except Exception as _exc:
        logger.warning(f"Dhan entry rescue error (non-fatal): {_exc}")
    return _promoted


async def _dhan_entry_rescue_loop():
    """Periodic safety net: every 30 s, promote any stuck ORDER_PLACED Dhan trade
    whose fill order_sync missed (e.g. the Dhan API was rate-limited at fill time).
    Bounded and non-fatal — a Dhan API failure just skips this cycle."""
    await asyncio.sleep(30)
    while not app_state.shutdown_requested:
        try:
            await rescue_stuck_dhan_entries()
        except Exception as _exc:
            logger.debug(f"Dhan entry rescue loop error (non-fatal): {_exc}")
        await asyncio.sleep(30)


async def _startup_reconciliation(
    delay: int = 12,
    force_symbols: Optional[set] = None,
):
    """
    Runs once ~12 s after boot (or immediately when called manually via /api/reconcile).

    force_symbols
        Optional set of UPPERCASE tradingsymbols whose recent-exit suppression
        should be IGNORED — i.e., re-import them even if exit_registry says
        they were just sold via the terminal.  Used by the "Force Import"
        button in the UI when the user explicitly wants to re-track a
        residual CNC holding.

    Phase 1  — validate existing MONITORING trades against broker state.
    Phase 1b — quantity reconciliation.
    Phase 1c — cleanup ORDER_ERROR trades.
    Phase 2  — import untracked positions + holdings.
    Dhan token correction — sync instrument_tokens from live Dhan API.
    """
    global _reconciliation_running
    await asyncio.sleep(delay)

    # Prune stale exit_registry rows (older than 7 days) so the table
    # does not grow unbounded.  No-op if the table is empty.
    try:
        _pruned = prune_old_exit_registry()
        if _pruned:
            logger.info(f"Reconcile: pruned {_pruned} stale exit_registry row(s).")
    except Exception:
        pass

    if _reconciliation_running:
        logger.warning("Reconciliation already in progress — skipping duplicate invocation.")
        return
    _reconciliation_running = True

    if not settings.KITE_ACCESS_TOKEN:
        _reconciliation_running = False
        return
    try:
        positions = kite_client.get_positions()
        holdings  = kite_client.get_holdings()
    except Exception as exc:
        logger.warning(f"Startup reconciliation aborted — could not fetch broker state: {exc}")
        _reconciliation_running = False
        return

    pos_map = {
        p["tradingsymbol"]: p
        for p in positions
        if (p.get("quantity") or 0) != 0
        and not (
            (p.get("quantity") or 0) < 0
            and (p.get("buy_quantity") or 0) == 0
            and p.get("product", "") in ("CNC", "MTF")
        )
    }
    hold_map = {
        h["tradingsymbol"]: h
        for h in holdings
        if (h.get("quantity") or 0) > 0
        or (h.get("t1_quantity") or 0) > 0
        or (h.get("mtf") or {}).get("quantity", 0) > 0
    }

    # ── Phase 1: validate ─────────────────────────────────────────────────────
    try:
        active_trades = get_active_trades()
        for trade in active_trades:
            if getattr(trade, "broker", None) == "dhan":
                logger.debug(
                    f"Reconcile: skipping Dhan trade {trade.tradingsymbol} "
                    f"[{trade.trade_ref}] — verified against Dhan state only"
                )
                continue
            sym = trade.tradingsymbol
            if sym in pos_map:
                log_event(trade.id, "RECONCILE", {
                    "status": "confirmed",
                    "message": f"{sym} confirmed in live positions.",
                })
            elif sym in hold_map and trade.product in ("CNC", "MTF"):
                if not has_moved_to_holdings_log(trade.id):
                    msg = (f"{sym} [{trade.trade_ref}] moved from positions → holdings overnight. "
                           f"Monitoring continues (Target ₹{trade.target_price or '—'}, "
                           f"SL ₹{trade.sl_price or '—'}).")
                    log_event(trade.id, "RECONCILE", {"status": "moved_to_holdings", "message": msg})
                    await broadcast_log("RECONCILE", msg, level="INFO")
            else:
                trade_orders       = get_orders_for_trade(trade.id)
                entry_orders       = [o for o in trade_orders if o.order_type == "ENTRY"]
                all_rejected       = bool(entry_orders) and all(o.status == "REJECTED" for o in entry_orders)
                no_entry_orders    = not entry_orders
                has_complete_entry = any(o.status == "COMPLETE" for o in entry_orders)
                has_pending_open   = any(o.status in ("PENDING", "OPEN") for o in entry_orders)

                if all_rejected or no_entry_orders or has_complete_entry:
                    _auto_close_status = (
                        "CANCELLED"
                        if trade.status in ("WAITING_ENTRY", "ORDER_PLACED")
                        else "MANUALLY_EXITED"
                    )
                    transition_trade_status(trade.id, _auto_close_status)
                    # ── Tag the symbol externally managed: it was sold outside
                    # the terminal, so future drift on it shouldn't page every
                    # 5 min.
                    if no_entry_orders or has_complete_entry:
                        try:
                            mark_externally_managed(
                                tradingsymbol = sym,
                                broker        = getattr(trade, "broker", "zerodha") or "zerodha",
                                source        = "RECONCILE_AUTOCLOSE",
                                note          = (
                                    f"Auto-tagged by reconcile auto-close "
                                    f"(trade_ref={trade.trade_ref})."
                                ),
                            )
                            # Drop the drift loop's dedup state so it can re-alert
                            # if the symbol re-appears via the terminal.
                            try:
                                from loops.drift import report_auto_close as _rac
                                _rac(sym, trade.id)
                            except Exception:
                                pass
                        except Exception as _tag_exc:
                            logger.debug(f"externally_managed tag failed for {sym}: {_tag_exc}")
                    if all_rejected:
                        reason   = entry_orders[0].rejection_reason or "Rejected by Zerodha"
                        auto_msg = (f"{sym} [{trade.trade_ref}] entry order REJECTED "
                                    f"({reason}). Auto-closed.")
                    elif no_entry_orders:
                        auto_msg = (f"{sym} [{trade.trade_ref}] not found in positions/holdings "
                                    f"(sold externally). Auto-closed.")
                    else:
                        auto_msg = (f"{sym} [{trade.trade_ref}] filled entry order absent from "
                                    f"positions/holdings — closed externally. Auto-closed.")
                    log_event(trade.id, "RECONCILE", {"status": "auto_closed", "message": auto_msg})
                    await broadcast_log("RECONCILE", auto_msg, level="WARNING")
                    logger.warning(f"Reconcile auto-closed: {auto_msg}")
                    asyncio.create_task(telegram_alerts.alert_reconcile_warning(sym, trade.trade_ref))
                    await broadcast({"type": "POSITIONS_REFRESH"})
                elif has_pending_open:
                    msg = (f"WARNING: {sym} [{trade.trade_ref}] not found in positions/holdings "
                           f"but entry order is still PENDING/OPEN. Manual review needed.")
                    log_event(trade.id, "RECONCILE", {"status": "pending_ambiguous", "message": msg})
                    await broadcast_log("RECONCILE", msg, level="WARNING")
                    asyncio.create_task(telegram_alerts.alert_reconcile_warning(sym, trade.trade_ref))
                else:
                    msg = (f"WARNING: {sym} [{trade.trade_ref}] not found in positions or holdings. "
                           f"May have been closed externally.")
                    log_event(trade.id, "RECONCILE", {"status": "not_found", "message": msg})
                    await broadcast_log("RECONCILE", msg, level="WARNING")
                    asyncio.create_task(telegram_alerts.alert_reconcile_warning(sym, trade.trade_ref))
    except Exception as exc:
        logger.warning(f"Startup reconciliation Phase 1 error (non-fatal): {exc}")

    # ── Phase 1c: cleanup ORDER_ERROR trades ─────────────────────────────────
    try:
        for trade in get_order_error_trades():
            if getattr(trade, "broker", None) == "dhan":
                continue
            sym = trade.tradingsymbol
            if sym not in pos_map and sym not in hold_map:
                auto_msg = (f"{sym} [{trade.trade_ref}] in ORDER_ERROR but no longer in broker "
                            f"positions/holdings — position settled or expired. Auto-closed.")
                transition_trade_status(trade.id, "MANUALLY_EXITED")
                log_event(trade.id, "RECONCILE", {"status": "auto_closed_order_error", "message": auto_msg})
                await broadcast_log("RECONCILE", auto_msg, level="INFO")
                await broadcast({"type": "POSITIONS_REFRESH"})
                logger.info(f"Reconcile Phase 1c: {auto_msg}")
            else:
                warn_msg = (f"WARNING: {sym} [{trade.trade_ref}] is ORDER_ERROR but still appears "
                            f"in broker state. Manual exit required.")
                logger.warning(warn_msg)
                await broadcast_log("RECONCILE", warn_msg, level="WARNING")
    except Exception as exc:
        logger.warning(f"Startup reconciliation Phase 1c error (non-fatal): {exc}")

    # ── Phase 1d: rescue Dhan ORDER_PLACED trades already filled at the broker ──
    # Promotes ORDER_PLACED Dhan trades that have a matching live position.
    # Shared with the periodic _dhan_entry_rescue_loop(). Idempotent, non-fatal.
    await rescue_stuck_dhan_entries()

    # ── Phase 1e: sync avg_price for already-MONITORING Dhan trades ──────────
    # Multi-leg Dhan fills (PART_TRADED → TRADED) can leave entry_price at the
    # first leg / trigger price instead of the weighted average, so Monitor P&L
    # disagrees with Holdings (which uses the broker's avg_price). For each
    # MONITORING Dhan trade, adopt the broker's avg_price when it differs by
    # more than ₹0.01, and log the correction.
    if settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN:
        try:
            from database import get_db as _get_db1e, Trade as _TradeModel1e
            with _get_db1e() as _rdb1e:
                _mon_dhan_trades = _rdb1e.query(_TradeModel1e).filter(
                    _TradeModel1e.status.in_(["MONITORING", "PARTIAL_EXIT"]),
                    _TradeModel1e.broker  == "dhan",
                ).all()

            if _mon_dhan_trades:
                # Re-use Phase 1d's Dhan positions if available; otherwise fetch.
                try:
                    _dhan_pos_1e = dhan_client.get_positions()
                except Exception as _dp1e_exc:
                    logger.debug(f"Reconcile Phase 1e: Dhan positions fetch failed — {_dp1e_exc}")
                    _dhan_pos_1e = []

                # Also fetch holdings so CNC/MTF trades are covered
                try:
                    _dhan_hld_1e = dhan_client.get_holdings()
                except Exception as _dh1e_exc:
                    logger.debug(f"Reconcile Phase 1e: Dhan holdings fetch failed — {_dh1e_exc}")
                    _dhan_hld_1e = []

                # Build symbol → avg_price map from positions + holdings
                _dhan_avg_map: dict = {}
                for _dp1e in _dhan_pos_1e:
                    _sym1e = (_dp1e.get("tradingsymbol") or "").upper()
                    _avg1e = float(_dp1e.get("average_price") or _dp1e.get("buy_avg") or 0.0)
                    if _sym1e and _avg1e > 0:
                        _dhan_avg_map[_sym1e] = _avg1e
                for _dh1e in _dhan_hld_1e:
                    _sym1e = (_dh1e.get("tradingsymbol") or "").upper()
                    _avg1e = float(_dh1e.get("avg_price") or _dh1e.get("average_price") or 0.0)
                    if _sym1e and _avg1e > 0 and _sym1e not in _dhan_avg_map:
                        _dhan_avg_map[_sym1e] = _avg1e

                # Quantity map, built exactly like drift.py's live state so the
                # two never disagree: signed net qty from positions, dp + t1 from
                # holdings. t1_quantity matters: a CNC buy sits in t1Qty on T+1
                # with dpQty still 0 — the day this correction is most needed.
                _dhan_qty_map: dict = {}
                for _dp1e in _dhan_pos_1e:
                    _sym1e = (_dp1e.get("tradingsymbol") or "").upper()
                    _q1e   = abs(int(_dp1e.get("quantity") or 0))
                    if _sym1e and _q1e > 0:
                        _dhan_qty_map[_sym1e] = _dhan_qty_map.get(_sym1e, 0) + _q1e
                for _dh1e in _dhan_hld_1e:
                    _sym1e = (_dh1e.get("tradingsymbol") or "").upper()
                    _q1e   = int(_dh1e.get("quantity") or 0) + int(_dh1e.get("t1_quantity") or 0)
                    if _sym1e and _q1e > 0:
                        _dhan_qty_map[_sym1e] = _dhan_qty_map.get(_sym1e, 0) + _q1e

                _synced_avg = 0
                for _mt in _mon_dhan_trades:
                    _key1e = (_mt.tradingsymbol or "").upper()
                    _broker_avg = _dhan_avg_map.get(_key1e)
                    if not _broker_avg or _broker_avg <= 0:
                        continue
                    _cur_entry = float(_mt.entry_price or 0)
                    if abs(_broker_avg - _cur_entry) < 0.01:
                        continue  # already in sync — skip

                    update_entry_price(_mt.id, _broker_avg)
                    _synced_avg += 1
                    _sync_msg = (
                        f"{_mt.tradingsymbol} [{_mt.trade_ref}] entry_price corrected: "
                        f"₹{_cur_entry:.4f} → ₹{_broker_avg:.4f} (from Dhan avg_price)."
                    )
                    log_event(_mt.id, "RECONCILE_DHAN_AVG_SYNC", {
                        "old_entry_price": _cur_entry,
                        "new_entry_price": _broker_avg,
                        "source": "dhan_position_avg",
                        "note": (
                            "Synced to broker weighted-average fill price so "
                            "Monitor P&L matches Holdings P&L."
                        ),
                    })
                    await broadcast_log("RECONCILE_DHAN_AVG_SYNC", _sync_msg, level="INFO")
                    logger.info(f"Reconcile Phase 1e: {_sync_msg}")

                # ── Quantity sync (separate loop, deliberately) ──────────
                # The avg-price loop `continue`s when a price is missing or
                # already correct, which would skip exactly the trades that need
                # this. Phase 1b can't cover it either: its maps come from
                # kite_client, so it skips Dhan trades.
                #
                # RAISE-ONLY. Lowering a Dhan trade here would fight the T+1
                # settlement window (a freshly sold CNC holding can read low for
                # a day); Phase 1b owns the shrink direction for Zerodha with its
                # settlement-aware guards.
                _synced_qty = 0
                _by_symbol: dict = {}
                for _mt in _mon_dhan_trades:
                    _by_symbol.setdefault((_mt.tradingsymbol or "").upper(), []).append(_mt)

                for _key1e, _sym_trades in _by_symbol.items():
                    _broker_qty = int(_dhan_qty_map.get(_key1e) or 0)
                    if _broker_qty <= 0:
                        continue
                    _local_qty = sum(int(t.quantity or 0) for t in _sym_trades)
                    if _local_qty >= _broker_qty:
                        continue
                    if len(_sym_trades) != 1:
                        # Several records share this symbol: no non-arbitrary
                        # owner for the extra shares; guessing corrupts P&L.
                        logger.warning(
                            f"Reconcile Phase 1e: {_key1e} broker qty {_broker_qty} > "
                            f"local {_local_qty}, but {len(_sym_trades)} Dhan trades "
                            f"share this symbol — cannot attribute the extra "
                            f"{_broker_qty - _local_qty} share(s). Left for manual resolution."
                        )
                        continue

                    _qt = _sym_trades[0]
                    _q_before = int(_qt.quantity or 0)
                    update_trade_exits(_qt.id, quantity=_broker_qty)
                    _synced_qty += 1
                    _qty_msg = (
                        f"{_qt.tradingsymbol} [{_qt.trade_ref}] quantity corrected: "
                        f"{_q_before} -> {_broker_qty} shares (from Dhan position/holding). "
                        f"The {_broker_qty - _q_before} extra share(s) were unprotected; "
                        f"SL/target now cover the full position."
                    )
                    log_event(_qt.id, "RECONCILE_DHAN_QTY_SYNC", {
                        "old_quantity": _q_before,
                        "new_quantity": _broker_qty,
                        "source": "dhan_position_holding_qty",
                        "note": (
                            "Broker held more than the terminal was monitoring — "
                            "typically a residual entry fill on an order that was "
                            "later cancelled."
                        ),
                    })
                    await broadcast_log("RECONCILE_DHAN_QTY_SYNC", _qty_msg, level="WARNING")
                    logger.warning(f"Reconcile Phase 1e: {_qty_msg}")

                if _synced_avg or _synced_qty:
                    await broadcast({"type": "POSITIONS_REFRESH"})
                    logger.info(
                        f"Reconcile Phase 1e: synced avg_price for {_synced_avg} and "
                        f"quantity for {_synced_qty} Dhan MONITORING trade(s)."
                    )
                else:
                    logger.debug("Reconcile Phase 1e: all Dhan trades already in sync.")

        except Exception as _phase1e_exc:
            logger.warning(f"Startup reconciliation Phase 1e error (non-fatal): {_phase1e_exc}")

    # ── Phase 2: import untracked positions + holdings ────────────────────────
    try:
        monitored_symbols = get_all_tracked_symbols()
        imported = 0

        _force_set = {(s or "").upper() for s in (force_symbols or set())}
        for sym, pos in pos_map.items():
            if sym in monitored_symbols:
                continue
            product = pos.get("product", "CNC")
            if product in ("MIS", "BO", "CO"):
                continue
            # Skip derivatives (NFO / BFO / CDS / MCX): managed by external
            # systems; still visible in Trade > Positions via the broker API.
            if pos.get("exchange", "NSE").upper() in ("NFO", "BFO", "CDS", "MCX"):
                continue
            qty = pos.get("quantity", 0)
            if qty == 0:
                continue
            # ── Settlement-aware guard ───────────────────────────────────────
            # Just exited via the terminal: the broker may still report a
            # non-zero qty (CNC T+1, poll lag). Don't re-import unless the symbol
            # is in force_symbols.
            if sym.upper() not in _force_set:
                _recent_pos = find_recent_exit(sym, "zerodha", quantity=abs(qty))
                if _recent_pos:
                    _skip_msg = (
                        f"{sym} skipped — manually exited via terminal at "
                        f"{_recent_pos['exit_ts']} ({_recent_pos['source']}). "
                        f"Position will clear on settlement. Use Force Import "
                        f"if you really want to re-track this."
                    )
                    log_event(None, "RECONCILE_SKIPPED", {
                        "tradingsymbol":  sym,
                        "source":         "position",
                        "broker":         "zerodha",
                        "broker_qty":     qty,
                        "exit_ts":        _recent_pos["exit_ts"],
                        "exit_source":    _recent_pos["source"],
                        "suppress_until": _recent_pos["suppress_until"],
                        "exit_registry_id": _recent_pos["id"],
                        "note": (
                            "Reconcile import refused due to recent terminal exit. "
                            "Click Force Import in the UI to override."
                        ),
                    })
                    await broadcast_log("RECONCILE_SKIPPED", _skip_msg, level="INFO")
                    logger.info(f"Reconcile Phase 2 (pos): {_skip_msg}")
                    continue
            else:
                # Force import: clear the exit_registry row so later
                # reconciles stop flagging it.
                _recent_pos = find_recent_exit(sym, "zerodha")
                if _recent_pos:
                    clear_exit_registry_row(_recent_pos["id"])
            token = pos.get("instrument_token")
            avg   = pos.get("average_price") or 0.0
            try:
                trade = create_trade(
                    tradingsymbol=sym,
                    exchange=pos.get("exchange", "NSE"),
                    product=product,
                    direction="BUY" if qty > 0 else "SELL",
                    quantity=abs(qty),
                    entry_price=avg,
                    instrument_token=token,
                    status="MONITORING",
                )
                monitored_symbols.add(sym)
                imported += 1
                msg = (f"{sym} imported from live positions "
                       f"(qty={abs(qty)}, avg=₹{avg}). Monitoring started. [trade #{trade.id}]")
                log_event(trade.id, "RECONCILE_IMPORT", {"source": "position", "symbol": sym, "qty": abs(qty), "avg": avg})
                await broadcast_log("RECONCILE_IMPORT", msg, level="INFO")
            except Exception as ie:
                logger.warning(f"Reconcile Phase 2: failed to import position {sym}: {ie}")

        for sym, hld in hold_map.items():
            if sym in monitored_symbols:
                continue
            qty = (hld.get("quantity") or 0) + (hld.get("t1_quantity") or 0)
            if qty <= 0:
                continue
            # ── Settlement-aware guard (same logic as positions branch) ──────
            if sym.upper() not in _force_set:
                _recent_hld = find_recent_exit(sym, "zerodha", quantity=qty)
                if _recent_hld:
                    _skip_msg = (
                        f"{sym} skipped — manually exited via terminal at "
                        f"{_recent_hld['exit_ts']} ({_recent_hld['source']}). "
                        f"Holding will clear on T+1 settlement. Use Force Import "
                        f"if you really want to re-track this."
                    )
                    log_event(None, "RECONCILE_SKIPPED", {
                        "tradingsymbol":  sym,
                        "source":         "holding",
                        "broker":         "zerodha",
                        "broker_qty":     qty,
                        "exit_ts":        _recent_hld["exit_ts"],
                        "exit_source":    _recent_hld["source"],
                        "suppress_until": _recent_hld["suppress_until"],
                        "exit_registry_id": _recent_hld["id"],
                        "note": (
                            "Reconcile import refused due to recent terminal exit. "
                            "Click Force Import in the UI to override."
                        ),
                    })
                    await broadcast_log("RECONCILE_SKIPPED", _skip_msg, level="INFO")
                    logger.info(f"Reconcile Phase 2 (hld): {_skip_msg}")
                    continue
            else:
                _recent_hld = find_recent_exit(sym, "zerodha")
                if _recent_hld:
                    clear_exit_registry_row(_recent_hld["id"])
            token   = hld.get("instrument_token")
            avg     = hld.get("average_price") or 0.0
            product = "MTF" if (hld.get("mtf") or {}).get("quantity", 0) > 0 else "CNC"
            try:
                trade = create_trade(
                    tradingsymbol=sym,
                    exchange=hld.get("exchange", "NSE"),
                    product=product,
                    direction="BUY",
                    quantity=qty,
                    entry_price=avg,
                    instrument_token=token,
                    status="MONITORING",
                )
                monitored_symbols.add(sym)
                imported += 1
                msg = (f"{sym} imported from holdings "
                       f"(qty={qty}, avg=₹{avg}). Monitoring started. [trade #{trade.id}]")
                log_event(trade.id, "RECONCILE_IMPORT", {"source": "holding", "symbol": sym, "qty": qty, "avg": avg})
                await broadcast_log("RECONCILE_IMPORT", msg, level="INFO")
            except Exception as ie:
                logger.warning(f"Reconcile Phase 2: failed to import holding {sym}: {ie}")

        if imported:
            await broadcast({"type": "POSITIONS_REFRESH"})
            logger.info(f"Reconcile Phase 2: imported {imported} untracked instrument(s).")
        else:
            logger.info("Reconcile Phase 2: all broker positions/holdings already tracked.")
    except Exception as exc:
        logger.warning(f"Startup reconciliation Phase 2 error (non-fatal): {exc}")

    # ── Phase 1b: quantity reconciliation ────────────────────────────────────
    try:
        remaining_active = get_all_monitor_trades()
        sym_groups: dict = defaultdict(list)
        for t in remaining_active:
            if getattr(t, "broker", None) == "dhan":
                continue
            sym_groups[t.tradingsymbol].append(t)

        for sym, trades_for_sym in sym_groups.items():
            broker_qty = 0
            if sym in pos_map:
                broker_qty += abs(pos_map[sym].get("quantity", 0))
            if sym in hold_map:
                hld = hold_map[sym]
                broker_qty += (hld.get("quantity") or 0) + (hld.get("t1_quantity") or 0)
                broker_qty += (hld.get("mtf") or {}).get("quantity", 0)
                broker_qty += hld.get("collateral_quantity") or 0

            local_qty = sum(t.quantity for t in trades_for_sym)

            # Under-count: the broker holds MORE than the terminal monitors, so
            # the difference has no SL and no target. This phase must handle
            # both directions, not only shrink local records.
            #
            # Only raise when the symbol maps to exactly ONE monitored trade:
            # with several there is no non-arbitrary owner for the extra shares,
            # and picking one would corrupt per-trade P&L. Leave that case to the
            # drift alert and the trader.
            if local_qty < broker_qty:
                if len(trades_for_sym) != 1:
                    logger.warning(
                        f"Reconcile Phase 1b: {sym} broker qty {broker_qty} > local "
                        f"{local_qty}, but {len(trades_for_sym)} trades share this "
                        f"symbol — cannot attribute the extra {broker_qty - local_qty} "
                        f"shares unambiguously. Left for manual resolution."
                    )
                    continue
                _u_trade = trades_for_sym[0]
                _u_before = int(_u_trade.quantity or 0)
                update_trade_exits(_u_trade.id, quantity=broker_qty)
                _raise_msg = (
                    f"{sym} [{_u_trade.trade_ref}] qty reconciliation: "
                    f"raised {_u_before} -> {broker_qty} shares to match the broker. "
                    f"The {broker_qty - _u_before} extra share(s) were unprotected; "
                    f"SL/target now cover the full position."
                )
                log_event(_u_trade.id, "RECONCILE_QTY", {
                    "status": "qty_raised", "message": _raise_msg,
                    "broker_qty": broker_qty, "local_qty_before": _u_before,
                    "new_qty": broker_qty,
                })
                await broadcast_log("RECONCILE_QTY", _raise_msg, level="WARNING")
                await broadcast({"type": "POSITIONS_REFRESH"})
                continue

            if local_qty == broker_qty:
                continue

            excess = local_qty - broker_qty
            for trade in sorted(trades_for_sym, key=lambda t: t.id):
                if excess <= 0:
                    break
                if trade.quantity <= excess:
                    excess -= trade.quantity
                    transition_trade_status(trade.id, "MANUALLY_EXITED")
                    prune_msg = (
                        f"{sym} [{trade.trade_ref}] qty reconciliation: "
                        f"broker has {broker_qty}, local total was {local_qty}. "
                        f"Closed stale {trade.quantity}-share record. Auto-closed."
                    )
                    log_event(trade.id, "RECONCILE_QTY", {
                        "status": "qty_pruned", "message": prune_msg,
                        "broker_qty": broker_qty, "local_qty_before": local_qty,
                    })
                    await broadcast_log("RECONCILE_QTY", prune_msg, level="INFO")
                    asyncio.create_task(telegram_alerts.alert_manual_exit(
                        symbol=sym, qty=trade.quantity, ltp=0.0, trade_ref=trade.trade_ref,
                    ))
                else:
                    new_qty = trade.quantity - excess
                    update_trade_exits(trade.id, quantity=new_qty)
                    transition_trade_status(trade.id, "PARTIAL_EXIT")
                    prune_msg = (
                        f"{sym} [{trade.trade_ref}] qty reconciliation: "
                        f"reduced from {trade.quantity} → {new_qty} shares "
                        f"to match broker qty {broker_qty}."
                    )
                    log_event(trade.id, "RECONCILE_QTY", {
                        "status": "qty_reduced", "message": prune_msg,
                        "broker_qty": broker_qty, "new_qty": new_qty,
                    })
                    await broadcast_log("RECONCILE_QTY", prune_msg, level="INFO")
                    asyncio.create_task(telegram_alerts.alert_partial_exit(
                        symbol=sym, qty_exited=excess, qty_remaining=new_qty,
                        ltp=0.0, trade_ref=trade.trade_ref,
                    ))
                    excess = 0
            await broadcast({"type": "POSITIONS_REFRESH"})
    except Exception as exc:
        logger.warning(f"Startup reconciliation Phase 1b error (non-fatal): {exc}")

    # ── Dhan instrument_token sync: Dhan trades carry their OWN security_id ──
    #
    # Dhan trades store the Dhan security_id in Trade.instrument_token
    # (DhanBroker.get_instrument_token), never a Kite token; Dhan prices are
    # looked up via dhan_ltp_by_sid keyed by security_id
    # (app_state.ltp_for_trade). This re-resolves each active Dhan trade's
    # security_id from the Dhan instrument master: a no-op for healthy trades,
    # and it repairs legacy rows that once stored a Kite token (which would
    # otherwise go unmonitored).
    if settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN:
        try:
            # Resolved from the Dhan instrument master only (no Zerodha), so the
            # Dhan WebSocket feed drives SL/Target directly.
            from database import get_db as _get_db, Trade as _TradeModel
            _synced = 0
            with _get_db() as _cdb:
                _dhan_trades = _cdb.query(_TradeModel).filter(
                    _TradeModel.status.in_(["WAITING_ENTRY", "ORDER_PLACED", "MONITORING", "PARTIAL_EXIT"]),
                    _TradeModel.broker == "dhan",
                ).all()
                for _dt in _dhan_trades:
                    try:
                        _sid = dhan_client.get_security_id_as_token(_dt.exchange, _dt.tradingsymbol)
                    except Exception:
                        _sid = None
                    if _sid and _sid != _dt.instrument_token:
                        logger.info(
                            f"Startup: keying Dhan trade {_dt.tradingsymbol} [{_dt.trade_ref}] to its "
                            f"Dhan security_id: {_dt.instrument_token} → {_sid}"
                        )
                        log_event(_dt.id, "DHAN_SECURITY_ID_SYNCED", {
                            "symbol":     _dt.tradingsymbol,
                            "old_token":  _dt.instrument_token,
                            "new_token":  _sid,
                            "source":     "dhan_instruments_master",
                            "note": (
                                "instrument_token set to the Dhan security_id so the Dhan "
                                "feed drives SL/Target directly (Zerodha-independent)."
                            ),
                        })
                        _dt.instrument_token = _sid
                        _synced += 1
                _cdb.commit()
            if _synced:
                logger.info(
                    f"Startup: keyed {_synced} Dhan trade(s) to their Dhan security_id. "
                    f"Resubscribing Dhan feed."
                )
                dhan_supervisor.resubscribe()
        except Exception as _dtc_exc:
            logger.warning(f"Dhan token sync error (non-fatal): {_dtc_exc}")

    # ── Seed holding/position tokens for live ticks ───────────────────────────
    try:
        hold_tokens = [h.get("instrument_token") for h in holdings if h.get("instrument_token")]
        pos_tokens  = [p.get("instrument_token") for p in positions if p.get("instrument_token")]
        set_holding_tokens(hold_tokens)
        set_position_tokens(pos_tokens)
        supervisor.resubscribe()
        logger.info(
            f"Reconcile: seeded {len(hold_tokens)} holding + "
            f"{len(pos_tokens)} position tokens into ticker subscription."
        )
    except Exception as exc:
        logger.warning(f"Reconciliation token subscription error (non-fatal): {exc}")

    _reconciliation_running = False
