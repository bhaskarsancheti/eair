"""
broadcaster.py — Sends JSON messages to all connected frontend WebSocket clients.

Called from both the main asyncio loop and (via bridge) from the
KiteTicker background thread.
"""
import asyncio
import json
import logging

import app_state

logger = logging.getLogger("broadcaster")


async def broadcast(message: dict):
    """Fan-out a JSON message to every connected frontend client.

    B5 fix: sends to all clients concurrently via asyncio.gather so a single
    slow or blocked WebSocket tab cannot delay tick/P&L delivery to all others.
    Any client that errors is collected and removed after the gather completes.
    """
    if not app_state.connected_ws_clients:
        return

    payload = json.dumps(message)
    clients = list(app_state.connected_ws_clients)

    results = await asyncio.gather(
        *[ws.send_text(payload) for ws in clients],
        return_exceptions=True,
    )

    dead = {ws for ws, result in zip(clients, results) if isinstance(result, Exception)}
    if dead:
        app_state.connected_ws_clients -= dead
        logger.debug(f"Broadcaster: removed {len(dead)} dead client(s)")


async def broadcast_log(event_type: str, message: str, level: str = "INFO", trade_id=None):
    """Convenience wrapper that also persists to the DB event log."""
    from database import log_event
    log_event(trade_id, event_type, {"message": message, "level": level})
    await broadcast({
        "type": "LOG",
        "data": {
            "level": level,
            "event_type": event_type,
            "message": message,
            "trade_id": trade_id,
        },
    })


async def broadcast_positions_update(trades: list, degraded: list = None):
    """Sends a full positions snapshot to the frontend.

    `degraded` (2026-08-03) names any broker whose positions could not be
    fetched this cycle. Sent as a SIBLING key, not inside `data`, so older
    clients that only read `data` are unaffected. Without it an empty snapshot
    is ambiguous: flat book, or broker unreachable?
    """
    await broadcast({
        "type":     "POSITIONS_UPDATE",
        "data":     trades,
        "degraded": degraded or [],
    })


async def broadcast_tick(instrument_token: int, ltp: float, tradingsymbol: str = ""):
    """Broadcasts a price tick for the frontend P&L ticker."""
    await broadcast({
        "type": "TICK",
        "data": {
            "token": instrument_token,
            "ltp": ltp,
            "symbol": tradingsymbol,
        },
    })


async def broadcast_trades_update(trades: list):
    """Sends a full trades snapshot to the frontend — replaces 3 s REST poll."""
    await broadcast({"type": "TRADES_UPDATE", "data": trades})


async def broadcast_holdings_update(holdings: list, tags: list):
    """Sends holdings + investment tags to the frontend — replaces 5 s REST poll."""
    await broadcast({"type": "HOLDINGS_UPDATE", "data": holdings, "tags": tags})
