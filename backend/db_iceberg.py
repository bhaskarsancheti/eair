"""
db_iceberg.py — Iceberg order helpers.
"""
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from utils import to_d

from broker_interface import Token
from db_base import get_db, _now
from db_models import IcebergOrder, Trade


def create_iceberg(
    tradingsymbol: str,
    exchange: str,
    product: str,
    direction: str,
    total_quantity: int,
    chunk_size: int,
    order_type: str,
    price: float = None,
    interval_seconds: int = 0,
    instrument_token: int = None,
    trade_id: int = None,
) -> "IcebergOrder":
    import math
    legs_total = math.ceil(total_quantity / chunk_size)

    # [2026-08-21 broker-isolation fix] Same choke-point treatment as
    # db_trades.create_trade(): IcebergOrder.instrument_token is a plain
    # Integer column with no broker column of its own (see db_models.py —
    # broker is resolved by iceberg_executor.py joining to Trade via
    # trade_id), so a plain `.value` unwrap here is sufficient; nothing else
    # needs to change. Defensive isinstance check for the same reason as
    # create_trade() — not every caller is guaranteed to have migrated to
    # passing a Token yet.
    if isinstance(instrument_token, Token):
        instrument_token = instrument_token.value

    with get_db() as db:
        iceberg = IcebergOrder(
            iceberg_ref=str(uuid.uuid4())[:8].upper(),
            trade_id=trade_id,
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            product=product,
            direction=direction,
            total_quantity=total_quantity,
            chunk_size=chunk_size,
            legs_total=legs_total,
            order_type=order_type,
            price=price,
            interval_seconds=interval_seconds,
            instrument_token=instrument_token,
            status="ACTIVE",
        )
        db.add(iceberg)
        db.flush()
        iceberg_id = iceberg.id
    with get_db() as db:
        return db.query(IcebergOrder).filter(IcebergOrder.id == iceberg_id).first()


def get_active_icebergs() -> List["IcebergOrder"]:
    """Returns all icebergs the executor should process (ACTIVE only)."""
    with get_db() as db:
        return db.query(IcebergOrder).filter(IcebergOrder.status == "ACTIVE").all()


def get_all_icebergs() -> List["IcebergOrder"]:
    """Returns all icebergs (for the API list endpoint)."""
    with get_db() as db:
        return db.query(IcebergOrder).order_by(IcebergOrder.created_at.desc()).all()


def get_iceberg_by_id(iceberg_id: int) -> Optional["IcebergOrder"]:
    with get_db() as db:
        return db.query(IcebergOrder).filter(IcebergOrder.id == iceberg_id).first()


def update_iceberg_chunk_placed(iceberg_id: int, kite_order_id: str, next_chunk_at: str):
    with get_db() as db:
        ig = db.query(IcebergOrder).filter(IcebergOrder.id == iceberg_id).first()
        if ig:
            ig.legs_placed           += 1
            ig.current_kite_order_id  = kite_order_id
            ig.next_chunk_at          = next_chunk_at
            ig.updated_at             = _now()


def update_iceberg_chunk_filled(
    iceberg_id: int, fill_qty: int, fill_price: float, kite_order_id: str = None,
) -> bool:
    """
    Called when a child order is confirmed COMPLETE.
    Updates iceberg fill stats and propagates blended avg fill price to the parent Trade.

    [2026-08-27 FIX / audit 2.5] kite_order_id + last_filled_order_id make this
    idempotent against the same order_id being credited twice. The previous
    only guard against double-crediting was iceberg_executor.py's in-process
    app_state.iceberg_runtime dict, which is empty after any restart — the DB
    write that advances current_kite_order_id to the NEXT chunk only happens
    in _fire_next_chunk(), which can be delayed by the configured inter-chunk
    interval, so a restart during that window left the DB's
    current_kite_order_id still pointing at the just-filled (COMPLETE) order.
    On restart the executor would re-read that same order as "the current
    chunk," see it's COMPLETE, and re-credit it — inflating trade.quantity
    beyond what's actually held. Returns False (no-op) on a duplicate call.
    """
    with get_db() as db:
        ig = db.query(IcebergOrder).filter(IcebergOrder.id == iceberg_id).first()
        if not ig:
            return False
        if kite_order_id and ig.last_filled_order_id == kite_order_id:
            return False
        prev_filled = ig.quantity_filled or 0
        prev_avg    = ig.avg_fill_price  or 0.0
        new_filled  = prev_filled + fill_qty
        if new_filled > 0:
            d_new_avg = (
                (to_d(prev_avg) * to_d(prev_filled)) + (to_d(fill_price) * to_d(fill_qty))
            ) / to_d(new_filled)
            new_avg = float(d_new_avg.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        else:
            new_avg = fill_price

        ig.avg_fill_price  = new_avg
        ig.quantity_filled = new_filled
        ig.legs_filled    += 1
        ig.updated_at      = _now()
        if kite_order_id:
            ig.last_filled_order_id = kite_order_id

        if ig.quantity_filled >= ig.total_quantity:
            ig.status = "COMPLETED"
            ig.current_kite_order_id = None

        if ig.trade_id:
            trade = db.query(Trade).filter(Trade.id == ig.trade_id).first()
            if trade:
                trade.quantity    = new_filled
                trade.entry_price = new_avg
                trade.updated_at  = _now()

        return True


def get_active_iceberg_for_trade(trade_id: int) -> Optional["IcebergOrder"]:
    """Returns the ACTIVE iceberg linked to a given trade, or None."""
    with get_db() as db:
        return (db.query(IcebergOrder)
                  .filter(IcebergOrder.trade_id == trade_id,
                          IcebergOrder.status == "ACTIVE")
                  .first())


def get_open_iceberg_for_trade(trade_id: int) -> Optional["IcebergOrder"]:
    """[2026-10-06 H5] The iceberg still attached to a trade in ANY non-final
    state — ACTIVE, PAUSED or ERROR. get_active_iceberg_for_trade() only sees
    ACTIVE, so a paused/errored iceberg made exits use the PLANNED quantity
    and could later be resumed onto a closed trade."""
    with get_db() as db:
        return (db.query(IcebergOrder)
                  .filter(IcebergOrder.trade_id == trade_id,
                          IcebergOrder.status.in_(["ACTIVE", "PAUSED", "ERROR"]))
                  .order_by(IcebergOrder.id.desc())
                  .first())


def update_iceberg_status(iceberg_id: int, status: str, error_reason: str = None):
    with get_db() as db:
        ig = db.query(IcebergOrder).filter(IcebergOrder.id == iceberg_id).first()
        if ig:
            ig.status     = status
            ig.updated_at = _now()
            if error_reason:
                ig.error_reason = error_reason
