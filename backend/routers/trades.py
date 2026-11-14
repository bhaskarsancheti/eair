"""
routers/trades.py — Trade CRUD, actions, orders, and logs.

Routes:
    GET    /api/trades
    POST   /api/trade                       — place new entry (MARKET or LIMIT/WAITING)
    POST   /api/trades/create               — alias for /api/trade
    PUT    /api/trade/{id}
    POST   /api/trade/{id}/exit
    POST   /api/trade/{id}/cancel-entry
    POST   /api/trade/{id}/partial-exit
    POST   /api/trade/{id}/partial-buy
    POST   /api/trade/{id}/trailing-sl
    DELETE /api/trades/closed
    GET    /api/orders
    GET    /api/requests
    GET    /api/logs
    GET    /api/trades/position-size        — advisory position-sizing calculator
"""
from db_models import OPEN_TRADE_STATUSES
import asyncio
import time
import datetime
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse

import app_state
import kite_client
import telegram_alerts
from broker_interface import BrokerIsolationError, Token, token_for
from broadcaster import broadcast, broadcast_log
from config import settings
from utils import is_market_open, calc_pnl, to_float, round_to_tick
import risk_checks
from database import (
    log_event,
    async_create_trade,
    get_all_trades,
    get_trade_by_id,
    update_trade_exits,
    transition_trade_status,
    set_trailing_sl_offset,
    get_all_orders,
    get_orders_needing_sync,
    get_recent_logs,
    query_logs,
    get_pending_tif_jobs,
    create_tif_job,
    create_order_record,
    clear_closed_trades,
    get_iceberg_by_id,
    create_iceberg,
    get_all_active_trades,
)
from models import (
    ExecuteTradeRequest,
    PartialExitRequest,
    PartialBuyRequest,
    TrailingSlRequest,
)
from ticker_supervisor import supervisor
from dhan_ticker_supervisor import dhan_supervisor

try:
    from kiteconnect import exceptions as kite_exceptions
except ImportError:
    kite_exceptions = None

router = APIRouter()
logger = logging.getLogger("routers.trades")

from pydantic import BaseModel, ConfigDict


class _LenientBody(BaseModel):
    """Base for raw frontend payloads: validates the body is a JSON object and
    permits unknown keys, while leaving value-level coercion to the handlers
    below (which return clean 400s instead of unhandled 500s)."""
    model_config = ConfigDict(extra="allow")


class CreateTradeBody(_LenientBody):
    pass


class ModifyTradeBody(_LenientBody):
    pass


def _coerce_int(value, field: str, *, default=None):
    """int() with a clean 400 on failure.  Empty/None -> default."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} must be a whole number (got {value!r}).")


def _coerce_float(value, field: str, *, default=None):
    """float() with a clean 400 on failure.  Empty/None -> default."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} must be a number (got {value!r}).")


# ── Trades ────────────────────────────────────────────────────────────────────


def _build_execute_request(**kwargs) -> ExecuteTradeRequest:
    """Construct an ExecuteTradeRequest, turning validation failures (e.g.
    LIMIT with no price) into a clean HTTP 422 instead of a 500."""
    from pydantic import ValidationError
    try:
        return ExecuteTradeRequest(**kwargs)
    except ValidationError as exc:
        msgs = "; ".join(e.get("msg", "") for e in exc.errors())
        raise HTTPException(status_code=422, detail=msgs or "Invalid order request")

@router.get("/api/trades")
async def get_trades():
    trades = get_all_trades()
    result = []
    for t in trades:
        try:
            ltp = app_state.ltp_for_trade(token_for(t.instrument_token, getattr(t, "broker", "zerodha") or "zerodha"), t.exchange, t.tradingsymbol)
        except BrokerIsolationError:
            ltp = None
        pnl  = None
        if ltp and t.entry_price and t.status in ("MONITORING", "PARTIAL_EXIT"):
            pnl = to_float(calc_pnl(t.entry_price, ltp, t.quantity, t.direction))
        result.append({
            "id":                      t.id,
            "trade_ref":               t.trade_ref,
            "instrument_token":        t.instrument_token,
            "tradingsymbol":           t.tradingsymbol,
            "exchange":                t.exchange,
            "product":                 t.product,
            "direction":               t.direction,
            "quantity":                t.quantity,
            "entry_price":             t.entry_price,
            "target_price":            t.target_price,
            "sl_price":                t.sl_price,
            "trailing_sl_price":       t.trailing_sl_price,
            "trailing_sl_offset":      t.trailing_sl_offset,
            "broker_limit_price":      t.broker_limit_price,
            "entry_trigger_direction": t.entry_trigger_direction,
            "status":                  t.status,
            "created_at":              t.created_at,
            "ltp":                     ltp,
            "pnl":                     pnl,
            "exit_price":              getattr(t, 'exit_price', None),
            "r_multiple":              getattr(t, 'r_multiple', None),
            "broker":                  getattr(t, 'broker', 'zerodha') or 'zerodha',
            "day_close_sl_enabled":    bool(getattr(t, 'day_close_sl_enabled', 0)),
            "day_close_sl_time":       getattr(t, 'day_close_sl_time', None),
            # Must match _trades_push_loop's payload exactly, or a REST
            # reload and the WS push disagree (e.g. iceberg badge flips ICE→MKT).
            "iceberg_chunk_size":      getattr(t, 'iceberg_chunk_size', None),
            "iceberg_interval_secs":   getattr(t, 'iceberg_interval_secs', None),
            "tick_size":               getattr(t, 'tick_size', 0.05),
            "tif_seconds":             getattr(t, 'tif_seconds', None),
            "tif_fallback":            getattr(t, 'tif_fallback', None),
        })
    return result


def _normalize_tif_fallback(value: str) -> str:
    """Map any human-readable TIF fallback string to the Pydantic enum value."""
    v = (value or "").upper().replace(" ", "_").replace("-", "_")
    if "MARKET" in v:
        return "CONVERT_TO_MARKET"
    return "CANCEL"


async def _run_tif(job_id: int, order_id: int, fallback_action: str) -> None:
    """Async wrapper so call_later can schedule tif_runner. Mirrors
    synthetic_engine._schedule_tif() without importing a private helper."""
    from tif_runner import run_tif_job
    await run_tif_job(job_id, order_id, fallback_action)


