"""
routers/holdings.py — Holdings, positions, instruments, kite orders, funds, icebergs.

Routes:
    GET  /api/holdings
    GET  /api/holdings/raw
    POST /api/reconcile
    POST /api/holdings/monitor
    POST /api/holdings/exit
    GET  /api/instruments/search
    GET  /api/instruments
    GET  /api/positions
    GET  /api/orders/kite
    GET  /api/orders/all
    DELETE /api/orders/kite/{order_id}          (deprecated — broker-blind)
    POST /api/orders/{broker}/{order_id}/cancel
    POST /api/orders/{broker}/{order_id}/modify
    POST /api/orders/{broker}/{order_id}/to-market
    GET  /api/quote/{tradingsymbol}
    GET  /api/margins
    GET  /api/funds
    GET  /api/icebergs
    GET  /api/iceberg/{iceberg_id}
    POST /api/iceberg/{iceberg_id}/pause
    POST /api/iceberg/{iceberg_id}/resume
    POST /api/iceberg/{iceberg_id}/cancel
"""
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

import app_state
import kite_client
import dhan_client
import dhan_instruments
import telegram_alerts
from broker_interface import Token
from broadcaster import broadcast, broadcast_log
from config import settings
from utils import is_market_open
from database import (
    log_event,
    get_trade_by_id,
    update_trade_exits,
    transition_trade_status,
    get_monitoring_trades_for_symbol,
    get_active_monitor_trades_for_symbol,
    set_holding_tokens,
    set_position_tokens,
    compute_and_store_r_multiple,
    async_create_trade,
    get_all_icebergs,
    get_iceberg_by_id,
    update_iceberg_status,
    create_order_record,
)
from models import (
    HoldingMonitorRequest,
    HoldingExitRequest,
)
from broker_interface import FundInfo
import order_actions
from order_actions import OrderActionError
from ticker_supervisor import supervisor
from dhan_ticker_supervisor import dhan_supervisor

try:
    from kiteconnect import exceptions as kite_exceptions
except ImportError:
    kite_exceptions = None

router = APIRouter()
logger = logging.getLogger("routers.holdings")


# ── Iceberg helper ────────────────────────────────────────────────────────────

# Last successful Dhan holdings merge. Re-served (tagged stale=True) when a
# later Dhan fetch fails, so the Holdings page doesn't blank.
_last_good_dhan_holdings: list = []


def _iceberg_to_dict(ig) -> dict:
    """Converts an IcebergOrder ORM row to a JSON-safe dict."""
    return {
        "id":                    ig.id,
        "iceberg_ref":           ig.iceberg_ref,
        "trade_id":              ig.trade_id,
        "tradingsymbol":         ig.tradingsymbol,
        "exchange":              ig.exchange,
        "product":               ig.product,
        "direction":             ig.direction,
        "total_quantity":        ig.total_quantity,
        "chunk_size":            ig.chunk_size,
        "legs_total":            ig.legs_total,
        "legs_placed":           ig.legs_placed,
        "legs_filled":           ig.legs_filled,
        "quantity_filled":       ig.quantity_filled,
        "order_type":            ig.order_type,
        "price":                 ig.price,
        "interval_seconds":      ig.interval_seconds,
        "status":                ig.status,
        "current_kite_order_id": ig.current_kite_order_id,
        "avg_fill_price":        ig.avg_fill_price,
        "error_reason":          ig.error_reason,
        "created_at":            ig.created_at,
        "updated_at":            ig.updated_at,
    }


# ── Holdings ──────────────────────────────────────────────────────────────────

@router.get("/api/holdings")
async def get_holdings():
    result = []
    try:
        # ── Zerodha (broker-isolated) ─────────────────────────────────────────
        # Own try/except (broker isolation, see docs/ARCHITECTURE.md): a Zerodha
        # failure such as the daily-expired token must degrade to "no Zerodha
        # holdings", never 500 the endpoint and hide Dhan's holdings.
        raw = await asyncio.to_thread(kite_client.get_holdings)
        logging.info(f"[holdings] Zerodha returned {len(raw)} raw rows")
        for h in raw:
            qty       = h.get("quantity", 0) or 0
            t1qty     = h.get("t1_quantity", 0) or 0
            auth_qty  = h.get("authorised_quantity", 0) or 0
            coll_qty  = h.get("collateral_quantity", 0) or 0
            product   = h.get("product", "CNC")
            mtf_obj   = h.get("mtf") or {}
            mtf_qty   = mtf_obj.get("quantity", 0) or 0
            total     = qty + t1qty + auth_qty
            sym       = h.get("tradingsymbol", "?")
            logging.info(f"[holdings] {sym} qty={qty} t1={t1qty} auth={auth_qty} coll={coll_qty} mtf={mtf_qty} product={product}")
            if total <= 0 and mtf_qty <= 0 and coll_qty <= 0:
                continue
            avg_price = h.get("average_price", 0) or 0
            ltp       = h.get("last_price", 0) or 0
            if total == 0 and mtf_qty > 0:
                avg_price = mtf_obj.get("average_price", 0) or avg_price
                total     = mtf_qty
            if total == 0 and mtf_qty == 0 and coll_qty > 0:
                total = coll_qty
            result.append({
                "tradingsymbol":       h.get("tradingsymbol"),
                "exchange":            h.get("exchange", "NSE"),
                "product":             product,
                "instrument_token":    h.get("instrument_token"),
                "quantity":            qty,
                "t1_quantity":         t1qty + auth_qty,
                "mtf_quantity":        mtf_qty,
                "collateral_quantity": coll_qty,
                "is_pledged":          coll_qty > 0 and qty == 0 and mtf_qty == 0,
                "total_quantity":      total,
                "avg_price":           avg_price,
                "ltp":                 ltp,
                "pnl":                 h.get("pnl", 0),
                "day_change":          h.get("day_change", 0),
                "day_change_pct":      h.get("day_change_percentage", 0),
                "invested_value":      round(avg_price * total, 2),
                "current_value":       round(ltp * total, 2),
                "broker":              "zerodha",
            })
        logging.info(f"[holdings] Returning {len(result)} Zerodha holdings after filter")
    except Exception as zexc:
        # Continue with an empty Zerodha set so Dhan holdings are still returned.
        logging.warning(f"[holdings] Zerodha fetch failed ({zexc}) — serving Dhan-only holdings.")

    try:
        # Merge Dhan holdings if connected.
        global _last_good_dhan_holdings
        dhan_broker = app_state.broker_registry.get("dhan")
        if dhan_broker and dhan_broker.is_connected():
            try:
                dhan_raw = await asyncio.to_thread(dhan_client.get_holdings)
                logging.info(f"[holdings] Dhan returned {len(dhan_raw)} raw rows")
                dhan_rows = []
                for dh in dhan_raw:
                    if not dh.get("tradingsymbol") or (dh.get("total_quantity") or 0) <= 0:
                        continue
                    # Broker isolation: never resolve a Kite instrument_token for a
                    # Dhan holding — its live price would then come from a Zerodha
                    # tick. dhan_client's normalisation already computes ltp/day
                    # change from Dhan data; instrument_token stays None.
                    dh["stale"] = False
                    logging.info(
                        f"[holdings][D] {dh['tradingsymbol']} qty={dh['quantity']} "
                        f"t1={dh['t1_quantity']} avg={dh['avg_price']}"
                    )
                    dhan_rows.append(dh)
                # Cache for the stale fallback below.
                _last_good_dhan_holdings = dhan_rows
                result.extend(dhan_rows)
            except Exception as dhan_exc:
                # Transient Dhan failure: re-serve the last good snapshot, tagged stale.
                if _last_good_dhan_holdings:
                    for dh in _last_good_dhan_holdings:
                        dh["stale"] = True
                    result.extend(_last_good_dhan_holdings)
                    logging.warning(
                        f"[holdings] Dhan fetch failed ({dhan_exc}) — served "
                        f"{len(_last_good_dhan_holdings)} last-good rows (stale)."
                    )
                else:
                    logging.warning(
                        f"[holdings] Dhan fetch failed, no cached snapshot to serve: {dhan_exc}"
                    )

        logging.info(f"[holdings] Returning {len(result)} total holdings")
        h_tokens = [h["instrument_token"] for h in result if h.get("instrument_token")]
        set_holding_tokens(h_tokens)
        supervisor.resubscribe()
        return result
    except Exception as e:
        logging.error(f"[holdings] Error: {e}")
        raise HTTPException(500, str(e))


