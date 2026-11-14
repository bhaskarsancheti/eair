"""
loops/ltp_poll.py — REST LTP poll fallback loop.

When the active broker's WebSocket feed is disconnected, polls every 3 s and:
  - Injects synthetic ticks for WAITING_ENTRY / SL / Target evaluation
  - Broadcasts LTP_UPDATE to all frontend WebSocket clients
Also polls holdings so their prices stay fresh when the ticker is disconnected.

Broker-agnostic design:
  All LTP and holdings fetches go through the broker registry (BaseBroker
  interface), never kite_client directly, so Dhan trades also get
  REST-fallback ticks when the Dhan WebSocket feed drops.
Feed-alive heuristic:
  Zerodha : app_state.ticker_connected (set by KiteTicker callbacks)
  Dhan    : app_state.dhan_ltp_ts freshness — if any sid was ticked within
            the last 30 s the WebSocket feed is considered live and REST
            polling is skipped to avoid redundant API calls.
"""
import asyncio
import datetime
import logging
import time

import app_state
import dhan_instruments
from broadcaster import broadcast
from config import settings
from database import get_all_active_trades

# ── Market hours helper (IST, NSE/BSE regular session) ───────────────────────
# Local copy (same helper exists elsewhere) to avoid circular imports.
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _is_market_open() -> bool:
    """Return True during NSE/BSE regular session (09:15–15:30 IST, Mon–Fri)."""
    now = datetime.datetime.now(_IST)
    if now.weekday() >= 5:      # Saturday / Sunday
        return False
    t = now.time()
    return datetime.time(9, 15) <= t <= datetime.time(15, 30)

logger = logging.getLogger("background.ltp_poll")

# ── Staleness window for Dhan WebSocket feed health check ────────────────────
# If no Dhan tick has arrived within this many seconds, treat the feed as
# disconnected and start REST polling.  Matches the Dhan WS heartbeat cycle.
_DHAN_FEED_STALE_SECS: float = 30.0

# Guards against overlapping polls when REST calls outlast the 3 s sleep; a
# locked iteration is skipped. Created inside _ltp_poll_loop() because
# asyncio.Lock() must be created within the running event loop.
_poll_lock: asyncio.Lock | None = None


def _active_broker_feed_is_live() -> bool:
    """
    Return True when the active broker's WebSocket feed is delivering ticks
    and REST polling is unnecessary.

    Zerodha: check app_state.ticker_connected (set by KiteTicker._on_connect /
             _on_close callbacks).
    Dhan   : check app_state.dhan_ltp_ts — if any security_id received a tick
             within the last _DHAN_FEED_STALE_SECS seconds the feed is live.
    Other  : default to False so polling always runs (safe fallback).
    """
    broker = app_state.broker
    if broker is None:
        return False

    name = broker.broker_name
    if name == "Zerodha":
        return app_state.ticker_connected

    if name == "Dhan":
        if not app_state.dhan_ltp_ts:
            return False   # no ticks ever received → feed never started
        cutoff = time.monotonic() - _DHAN_FEED_STALE_SECS   # dhan_ltp_ts holds time.monotonic(), NOT time.time()
        return any(ts > cutoff for ts in app_state.dhan_ltp_ts.values())

    return False


def _active_broker_has_token() -> bool:
    """
    Return True when the active broker has a valid access token to make
    REST calls.  Prevents polluting logs with auth errors when the user
    has not logged in yet.
    """
    broker = app_state.broker
    if broker is None:
        return False

    name = broker.broker_name
    if name == "Zerodha":
        return bool(settings.KITE_ACCESS_TOKEN)
    if name == "Dhan":
        return bool(settings.DHAN_ACCESS_TOKEN)

    # Generic fallback: ask the broker itself
    return broker.is_connected()


def _broker_feed_is_live(name: str) -> bool:
    """Per-broker WebSocket feed health — independent of the active broker."""
    name = (name or "").lower()
    if name == "zerodha":
        return app_state.ticker_connected
    if name == "dhan":
        if not app_state.dhan_ltp_ts:
            return False
        cutoff = time.monotonic() - _DHAN_FEED_STALE_SECS   # dhan_ltp_ts holds time.monotonic(), NOT time.time()
        return any(ts > cutoff for ts in app_state.dhan_ltp_ts.values())
    return False


def _broker_has_token(name: str) -> bool:
    """Per-broker access-token presence."""
    name = (name or "").lower()
    if name == "zerodha":
        return bool(settings.KITE_ACCESS_TOKEN)
    if name == "dhan":
        # Pure "can we call Dhan at all" test (callers check feed liveness), plus
        # the shared REST backoff so an API already refusing us isn't hit every 3 s.
        if not settings.DHAN_ACCESS_TOKEN:
            return False
        try:
            import dhan_client as _dc
            # "data" family (marketfeed/LTP): separately metered from the
            # trading family, so a /v2/positions failure doesn't mute prices.
            if not _dc.rest_gate_open("data"):
                return False
        except Exception:
            pass
        return True
    _b = app_state.broker_registry.get(name)
    return bool(_b and _b.is_connected())


