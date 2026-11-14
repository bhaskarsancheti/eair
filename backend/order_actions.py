"""
order_actions.py — broker-agnostic actions on a working broker order.

Shared by:
  • routers/holdings.py  → the Orders tab action buttons (cancel / modify / → market)
  • tif_runner.py        → the TIF CONVERT_TO_MARKET fallback

Design rules, both of which exist because of real incidents:

1. **Everything is keyed off the BROKER's order book, never a terminal Order or
   Trade record.**  The Orders tab mirrors the full broker order book, which
   includes orders placed directly in the Zerodha or Dhan app.  Those have no
   `Order` row, no `trade_id`, and no `order.quantity` to read.  Any action that
   needed a local record would silently fail on exactly those rows.

2. **Size actions off the PENDING quantity, never the original quantity.**
   On a partially filled order (e.g. 1519 of 4387 filled)
   re-placing `order.quantity` cancels the 2868 residual and buys 4387 — a 1519
   overshoot.  `pending_quantity()` below is the single source of that number.

The broker is always resolved through `app_state.broker_registry`, never
`app_state.broker`: the user may have switched the active broker after the order
was placed, and a Dhan order must cancel via the Dhan adapter regardless.
"""
import asyncio
import logging
from typing import Optional, Tuple

import app_state

logger = logging.getLogger("order_actions")

# Statuses where nothing is left working at the broker.
TERMINAL_STATUSES = frozenset({"COMPLETE", "REJECTED", "CANCELLED"})


class OrderActionError(Exception):
    """Raised for any expected, user-facing failure (bad broker, dead order …)."""


# ── Resolution helpers ────────────────────────────────────────────────────────

def resolve_broker(broker_name: str):
    """Resolve a broker adapter by name from the registry. Never falls back."""
    key = (broker_name or "").lower().strip()
    if not key:
        raise OrderActionError("No broker specified for this order.")
    broker = app_state.broker_registry.get(key)
    if broker is None:
        raise OrderActionError(
            f"Unknown broker '{key}'. Known: {list(app_state.broker_registry.keys())}"
        )
    if not broker.is_connected():
        disp = {"zerodha": "Zerodha", "dhan": "Dhan"}.get(key, key.title())
        raise OrderActionError(
            f"{disp} session is not active — log in via Settings and retry."
        )
    return broker


async def fetch_broker_order(broker, order_id: str) -> Optional[dict]:
    """
    Return the normalised order dict for `order_id` from the broker's book.

    `get_orders()` is a blocking call on both adapters, so it is offloaded.
    For Dhan it is usually served from the adaptive cache and costs nothing.
    """
    try:
        orders = await asyncio.to_thread(broker.get_orders)
    except Exception as exc:
        raise OrderActionError(f"Could not read the order book: {exc}") from exc
    for o in orders or []:
        if str(o.get("order_id")) == str(order_id):
            return o
    return None


def is_terminal(order: dict) -> bool:
    """True when the broker has finished with this order."""
    return str(order.get("status") or "").upper() in TERMINAL_STATUSES


def pending_quantity(order: dict) -> int:
    """
    Quantity still working at the broker.

    A terminal order returns 0 regardless of the quantity fields.  Without that
    guard a REJECTED 100-qty order (filled 0) derives 100, and some brokers
    leave a stale non-zero pending_quantity on cancelled payloads — either would
    make a dead order look actionable.

    Otherwise: prefer the broker's own `pending_quantity`, falling back to
    `quantity - filled_quantity`.  The fallback is not defensive padding — Dhan
    populates the field from `remainingQuantity`, which is absent on some order
    payloads, and Zerodha reports 0 for it on certain varieties.  Deriving it is
    always safe because both source fields are mandatory in the adapter contract.
    """
    if is_terminal(order):
        return 0
    pend = int(order.get("pending_quantity") or 0)
    if pend > 0:
        return pend
    return max(0, int(order.get("quantity") or 0) - int(order.get("filled_quantity") or 0))


def is_working(order: dict) -> bool:
    """True when the order still has quantity live at the exchange."""
    return pending_quantity(order) > 0


async def _require_working_order(broker, order_id: str) -> dict:
    order = await fetch_broker_order(broker, order_id)
    if order is None:
        raise OrderActionError(
            f"Order {order_id} is not in today's order book at this broker."
        )
    if not is_working(order):
        raise OrderActionError(
            f"Order {order_id} is no longer working "
            f"(status={order.get('status')}, pending={pending_quantity(order)}). "
            f"Nothing to act on."
        )
    return order


async def _best_effort_ltp(broker, order: dict) -> Optional[float]:
    """
    LTP for market-protection pricing.  Best-effort by design: without it the
    adapters fall back to a plain MARKET order rather than failing the action.
    """
    try:
        ltp = await asyncio.to_thread(
            broker.get_ltp, order.get("exchange"), order.get("tradingsymbol")
        )
        return float(ltp) if ltp else None
    except Exception as exc:
        logger.warning(
            f"order_actions: LTP lookup failed for "
            f"{order.get('exchange')}:{order.get('tradingsymbol')} — {exc}. "
            f"Falling back to a plain MARKET order."
        )
        return None