@router.get("/api/holdings/raw")
async def get_holdings_raw():
    """Debug endpoint — returns exactly what Zerodha sends back, unfiltered."""
    try:
        raw = await asyncio.to_thread(kite_client.get_holdings)
        return {"count": len(raw), "holdings": raw}
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/api/reconcile")
async def manual_reconcile():
    """Manually trigger the startup reconciliation without restarting the server."""
    from background import _startup_reconciliation
    asyncio.create_task(_startup_reconciliation(delay=0), name="manual_reconciliation")
    return {"status": "reconciliation started", "note": "Check the Logs tab — results appear within a few seconds."}


@router.post("/api/reconcile/force-import")
async def force_reconcile_import(payload: dict):
    """
    Re-import a symbol whose previous reconcile attempt was refused because the
    user had recently exited it via the terminal.  The settlement-aware guard
    in loops/reconciliation.py blocks normal Reconcile to prevent re-tracking
    a residual CNC holding (or intraday poll race), but the user can override
    here when they explicitly want to monitor the broker-side position again.

    Request body:
        { "symbols": ["SYMBOL", ...] }   or
        { "symbol":   "SYMBOL" }

    Effect:
        - Each symbol is added to force_symbols when reconciliation runs.
        - Any matching exit_registry row is cleared so future drift checks
          are no longer suppressed.
        - Caller still needs to refresh the UI to see the new MONITORING trade.
    """
    from background import _startup_reconciliation
    raw = payload.get("symbols") or ([payload.get("symbol")] if payload.get("symbol") else [])
    symbols = {(s or "").upper() for s in raw if s}
    if not symbols:
        raise HTTPException(400, "Provide 'symbol' or 'symbols' in the request body.")
    asyncio.create_task(
        _startup_reconciliation(delay=0, force_symbols=symbols),
        name=f"force_import_{'_'.join(sorted(symbols))[:60]}",
    )
    return {
        "status":  "force-import started",
        "symbols": sorted(symbols),
        "note":    "Reconcile is running with suppression overridden for these symbols.",
    }


@router.get("/api/externally-managed")
async def list_externally_managed_route():
    """List every symbol currently tagged as externally-managed."""
    from database import list_externally_managed as _lem
    return {"symbols": _lem()}


@router.post("/api/externally-managed")
async def add_externally_managed_route(payload: dict):
    """
    Manually tag a symbol as externally-managed.  Body: {symbol, broker?, note?}
    Broker defaults to the currently active broker if omitted.
    """
    from database import mark_externally_managed as _mem
    sym  = (payload.get("symbol") or "").strip().upper()
    if not sym:
        raise HTTPException(400, "symbol is required")
    brk  = (payload.get("broker") or app_state.active_broker_name or "zerodha").lower()
    note = payload.get("note")
    created = _mem(tradingsymbol=sym, broker=brk, source="MANUAL_TAG", note=note)
    return {"status": "tagged", "created": created, "symbol": sym, "broker": brk}


@router.delete("/api/externally-managed")
async def remove_externally_managed_route(symbol: str = Query(...), broker: str = Query(None)):
    """Remove an externally-managed tag.  Caller passes ?symbol=X&broker=Y."""
    from database import unmark_externally_managed as _uem
    sym = (symbol or "").strip().upper()
    if not sym:
        raise HTTPException(400, "symbol is required")
    brk = (broker or app_state.active_broker_name or "zerodha").lower()
    deleted = _uem(tradingsymbol=sym, broker=brk)
    return {"status": "ok", "deleted": deleted, "symbol": sym, "broker": brk}