@router.post("/api/trade")
async def execute_trade(req: ExecuteTradeRequest, force: bool = Query(default=False)):
    """
    Place a new entry.

    MARKET (or LIMIT with no trigger) → sent to the broker now; the trade
    stays ORDER_PLACED until order sync sees the fill.
    LIMIT / MARKET_PROTECTION with a trigger price → WAITING_ENTRY, fired by
    the synthetic engine.

    req.broker picks the broker ("zerodha", "dhan" or "both"); default is
    the active broker.
    """
    # Automated order features (price triggers, iceberg, TIF, EOD SL) are off
    # until the user turns them on in Settings.
    risk_checks.check_automation_allowed(req)
    risk_checks.check_equity_only(req)
    try:
        # ── Both-broker fan-out ───────────────────────────────────────────────
        # "both" = two fully independent orders (no grouping, no shared id),
        # same as placing each manually. NSE/BSE equity only: symbol parity
        # for F&O / commodities is not guaranteed across brokers.
        _req_broker_raw = (getattr(req, "broker", None) or "").lower().strip()
        if _req_broker_raw == "both":
            _exch = (req.exchange or "").upper()
            if _exch not in ("NSE", "BSE"):
                raise HTTPException(
                    400,
                    f"'Both' broker is supported only for NSE/BSE equity. "
                    f"Requested exchange={_exch}. Place the order on each broker "
                    f"individually if symbol parity is not guaranteed."
                )

            # Make sure BOTH brokers are connected before fanning out.
            _z = app_state.broker_registry.get("zerodha")
            _d = app_state.broker_registry.get("dhan")
            if not (_z and _z.is_connected()):
                raise HTTPException(400, "Zerodha is not connected — log in via ⚙ Settings.")
            if not (_d and _d.is_connected()):
                raise HTTPException(400, "Dhan is not connected — log in via ⚙ Settings.")

            async def _leg(broker_key: str):
                # Re-run the single-broker path below for this broker.
                _leg_req = req.model_copy(update={"broker": broker_key})
                try:
                    return {"broker": broker_key,
                            "result": await execute_trade(_leg_req, force=force)}
                except HTTPException as e:
                    return {"broker": broker_key,
                            "error": e.detail, "status_code": e.status_code}
                except Exception as e:
                    logger.exception(f"Both-leg {broker_key} failed: {e}")
                    return {"broker": broker_key, "error": str(e), "status_code": 500}

            # Sequential (Zerodha, then Dhan). One leg failing never blocks
            # or rolls back the other.
            leg_z = await _leg("zerodha")
            leg_d = await _leg("dhan")
            return {"legs": [leg_z, leg_d]}

        # ── Resolve target broker (single-broker path) ───────────────────────
        req_broker = _req_broker_raw or app_state.active_broker_name
        req_broker = req_broker.lower().strip()
        if req_broker not in app_state.broker_registry:
            logger.warning(
                f"execute_trade: requested broker '{req_broker}' not in registry "
                f"{list(app_state.broker_registry.keys())} — falling back to active broker "
                f"'{app_state.active_broker_name}'"
            )
            req_broker = app_state.active_broker_name
        target_broker = app_state.broker_registry[req_broker]
        logger.info(
            f"execute_trade: {req.tradingsymbol} {req.direction} qty={req.quantity} "
            f"order_type={req.order_type} broker={req_broker} "
            f"(requested={getattr(req, 'broker', None) or 'None→active'})"
        )

        # ── Broker session guard ──────────────────────────────────────────────
        # Fail fast without a live session; otherwise it surfaces later as a
        # misleading "Instrument … not found".
        if not target_broker.is_connected():
            _disp = {"zerodha": "Zerodha", "dhan": "Dhan"}.get(req_broker, req_broker.title())
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{_disp} session is not active — log in via ⚙ Settings "
                    f"(click 'Login Now') and retry."
                ),
            )

        # ── Circuit breaker gate ──────────────────────────────────────────────
        # Shared with add-to-position via risk_checks.
        risk_checks.check_circuit_breaker(req.tradingsymbol)

        # ── F&O lot-size validation ──────────────────────────────────────────
        # If lot_size is given, quantity must be a whole multiple of it. The
        # exchange would reject it anyway; this gives a readable error first.
        if req.lot_size and req.lot_size > 1:
            if req.quantity % req.lot_size != 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Quantity {req.quantity} is not a whole-number multiple of "
                        f"lot size {req.lot_size} for {req.tradingsymbol}. "
                        f"Valid quantities: {req.lot_size}, {req.lot_size * 2}, "
                        f"{req.lot_size * 3}, … "
                        f"(nearest valid: {round(req.quantity / req.lot_size) * req.lot_size})"
                    ),
                )

        # ── Order-size safety cap (quantity) ──────────────────────────────────
        # Per-order fat-finger guard (MAX_ORDER_QUANTITY; 0 = off).
        risk_checks.check_quantity_cap(req.quantity)

        # ── Long-only guard ───────────────────────────────────────────────────
        # The terminal is long-only cash/delivery: there is no short-margin
        # handling anywhere, so a SELL entry would be a naked short. This is a
        # new-entry path only (exits go through /exit, /partial-exit or
        # holdings exit), so rejecting SELL here is safe. Covers /api/trade,
        # /api/trades/create and the webhook.
        if req.direction == "SELL":
            raise HTTPException(
                status_code=400,
                detail=(
                    "SELL is not allowed for new entries — this terminal is "
                    "long-only cash/delivery. To exit an existing position use "
                    "the Exit/Partial-Exit action on that trade instead."
                ),
            )

        # ── Order-entry gates intentionally absent ────────────────────────────
        # Discretionary order box by design: NO max-concurrent-trades cap and
        # NO duplicate-pending-order guard. Any number of orders may be placed
        # on either broker regardless of what is pending or active.

        # ── Market hours guard ────────────────────────────────────────────────
        # Opt-in (MARKET_HOURS_GUARD). Only new entries; exits and pending
        # triggers are never affected. ?force=true overrides.
        if settings.MARKET_HOURS_GUARD and not is_market_open() and not force:
            logger.warning(
                f"execute_trade BLOCKED by market hours guard: {req.tradingsymbol} "
                f"({req.direction}) — market is closed."
            )
            raise HTTPException(
                status_code=403,
                detail=(
                    "Market is closed — new entries blocked outside 09:15–15:30 IST "
                    "Mon–Fri. Add '?force=true' to the request URL to override "
                    "(pre-market / emergency use only)."
                ),
            )

        # ── Resolve instrument token ──────────────────────────────────────────
        token     = target_broker.get_instrument_token(req.exchange, req.tradingsymbol)
        _ts_key   = f"{req.exchange}:{req.tradingsymbol}"
        _cached_ts = app_state.tick_size_cache.get(_ts_key)
        if _cached_ts and (time.time() - _cached_ts[1] < 86400):
            tick_size = _cached_ts[0]
        else:
            tick_size = await asyncio.to_thread(
                kite_client.get_instrument_tick_size, req.exchange, req.tradingsymbol
            )
            app_state.tick_size_cache[_ts_key] = (tick_size, time.time())

        if not token:
            if req_broker == "dhan":
                _nf_detail = (
                    f"{req.tradingsymbol}:{req.exchange} is not in the Dhan instrument "
                    f"master. Refresh it via ⚙ Settings → Dhan, or verify the symbol."
                )
            else:
                _nf_detail = (
                    f"Instrument {req.tradingsymbol}:{req.exchange} not found. "
                    f"If the symbol is correct, the broker session may have expired — "
                    f"re-login via ⚙ Settings and retry."
                )
            raise HTTPException(status_code=404, detail=_nf_detail)

        # ── Order-size safety cap (value) ─────────────────────────────────────
        # Notional cap (catches a sane quantity on an expensive/wrong symbol).
        # Reference price: request price, else live LTP; with neither, the
        # check is skipped rather than blocking a legitimate MARKET order.
        if settings.MAX_ORDER_VALUE:
            _ref_price = req.price or req.broker_limit_price
            if not _ref_price:
                try:
                    _ref_price = app_state.ltp_for_trade(token, req.exchange, req.tradingsymbol)
                except BrokerIsolationError:
                    _ref_price = None
            risk_checks.check_value_cap(req.quantity, _ref_price)

        target = req.target_price
        sl     = req.sl_price

        # ── LIMIT / MARKET-PROTECTION-with-trigger: synthetic watch-and-fire ──
        # With a trigger price both go to WAITING_ENTRY. On fire:
        # LIMIT → broker LIMIT at broker_limit_price; MPP → market-protection
        # order (broker_limit_price NULL).
        if req.order_type in ("LIMIT", "MARKET_PROTECTION") and req.price:
            if req.trigger_direction:
                trigger_direction = req.trigger_direction
                logger.info(
                    f"WAITING_ENTRY {req.tradingsymbol} trigger=₹{req.price} "
                    f"→ {trigger_direction} (from frontend)"
                )
            else:
                # Broker-checked lookup. Never read app_state.latest_ticks
                # directly: it is Zerodha-only, and a Dhan security_id could
                # collide with an unrelated Kite token.
                try:
                    cached_ltp = app_state.ltp_for_trade(token)
                except BrokerIsolationError:
                    cached_ltp = None
                if cached_ltp is not None:
                    if req.price > cached_ltp:
                        trigger_direction = "ABOVE"
                    elif req.price < cached_ltp:
                        trigger_direction = "BELOW"
                    else:
                        trigger_direction = "EXACT"
                else:
                    trigger_direction = "ABOVE"
                    logger.warning(
                        f"No cached LTP for {req.tradingsymbol} (token={token}), "
                        f"defaulting trigger_direction=ABOVE"
                    )
                logger.info(
                    f"WAITING_ENTRY {req.tradingsymbol} trigger=₹{req.price} "
                    f"cached_ltp=₹{cached_ltp} → {trigger_direction} (from cache)"
                )

            # broker_limit_price only for LIMIT; NULL makes _fire_entry use
            # its MARKET_PROTECTION branch.
            if req.order_type == "LIMIT":
                stored_limit_price = req.broker_limit_price or req.price
            else:
                stored_limit_price = None

            trade = await async_create_trade(
                tradingsymbol=req.tradingsymbol,
                exchange=req.exchange,
                product=req.product,
                direction=req.direction,
                quantity=req.quantity,
                entry_price=req.price,
                instrument_token=token,
                target_price=target,
                sl_price=sl,
                entry_trigger_direction=trigger_direction,
                status="WAITING_ENTRY",
                iceberg_chunk_size=req.iceberg_chunk_size,
                iceberg_interval_secs=req.iceberg_interval_secs,
                broker_limit_price=stored_limit_price,
                tif_seconds=req.tif_seconds if req.tif_seconds and req.tif_seconds > 0 else None,
                tif_fallback=req.tif_fallback or "CANCEL",
                broker=req_broker,
                tick_size=tick_size,
                day_close_sl_enabled=req.day_close_sl_enabled,
                day_close_sl_time=req.day_close_sl_time,
            )

            supervisor.resubscribe()
            dhan_supervisor.resubscribe()

            if trigger_direction == "ABOVE":
                direction_hint, cond_str = "↑ breakout", "≥"
            elif trigger_direction == "EXACT":
                direction_hint, cond_str = "= exact", "="
            else:
                direction_hint, cond_str = "↓ dip", "≤"
            log_event(trade.id, "WAITING_ENTRY", {
                "symbol": req.tradingsymbol, "direction": req.direction,
                "qty": req.quantity, "limit_price": req.price,
                "trigger_direction": trigger_direction,
            })
            await broadcast_log(
                "WAITING_ENTRY",
                f"Watching {req.tradingsymbol} for {req.direction} entry at ₹{req.price} "
                f"({direction_hint} — fires when LTP {cond_str} ₹{req.price})",
                level="INFO", trade_id=trade.id,
            )
            await broadcast({"type": "POSITIONS_REFRESH"})

            asyncio.create_task(telegram_alerts.alert_waiting_entry(
                symbol=req.tradingsymbol, direction=req.direction, qty=req.quantity,
                trigger=req.price, trigger_dir=trigger_direction,
                target=target, sl=sl, trade_ref=trade.trade_ref,
                broker=req_broker,
            ))

            return {"trade_id": trade.id, "trade_ref": trade.trade_ref, "status": "WAITING_ENTRY"}

        # ── MARKET / MARKET_PROTECTION order: place with broker immediately ───
        # Reference LTP for the protection band, from this broker ONLY (no
        # cross-broker fallback — brokers fail independently). A failure must
        # not abort the order: it is then sent without a band.
        try:
            entry_price = await asyncio.to_thread(
                target_broker.get_ltp, req.exchange, req.tradingsymbol
            )
        except Exception as _ltp_exc:
            entry_price = None
            logger.warning(
                f"{req_broker} get_ltp failed for {req.exchange}:{req.tradingsymbol} "
                f"({_ltp_exc}) — placing MARKET without a protection band."
            )

        # ── Immediate (resting) broker LIMIT ──────────────────────────────────
        # A LIMIT here has no trigger, so req.price is None and the price is
        # broker_limit_price (rounded onto the tick). Never send a LIMIT with
        # price=None.
        _limit_px = None
        if req.order_type == "LIMIT":
            _raw_limit = req.price or req.broker_limit_price
            _limit_px = round_to_tick(float(_raw_limit), tick_size or 0.05) if _raw_limit else None
            if not _limit_px or _limit_px <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="LIMIT order needs a limit price (Broker Limit ₹) or a trigger price.",
                )
            entry_price = _limit_px   # placeholder until the real fill backfills it

        # ── MARKET + ICEBERG: create trade then start iceberg executor ─────────
        if req.iceberg_chunk_size:
            trade = await async_create_trade(
                tradingsymbol=req.tradingsymbol,
                exchange=req.exchange,
                product=req.product,
                direction=req.direction,
                quantity=req.quantity,
                entry_price=entry_price,
                instrument_token=token,
                target_price=target,
                sl_price=sl,
                status="MONITORING",
                iceberg_chunk_size=req.iceberg_chunk_size,
                iceberg_interval_secs=req.iceberg_interval_secs,
                broker=req_broker,
                tick_size=tick_size,
                day_close_sl_enabled=req.day_close_sl_enabled,
                day_close_sl_time=req.day_close_sl_time,
            )
            iceberg = create_iceberg(
                tradingsymbol    = req.tradingsymbol,
                exchange         = req.exchange,
                product          = req.product,
                direction        = req.direction,
                total_quantity   = req.quantity,
                chunk_size       = req.iceberg_chunk_size,
                order_type       = req.order_type,
                price            = _limit_px if req.order_type == "LIMIT" else None,
                interval_seconds = req.iceberg_interval_secs or 0,
                instrument_token = token,
                trade_id         = trade.id,
            )
            log_event(trade.id, "ICEBERG_CREATED", {
                "iceberg_id": iceberg.id, "iceberg_ref": iceberg.iceberg_ref,
                "legs_total": iceberg.legs_total, "chunk_size": req.iceberg_chunk_size,
            })
            await broadcast_log(
                "ICEBERG_CREATED",
                f"Iceberg {iceberg.iceberg_ref}: {req.direction} {req.quantity} "
                f"{req.tradingsymbol} in {iceberg.legs_total} chunks of {req.iceberg_chunk_size} "
                f"[{req.order_type}]",
                level="INFO", trade_id=trade.id,
            )
            await broadcast({"type": "POSITIONS_REFRESH"})
            return {
                "trade_id": trade.id, "trade_ref": trade.trade_ref,
                "status": "MONITORING", "iceberg_id": iceberg.id,
                "iceberg_ref": iceberg.iceberg_ref, "legs_total": iceberg.legs_total,
            }

        # ── MARKET single-order: place with broker immediately ─────────────────
        # Write-ahead: create the trade BEFORE calling the broker, so a DB
        # failure can't orphan a live order. A broker failure afterwards
        # marks it ORDER_ERROR for reconciliation to surface.
        trade = await async_create_trade(
            tradingsymbol=req.tradingsymbol,
            exchange=req.exchange,
            product=req.product,
            direction=req.direction,
            quantity=req.quantity,
            entry_price=entry_price,
            instrument_token=token,
            target_price=target,
            sl_price=sl,
            status="ORDER_PLACED",
            broker=req_broker,
            tick_size=tick_size,
            day_close_sl_enabled=req.day_close_sl_enabled,
            day_close_sl_time=req.day_close_sl_time,
        )

        try:
            kite_order_id = await target_broker.place_entry_order(
                tradingsymbol=req.tradingsymbol,
                exchange=req.exchange,
                transaction_type=req.direction,
                quantity=req.quantity,
                product=req.product,
                order_type=req.order_type,
                price=_limit_px if req.order_type == "LIMIT" else None,
                ltp=entry_price if req.order_type in ("MARKET", "MARKET_PROTECTION") else None,
            )
        except Exception as _broker_exc:
            # Broker rejected — mark record so reconciliation can surface it.
            try:
                transition_trade_status(trade.id, "ORDER_ERROR")
            except Exception:
                pass
            raise _broker_exc

        # Do NOT move to MONITORING here: the broker has only accepted the
        # order (a protected-market LIMIT can sit unfilled). It stays
        # ORDER_PLACED until order sync sees COMPLETE and writes the real fill
        # price — no phantom Active position for an unfilled/cancelled order.

        # Best-effort: the broker order is live and the trade exists, so a DB
        # failure must not abort the response. Reconciliation recovers it.
        try:
            create_order_record(
                trade_id=trade.id,
                order_type="ENTRY",
                direction=req.direction,
                quantity=req.quantity,
                order_variety="regular",
                # LIMIT price actually sent, for audit (None for market-
                # protection: the band is computed in the broker adapter).
                price=_limit_px if req.order_type == "LIMIT" else None,
                kite_order_id=kite_order_id,
            )
        except Exception as _rec_exc:
            logger.error(
                f"[B23] create_order_record failed for {req.tradingsymbol} "
                f"order {kite_order_id}: {_rec_exc} — reconciliation will recover."
            )

        if req.tif_seconds and req.tif_seconds > 0:
            expiry_at = (datetime.datetime.now() +
                         datetime.timedelta(seconds=req.tif_seconds)).isoformat()
            from database import get_all_orders as _orders, get_db, Order as _O
            with get_db() as db:
                o = db.query(_O).filter(_O.kite_order_id == kite_order_id).first()
                if o:
                    _tif_job_id  = create_tif_job(o.id, expiry_at, req.tif_fallback or "CANCEL")
                    _tif_order_id = o.id
                    _tif_action   = req.tif_fallback or "CANCEL"
                    # create_tif_job() only writes the DB row; this timer is
                    # what actually fires it (same as synthetic_engine._fire_entry).
                    asyncio.get_running_loop().call_later(
                        req.tif_seconds,
                        lambda jid=_tif_job_id, oid=_tif_order_id, fa=_tif_action:
                            asyncio.create_task(_run_tif(jid, oid, fa)),
                    )

        supervisor.resubscribe()
        dhan_supervisor.resubscribe()

        # Describe what was actually sent (LIMIT / protected market / plain market).
        if req.order_type == "LIMIT":
            _entry_desc = f"LIMIT ₹{_limit_px}"
        elif entry_price:
            _entry_desc = f"MARKET-PROTECTION (LTP ₹{entry_price} ± {settings.MARKET_PROTECTION_PCT}% band)"
        else:
            _entry_desc = "MARKET (no LTP, no band)"
        logger.info(
            f"ENTRY placed: broker={req_broker} {req.direction} {req.quantity} "
            f"{req.tradingsymbol} req_order_type={req.order_type} {_entry_desc} "
            f"order_id={kite_order_id}"
        )

        log_event(trade.id, "TRADE_CREATED", {
            "symbol": req.tradingsymbol, "direction": req.direction,
            "qty": req.quantity, "kite_order_id": kite_order_id,
            "broker": req_broker, "order_type": req.order_type,
            "limit_price": _limit_px, "ltp_ref": entry_price,
        })
        await broadcast_log(
            "TRADE_CREATED",
            f"ENTRY [{req_broker.upper()}]: {req.direction} {req.quantity} {req.tradingsymbol} @ {_entry_desc} → {kite_order_id}",
            level="INFO", trade_id=trade.id,
        )
        await broadcast({"type": "POSITIONS_REFRESH"})

        return {"trade_id": trade.id, "trade_ref": trade.trade_ref,
                "kite_order_id": kite_order_id, "status": "ORDER_PLACED"}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"execute_trade error: {e}")
        if kite_exceptions and isinstance(e, (
            kite_exceptions.InputException,
            kite_exceptions.OrderException,
            kite_exceptions.NetworkException,
            kite_exceptions.DataException,
        )):
            raise HTTPException(400, str(e))
        raise HTTPException(500, str(e))


