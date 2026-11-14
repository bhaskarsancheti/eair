"""
chart_data.py — OHLC orchestrator for the Charts tab.

Fetches candles for a symbol + timeframe with a dual-broker fallback:
default Dhan -> Zerodha (overridable per request via broker_pref).  Handles
Dhan's missing native 30m interval by resampling two native 15m candles,
caches results per timeframe in app_state.ohlc_cache, and throttles
concurrent historical calls so many cards opening at once don't burst the
broker history APIs.
"""
import asyncio
import datetime
import logging
import time

import app_state
from utils import resample_candles

logger = logging.getLogger("chart_data")

TIMEFRAMES = ("5m", "15m", "30m", "1h", "1D")

_LOOKBACK_DAYS = {"5m": 5, "15m": 12, "30m": 18, "1h": 40, "1D": 300}
_CACHE_TTL     = {"5m": 20, "15m": 45, "30m": 90, "1h": 120, "1D": 300}

_sem = asyncio.Semaphore(4)


def _cache_key(exchange: str, symbol: str, timeframe: str) -> str:
    return f"{exchange.upper()}:{symbol.upper()}:{timeframe}"


async def get_candles(exchange: str, symbol: str, timeframe: str,
                      broker_pref: str = "dhan") -> dict:
    exchange  = (exchange or "NSE").upper()
    symbol    = (symbol or "").upper()
    timeframe = timeframe if timeframe in TIMEFRAMES else "15m"

    key = _cache_key(exchange, symbol, timeframe)
    ttl = _CACHE_TTL.get(timeframe, 60)
    _cache = getattr(app_state, "ohlc_cache", None)
    if _cache is None:
        _cache = {}
        try:
            app_state.ohlc_cache = _cache
        except Exception:
            pass
    cached = _cache.get(key)
    if cached and (time.time() - cached[0]) < ttl:
        payload = dict(cached[1])
        payload["cached"] = True
        return payload

    order = (["zerodha", "dhan"] if (broker_pref or "dhan").lower() == "zerodha"
             else ["dhan", "zerodha"])

    to_dt   = datetime.datetime.now()
    from_dt = to_dt - datetime.timedelta(days=_LOOKBACK_DAYS.get(timeframe, 15))

    candles: list = []
    source = None
    # 2026-08-27: names of brokers already tried (and failed/empty) this call,
    # in order — lets us log a genuine fallback success (as opposed to just
    # every successful call) without a separate "did the primary fail" flag.
    _tried_and_failed: list = []
    async with _sem:
        for bname in order:
            broker = app_state.broker_registry.get(bname)
            if not broker or not broker.is_connected():
                continue
            try:
                if timeframe == "30m" and bname == "dhan":
                    base = await asyncio.to_thread(
                        broker.get_ohlc, exchange, symbol, "15m", from_dt, to_dt)
                    rows = resample_candles(base, 2)
                else:
                    rows = await asyncio.to_thread(
                        broker.get_ohlc, exchange, symbol, timeframe, from_dt, to_dt)
            except Exception as exc:
                logger.warning(f"[chart_data] {bname} get_ohlc {key} failed: {exc}")
                rows = []
            if rows:
                candles, source = rows, bname
                if _tried_and_failed:
                    logger.info(
                        f"[chart_data] {bname} served {key} after "
                        f"{'/'.join(_tried_and_failed)} failed — fallback OK."
                    )
                break
            _tried_and_failed.append(bname)

    payload = {
        "symbol": symbol, "exchange": exchange, "timeframe": timeframe,
        "source": source, "cached": False, "candles": candles,
    }
    if candles:
        _cache[key] = (time.time(), payload)
    return payload