@router.post("/api/holdings/monitor")
async def monitor_holding(req: HoldingMonitorRequest):
    try:
        req_broker = (req.broker or "").strip().lower() or app_state.active_broker_name

        if req_broker == "dhan":
            if req.instrument_token:
                token = int(req.instrument_token)
                logger.info(
                    f"[monitor] Dhan security_id for {req.tradingsymbol}: "
                    f"{token} (from API response — authoritative)"
                )
            else:
                try:
                    token = dhan_client.get_security_id_as_token(req.exchange, req.tradingsymbol)
                    if token:
                        logger.info(
                            f"[monitor] Dhan security_id for {req.tradingsymbol}: "
                            f"{token} (from scrip master CSV — may be stale)"
                        )
                except Exception as _tok_err:
                    logger.warning(
                        f"[monitor] Dhan security_id lookup failed for "
                        f"{req.tradingsymbol}: {_tok_err}"
                    )
                    token = None
                if not token:
                    logger.warning(
                        f"[monitor] No Dhan security_id for {req.tradingsymbol} "
                        f"({req.exchange}) — monitoring will use REST polling only. "
                        f"Run POST /api/instruments/dhan/refresh if this persists."
                    )
        else:
            try:
                _tok_obj = app_state.broker.get_instrument_token(req.exchange, req.tradingsymbol)
                # get_instrument_token() returns a broker-tagged Token; unwrap to
                # a plain int like the Dhan branch. A Token compared to the int
                # DB column is never equal (spurious "corrections" every call),
                # and a Token can't be stored in the Integer column.
                token = _tok_obj.value if isinstance(_tok_obj, Token) else _tok_obj
            except Exception as _tok_err:
                logger.warning(
                    f"[monitor] Instrument token lookup failed for "
                    f"{req.tradingsymbol}: {_tok_err}"
                )
                token = None
            if not token:
                raise HTTPException(
                    404,
                    f"Instrument '{req.tradingsymbol}' not found on Zerodha {req.exchange}. "
                    f"Check the symbol spelling or run POST /api/instruments/refresh."
                )

        # Upsert: update existing MONITORING trade for this symbol+broker
        existing = get_monitoring_trades_for_symbol(req.tradingsymbol, broker=req_broker)
        if existing:
            primary = existing[0]
            for dup in existing[1:]:
                transition_trade_status(dup.id, "MANUALLY_EXITED")
                log_event(dup.id, "HOLDING_MONITOR_DUPLICATE_REMOVED", {"kept_id": primary.id})
            update_trade_exits(
                primary.id,
                target_price=req.target_price,
                sl_price=req.sl_price,
                entry_price=req.avg_price,
                quantity=req.quantity,
            )
            if token and token != primary.instrument_token:
                from database import get_db
                from database import Trade as _Trade
                with get_db() as _db:
                    _row = _db.query(_Trade).filter(_Trade.id == primary.id).first()
                    if _row:
                        logger.info(
                            f"[monitor] Correcting instrument_token for {req.tradingsymbol} "
                            f"[{primary.trade_ref}]: {primary.instrument_token} → {token}"
                        )
                        _row.instrument_token = token
                        _db.commit()
            supervisor.resubscribe()
            dhan_supervisor.resubscribe()
            log_event(primary.id, "HOLDING_MONITOR_UPDATED", {
                "symbol": req.tradingsymbol,
                "broker": req_broker,
                "target_price": req.target_price,
                "sl_price": req.sl_price,
                "instrument_token": token,
            })
            return {"trade_id": primary.id, "trade_ref": primary.trade_ref, "updated": True}

        # The Dhan branch may continue with token=None so an EXISTING trade
        # can still be updated, but a NEW trade needs a token: create_trade()
        # rejects None (it could never match a price tick). Return 404 like the
        # Zerodha branch instead of a raw 500.
        if not token:
            raise HTTPException(
                404,
                f"Could not resolve a Dhan instrument token for "
                f"'{req.tradingsymbol}' ({req.exchange}) — this holding cannot "
                f"be auto-monitored yet. Run POST /api/instruments/dhan/refresh "
                f"and try again."
            )

        # No existing trade — create fresh
        trade = await async_create_trade(
            tradingsymbol=req.tradingsymbol,
            exchange=req.exchange,
            product=req.product,
            direction=req.direction,
            quantity=req.quantity,
            entry_price=req.avg_price,
            instrument_token=token,
            target_price=req.target_price,
            sl_price=req.sl_price,
            status="MONITORING",
            broker=req_broker,
        )
        supervisor.resubscribe()
        dhan_supervisor.resubscribe()
        log_event(trade.id, "HOLDING_MONITORED", {
            "symbol": req.tradingsymbol, "qty": req.quantity, "avg_price": req.avg_price
        })
        return {"trade_id": trade.id, "trade_ref": trade.trade_ref, "updated": False}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