@router.post("/api/trades/create")
async def create_trade_frontend(body: CreateTradeBody):
    data = body.model_dump()
    """
    Frontend-facing trade creation endpoint.
    Maps frontend field names → ExecuteTradeRequest field names and calls execute_trade.
    """
    tradingsymbol = (data.get("symbol") or "").strip().upper()
    if not tradingsymbol:
        raise HTTPException(400, "symbol is required")

    tif_seconds = None
    tif_raw  = data.get("time_in_force")
    tif_unit = (data.get("time_in_force_unit") or "seconds").lower()
    if tif_raw:
        try:
            tif_val = float(tif_raw)
            if tif_unit in ("minute", "minutes", "min"):
                tif_seconds = int(tif_val * 60)
            elif tif_unit in ("hour", "hours", "hr"):
                tif_seconds = int(tif_val * 3600)
            else:
                tif_seconds = int(tif_val)
        except (ValueError, TypeError):
            pass

    iceberg_chunk_size    = _coerce_int(data.get("iceberg_chunk_size"),    "iceberg_chunk_size")
    iceberg_interval_secs = _coerce_int(data.get("iceberg_interval_secs"), "iceberg_interval_secs")

    _blp = _coerce_float(data.get("broker_limit_price"), "broker_limit_price")
    broker_limit_price = _blp if (_blp and _blp > 0) else None

    td_raw = (data.get("trigger_direction") or "").strip().upper()
    trigger_direction_val = td_raw if td_raw in ("ABOVE", "BELOW", "EXACT") else None

    broker_val = (data.get("broker") or "").strip().lower() or None

    _qty = _coerce_int(data.get("quantity"), "quantity", default=0)
    if _qty <= 0:
        raise HTTPException(
            400,
            "quantity must be ≥ 1. If you used the ₹ Amount field, "
            "the amount entered may be less than the stock price — enter quantity directly."
        )

    req = _build_execute_request(
        tradingsymbol=tradingsymbol,
        exchange=data.get("exchange", "NSE"),
        product=data.get("product", "CNC"),
        direction=data.get("direction", "BUY"),
        quantity=_qty,
        order_type=data.get("order_type", "MARKET"),
        price=data.get("trigger_price") or data.get("price") or None,
        target_price=data.get("target") or data.get("target_price") or None,
        sl_price=data.get("stoploss") or data.get("sl_price") or None,
        tif_seconds=tif_seconds,
        tif_fallback=_normalize_tif_fallback(
            data.get("time_in_force_fallback") or data.get("tif_fallback") or "CANCEL"
        ),
        iceberg_chunk_size=iceberg_chunk_size,
        iceberg_interval_secs=iceberg_interval_secs,
        broker_limit_price=broker_limit_price,
        trigger_direction=trigger_direction_val,
        broker=broker_val,
        day_close_sl_enabled=bool(data.get("day_close_sl_enabled", False)),
        day_close_sl_time=data.get("day_close_sl_time") or None,
    )
    return await execute_trade(req)


