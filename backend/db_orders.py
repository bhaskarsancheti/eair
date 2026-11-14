"""
db_orders.py — Order record helpers.
"""
import datetime
from typing import List

from db_base import get_db, _now
from db_models import Order
from sqlalchemy import or_


def create_order_record(
    trade_id, order_type, direction, quantity,
    order_variety, price=None, trigger_price=None,
    kite_order_id=None
) -> int:
    with get_db() as db:
        order = Order(
            trade_id=trade_id,
            kite_order_id=kite_order_id,
            order_type=order_type,
            direction=direction,
            quantity=quantity,
            order_variety=order_variety,
            price=price,
            trigger_price=trigger_price,
            status="PENDING" if kite_order_id else "FAILED",
        )
        db.add(order)
        db.flush()
        return order.id


def update_order_status(order_id: int, status: str, fill_price=None, rejection_reason=None):
    with get_db() as db:
        order = db.query(Order).filter(Order.id == order_id).first()
        if order:
            order.status = status
            if fill_price:
                order.fill_price = fill_price
                order.filled_at = _now()
            if rejection_reason:
                order.rejection_reason = rejection_reason


def get_orders_for_trade(trade_id: int):
    with get_db() as db:
        return db.query(Order).filter(Order.trade_id == trade_id).order_by(Order.placed_at.desc()).all()


def get_all_orders():
    with get_db() as db:
        return db.query(Order).order_by(Order.placed_at.desc()).limit(200).all()


def get_pending_orders():
    with get_db() as db:
        return db.query(Order).filter(Order.status.in_(["PENDING", "OPEN", "REJECTED", "CANCELLED"])) \
                               .order_by(Order.placed_at.desc()).all()


def get_orders_needing_sync() -> List[Order]:
    """Returns orders in PENDING, OPEN, or PART_TRADED state that need status polling."""
    with get_db() as db:
        return db.query(Order).filter(
            Order.status.in_(["PENDING", "OPEN", "PART_TRADED"]),
            Order.kite_order_id.isnot(None),
        ).all()


def get_complete_orders_missing_fill(hours: int = 24) -> List[Order]:
    """
    Returns COMPLETE orders placed within the last `hours` hours that have
    no fill_price recorded.

    Used by order_sync to backfill Dhan fill prices that were zero at the
    exact moment of the PENDING→COMPLETE status transition (Dhan populates
    averagePrice with a short lag after exchange confirmation).  The sweep
    runs every 4 s and stops retrying once fill_price is written.
    """
    # [2026-10-06 FIX] _now() returns an ISO *string*, so the old
    # `_now() - timedelta(...)` raised TypeError on every call and the whole
    # backfill sweep silently never ran (reported 2026-09-10). Compute the
    # cutoff as a datetime, then format it exactly like Order.placed_at.
    cutoff = (datetime.datetime.now() - datetime.timedelta(hours=hours)).isoformat(
        timespec="milliseconds"
    )
    with get_db() as db:
        return db.query(Order).filter(
            Order.status == "COMPLETE",
            Order.fill_price.is_(None),
            Order.kite_order_id.isnot(None),
            Order.placed_at >= cutoff,
        ).all()


EXIT_ORDER_TYPES = ("EXIT_SL", "EXIT_TARGET", "EXIT_MANUAL", "PARTIAL_EXIT")


def _ist_day_bounds_local(ist_date: datetime.date) -> tuple:
    """
    [2026-10-06 H1] The [start, end) of an IST calendar day, expressed in the
    same naive *server-local* ISO format that _now() writes into filled_at /
    placed_at. Correct whatever the server's own timezone is (the Linux VPS
    may well be on UTC).
    """
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    start_ist = datetime.datetime.combine(ist_date, datetime.time.min, tzinfo=ist)
    end_ist   = start_ist + datetime.timedelta(days=1)
    to_local = lambda d: d.astimezone().replace(tzinfo=None).isoformat(timespec="milliseconds")
    return to_local(start_ist), to_local(end_ist)


def compute_day_realized_pnl(ist_date: datetime.date) -> tuple:
    """
    [2026-10-06 H1] Realized P&L for one IST trading day, derived purely from
    FILLED exit orders — never from trigger prices, never a running sum.

    Every COMPLETE exit-type order (SL / target / manual / partial exit) whose
    fill landed in that IST day contributes
        (fill_price − trade.entry_price) × order.quantity   (sign-flipped for SELL trades)
    so a rejected or cancelled exit contributes nothing, partial exits are
    counted, and recomputing any number of times can never double-count.

    If a COMPLETE order has no fill_price yet (Dhan backfills it a moment
    later) the trade's provisional exit_price is used until the backfill lands.

    Returns (pnl: float, fills_counted: int).
    """
    from decimal import Decimal, ROUND_HALF_UP
    from db_models import Trade
    start, end = _ist_day_bounds_local(ist_date)
    total = Decimal("0")
    counted = 0
    with get_db() as db:
        rows = (
            db.query(Order, Trade)
            .join(Trade, Trade.id == Order.trade_id)
            .filter(
                Order.status == "COMPLETE",
                Order.order_type.in_(list(EXIT_ORDER_TYPES)),
                # coarse SQL prefilter so this never scans all history; the
                # exact [start, end) window is applied in Python below
                or_(Order.filled_at >= start, Order.placed_at >= start),
            )
            .all()
        )
        for o, t in rows:
            stamp = o.filled_at or o.placed_at or ""
            if not (start <= str(stamp) < end):
                continue
            px = o.fill_price or t.exit_price
            if not px or not t.entry_price or not o.quantity:
                continue
            d_px, d_entry, d_qty = Decimal(str(px)), Decimal(str(t.entry_price)), Decimal(int(o.quantity))
            if (t.direction or "BUY").upper() == "BUY":
                total += (d_px - d_entry) * d_qty
            else:
                total += (d_entry - d_px) * d_qty
            counted += 1
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)), counted


def get_completed_orders_for_slippage() -> List[dict]:
    """
    Returns all COMPLETE orders with slippage and execution-time data.
    """
    with get_db() as db:
        orders = db.query(Order).filter(
            Order.status     == "COMPLETE",
            Order.fill_price.isnot(None),
        ).order_by(Order.placed_at.desc()).all()

        result = []
        for o in orders:
            slippage_pts = slippage_pct = None
            if o.price is not None and o.fill_price is not None:
                raw = (o.fill_price - o.price) if o.direction == "BUY" \
                      else (o.price - o.fill_price)
                slippage_pts = round(raw, 2)
                slippage_pct = round(raw / o.price * 100, 4) if o.price else None

            exec_secs = None
            if o.placed_at and o.filled_at:
                try:
                    placed = datetime.datetime.fromisoformat(str(o.placed_at))
                    filled = datetime.datetime.fromisoformat(str(o.filled_at))
                    exec_secs = round((filled - placed).total_seconds(), 1)
                except Exception:
                    pass

            result.append({
                "order_id":       o.id,
                "trade_id":       o.trade_id,
                "kite_order_id":  o.kite_order_id,
                "order_type":     o.order_type,
                "direction":      o.direction,
                "quantity":       o.quantity,
                "intended_price": o.price,
                "fill_price":     o.fill_price,
                "slippage_pts":   slippage_pts,
                "slippage_pct":   slippage_pct,
                "placed_at":      str(o.placed_at) if o.placed_at else None,
                "filled_at":      str(o.filled_at) if o.filled_at else None,
                "exec_secs":      exec_secs,
            })
        return result