@router.post("/api/holdings/exit")
async def exit_holding(req: HoldingExitRequest):
    try:
        # BUY here ("add to position") is new capital, so it gets the same
        # gates as POST /api/trade (circuit breaker, MARKET_HOURS_GUARD).
        # SELL is an exit and deliberately ungated, like all exits.
        if req.direction == "BUY":
            if app_state.circuit_breaker_tripped:
                logging.warning(
                    f"holdings/exit BLOCKED by circuit breaker: {req.tradingsymbol} BUY "
                    f"(day P&L ₹{app_state.day_realized_pnl:+.2f}, limit ₹{app_state.circuit_breaker_limit:+.2f})"
                )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Circuit breaker active — adding to a position blocked. "
                        f"Day P&L: ₹{app_state.day_realized_pnl:+.2f} "
                        f"(limit: ₹{app_state.circuit_breaker_limit:+.2f}). "
                        f"Reset via POST /api/risk/circuit-breaker/reset"
                    ),
                )
            if settings.MARKET_HOURS_GUARD and not is_market_open():
                logging.warning(
                    f"holdings/exit BLOCKED by market hours guard: {req.tradingsymbol} BUY "
                    f"— market is closed."
                )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Market is closed — adding to a position is blocked outside "
                        "09:15–15:30 IST Mon–Fri."
                    ),
                )
        if req.order_type == "LIMIT" and not req.price:
            raise HTTPException(400, "price is required for LIMIT orders")
        if req.direction == "BUY":
            # New exposure: same fat-finger caps as a new entry (breaker checked above).
            import risk_checks
            risk_checks.check_quantity_cap(int(req.quantity))
            risk_checks.check_value_cap(int(req.quantity), req.price or getattr(req, "ltp", None))
        _exit_broker_name = (req.broker or "").strip().lower() or app_state.active_broker_name
        _exit_broker = app_state.broker_registry.get(_exit_broker_name, app_state.broker)
        logging.info(f"[holdings/exit] {req.tradingsymbol}: using broker={_exit_broker_name}")
        # BUY (gated above) goes through place_entry_order like any new entry.
        place_fn = _exit_broker.place_exit_order if req.direction == "SELL" else _exit_broker.place_entry_order
        kite_order_id = await place_fn(
            tradingsymbol=req.tradingsymbol,
            exchange=req.exchange,
            transaction_type=req.direction,
            quantity=req.quantity,
            product=req.product,
            order_type=req.order_type,
            price=req.price if req.order_type == "LIMIT" else None,
            ltp=req.ltp,
        )
        log_event(None, "HOLDING_ORDER", {
            "symbol": req.tradingsymbol, "direction": req.direction,
            "qty": req.quantity, "order_type": req.order_type,
        })

        # Sync Monitor state
        trades = get_active_monitor_trades_for_symbol(req.tradingsymbol)
        if trades:
            # Record the order against the first affected trade so order sync /
            # reconciliation can verify the fill (a rejected or partial fill
            # would otherwise be invisible). kite_order_id is unique per Order
            # row, so it attaches to one trade only — best effort.
            try:
                create_order_record(
                    trade_id=trades[0].id,
                    order_type="EXIT_MANUAL",
                    direction=req.direction,
                    quantity=req.quantity,
                    order_variety="regular",
                    kite_order_id=kite_order_id,
                )
            except Exception as _rec_exc:
                logging.error(
                    f"[holdings/exit] create_order_record failed for "
                    f"{req.tradingsymbol} order {kite_order_id}: {_rec_exc} — "
                    f"reconciliation will need to recover this manually."
                )
            remaining = req.quantity
            for trade in trades:
                if remaining <= 0:
                    break
                if remaining >= trade.quantity:
                    remaining -= trade.quantity
                    transition_trade_status(trade.id, "MANUALLY_EXITED")
                    r_mult = compute_and_store_r_multiple(trade.id, req.ltp or req.price or 0.0)
                    log_event(trade.id, "HOLDING_EXIT_SYNCED", {
                        "symbol": req.tradingsymbol, "qty_exited": trade.quantity,
                        "kite_order_id": kite_order_id,
                    })
                    await broadcast_log(
                        "MANUALLY_EXITED",
                        f"{req.tradingsymbol} [{trade.trade_ref}] fully exited via Holdings tab.",
                        level="INFO", trade_id=trade.id,
                    )
                    asyncio.create_task(telegram_alerts.alert_manual_exit(
                        symbol=req.tradingsymbol,
                        qty=trade.quantity,
                        ltp=req.ltp or req.price or 0.0,
                        trade_ref=trade.trade_ref,
                        r_multiple=r_mult,
                    ))
                else:
                    new_qty = trade.quantity - remaining
                    update_trade_exits(trade.id, quantity=new_qty)
                    transition_trade_status(trade.id, "PARTIAL_EXIT")
                    log_event(trade.id, "HOLDING_PARTIAL_EXIT_SYNCED", {
                        "symbol": req.tradingsymbol, "qty_exited": remaining,
                        "qty_remaining": new_qty, "kite_order_id": kite_order_id,
                    })
                    await broadcast_log(
                        "PARTIAL_EXIT",
                        f"{req.tradingsymbol} [{trade.trade_ref}] partial exit "
                        f"{remaining} shares via Holdings tab. Remaining: {new_qty}.",
                        level="INFO", trade_id=trade.id,
                    )
                    asyncio.create_task(telegram_alerts.alert_partial_exit(
                        symbol=req.tradingsymbol,
                        qty_exited=remaining,
                        qty_remaining=new_qty,
                        ltp=req.price or 0.0,
                        trade_ref=trade.trade_ref,
                    ))
                    remaining = 0
            await broadcast({"type": "POSITIONS_REFRESH"})

        return {"kite_order_id": kite_order_id}
    except HTTPException:
        raise
    except Exception as e:
        if kite_exceptions and isinstance(e, (
            kite_exceptions.InputException, kite_exceptions.OrderException,
        )):
            raise HTTPException(400, str(e))
        raise HTTPException(500, str(e))


# ── Instruments / Quote ───────────────────────────────────────────────────────

@router.get("/api/instruments/search")
async def search_instruments(q: str = Query(""), exchange: str = Query("NSE")):
    try:
        results = await asyncio.to_thread(kite_client.search_instruments, q, exchange)
        return results[:10]
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/instruments")
async def search_instruments_alias(q: str = Query(""), exchange: str = Query("NSE")):
    """Frontend-facing instrument search. Returns { results: [...] }"""
    try:
        raw = await asyncio.to_thread(kite_client.search_instruments, q, exchange)
        results = [
            {
                "symbol":           r.get("tradingsymbol"),
                "name":             r.get("name", ""),
                "exchange":         r.get("exchange", exchange),
                "instrument_token": r.get("instrument_token"),
                "lot_size":         r.get("lot_size", 1),
                "tick_size":        r.get("tick_size", 0.05),
            }
            for r in raw[:10]
        ]
        return {"results": results}
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/positions")
async def get_positions():
    """Returns the cached positions snapshot (refreshed every 2.5 s by the
    positions_poller background loop).  Falls back to a live fetch on cold
    start (cache empty) or if the poller has not yet populated it.
    """
    import time as _time
    from loops.positions_poller import fetch_positions_snapshot

    age = _time.monotonic() - app_state.cached_positions_ts
    if app_state.cached_positions and age <= app_state._POSITIONS_CACHE_TTL:
        return app_state.cached_positions

    # Cold-start or stale cache — fetch live and populate
    try:
        snapshot = await fetch_positions_snapshot()
        app_state.cached_positions    = snapshot
        app_state.cached_positions_ts = _time.monotonic()
        return snapshot
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/dhan/quota")
async def get_dhan_quota():
    """Dhan REST consumption against its published per-bucket ceilings.

    Check this before blaming the token: quota rejections look like auth
    failures. `order.pct_of_limit.hour` matters most — /v2/orders and
    /v2/trades/ share a 1,000/hour, 7,000/day bucket that Dhan counts
    server-side and a restart does NOT reset.
    """
    return {
        "buckets": dhan_client.quota_report(),
        "note": ("Dhan meters hour/day server-side per client id; restarting "
                 "this process does not clear them."),
    }


