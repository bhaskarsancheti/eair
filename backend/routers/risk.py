"""
routers/risk.py — Risk management endpoints.

Routes:
    GET  /api/risk/circuit-breaker
    POST /api/risk/circuit-breaker/reset
    POST /api/risk/circuit-breaker/set
"""
import datetime
import logging

from fastapi import APIRouter, HTTPException, Query

import app_state
from broadcaster import broadcast, broadcast_log
from config import settings
from database import log_event
from utils import _save_to_env

router = APIRouter()
logger = logging.getLogger("routers.risk")


# ── Risk management endpoints ─────────────────────────────────────────────────

@router.get("/api/risk/circuit-breaker")
async def get_circuit_breaker():
    """Return current circuit breaker status and day P&L summary."""
    return {
        "tripped":      app_state.circuit_breaker_tripped,
        "day_pnl":      round(app_state.day_realized_pnl, 2),
        "limit":        app_state.circuit_breaker_limit,
        "tripped_at":   app_state.circuit_breaker_tripped_at or None,
        "reset_at":     app_state.circuit_breaker_reset_at  or None,
        "enabled":      app_state.circuit_breaker_limit < 0,
    }


@router.post("/api/risk/circuit-breaker/reset")
async def reset_circuit_breaker():
    """Manually reset the circuit breaker so new entries are allowed again."""
    was_tripped = app_state.circuit_breaker_tripped
    app_state.circuit_breaker_tripped    = False
    app_state.circuit_breaker_reset_at   = datetime.datetime.now().isoformat(timespec='seconds')
    app_state._cb_telegram_sent          = False
    logger.info(
        f"Circuit breaker manually reset "
        f"(was_tripped={was_tripped}, day_pnl=₹{app_state.day_realized_pnl:+.2f})"
    )
    log_event(None, "CIRCUIT_BREAKER_RESET", {
        "was_tripped": was_tripped,
        "day_pnl":     app_state.day_realized_pnl,
        "limit":       app_state.circuit_breaker_limit,
    })
    await broadcast_log(
        "CIRCUIT_BREAKER",
        f"Circuit breaker manually reset — new entries allowed "
        f"(day P&L ₹{app_state.day_realized_pnl:+.2f})",
        level="INFO",
    )
    return {
        "status":   "reset",
        "day_pnl":  round(app_state.day_realized_pnl, 2),
        "limit":    app_state.circuit_breaker_limit,
    }


@router.post("/api/risk/circuit-breaker/set")
async def set_circuit_breaker_limit(
    limit: float = Query(..., description="Loss limit in ₹ (negative, e.g. -5000). Pass 0 to disable.")
):
    """Update the daily loss limit at runtime without a server restart."""
    if limit > 0:
        raise HTTPException(400, "Limit must be 0 (disabled) or a negative value (e.g. -5000)")
    app_state.circuit_breaker_limit = limit
    object.__setattr__(settings, "DAILY_LOSS_LIMIT", limit)
    _save_to_env({"DAILY_LOSS_LIMIT": str(limit)})
    app_state._evaluate_circuit_breaker()
    logger.info(f"Circuit breaker limit updated to ₹{limit:+.2f}")
    log_event(None, "CIRCUIT_BREAKER_LIMIT_CHANGED", {"new_limit": limit})
    return {
        "status":   "updated",
        "limit":    limit,
        "tripped":  app_state.circuit_breaker_tripped,
        "day_pnl":  round(app_state.day_realized_pnl, 2),
    }