@router.put("/api/trade/{trade_id}")
async def modify_trade(trade_id: int, body: ModifyTradeBody):
    data = body.model_dump()
    trade = get_trade_by_id(trade_id)
    if not trade:
        raise HTTPException(404, "Trade not found")

    target_price          = data.get("target_price")
    sl_price              = data.get("sl_price")
    entry_price           = data.get("entry_price")
    quantity              = data.get("quantity")
    to_market             = bool(data.get("convert_to_market"))
    fire_order_type       = data.get("fire_order_type", "MARKET_PROTECTION")
    fire_price            = data.get("fire_price")
    day_close_sl_enabled  = data.get("day_close_sl_enabled")   # None = untouched
    day_close_sl_time     = data.get("day_close_sl_time")

    if trade.status == "WAITING_ENTRY":
        if to_market:
            new_req = _build_execute_request(
                tradingsymbol=trade.tradingsymbol,
                exchange=trade.exchange,
                product=trade.product,
                direction=trade.direction,
                quantity=_coerce_int(quantity, "quantity", default=trade.quantity) or trade.quantity,
                order_type=fire_order_type,
                price=_coerce_float(fire_price, "fire_price"),
                target_price=target_price if target_price is not None else trade.target_price,
                sl_price=sl_price if sl_price is not None else trade.sl_price,
                tif_seconds=None,
                tif_fallback="CANCEL",
            )
            result = await execute_trade(new_req)
            transition_trade_status(trade_id, "CANCELLED")
            supervisor.resubscribe()
            dhan_supervisor.resubscribe()
            return result

        update_trade_exits(
            trade_id,
            target_price=target_price,
            sl_price=sl_price,
            entry_price=entry_price,
            quantity=quantity,
        )
        raw_blp = data.get("broker_limit_price")
        if "broker_limit_price" in data:  # key present (even as null) = explicit intent; absent = no change
            _blp = _coerce_float(raw_blp, "broker_limit_price")
            new_blp = _blp if (_blp and _blp > 0) else None
            from database import get_db, Trade as _Trade
            with get_db() as db:
                _t = db.query(_Trade).filter(_Trade.id == trade_id).first()
                if _t:
                    _t.broker_limit_price = new_blp
                    _t.updated_at = datetime.datetime.now().isoformat(timespec="milliseconds")
        # Persist EOD Check setting when supplied
        if day_close_sl_enabled is not None:
            from database import update_day_close_sl
            update_day_close_sl(
                trade_id,
                enabled=bool(day_close_sl_enabled),
                check_time=day_close_sl_time,
            )
        supervisor.resubscribe()
        await broadcast({"type": "POSITIONS_REFRESH"})
        return {"status": "updated"}

    if trade.status not in ("MONITORING", "PARTIAL_EXIT"):
        raise HTTPException(400, f"Cannot modify trade in status {trade.status}")

    # Write the EOD flag to the DB directly, BEFORE queuing the command:
    # while the command waits in the queue the tick evaluator could still see
    # the old flag and fire a tight SL the user just deferred to EOD.
    # update_day_close_sl() invalidates the trade cache. It is metadata-only,
    # so it is safe outside the queue; SL/target changes still go through the
    # queue to stay serialised with the rate limiter.
    if day_close_sl_enabled is not None:
        from database import update_day_close_sl
        update_day_close_sl(
            trade_id,
            enabled=bool(day_close_sl_enabled),
            check_time=day_close_sl_time,
        )
        # Clear "already checked today" so a changed check time isn't skipped.
        # Guarded so a failure here can never prevent the command_queue.put
        # below (that would silently drop the SL/target update).
        try:
            from loops.day_close_sl import clear_eod_checked
            clear_eod_checked(trade_id)
        except Exception as _ce:
            import logging as _log
            _log.getLogger("trades").warning(f"[DayCloseSL] clear_eod_checked skipped: {_ce}")

    await app_state.command_queue.put({
        "type":              "MODIFY",
        "trade_id":          trade_id,
        "target_price":      target_price,
        "sl_price":          sl_price,
        "day_close_sl_enabled": day_close_sl_enabled,
        "day_close_sl_time":    day_close_sl_time,
    })

    # Push now so the UI (e.g. EOD badge) updates without waiting for the poll.
    await broadcast({"type": "POSITIONS_REFRESH"})

    return {"status": "queued"}