@router.get("/api/positions/status")
async def get_positions_status():
    """Which brokers failed the last positions fetch, and how stale we are.

    /api/positions returns a bare list, so an empty response alone can't
    distinguish "flat book" from "broker unreachable". The WS POSITIONS_UPDATE
    carries the same info in `degraded`; this serves the REST fallback.
    """
    import time as _time
    degraded = list(app_state.positions_degraded or [])
    return {
        "degraded":     degraded,
        "ok":           not degraded,
        "snapshot_age_s": round(_time.monotonic() - app_state.cached_positions_ts, 1)
                          if app_state.cached_positions_ts else None,
    }


@router.get("/api/orders/kite")
async def get_kite_orders():
    """Returns Zerodha's full order book — open, completed, rejected, cancelled."""
    try:
        orders = await asyncio.to_thread(kite_client.get_orders)
        try:
            trades_list = await asyncio.to_thread(kite_client.get_trades)
        except Exception:
            trades_list = []
        trades_map: dict = {}
        for t in trades_list:
            oid = str(t.get("order_id", ""))
            trades_map.setdefault(oid, []).append(t)

        result = []
        for o in orders:
            oid = str(o.get("order_id", ""))
            fills = trades_map.get(oid, [])
            result.append({
                "order_id":         oid,
                "tradingsymbol":    o.get("tradingsymbol"),
                "exchange":         o.get("exchange"),
                "transaction_type": o.get("transaction_type"),
                "quantity":         o.get("quantity", 0),
                "pending_quantity": o.get("pending_quantity", 0),
                "filled_quantity":  o.get("filled_quantity", 0),
                "price":            o.get("price", 0),
                "average_price":    o.get("average_price", 0),
                "trigger_price":    o.get("trigger_price", 0),
                "product":          o.get("product"),
                "order_type":       o.get("order_type"),
                "variety":          o.get("variety"),
                "status":           o.get("status"),
                "status_message":   o.get("status_message", ""),
                "placed_at":        str(o.get("order_timestamp") or o.get("placed_at") or ""),
                "exchange_timestamp": str(o.get("exchange_timestamp") or ""),
                "fills":            [
                    {
                        "trade_id":    t.get("trade_id"),
                        "quantity":    t.get("quantity"),
                        "fill_price":  t.get("average_price"),
                        "fill_time":   str(t.get("fill_timestamp") or ""),
                    }
                    for t in fills
                ],
            })
        return result
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/orders/all")
async def get_all_orders():
    """
    Returns the merged order book for ALL connected brokers (Zerodha + Dhan).
    Each order has a 'broker' field: 'zerodha' or 'dhan'.
    Fills (trade executions) are attached to each order under 'fills'.

    Returns {"orders": [...], "degraded": [...]}: `degraded` names brokers
    whose fetch failed, so "zero working orders" is never confused with
    "order book failed to load".
    """
    combined = []
    degraded: list = []

    # ── Zerodha ──────────────────────────────────────────────────────────────
    try:
        kite_orders = await asyncio.to_thread(kite_client.get_orders)
        try:
            kite_trades = await asyncio.to_thread(kite_client.get_trades)
        except Exception:
            kite_trades = []
        trades_map: dict = {}
        for t in kite_trades:
            oid = str(t.get("order_id", ""))
            trades_map.setdefault(oid, []).append(t)

        for o in kite_orders:
            oid   = str(o.get("order_id", ""))
            fills = trades_map.get(oid, [])
            combined.append({
                "broker":           "zerodha",
                "order_id":         oid,
                "tradingsymbol":    o.get("tradingsymbol"),
                "exchange":         o.get("exchange"),
                "transaction_type": o.get("transaction_type"),
                "quantity":         o.get("quantity", 0),
                "pending_quantity": o.get("pending_quantity", 0),
                "filled_quantity":  o.get("filled_quantity", 0),
                "price":            o.get("price", 0),
                "average_price":    o.get("average_price", 0),
                "trigger_price":    o.get("trigger_price", 0),
                "product":          o.get("product"),
                "order_type":       o.get("order_type"),
                "variety":          o.get("variety"),
                "status":           o.get("status"),
                "status_message":   o.get("status_message", ""),
                "placed_at":        str(o.get("order_timestamp") or o.get("placed_at") or ""),
                "exchange_timestamp": str(o.get("exchange_timestamp") or ""),
                "fills": [
                    {
                        "trade_id":   t.get("trade_id"),
                        "quantity":   t.get("quantity"),
                        "fill_price": t.get("average_price"),
                        "fill_time":  str(t.get("fill_timestamp") or ""),
                    }
                    for t in fills
                ],
            })
    except Exception as exc:
        logger.warning(f"/api/orders/all Zerodha fetch failed: {exc}")
        degraded.append({"broker": "zerodha", "error": str(exc)})

    # ── Dhan ─────────────────────────────────────────────────────────────────
    try:
        if "dhan" in app_state.broker_registry and app_state.broker_registry["dhan"].is_connected():
            # get_orders() merges the trade book itself and both calls share an
            # adaptive cache: never fetch /v2/trades/ redundantly — this tab
            # polls every 8 s against Dhan's 1,000/hour order-bucket ceiling.
            dhan_orders = await asyncio.to_thread(dhan_client.get_orders)   # already fully normalised + broker='dhan'
            # Only fetch the trade book when a filled order still lacks fills
            # (get_orders() already attaches memoised fills).
            _need_tb = any(o.get("status") in ("COMPLETE", "PART_TRADED") and not o.get("fills")
                           for o in dhan_orders)
            dhan_trades = (await asyncio.to_thread(dhan_client.get_trade_book)) if _need_tb else []
            # Group dhan trade-book entries by order_id for fill injection
            dhan_fills_map: dict = {}
            for t in dhan_trades:
                oid = str(t.get("order_id", ""))
                dhan_fills_map.setdefault(oid, []).append({
                    "trade_id":   t.get("trade_id"),
                    "quantity":   t.get("quantity"),
                    "fill_price": t.get("fill_price"),
                    "fill_time":  t.get("fill_time"),
                })
            for o in dhan_orders:
                oid   = o.get("order_id", "")
                fills = dhan_fills_map.get(oid) or o.get("fills") or []
                o["fills"] = fills
                # Dhan can return averagePrice=0 for filled orders; backfill it
                # with the VWAP of the trade-book fills.
                if o.get("average_price", 0) == 0 and fills:
                    total_qty = sum(f.get("quantity") or 0 for f in fills)
                    total_val = sum(
                        (f.get("fill_price") or 0) * (f.get("quantity") or 0)
                        for f in fills
                    )
                    if total_qty > 0:
                        o["average_price"] = round(total_val / total_qty, 2)
            combined.extend(dhan_orders)
    except Exception as exc:
        logger.warning(f"/api/orders/all Dhan fetch failed: {exc}")
        degraded.append({"broker": "dhan", "error": str(exc)})

    # Sort by placed_at descending so newest orders appear first
    combined.sort(key=lambda o: o.get("placed_at") or "", reverse=True)
    return {"orders": combined, "degraded": degraded}


