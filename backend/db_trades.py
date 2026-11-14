"""
db_trades.py — All trade-related DB helper functions.
"""
import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from utils import to_d
from sqlalchemy import or_, and_

from broker_interface import Token
from db_base import get_db, _now
from db_models import (
    Trade, Order, EventLog,
    InvalidTransitionError, ALLOWED_TRANSITIONS, new_trade_ref,
    OPEN_TRADE_STATUSES, REARM_TRANSITIONS,
)
from db_events import auto_purge_event_log


# ── In-memory active trade cache ─────────────────────────────────────────────

def invalidate_trade_cache() -> None:
    """Mark the active trade cache as stale."""
    import app_state as _as
    _as._trade_cache_dirty = True


def get_cached_active_trades() -> list:
    """
    Return the in-memory list of MONITORING + WAITING_ENTRY + ORDER_PLACED trades.
    If the cache is dirty, reload from DB first.

    Each dirty reload also rebuilds _eod_active_trades (trade IDs with
    day_close_sl_enabled=1), so EOD-protected trades are recognised on the
    first tick after a restart.
    """
    import app_state as _as
    if _as._trade_cache_dirty:
        with get_db() as db:
            _as._trade_cache = (
                db.query(Trade)
                # PARTIAL_EXIT must be here, or the remaining quantity never
                # gets its SL/Target evaluated.
                .filter(Trade.status.in_(["MONITORING", "PARTIAL_EXIT", "WAITING_ENTRY", "ORDER_PLACED"]))
                .all()
            )
            _as._trade_cache_dirty = False
        # Union (|=), not assignment: a stale DB read must never wipe IDs just
        # added by update_day_close_sl(). Removals happen there via discard().
        _as._eod_active_trades |= {
            t.id for t in _as._trade_cache
            if bool(getattr(t, "day_close_sl_enabled", 0))
        }
    return _as._trade_cache


def get_active_trades() -> List[Trade]:
    with get_db() as db:
        return db.query(Trade).filter(Trade.status.in_(list(OPEN_TRADE_STATUSES))).all()


# ── Holdings / Positions token sets ──────────────────────────────────────────

_holding_tokens: set = set()
_position_tokens: set = set()


def set_holding_tokens(tokens):
    """Store holding instrument tokens so the ticker subscribes to them."""
    global _holding_tokens
    _holding_tokens = {t for t in tokens if t}
    import app_state as _as
    _as.holding_tokens = _holding_tokens


def set_position_tokens(tokens):
    """Store position instrument tokens so the ticker subscribes to them."""
    global _position_tokens
    _position_tokens = {t for t in tokens if t}
    import app_state as _as
    _as.position_tokens = _position_tokens


def get_active_instrument_tokens() -> List[int]:
    """Returns Zerodha instrument tokens for live KiteTicker subscriptions."""
    with get_db() as db:
        rows = (db.query(Trade.instrument_token)
                .filter(
                    Trade.status.in_(["WAITING_ENTRY", "MONITORING", "PARTIAL_EXIT"]),
                    # Dhan trades are keyed by their Dhan security_id and driven by
                    # the Dhan feed — never subscribe them on the Kite ticker.
                    or_(Trade.broker.is_(None), Trade.broker != "dhan"),
                )
                .distinct().all())
        trade_tokens = {r[0] for r in rows}
    import app_state as _as_
    h = _as_.holding_tokens  if _as_.holding_tokens  else _holding_tokens
    p = _as_.position_tokens if _as_.position_tokens else _position_tokens
    return list(trade_tokens | h | p)


def get_all_trades():
    with get_db() as db:
        return db.query(Trade).filter(Trade.cleared == 0).order_by(Trade.created_at.desc()).all()


_ACTIVE_STATUSES = {"MONITORING", "PARTIAL_EXIT", "WAITING_ENTRY", "ORDER_PLACED"}


def clear_closed_trades() -> int:
    """Mark all non-active (closed) trades as cleared. Returns count cleared."""
    with get_db() as db:
        rows = db.query(Trade).filter(
            Trade.cleared == 0,
            Trade.status.notin_(list(_ACTIVE_STATUSES)),
        ).all()
        for t in rows:
            t.cleared = 1
            t.updated_at = _now()
        return len(rows)


def auto_clear_previous_day_trades() -> int:
    """On startup: clear closed trades older than 7 days."""
    import datetime as _dt
    seven_days_ago = (_dt.date.today() - _dt.timedelta(days=7)).isoformat()
    with get_db() as db:
        rows = db.query(Trade).filter(
            Trade.cleared == 0,
            Trade.status.notin_(list(_ACTIVE_STATUSES)),
            Trade.updated_at < seven_days_ago,
        ).all()
        for t in rows:
            t.cleared = 1
            t.updated_at = _now()
        count = len(rows)
    auto_purge_event_log()
    return count