@router.post("/api/trade/{trade_id}/exit")
async def force_exit(trade_id: int):
    trade = get_trade_by_id(trade_id)
    if not trade or trade.status not in OPEN_TRADE_STATUSES:
        raise HTTPException(400, "Trade not in MONITORING/PARTIAL_EXIT state")
    await app_state.command_queue.put({"type": "FORCE_EXIT", "trade_id": trade_id})
    return {"status": "queued"}


@router.post("/api/trade/{trade_id}/cancel-entry")
async def cancel_entry(trade_id: int):
    trade = get_trade_by_id(trade_id)
    if not trade or trade.status not in ("WAITING_ENTRY", "ORDER_PLACED"):
        raise HTTPException(400, f"Trade is not cancellable (status={trade and trade.status})")

    # ORDER_PLACED: a live broker order exists — cancel it at the broker too.
    # If any entry order already FILLED, or any cancel is not confirmed, refuse
    # to touch the trade status: marking it CANCELLED could leave a real filled
    # position with no SL/target monitoring. Order sync's orphan-recovery sweep
    # handles a trade whose order actually filled.
    if trade.status == "ORDER_PLACED":
        from database import get_orders_for_trade
        _entry_orders = [o for o in get_orders_for_trade(trade_id) if o.order_type == "ENTRY"]
        _already_filled = [o for o in _entry_orders if o.status == "COMPLETE"]
        if _already_filled:
            raise HTTPException(
                409,
                f"Cannot cancel — the entry order for {trade.tradingsymbol} has already "
                f"filled at the broker (order {_already_filled[0].kite_order_id}). "
                f"Refresh Positions; no changes were made to this trade."
            )

        open_orders = [o for o in _entry_orders if o.status in ("PENDING", "OPEN")]
        _cancel_broker = app_state.broker_registry.get(
            getattr(trade, "broker", "zerodha") or "zerodha",
            app_state.broker,
        )
        _uncancelled = []
        for _ord in open_orders:
            try:
                _ok = await _cancel_broker.cancel_order(_ord.kite_order_id)
            except Exception as _ce:
                _ok = False
                logger.warning(
                    f"[CancelEntry] cancel_order raised for {_ord.kite_order_id}: {_ce}"
                )
            if _ok:
                logger.info(
                    f"[CancelEntry] Cancelled broker order {_ord.kite_order_id} "
                    f"for ORDER_PLACED trade #{trade_id}"
                )
            else:
                _uncancelled.append(_ord.kite_order_id)
                logger.warning(
                    f"[CancelEntry] Broker reported failure cancelling order "
                    f"{_ord.kite_order_id} for trade #{trade_id} — may have just filled."
                )

        if _uncancelled:
            log_event(trade_id, "CANCEL_ENTRY_UNCERTAIN", {
                "symbol": trade.tradingsymbol, "uncancelled_order_ids": _uncancelled,
            })
            raise HTTPException(
                409,
                f"Could not confirm order(s) {', '.join(_uncancelled)} were cancelled at "
                f"the broker — they may have just filled. Refresh and check Positions/"
                f"Orders before retrying. No changes were made to this trade."
            )

    transition_trade_status(trade_id, "CANCELLED")
    log_event(trade_id, "ENTRY_CANCELLED", {"symbol": trade.tradingsymbol, "limit_price": trade.entry_price})
    await broadcast_log(
        "ENTRY_CANCELLED",
        f"Limit entry for {trade.tradingsymbol} @ ₹{trade.entry_price} cancelled by user.",
        level="INFO", trade_id=trade_id,
    )
    await broadcast({"type": "POSITIONS_REFRESH"})

    asyncio.create_task(telegram_alerts.alert_entry_cancelled(
        symbol=trade.tradingsymbol,
        trigger=trade.entry_price or 0,
        reason="user cancelled",
        trade_ref=trade.trade_ref,
        broker=getattr(trade, 'broker', 'zerodha') or 'zerodha',
    ))
    return {"status": "cancelled"}