# ── Order actions (broker-scoped) ─────────────────────────────────────────────
#
# These three endpoints back the Cancel / Modify / To-Market buttons in the
# Orders tab.  Three properties matter and are easy to get wrong:
#
#   1. The broker comes from the URL via app_state.broker_registry — NEVER
#      app_state.broker. The active broker can differ from the one that placed
#      the order, and a Dhan order must go through the Dhan adapter.
#
#   2. They work on ANY order in the broker's book, including ones placed
#      directly in the Zerodha or Dhan app that have no terminal Order record.
#      All state comes from the broker; nothing is read from the local DB.
#
#   3. To-Market is sized off the PENDING quantity, so a partially filled order
#      converts only the residual.  See order_actions.py.


class ModifyOrderRequest(BaseModel):
    """All fields optional — None means 'leave this as the broker has it'."""
    price:         Optional[float] = None
    quantity:      Optional[int]   = None
    trigger_price: Optional[float] = None
    order_type:    Optional[str]   = None


def _order_action_error(exc: OrderActionError) -> HTTPException:
    """OrderActionError is always a user-facing, expected condition -> 400."""
    return HTTPException(400, str(exc))


@router.post("/api/orders/{broker}/{order_id}/cancel")
async def cancel_broker_order(broker: str, order_id: str):
    """Cancel whatever quantity is still working on this order."""
    try:
        result = await order_actions.cancel(broker, order_id)
    except OrderActionError as e:
        raise _order_action_error(e)
    except Exception as e:
        logger.exception(f"cancel {broker}/{order_id} failed: {e}")
        raise HTTPException(500, str(e))

    log_event(None, "ORDER_CANCELLED", result)
    await broadcast_log(
        "ORDER_CANCELLED",
        f"Cancelled {result['cancelled_quantity']} qty of "
        f"{result['tradingsymbol']} ({broker.upper()[:1]}) — order {order_id}.",
        level="INFO",
    )
    return {"status": "cancelled", **result}


@router.post("/api/orders/{broker}/{order_id}/modify")
async def modify_broker_order(broker: str, order_id: str, req: ModifyOrderRequest):
    """Reprice or resize a working order in place."""
    try:
        result = await order_actions.modify(
            broker, order_id,
            price=req.price,
            quantity=req.quantity,
            trigger_price=req.trigger_price,
            order_type=req.order_type,
        )
    except OrderActionError as e:
        raise _order_action_error(e)
    except Exception as e:
        logger.exception(f"modify {broker}/{order_id} failed: {e}")
        raise HTTPException(500, str(e))

    log_event(None, "ORDER_MODIFIED", result)
    _bits = []
    if req.price is not None:
        _bits.append(f"price -> Rs.{req.price}")
    if req.quantity is not None:
        _bits.append(f"qty -> {req.quantity}")
    if req.trigger_price is not None:
        _bits.append(f"trigger -> Rs.{req.trigger_price}")
    await broadcast_log(
        "ORDER_MODIFIED",
        f"Modified {result['tradingsymbol']} ({broker.upper()[:1]}): "
        f"{', '.join(_bits) or 'no-op'} — order {result['order_id']}.",
        level="INFO",
    )
    return {"status": "modified", **result}


@router.post("/api/orders/{broker}/{order_id}/to-market")
async def convert_broker_order_to_market(broker: str, order_id: str):
    """
    Cancel the working portion and re-place it as a market-protection order
    for instant execution.  Only the residual is converted.
    """
    try:
        result = await order_actions.convert_to_market(broker, order_id)
    except OrderActionError as e:
        raise _order_action_error(e)
    except Exception as e:
        logger.exception(f"to-market {broker}/{order_id} failed: {e}")
        raise HTTPException(500, str(e))

    log_event(None, "ORDER_CONVERTED_TO_MARKET", result)
    await broadcast_log(
        "ORDER_CONVERTED_TO_MARKET",
        f"{result['tradingsymbol']} ({broker.upper()[:1]}): "
        f"{result['converted_quantity']} qty LIMIT -> MARKET-protection "
        f"(new order {result['order_id']}).",
        level="INFO",
    )
    return {"status": "converted", **result}