def get_trade_by_id(trade_id: int) -> Optional[Trade]:
    with get_db() as db:
        return db.query(Trade).filter(Trade.id == trade_id).first()


def create_trade(
    tradingsymbol, exchange, product, direction, quantity,
    entry_price, instrument_token,
    target_price=None, sl_price=None,
    status="MONITORING", entry_trigger_direction=None,
    iceberg_chunk_size=None, iceberg_interval_secs=None,
    broker_limit_price=None,
    tif_seconds=None, tif_fallback=None,
    broker="zerodha",
    tick_size: float = 0.05,
    day_close_sl_enabled: bool = False,
    day_close_sl_time: str = None,
) -> Trade:
    # entry_price may be None (MARKET order with no LTP). The column is NOT NULL,
    # so store 0.0; order_sync backfills the fill price via update_entry_price(),
    # which skips the SL/target rescale when the old entry is 0 (absolute
    # SL/target are preserved).
    if entry_price is None:
        entry_price = 0.0

    # The single place a broker-tagged Token (from get_instrument_token()) is
    # unwrapped for the plain Integer column. Some callers pass a bare
    # int/str/None, so only unwrap a real Token.
    if isinstance(instrument_token, Token):
        instrument_token = instrument_token.value

    # instrument_token is NOT NULL. Fail loud here instead of an opaque
    # IntegrityError: a trade with no token can never match a price tick, so
    # it would be silently unmonitored. Do NOT make the column nullable.
    if instrument_token is None:
        raise ValueError(
            f"create_trade({tradingsymbol!r}, broker={broker!r}): instrument_token "
            f"is required and cannot be None -- a trade with no instrument_token "
            f"can never be matched to a live price tick, so it can never have its "
            f"SL/Target evaluated. Resolve the instrument token before creating "
            f"the trade, or handle the lookup failure explicitly at the caller."
        )

    with get_db() as db:
        trade = Trade(
            trade_ref=new_trade_ref(),
            instrument_token=instrument_token,
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            product=product,
            direction=direction,
            quantity=quantity,
            entry_price=entry_price,
            target_price=target_price,
            sl_price=sl_price,
            status=status,
            entry_trigger_direction=entry_trigger_direction,
            iceberg_chunk_size=iceberg_chunk_size,
            iceberg_interval_secs=iceberg_interval_secs,
            broker_limit_price=broker_limit_price,
            tif_seconds=tif_seconds,
            tif_fallback=tif_fallback,
            broker=broker,
            tick_size=tick_size,
            day_close_sl_enabled=1 if day_close_sl_enabled else 0,
            day_close_sl_time=day_close_sl_time if day_close_sl_enabled else None,
        )
        db.add(trade)
        db.flush()
        db.refresh(trade)
        trade_id = trade.id
    invalidate_trade_cache()
    try:
        import app_state as _as
        _as.active_trade_count = max(0, _as.active_trade_count + 1)
    except Exception:
        pass
    with get_db() as db:
        return db.query(Trade).filter(Trade.id == trade_id).first()


def update_trade_status(trade_id: int, status: str):
    """
    Legacy direct-write. Bypasses state-machine validation. DEPRECATED.
    """
    import logging as _log
    _log.getLogger("database.deprecated").warning(
        f"[DEPRECATED] update_trade_status(#{trade_id}, {status!r}) bypasses "
        f"state-machine validation — replace with transition_trade_status()."
    )
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if trade:
            trade.status = status
            trade.updated_at = _now()
    invalidate_trade_cache()


def transition_trade_status(trade_id: int, new_status: str) -> None:
    """
    Validated status transition — the correct function to call everywhere.
    """
    import logging as _log
    _logger = _log.getLogger("database.transition")

    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        current = trade.status
        allowed = ALLOWED_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise InvalidTransitionError(
                f"Trade #{trade_id} ({trade.tradingsymbol}): "
                f"{current!r} → {new_status!r} is not an allowed transition. "
                f"Allowed from {current!r}: "
                f"{sorted(allowed) if allowed else ['none — terminal state']}"
            )
        trade.status = new_status
        trade.updated_at = _now()
        _logger.debug(
            f"Trade #{trade_id} ({trade.tradingsymbol}): {current!r} → {new_status!r}"
        )
    invalidate_trade_cache()
    _terminal_statuses = {"COMPLETED", "CANCELLED", "MANUALLY_EXITED", "REJECTED", "ERROR",
                          "SL_TRIGGERED", "TARGET_TRIGGERED"}
    if new_status in _terminal_statuses:
        try:
            import app_state as _as
            _as.active_trade_count = max(0, _as.active_trade_count - 1)
        except Exception:
            pass