@router.post("/api/trade/{trade_id}/partial-exit")
async def partial_exit(trade_id: int, req: PartialExitRequest):
    trade = get_trade_by_id(trade_id)
    if not trade or trade.status not in ("MONITORING", "PARTIAL_EXIT"):
        raise HTTPException(400, "Trade not in MONITORING state")
    await app_state.command_queue.put({
        "type": "PARTIAL_EXIT", "trade_id": trade_id,
        "quantity": req.quantity, "order_type": req.order_type, "price": req.price,
    })
    return {"status": "queued"}


@router.post("/api/trade/{trade_id}/partial-buy")
async def partial_buy(trade_id: int, req: PartialBuyRequest):
    trade = get_trade_by_id(trade_id)
    if not trade or trade.status not in ("MONITORING", "PARTIAL_EXIT"):
        raise HTTPException(400, "Trade not in MONITORING state")
    # Same new-exposure gates as a new entry, reported synchronously.
    _ref = req.price
    if not _ref:
        try:
            _ref = app_state.ltp_for_trade(token_for(trade.instrument_token, getattr(trade, "broker", "zerodha") or "zerodha"),
                                           trade.exchange, trade.tradingsymbol)
        except BrokerIsolationError:
            _ref = None
    risk_checks.check_new_exposure(trade.tradingsymbol, req.quantity, _ref)
    await app_state.command_queue.put({
        "type": "PARTIAL_BUY", "trade_id": trade_id,
        "quantity": req.quantity, "order_type": req.order_type, "price": req.price,
    })
    return {"status": "queued"}