@router.delete("/api/orders/kite/{order_id}")
async def cancel_kite_order(order_id: str, variety: str = Query("regular")):
    """
    DEPRECATED — use POST /api/orders/{broker}/{order_id}/cancel.

    Searches every connected broker's order book for the ID and acts through
    the broker that owns it (never app_state.broker).
    """
    logger.warning(
        f"DELETE /api/orders/kite/{order_id} is deprecated — "
        f"use POST /api/orders/{{broker}}/{{order_id}}/cancel."
    )
    last_error = None
    for name, brk in app_state.broker_registry.items():
        try:
            if not brk.is_connected():
                continue
            found = await order_actions.fetch_broker_order(brk, order_id)
            if found is None:
                continue
            result = await order_actions.cancel(name, order_id, variety=variety)
            log_event(None, "ORDER_CANCELLED", result)
            return {"status": "cancelled", **result}
        except OrderActionError as e:
            last_error = e
        except Exception as e:
            last_error = e
    if last_error:
        raise HTTPException(400, str(last_error))
    raise HTTPException(404, f"Order {order_id} not found at any connected broker.")


@router.get("/api/quote/{tradingsymbol}")
async def get_quote(tradingsymbol: str, exchange: str = Query("NSE")):
    try:
        quote      = await asyncio.to_thread(kite_client.get_quote, exchange, tradingsymbol)
        ohlc       = quote.get("ohlc") or {}
        last_price = quote.get("last_price")
        prev_close = ohlc.get("close")
        net_change = quote.get("net_change") or 0
        change_pct = (
            round(net_change / prev_close * 100, 2)
            if prev_close and prev_close > 0
            else None
        )
        return {
            "ltp":              last_price,
            "open":             ohlc.get("open"),
            "high":             ohlc.get("high"),
            "low":              ohlc.get("low"),
            "close":            prev_close,
            "volume":           quote.get("volume"),
            "change":           net_change,
            "change_pct":       change_pct,
            "instrument_token": quote.get("instrument_token"),
        }
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/margins")
async def get_margins():
    """Returns available cash, available margin, and used margin for the active broker."""
    try:
        info = await asyncio.to_thread(app_state.broker.get_funds)
        return {
            "available_cash":   round(info.available_cash, 2),
            "available_margin": round(info.available_margin, 2),
            "used_margin":      round(info.used_margin, 2),
            "collateral":       round(info.withdrawal_balance or 0, 2),
        }
    except Exception as e:
        raise HTTPException(500, str(e))


# ── /api/funds cache ─────────────────────────────────────────────────────────
# The frontend polls every 4 s; a 15 s TTL stops margin figures flickering
# (they only change on a trade or funds transfer).
import time as _time


@router.get("/api/funds")
async def get_funds():
    """Returns normalised FundInfo for every broker, fetched in parallel."""
    if app_state.funds_cache and (_time.time() - app_state.funds_cache_ts) < app_state._FUNDS_CACHE_TTL:
        return app_state.funds_cache
    async def _fetch(name: str, b) -> tuple:
        try:
            info = await asyncio.to_thread(b.get_funds)
            return name, info
        except Exception as exc:
            logger.warning(f"get_funds({name}): {exc}")
            return name, FundInfo(available_cash=0, used_margin=0, total_net=0)

    connected = [(n, b) for n, b in app_state.broker_registry.items() if b.is_connected()]
    results   = await asyncio.gather(*[_fetch(n, b) for n, b in connected])

    # Always report BOTH brokers in the response — disconnected ones get a
    # zeroed entry tagged with connected=False so the UI can grey them out
    # instead of hiding them.
    brokers_out = {}
    total_cash       = 0.0
    total_margin_use = 0.0
    total_margin_av  = 0.0
    total_net        = 0.0
    connected_names  = {name for name, _ in results}
    for name, info in results:
        brokers_out[name] = {
            "connected":           True,
            "available_cash":      round(info.available_cash, 2),
            "used_margin":         round(info.used_margin, 2),
            "available_margin":    round(getattr(info, "available_margin", 0.0) or 0, 2),
            "total_net":           round(info.total_net, 2),
            "withdrawal_balance":  round(info.withdrawal_balance or 0, 2),
        }
        total_cash       += info.available_cash
        total_margin_use += info.used_margin
        total_margin_av  += getattr(info, "available_margin", 0.0) or 0
        total_net        += info.total_net

    # Surface every registered broker, not just the connected ones.
    for expected in ("zerodha", "dhan"):
        if expected not in connected_names:
            brokers_out.setdefault(expected, {
                "connected":          False,
                "available_cash":     0.0,
                "used_margin":        0.0,
                "available_margin":   0.0,
                "total_net":          0.0,
                "withdrawal_balance": 0.0,
            })

    result = {
        "total": {
            "available_cash":   round(total_cash, 2),
            "used_margin":      round(total_margin_use, 2),
            "available_margin": round(total_margin_av, 2),
            "total_net":        round(total_net, 2),
        },
        "brokers": brokers_out,
    }
    app_state.funds_cache    = result
    app_state.funds_cache_ts = _time.time()
    return result


# ── Iceberg Order API ─────────────────────────────────────────────────────────

@router.get("/api/icebergs")
async def list_icebergs():
    """Returns all iceberg orders, newest first."""
    try:
        return [_iceberg_to_dict(ig) for ig in get_all_icebergs()]
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/iceberg/{iceberg_id}")
async def get_iceberg(iceberg_id: int):
    ig = get_iceberg_by_id(iceberg_id)
    if not ig:
        raise HTTPException(404, "Iceberg not found")
    return _iceberg_to_dict(ig)


@router.post("/api/iceberg/{iceberg_id}/pause")
async def pause_iceberg(iceberg_id: int):
    ig = get_iceberg_by_id(iceberg_id)
    if not ig:
        raise HTTPException(404, "Iceberg not found")
    if ig.status != "ACTIVE":
        raise HTTPException(400, f"Iceberg is not ACTIVE (current: {ig.status})")
    update_iceberg_status(iceberg_id, "PAUSED")
    log_event(None, "ICEBERG_PAUSED", {"iceberg_id": iceberg_id})
    await broadcast({"type": "ICEBERG_UPDATE", "data": {"id": iceberg_id, "status": "PAUSED"}})
    return {"status": "PAUSED"}