def reopen_trade_after_failed_exit(trade_id: int, new_status: str, quantity: int) -> str:
    """
    Reopen a trade whose exit order the broker REJECTED or
    CANCELLED while the position is still (partly) open.

    The ONLY sanctioned way out of an exit status. Validates against
    db_models.REARM_TRANSITIONS (never ALLOWED_TRANSITIONS) and sets the
    remaining open quantity in the same DB transaction, so the engine can never
    observe a reopened trade with a stale quantity. Returns the previous status.
    """
    if new_status not in OPEN_TRADE_STATUSES:
        raise InvalidTransitionError(f"reopen target {new_status!r} is not an open status")
    if not quantity or quantity <= 0:
        raise ValueError(f"reopen of trade #{trade_id} needs a positive quantity, got {quantity!r}")
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        current = trade.status
        if new_status not in REARM_TRANSITIONS.get(current, set()):
            raise InvalidTransitionError(
                f"Trade #{trade_id} ({trade.tradingsymbol}): cannot reopen from {current!r}"
            )
        trade.status = new_status
        trade.quantity = int(quantity)
        trade.exit_price = None
        trade.r_multiple = None
        trade.updated_at = _now()
    invalidate_trade_cache()
    try:
        import app_state as _as
        _as.active_trade_count += 1
    except Exception:
        pass
    return current


def update_trade_exits(trade_id: int, target_price=None, sl_price=None,
                       entry_price=None, quantity=None):
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if trade:
            if target_price is not None:
                trade.target_price = target_price
            if sl_price is not None:
                trade.sl_price = sl_price
            if entry_price is not None:
                trade.entry_price = entry_price
            if quantity is not None:
                trade.quantity = int(quantity)
            trade.updated_at = _now()


def update_trailing_sl(trade_id: int, new_tsl: float):
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if trade:
            trade.trailing_sl_price = new_tsl
            trade.sl_price = new_tsl
            trade.updated_at = _now()


def set_trailing_sl_offset(trade_id: int, offset: float):
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if trade:
            trade.trailing_sl_offset = offset
            trade.updated_at = _now()


def update_day_close_sl(trade_id: int, enabled: bool, check_time: str = None):
    """Enable or disable EOD Check SL for a trade.

    When enabled=True, the intraday SL tick evaluation is bypassed; instead
    loops/day_close_sl.py checks LTP at check_time (IST) every trading day.
    When enabled=False, check_time is cleared so normal intraday SL resumes.

    _eod_active_trades is updated SYNCHRONOUSLY here (no await, so no context
    switch in between). The tick engine reads that set, not the ORM cache, so
    EOD protection is in force the moment this returns.
    """
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if trade:
            trade.day_close_sl_enabled = 1 if enabled else 0
            trade.day_close_sl_time    = check_time if enabled else None
            trade.updated_at           = _now()
    # ── Keep the authoritative EOD set in sync ────────────────────────────────
    import app_state as _as
    if enabled:
        _as._eod_active_trades.add(trade_id)
    else:
        _as._eod_active_trades.discard(trade_id)
    invalidate_trade_cache()


def get_all_active_trades() -> List[Trade]:
    """Returns all trades that are still live (have an open or pending position)."""
    with get_db() as db:
        return db.query(Trade).filter(
            Trade.status.in_(["WAITING_ENTRY", "ORDER_PLACED", "MONITORING", "PARTIAL_EXIT"])
        ).all()


def get_monitoring_trades_for_symbol(
    tradingsymbol: str,
    broker: str = None,
) -> List[Trade]:
    """Returns all MONITORING trades for a symbol, ordered oldest-first."""
    with get_db() as db:
        q = db.query(Trade).filter(
            Trade.tradingsymbol == tradingsymbol,
            # Include PARTIAL_EXIT so the monitor upsert updates the open trade
            # instead of creating a second one (duplicate exit on the same shares).
            Trade.status.in_(list(OPEN_TRADE_STATUSES)),
        )
        if broker:
            q = q.filter(Trade.broker == broker)
        return q.order_by(Trade.id.asc()).all()


def get_all_monitor_trades() -> List[Trade]:
    """Returns all trades in MONITORING or PARTIAL_EXIT status."""
    with get_db() as db:
        return db.query(Trade).filter(
            Trade.status.in_(["MONITORING", "PARTIAL_EXIT"])
        ).all()