@router.post("/api/trade/{trade_id}/trailing-sl")
async def set_trailing_sl(trade_id: int, req: TrailingSlRequest):
    trade = get_trade_by_id(trade_id)
    if not trade or trade.status not in OPEN_TRADE_STATUSES:
        raise HTTPException(400, "Trade not in MONITORING/PARTIAL_EXIT state")
    set_trailing_sl_offset(trade_id, req.offset)
    try:
        ltp = app_state.ltp_for_trade(token_for(trade.instrument_token, getattr(trade, "broker", "zerodha") or "zerodha"), trade.exchange, trade.tradingsymbol)
    except BrokerIsolationError:
        ltp = None
    if ltp:
        new_tsl = (ltp - req.offset) if trade.direction == "BUY" else (ltp + req.offset)
        from database import update_trailing_sl
        update_trailing_sl(trade_id, round(new_tsl, 2))
    await broadcast({"type": "POSITIONS_REFRESH"})
    return {"status": "trailing_sl_set", "offset": req.offset}


@router.delete("/api/trades/closed")
async def delete_closed_trades():
    """Clear all closed (non-active) trades from the monitor view."""
    n = clear_closed_trades()
    await broadcast({"type": "POSITIONS_REFRESH"})
    return {"status": "cleared", "count": n}


# ── Orders ────────────────────────────────────────────────────────────────────

@router.get("/api/orders")
async def get_orders():
    orders = get_all_orders()
    return [
        {
            "id":            o.id,
            "trade_id":      o.trade_id,
            "kite_order_id": o.kite_order_id,
            "order_type":    o.order_type,
            "direction":     o.direction,
            "quantity":      o.quantity,
            "price":         o.price,
            "status":        o.status,
            "fill_price":    o.fill_price,
            "placed_at":     o.placed_at,
            "rejection_reason": o.rejection_reason,
        }
        for o in orders
    ]


@router.get("/api/requests")
async def get_requests():
    return await get_orders()


# ── Logs ──────────────────────────────────────────────────────────────────────

@router.get("/api/logs")
async def get_logs(
    trade_id:   Optional[int] = Query(None,  description="Filter by trade ID"),
    event_type: Optional[str] = Query(None,  description="Substring filter on event_type"),
    since:      Optional[str] = Query(None,  description="ISO-8601 lower bound on logged_at"),
    until:      Optional[str] = Query(None,  description="ISO-8601 upper bound on logged_at"),
    limit:      int           = Query(200,   description="Max rows (capped at 1000)", ge=1, le=1000),
):
    """
    Queryable audit trail.  Returns EventLog rows newest-first.
    All query parameters are optional — omit for the latest *limit* rows.
    """
    try:
        return query_logs(
            trade_id=trade_id,
            event_type=event_type,
            since=since,
            until=until,
            limit=limit,
        )
    except Exception as e:
        logger.warning(f"get_logs error: {e}")
        return []



@router.get("/api/logs/export.tsv", response_class=PlainTextResponse)
async def export_logs_tsv(
    date:       Optional[str] = Query(None, description="Single calendar day, YYYY-MM-DD (server local time)"),
    since:      Optional[str] = Query(None, description="ISO-8601 lower bound; ignored when `date` is given"),
    until:      Optional[str] = Query(None, description="ISO-8601 upper bound; ignored when `date` is given"),
    event_type: Optional[str] = Query(None, description="Substring filter, e.g. DHAN_FEED"),
    limit:      int           = Query(20000, description="Max rows", ge=1, le=200000),
):
    """
    Download the audit trail as TSV, for a chosen day or range.

    Unlike the UI's TSV button (only the loaded /api/logs page), this
    exports a full day or range. Open it in a logged-in browser tab (the
    session cookie authenticates) and it downloads as a file.

        /api/logs/export.tsv?date=2026-07-27
        /api/logs/export.tsv?date=2026-07-27&event_type=DHAN
        /api/logs/export.tsv?since=2026-07-25T00:00:00&until=2026-07-28T00:00:00

    Columns: logged_at, event_type, payload. Rows are oldest-first (reading
    order); a final EXPORT_TRUNCATED row marks a hit limit.
    """
    if date:
        try:
            _d = datetime.datetime.strptime(date.strip(), "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(400, "date must be YYYY-MM-DD")
        since = f"{_d.isoformat()} 00:00:00"
        until = f"{(_d + datetime.timedelta(days=1)).isoformat()} 00:00:00"

    try:
        rows = query_logs(
            event_type=event_type,
            since=since,
            until=until,
            limit=limit,
            hard_cap=limit,
        )
    except Exception as e:
        logger.warning(f"export_logs_tsv error: {e}")
        raise HTTPException(500, f"Export failed: {e}")

    def _cell(v) -> str:
        # Tabs and newlines inside a payload would corrupt the TSV grid.
        return str(v if v is not None else "").replace("\t", " ").replace("\r", " ").replace("\n", " ")

    lines = ["logged_at\tevent_type\tpayload"]
    for r in reversed(rows):        # oldest-first: incident reading order
        lines.append("\t".join((
            _cell(r.get("logged_at")),
            _cell(r.get("event_type")),
            _cell(r.get("payload")),
        )))

    truncated = len(rows) >= limit
    if truncated:
        # Never return a silently truncated export.
        lines.append(
            f"# WARNING\tEXPORT_TRUNCATED\t"
            f"hit the {limit}-row limit — narrow the range or raise &limit="
        )

    stamp = date or datetime.datetime.now().strftime("%Y-%m-%d")
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/tab-separated-values",
        headers={
            "Content-Disposition": f'attachment; filename="kite-logs-{stamp}.tsv"',
            "X-Row-Count":  str(len(rows)),
            "X-Truncated":  "1" if truncated else "0",
        },
    )


@router.delete("/api/logs")
async def clear_logs():
    """
    Delete ALL EventLog rows immediately (full clear).
    Called by the frontend Clear button in the Logs tab.
    """
    def _do_clear():
        from db_base import get_db as _gdb
        from db_models import EventLog as _EL
        with _gdb() as db:
            n = db.query(_EL).delete(synchronize_session=False)
            return n
    deleted = await asyncio.to_thread(_do_clear)
    logger.info(f"Logs manually cleared — {deleted} rows deleted")
    return {"status": "cleared", "deleted": deleted}


