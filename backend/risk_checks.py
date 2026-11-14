"""
risk_checks.py — the ONE place new-exposure risk rules live.  [2026-10-06 H6]

Before this module, execute_trade() enforced the daily-loss breaker and the
fat-finger caps inline, while "Add to position" (synthetic_engine.
execute_partial_buy) enforced none of them — so an add could deploy unlimited
capital after the daily loss limit had tripped. Every path that ADDS exposure
now calls these same functions, with byte-identical rules and messages.

Exits are never gated by anything here.

Each function raises fastapi.HTTPException (so HTTP callers can let it
propagate unchanged) and returns None when the order may proceed.
"""
import logging

from fastapi import HTTPException

import app_state
from config import settings

logger = logging.getLogger("risk_checks")


def check_circuit_breaker(symbol: str = "") -> None:
    """Block new exposure while the daily-loss breaker is tripped."""
    if app_state.circuit_breaker_tripped:
        logger.warning(
            f"BLOCKED by circuit breaker: {symbol} "
            f"(day P&L ₹{app_state.day_realized_pnl:+.2f}, limit ₹{app_state.circuit_breaker_limit:+.2f})"
        )
        raise HTTPException(
            status_code=403,
            detail=(
                f"Circuit breaker active — new entries blocked. "
                f"Day P&L: ₹{app_state.day_realized_pnl:+.2f} "
                f"(limit: ₹{app_state.circuit_breaker_limit:+.2f}). "
                f"Reset via POST /api/risk/circuit-breaker/reset"
            ),
        )


def check_quantity_cap(quantity: int) -> None:
    """MAX_ORDER_QUANTITY fat-finger cap (0 = disabled)."""
    if settings.MAX_ORDER_QUANTITY and quantity > settings.MAX_ORDER_QUANTITY:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Quantity {quantity} exceeds MAX_ORDER_QUANTITY "
                f"({settings.MAX_ORDER_QUANTITY}) configured in .env / Settings UI. "
                f"Raise the cap there if this order size is intentional."
            ),
        )


def check_value_cap(quantity: int, ref_price) -> None:
    """MAX_ORDER_VALUE fat-finger cap (0 = disabled). Skipped when no reference
    price is known — only the quantity cap is unconditional (unchanged rule)."""
    if settings.MAX_ORDER_VALUE and ref_price:
        order_value = quantity * ref_price
        if order_value > settings.MAX_ORDER_VALUE:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Order value ₹{order_value:,.2f} ({quantity} × "
                    f"₹{ref_price:,.2f}) exceeds MAX_ORDER_VALUE "
                    f"(₹{settings.MAX_ORDER_VALUE:,.2f}) configured in .env / "
                    f"Settings UI. Raise the cap there if this order is intentional."
                ),
            )


def check_new_exposure(symbol: str, quantity: int, ref_price=None) -> None:
    """All three rules, in execute_trade's order. Used by add-to-position."""
    check_circuit_breaker(symbol)
    check_quantity_cap(quantity)
    check_value_cap(quantity, ref_price)


AUTOMATION_OFF_MSG = (
    "Automated order features are turned off. Turn them on in Settings → Risk limits "
    "→ 'Automated order features' to use price triggers, iceberg, time-in-force, "
    "end-of-day SL or the webhook."
)


def automation_features_used(req) -> list:
    """Names of the automation features a trade request asks for (empty = none)."""
    used = []
    # A LIMIT / market-protection request that carries `price` is a synthetic
    # price trigger (WAITING_ENTRY → fires later); an immediate broker LIMIT uses
    # broker_limit_price with price=None and is not automation.
    if getattr(req, "order_type", None) in ("LIMIT", "MARKET_PROTECTION") and getattr(req, "price", None):
        used.append("price trigger")
    if getattr(req, "iceberg_chunk_size", None):
        used.append("iceberg")
    if getattr(req, "tif_seconds", None):
        used.append("time-in-force")
    if getattr(req, "day_close_sl_enabled", False):
        used.append("end-of-day SL")
    return used


def check_automation_allowed(req) -> None:
    """Raise HTTP 403 when a request uses automation while AUTOMATION_ENABLED is off."""
    from config import settings
    if getattr(settings, "AUTOMATION_ENABLED", False):
        return
    used = automation_features_used(req)
    if used:
        from fastapi import HTTPException
        raise HTTPException(403, f"{AUTOMATION_OFF_MSG} (requested: {', '.join(used)})")


EQUITY_EXCHANGES = ("NSE", "BSE")
EQUITY_PRODUCTS = ("CNC", "MIS", "MTF", "INTRADAY", "CNC_MTF")


def check_equity_only(req) -> None:
    """EAIR trades NSE/BSE cash equities only: refuse derivatives and commodities (HTTP 400).

    Applies to every new order (ticket, both-broker fan-out, webhook). Exits of
    positions that already exist do not pass through here.
    """
    from config import settings
    if not getattr(settings, "EQUITY_ONLY", True):
        return
    exch = str(getattr(req, "exchange", "NSE") or "NSE").upper()
    prod = str(getattr(req, "product", "") or "").upper()
    if exch not in EQUITY_EXCHANGES or (prod and prod not in EQUITY_PRODUCTS):
        from fastapi import HTTPException
        raise HTTPException(
            400,
            f"EAIR trades NSE/BSE cash equities only (exchange {exch}, product {prod or '-'} "
            f"is not supported). Use NSE or BSE with CNC, MIS or MTF.",
        )