@router.post("/api/iceberg/{iceberg_id}/resume")
async def resume_iceberg(iceberg_id: int):
    ig = get_iceberg_by_id(iceberg_id)
    if not ig:
        raise HTTPException(404, "Iceberg not found")
    if ig.status != "PAUSED":
        raise HTTPException(400, f"Iceberg is not PAUSED (current: {ig.status})")
    # Never resume buying onto a closed trade.
    _rs_trade = get_trade_by_id(ig.trade_id) if ig.trade_id else None
    if _rs_trade is not None and _rs_trade.status not in (
            "MONITORING", "PARTIAL_EXIT", "ORDER_PLACED", "WAITING_ENTRY"):
        raise HTTPException(409, f"Trade is {_rs_trade.status} — iceberg cannot be resumed")
    update_iceberg_status(iceberg_id, "ACTIVE")
    log_event(None, "ICEBERG_RESUMED", {"iceberg_id": iceberg_id})
    await broadcast({"type": "ICEBERG_UPDATE", "data": {"id": iceberg_id, "status": "ACTIVE"}})
    return {"status": "ACTIVE"}


@router.post("/api/iceberg/{iceberg_id}/cancel")
async def cancel_iceberg(iceberg_id: int):
    ig = get_iceberg_by_id(iceberg_id)
    if not ig:
        raise HTTPException(404, "Iceberg not found")
    if ig.status in ("COMPLETED", "CANCELLED"):
        raise HTTPException(400, f"Iceberg is already {ig.status}")
    if ig.current_kite_order_id:
        try:
            # Use the broker that PLACED this leg, not the currently active one.
            _ig_trade  = get_trade_by_id(ig.trade_id) if ig.trade_id else None
            _ig_bname  = (getattr(_ig_trade, "broker", None) or "zerodha").lower()
            _ig_broker = app_state.broker_registry.get(_ig_bname, app_state.broker)
            await _ig_broker.cancel_order(ig.current_kite_order_id)
            logger.info(
                f"Cancelled in-flight child order {ig.current_kite_order_id} "
                f"for iceberg {iceberg_id} via {_ig_bname}"
            )
        except Exception as exc:
            logger.warning(f"Could not cancel child order {ig.current_kite_order_id}: {exc}")
    update_iceberg_status(iceberg_id, "CANCELLED")
    app_state.iceberg_runtime.pop(iceberg_id, None)
    log_event(None, "ICEBERG_CANCELLED", {"iceberg_id": iceberg_id})
    await broadcast({"type": "ICEBERG_UPDATE", "data": {"id": iceberg_id, "status": "CANCELLED"}})
    await broadcast_log(
        "ICEBERG_CANCELLED",
        f"Iceberg {ig.iceberg_ref} ({ig.tradingsymbol}) cancelled by user.",
        level="WARNING",
    )
    return {"status": "CANCELLED"}


# ── Investment / Pledged tagging endpoints ─────────────────────────────────
# source="INVESTMENT" → long-term holding, permanently silent in drift detector
# source="PLEDGED"    → pledged collateral — silent + future exit guard hook
#
# GET    /api/holdings/investment-tags   — list all tagged symbols
# POST   /api/holdings/mark-investment  — tag as INVESTMENT or PLEDGED
# DELETE /api/holdings/mark-investment  — remove tag

@router.get("/api/holdings/investment-tags")
async def list_investment_tags():
    """Return all holdings tagged as INVESTMENT or PLEDGED."""
    from database import list_externally_managed as _lem
    all_tags = _lem()
    filtered = [t for t in all_tags if t.get("source") in ("INVESTMENT", "PLEDGED")]
    return {"tags": filtered}


@router.post("/api/holdings/mark-investment")
async def mark_investment(payload: dict):
    """
    Tag a holding as INVESTMENT or PLEDGED.
    Body: { symbol: str, broker?: str, type?: "INVESTMENT"|"PLEDGED", note?: str }
    """
    from database import mark_externally_managed as _mem, log_event as _le
    sym = (payload.get("symbol") or "").strip().upper()
    if not sym:
        raise HTTPException(400, "symbol is required")
    brk      = (payload.get("broker") or app_state.active_broker_name or "zerodha").lower()
    tag_type = (payload.get("type") or "INVESTMENT").upper()
    if tag_type not in ("INVESTMENT", "PLEDGED"):
        raise HTTPException(400, "type must be INVESTMENT or PLEDGED")
    note    = payload.get("note") or f"Marked by user as {tag_type.lower()}"
    created = _mem(tradingsymbol=sym, broker=brk, source=tag_type, note=note)
    _le(None, "INVESTMENT_TAGGED", {"symbol": sym, "broker": brk, "type": tag_type, "created": created})
    logger.info(f"[Investment] {sym} ({brk}) tagged as {tag_type}. new={created}")
    # Push updated tags to all WS clients so HoldingsTab refreshes without a REST poll
    try:
        from database import list_externally_managed as _lem
        from broadcaster import broadcast_holdings_update as _bhu
        import asyncio as _asyncio
        _asyncio.create_task(_bhu([], _lem()))
    except Exception:
        pass
    return {"status": "ok", "symbol": sym, "broker": brk, "type": tag_type, "created": created}


@router.delete("/api/holdings/mark-investment")
async def unmark_investment(symbol: str = Query(...), broker: str = Query(None)):
    """Remove an INVESTMENT or PLEDGED tag from a holding."""
    from database import unmark_externally_managed as _uem, log_event as _le
    sym = (symbol or "").strip().upper()
    if not sym:
        raise HTTPException(400, "symbol is required")
    brk     = (broker or app_state.active_broker_name or "zerodha").lower()
    deleted = _uem(tradingsymbol=sym, broker=brk)
    _le(None, "INVESTMENT_UNTAGGED", {"symbol": sym, "broker": brk, "deleted": deleted})
    logger.info(f"[Investment] {sym} ({brk}) investment tag removed. deleted={deleted}")
    try:
        from database import list_externally_managed as _lem
        from broadcaster import broadcast_holdings_update as _bhu
        import asyncio as _asyncio
        _asyncio.create_task(_bhu([], _lem()))
    except Exception:
        pass
    return {"status": "ok", "symbol": sym, "broker": brk, "deleted": deleted}