async def _ltp_poll_loop():
    """
    REST-based LTP polling fallback.

    When the active broker's WebSocket feed is disconnected, polls every 3 s
    and:
      - Injects synthetic ticks for WAITING_ENTRY / SL / Target evaluation
      - Broadcasts LTP_UPDATE to all frontend WebSocket clients
    Also polls holdings so their prices stay fresh when the ticker is
    disconnected.
    """
    # Create the lock from inside the running event loop (required on 3.10+).
    global _poll_lock
    _poll_lock = asyncio.Lock()
    logger.info("LTP poll loop: started (fallback for disconnected ticker).")
    while True:
        await asyncio.sleep(3)

        # Gating is per broker (below): each broker's REST fallback runs only
        # when ITS OWN WebSocket feed is down.
        lock = _poll_lock
        if lock.locked():
            # Previous poll iteration still running — skip to avoid stampede.
            logger.debug("LTP poll: previous iteration still in progress, skipping.")
            continue

        async with lock:
            try:
                broker = app_state.broker

                trades = get_all_active_trades()

                # ── Holdings symbols (keep prices fresh when ticker is down) ──
                # Display-only; warmed via the active broker, and only when its own
                # feed is down (otherwise the WS keeps them fresh).
                from database import _holding_tokens
                holding_symbols: set = set()
                if (broker is not None and _holding_tokens
                        and not _broker_feed_is_live(broker.broker_name)
                        and _broker_has_token(broker.broker_name)):
                    try:
                        # Blocking REST call on the WS-outage path: offload it so
                        # it can't stall tick delivery for every other trade.
                        raw_h = await asyncio.to_thread(broker.get_holdings)
                        for h in raw_h:
                            t_val = h.get("instrument_token")
                            if t_val and t_val in _holding_tokens:
                                sym  = h.get("tradingsymbol")
                                exch = h.get("exchange", "NSE")
                                if sym:
                                    holding_symbols.add(f"{exch}:{sym}")
                    except Exception:
                        pass

                ltp_broadcast: dict = {}

                # ── Price each trade through ITS OWN broker ───────────────────
                # Never via the globally active broker. Ticks are tagged with their
                # source broker for broker-scoped matching. Holdings (display-only)
                # are folded into the active broker's batch.
                from collections import defaultdict as _defaultdict
                _by_broker = _defaultdict(list)
                for _t in trades:
                    _bn = (getattr(_t, "broker", None) or "zerodha").lower()
                    _by_broker[_bn].append(_t)

                for _bname, _btrades in _by_broker.items():
                    _bobj = app_state.broker_registry.get(_bname)
                    if _bobj is None:
                        continue
                    # Poll this broker only when ITS OWN feed is down.
                    if _broker_feed_is_live(_bname):
                        continue
                    if not _broker_has_token(_bname):
                        continue
                    # Dhan: skip REST before the instrument master loads or outside
                    # market hours (its REST LTP returns empty data then).
                    if _bname == "dhan" and (not dhan_instruments.is_loaded()
                                             or not _is_market_open()):
                        continue
                    _bkeys = set(f"{t.exchange}:{t.tradingsymbol}" for t in _btrades)
                    if _bobj is broker and holding_symbols:
                        _bkeys |= holding_symbols     # warm holdings via active broker
                    if not _bkeys:
                        continue
                    try:
                        # Offloaded for the same reason as get_holdings() above.
                        _bltps = await asyncio.to_thread(_bobj.get_ltps_batch, list(_bkeys))
                    except Exception as _bexc:
                        logger.debug(f"LTP poll: {_bname} get_ltps_batch failed — {_bexc}")
                        continue
                    _src = "dhan_poll" if _bname == "dhan" else "zerodha_poll"
                    for _t in _btrades:
                        _ltp = _bltps.get(f"{_t.exchange}:{_t.tradingsymbol}")
                        if _ltp is None:
                            continue
                        ltp_broadcast[str(_t.instrument_token)] = _ltp
                        tick = {
                            "instrument_token": _t.instrument_token,
                            "last_price":       _ltp,
                            "_source":          _src,
                            "_perf_recv":       time.perf_counter(),  # REST poll receipt time
                        }
                        try:
                            app_state.tick_queue.put_nowait(tick)
                        except asyncio.QueueFull:
                            pass

                if ltp_broadcast:
                    prev_data = {
                        str(tok): pc
                        for tok, pc in app_state.prev_close_cache.items()
                        if str(tok) in ltp_broadcast
                    }
                    await broadcast({"type": "LTP_UPDATE", "data": ltp_broadcast, "prev_close": prev_data})

            except Exception as exc:
                logger.debug(f"LTP poll error (non-fatal): {exc}")