# ── Actions ───────────────────────────────────────────────────────────────────

async def cancel(broker_name: str, order_id: str, variety: str = "regular") -> dict:
    """Cancel whatever is still working on `order_id`."""
    broker = resolve_broker(broker_name)
    order  = await _require_working_order(broker, order_id)
    pend   = pending_quantity(order)

    ok = await broker.cancel_order(str(order_id), variety=order.get("variety") or variety)
    if not ok:
        raise OrderActionError(
            f"Broker refused the cancel for {order_id} — it may have just filled. Refresh and retry."
        )
    logger.info(
        f"order_actions.cancel: {broker_name} {order_id} "
        f"({order.get('tradingsymbol')}) — {pend} qty cancelled."
    )
    return {
        "action":            "CANCEL",
        "broker":            broker_name,
        "order_id":          str(order_id),
        "tradingsymbol":     order.get("tradingsymbol"),
        "cancelled_quantity": pend,
    }


async def modify(
    broker_name: str,
    order_id: str,
    *,
    price: Optional[float] = None,
    quantity: Optional[int] = None,
    trigger_price: Optional[float] = None,
    order_type: Optional[str] = None,
) -> dict:
    """
    Modify a working order.

    `quantity` is the order's TOTAL size (filled + working), matching every
    broker's modify semantics.  It is validated against the already-filled
    quantity here so the user gets a readable error instead of a broker
    rejection code.
    """
    broker = resolve_broker(broker_name)
    order  = await _require_working_order(broker, order_id)

    filled = int(order.get("filled_quantity") or 0)
    if quantity is not None:
        quantity = int(quantity)
        if quantity <= 0:
            raise OrderActionError("Quantity must be greater than zero.")
        if quantity < filled:
            raise OrderActionError(
                f"Cannot set quantity to {quantity}: {filled} is already filled. "
                f"The minimum is {filled}, and {filled} means 'cancel the "
                f"{pending_quantity(order)} still working'."
            )

    if price is None and quantity is None and trigger_price is None and order_type is None:
        raise OrderActionError("Nothing to change.")

    new_id = await broker.modify_order(
        str(order_id),
        price=price,
        quantity=quantity,
        trigger_price=trigger_price,
        order_type=order_type,
        variety=order.get("variety") or "regular",
    )
    logger.info(
        f"order_actions.modify: {broker_name} {order_id} "
        f"({order.get('tradingsymbol')}) price={price} qty={quantity} "
        f"trigger={trigger_price} type={order_type} -> {new_id}"
    )
    return {
        "action":        "MODIFY",
        "broker":        broker_name,
        "order_id":      str(new_id),
        "prev_order_id": str(order_id),
        "tradingsymbol": order.get("tradingsymbol"),
        "price":         price,
        "quantity":      quantity,
        "trigger_price": trigger_price,
    }


async def convert_to_market(
    broker_name: str,
    order_id: str,
    ltp: Optional[float] = None,
) -> dict:
    """
    Cancel the working portion and re-place it as a market-protection order
    for **instant execution**.

    Sized off `pending_quantity`, never the original order quantity — see the
    module docstring.
    """
    broker = resolve_broker(broker_name)
    order  = await _require_working_order(broker, order_id)
    pend   = pending_quantity(order)

    if ltp is None:
        ltp = await _best_effort_ltp(broker, order)

    new_id = await broker.modify_to_market(
        str(order_id),
        order.get("exchange"),
        order.get("tradingsymbol"),
        order.get("transaction_type"),
        pend,
        order.get("product"),
        ltp=ltp,
    )
    logger.info(
        f"order_actions.convert_to_market: {broker_name} {order_id} "
        f"({order.get('tradingsymbol')}) — {pend} of "
        f"{order.get('quantity')} converted (ltp={ltp}) -> {new_id}"
    )
    return {
        "action":            "CONVERT_TO_MARKET",
        "broker":            broker_name,
        "order_id":          str(new_id),
        "prev_order_id":     str(order_id),
        "tradingsymbol":     order.get("tradingsymbol"),
        "converted_quantity": pend,
        "ltp":               ltp,
    }


# ── TIF support ───────────────────────────────────────────────────────────────

async def resolve_pending_for_tif(broker, kite_order_id: str) -> Tuple[Optional[int], Optional[dict]]:
    """
    Pending quantity for the TIF CONVERT_TO_MARKET fallback.

    Returns `(None, None)` when the order cannot be located.  The TIF runner
    treats that as "downgrade to CANCEL" rather than guessing, because guessing
    the full order quantity is the double-buy bug this function exists to
    prevent.
    """
    try:
        order = await fetch_broker_order(broker, kite_order_id)
    except OrderActionError as exc:
        logger.warning(f"resolve_pending_for_tif: {exc}")
        return None, None
    if order is None:
        return None, None
    return pending_quantity(order), order