# ── Position sizing calculator ────────────────────────────────────────────────

@router.get("/api/trades/position-size")
async def get_position_size(
    entry_price:     float          = Query(...,  description="Expected entry price (₹)"),
    sl_price:        float          = Query(...,  description="Stop-loss price (₹)"),
    risk_amount_inr: Optional[float]= Query(None, description="Fixed rupee amount you are willing to risk"),
    risk_pct:        Optional[float]= Query(None, description="Risk as % of capital (requires capital_inr)"),
    capital_inr:     Optional[float]= Query(None, description="Total capital for risk_pct calculation (also used to cap position size)"),
    direction:       str            = Query("BUY",  description="BUY or SELL"),
    target_price:    Optional[float]= Query(None,  description="Target price for R:R calculation"),
    lot_size:        int            = Query(1,      description="Lot size for F&O (qty rounded to nearest lot ≥ 1 lot)"),
):
    """
    Advisory position-sizing calculator.  Purely informational — no trade is
    placed or modified.

    Provide either:
      • risk_amount_inr — a fixed rupee risk amount (e.g. ₹2,000)
      • risk_pct + capital_inr — a percentage of capital (e.g. 1% of ₹5,00,000)

    Optional enhancements:
      • target_price — enables server-side R:R computation
      • lot_size     — rounds qty DOWN to nearest whole lot (e.g. 75 for Nifty options)
      • capital_inr  — also used as position-value cap so qty * entry ≤ capital

    Returns
    -------
    {
      "recommended_qty":    <int>,     # shares/units (lot-size-aligned if lot_size>1)
      "lots":               <int>,     # recommended_qty / lot_size (1 when lot_size=1)
      "risk_per_unit":      <float>,   # abs(entry - sl)
      "total_risk_inr":     <float>,   # recommended_qty * risk_per_unit
      "target_risk_inr":    <float>,   # the risk budget used as input
      "position_value_inr": <float>,   # recommended_qty * entry_price
      "reward_per_unit":    <float>,   # abs(target - entry) if target provided, else null
      "total_reward_inr":   <float>,   # recommended_qty * reward_per_unit, else null
      "reward_risk_ratio":  <float>,   # reward / risk per unit, else null
      "capped_by_capital":  <bool>,    # True when qty was reduced to fit within capital
      "entry_price", "sl_price", "target_price", "direction", "lot_size"
    }

    Example
    -------
    GET /api/trades/position-size?entry_price=1450&sl_price=1400&risk_amount_inr=5000&direction=BUY&target_price=1550
    """
    import math
    from utils import to_d

    d_entry     = to_d(entry_price)
    d_sl        = to_d(sl_price)
    d_risk_unit = abs(d_entry - d_sl)

    if d_risk_unit <= 0:
        raise HTTPException(
            status_code=400,
            detail="entry_price and sl_price must be different — "
                   "risk per unit is zero, cannot size a position.",
        )

    ls = max(1, int(lot_size))  # ensure lot_size ≥ 1

    # ── Determine the target risk amount ─────────────────────────────────────
    if risk_amount_inr is not None:
        d_target_risk = to_d(risk_amount_inr)
    elif risk_pct is not None and capital_inr is not None:
        if risk_pct <= 0 or capital_inr <= 0:
            raise HTTPException(
                status_code=400,
                detail="risk_pct and capital_inr must both be positive.",
            )
        d_target_risk = to_d(capital_inr) * to_d(risk_pct) / to_d(100)
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide either risk_amount_inr, or both risk_pct and capital_inr.",
        )

    if d_target_risk <= 0:
        raise HTTPException(
            status_code=400,
            detail="Computed target risk is zero or negative — check your inputs.",
        )

    # ── Quantity calculation — floor to risk budget, then align to lot size ──
    raw_qty = max(1, math.floor(float(d_target_risk / d_risk_unit)))

    # Lot-size alignment: round DOWN to the nearest whole lot (≥ 1 lot minimum)
    if ls > 1:
        lots    = max(1, raw_qty // ls)
        qty     = lots * ls
    else:
        lots    = raw_qty
        qty     = raw_qty

    # ── Capital cap ──────────────────────────────────────────────────────────
    # If capital_inr is provided, ensure position value doesn't exceed it.
    # Reduce qty to the largest lot-aligned multiple that fits.
    capped_by_capital = False
    if capital_inr and capital_inr > 0:
        d_cap = to_d(capital_inr)
        if to_d(qty) * d_entry > d_cap:
            capped_by_capital = True
            max_qty_by_cap = math.floor(float(d_cap / d_entry))
            if ls > 1:
                lots  = max(1, max_qty_by_cap // ls)
                qty   = lots * ls
            else:
                lots  = max(1, max_qty_by_cap)
                qty   = lots

    # ── Output calculations ───────────────────────────────────────────────────
    d_qty          = to_d(qty)
    actual_risk    = d_qty * d_risk_unit
    position_value = d_qty * d_entry

    # Reward / R:R (only when target_price is provided)
    d_reward_unit   = None
    total_reward    = None
    reward_risk     = None
    if target_price is not None:
        d_tgt         = to_d(target_price)
        d_reward_unit = abs(d_tgt - d_entry)
        if d_reward_unit > 0:
            total_reward = d_qty * d_reward_unit
            reward_risk  = d_reward_unit / d_risk_unit

    return {
        "recommended_qty":    qty,
        "lots":               lots,
        "lot_size":           ls,
        "risk_per_unit":      round(float(d_risk_unit),   2),
        "total_risk_inr":     round(float(actual_risk),   2),
        "target_risk_inr":    round(float(d_target_risk), 2),
        "position_value_inr": round(float(position_value), 2),
        "reward_per_unit":    round(float(d_reward_unit), 2) if d_reward_unit is not None else None,
        "total_reward_inr":   round(float(total_reward),  2) if total_reward  is not None else None,
        "reward_risk_ratio":  round(float(reward_risk),   2) if reward_risk   is not None else None,
        "capped_by_capital":  capped_by_capital,
        "entry_price":        entry_price,
        "sl_price":           sl_price,
        "target_price":       target_price,
        "direction":          direction.upper(),
        "note": (
            "Advisory estimate only — no order is placed. "
            "Qty is floored to the risk budget and capped to capital. "
            "F&O: pass lot_size= to get lot-aligned quantities. "
            "Intraday (MIS): use margin-based capital for accurate sizing."
        ),
    }