def get_active_monitor_trades_for_symbol(tradingsymbol: str) -> List[Trade]:
    """Returns MONITORING + PARTIAL_EXIT trades for a symbol, oldest-first."""
    with get_db() as db:
        return db.query(Trade).filter(
            Trade.tradingsymbol == tradingsymbol,
            Trade.status.in_(["MONITORING", "PARTIAL_EXIT"]),
        ).order_by(Trade.id.asc()).all()


def get_all_tracked_symbols() -> set:
    """Returns tradingsymbols for all trades that should NOT be re-imported by reconciliation."""
    with get_db() as db:
        rows = (db.query(Trade.tradingsymbol)
                  .filter(Trade.status.in_(list(_ACTIVE_STATUSES) + ["ORDER_ERROR"]))
                  .distinct()
                  .all())
        return {r[0] for r in rows}


def get_order_error_trades() -> list:
    """Returns all non-cleared trades currently in ORDER_ERROR status."""
    with get_db() as db:
        return (db.query(Trade)
                  .filter(Trade.status == "ORDER_ERROR", Trade.cleared == 0)
                  .all())


def has_moved_to_holdings_log(trade_id: int) -> bool:
    """Returns True if a 'moved_to_holdings' RECONCILE event already exists for this trade."""
    with get_db() as db:
        row = (db.query(EventLog)
               .filter(
                   EventLog.trade_id   == trade_id,
                   EventLog.event_type == "RECONCILE",
                   EventLog.payload.like('%"moved_to_holdings"%'),
               )
               .first())
        return row is not None


def get_waiting_entry_trades_for_token(instrument_token: int) -> List[Trade]:
    """Returns WAITING_ENTRY trades for a specific instrument token."""
    with get_db() as db:
        return db.query(Trade).filter(
            Trade.status == "WAITING_ENTRY",
            Trade.instrument_token == instrument_token,
        ).all()


def update_entry_price(trade_id: int, price: float):
    """
    Records the actual fill price once a WAITING_ENTRY trade is triggered.

    SL/Target rescale (fill-price correction):
      The frontend computes SL/target from the trigger price, but the fill can
      differ. Once known, sl_price and target_price are rescaled by
      fill / original_entry_price, i.e. the same percentage from the fill:

          new_sl = old_sl × (fill / old_entry)
                 = (old_entry × sl_pct) × (fill / old_entry)
                 = fill × sl_pct   ✓ exact

      trailing_sl_price is NOT rescaled — it is managed independently by the
      trailing-SL engine once monitoring starts.
    """
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if not trade:
            return

        old_entry = trade.entry_price
        if old_entry and old_entry != price:
            d_old   = Decimal(str(old_entry))
            d_new   = Decimal(str(price))
            ratio   = d_new / d_old
            tick    = Decimal(str(trade.tick_size or 0.05))

            if trade.sl_price:
                raw_sl = Decimal(str(trade.sl_price)) * ratio
                trade.sl_price = float(
                    (raw_sl / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
                )

            if trade.target_price:
                raw_tgt = Decimal(str(trade.target_price)) * ratio
                trade.target_price = float(
                    (raw_tgt / tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * tick
                )

        trade.entry_price = price
        trade.updated_at  = _now()
    invalidate_trade_cache()


def compute_and_store_r_multiple(trade_id: int, exit_ltp: float) -> Optional[float]:
    """
    Computes the R-multiple for a closing trade and persists exit_price and r_multiple.
    """
    with get_db() as db:
        trade = db.query(Trade).filter(Trade.id == trade_id).first()
        if not trade:
            return None
        trade.exit_price = exit_ltp
        trade.updated_at = _now()
        if not trade.sl_price or not trade.entry_price or not exit_ltp:
            return None
        d_exit   = to_d(exit_ltp)
        d_entry  = to_d(trade.entry_price)
        d_sl     = to_d(trade.sl_price)
        risk     = abs(d_entry - d_sl)
        if risk == 0:
            return None
        if trade.direction == "BUY":
            r = (d_exit - d_entry) / risk
        else:
            r = (d_entry - d_exit) / risk
        r_rounded = float(r.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        trade.r_multiple = r_rounded
        return r_rounded


def get_todays_closed_trades() -> List[Trade]:
    """Returns trades that closed today (for the daily scorecard)."""
    import datetime as _dt
    today = str(_dt.date.today())
    with get_db() as db:
        return db.query(Trade).filter(
            Trade.status.in_(["SL_TRIGGERED", "TARGET_TRIGGERED", "MANUALLY_EXITED"]),
            Trade.updated_at >= today,
            Trade.cleared == 0,
        ).all()

async def async_create_trade(**kwargs):
    """Async wrapper for create_trade that serialises via the write lock."""
    import asyncio
    from db_base import get_write_lock
    async with get_write_lock():
        return await asyncio.to_thread(create_trade, **kwargs)
