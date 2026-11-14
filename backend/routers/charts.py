"""
routers/charts.py — OHLC endpoint backing the Charts tab.

GET /api/chart/ohlc?exchange=NSE&symbol=RELIANCE&tf=15m&broker=dhan
Returns candles for the symbol+timeframe with Dhan-default, Zerodha-fallback
sourcing (see chart_data.get_candles).  Auth handled by PasswordAuthMiddleware.
"""
import logging

from fastapi import APIRouter, Query

import chart_data

router = APIRouter()
logger = logging.getLogger("routers.charts")


@router.get("/api/chart/ohlc")
async def chart_ohlc(
    exchange: str = Query("NSE"),
    symbol:   str = Query(..., min_length=1),
    tf:       str = Query("15m"),
    broker:   str = Query("dhan"),
):
    # Never raise to the client: a backend hiccup (missing dependency, broker
    # API error) is returned as a 200 with an `error` string so the Charts card
    # can show the real reason ("no data: …") instead of a generic "chart error".
    try:
        return await chart_data.get_candles(exchange, symbol, tf, broker_pref=broker)
    except Exception as exc:
        logger.exception(f"/api/chart/ohlc failed for {exchange}:{symbol} tf={tf}: {exc}")
        return {
            "symbol": symbol, "exchange": exchange, "timeframe": tf,
            "source": None, "cached": False, "candles": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
