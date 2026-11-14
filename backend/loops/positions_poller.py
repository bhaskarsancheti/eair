"""
loops/positions_poller.py — Background positions cache with WebSocket push.

Runs every 2.5 s, fetches both broker positions concurrently, writes the
merged result to app_state.cached_positions, and broadcasts a POSITIONS_UPDATE
message to all connected frontend clients.

/api/positions serves from this cache instead of calling brokers on every
frontend poll (avoids 500 ms+ latency and poll-race flicker).

Design notes:
  - Strict broker isolation: the Dhan LTP overlay reads/writes ONLY Dhan's own
    WS-tick cache (app_state.dhan_ltp_by_sid) and Dhan's REST LTP — never
    app_state.latest_ticks (Zerodha). The Zerodha side never reads Dhan's
    cache. See app_state.ltp_for_trade() for the Trades-page counterpart.
  - set_position_tokens() keeps the Zerodha ticker subscribed to Zerodha
    positions.
  - _sync_dhan_subscription() calls dhan_supervisor.resubscribe() when the
    live Dhan security_id set changes (throttled). Needed because the Dhan
    feed's subscription map is only rebuilt when a feed thread starts, so a
    position appearing mid-session would otherwise never be subscribed.
"""
import asyncio
import datetime
import hashlib
import logging
import time as _time
from typing import Optional

import app_state
import dhan_client
import dhan_instruments
from broadcaster import broadcast_positions_update
from database import set_position_tokens, get_cached_active_trades, get_active_instrument_tokens
from dhan_ticker_supervisor import dhan_supervisor

logger = logging.getLogger("positions_poller")

_POLL_INTERVAL = 2.5   # seconds between broker API calls

# ── Ticker subscription sync ─────────────────────────────────────────────────
# Kite: resubscribe only when the FULL active token set (trades + holdings +
# positions — exactly what resubscribe() subscribes) changes. Calling it on
# every 2.5 s poll costs a DB query + two Kite WS frames + a log line each
# time. The full set is compared, not just positions, because several paths
# create trades without resubscribing themselves (engine re-arm, iceberg
# executor, monitor upsert) and rely on this sync to pick up new tokens within
# one poll. A 300 s backstop re-sends the full set in case a frame was lost.
#
# Dhan: tracks the last live security_id set sent to the Dhan feed, so
# dhan_supervisor.resubscribe() runs only when that set changes.
_last_kite_token_set: frozenset = frozenset()
_last_kite_resubscribe_ts: float = 0.0
_KITE_RESUB_BACKSTOP_S: float = 300.0

_last_dhan_sid_set: frozenset = frozenset()
_last_dhan_resubscribe_ts: float = 0.0
_DHAN_RESUB_MIN_INTERVAL: float = 10.0   # seconds — floor between resubscribe() calls

# Rate-limits the "Dhan LTP still 0 after WS+REST" warning per security_id so
# a persistently-stuck symbol logs once a minute instead of every poll cycle.
_last_zero_ltp_warn_ts: dict = {}
_ZERO_LTP_WARN_INTERVAL: float = 60.0   # seconds

# ── Dhan REST LTP: market-hours gate ─────────────────────────────────────────
# Outside the session there are no WS ticks, so every sid misses the cache and
# (without this gate) every 2.5 s poll goes to REST for prices that can't
# exist — Dhan answers with 429/805 ("Too many requests… may result in the
# user being blocked"). The gate covers REST only; cache reads are untouched,
# so the UI keeps showing the last known price outside hours.
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _rest_ltp_allowed() -> bool:
    """True only during the NSE/BSE regular session, when a REST LTP can exist."""
    now = datetime.datetime.now(_IST)
    if now.weekday() >= 5:
        return False
    return datetime.time(9, 15) <= now.time() <= datetime.time(15, 30)


# ── Negative cache for unavailable prices ────────────────────────────────────
# A sid that just failed to price won't price 2.5 s later either; without this,
# one unpriceable instrument costs ~24 REST calls a minute. Short TTL so a
# recovering symbol re-prices quickly.
_no_price_until: dict = {}          # {sid: monotonic deadline}
_NO_PRICE_TTL_S: float = 30.0


def _no_price_recently(sid: int) -> bool:
    return _time.monotonic() < _no_price_until.get(sid, 0.0)


def _mark_no_price(sid: int) -> None:
    _no_price_until[sid] = _time.monotonic() + _NO_PRICE_TTL_S


def _clear_no_price(sid: int) -> None:
    _no_price_until.pop(sid, None)


# ── Per-broker last-good snapshot ────────────────────────────────────────────
# A broker we cannot REACH must not look like a broker reporting a FLAT BOOK.
# Returning [] on failure made the UI show "No open positions" over a live
# position — and when the other broker still had rows, the failing broker's
# rows silently vanished from an otherwise normal broadcast.
#
# On failure the last-good rows are carried forward flagged `stale`, and the
# broker is named in app_state.positions_degraded so the UI can say so.
#
# BOUNDED deliberately: minutes-old positions on a live book are dangerous
# (docs/ARCHITECTURE.md). Past _STALE_CARRY_MAX_S the rows are DROPPED and the
# broker stays degraded with rows_dropped=True, so the UI shows "unavailable",
# never a silently flat book.
_last_good_rows:  dict = {}    # {broker: [row, ...]}  last successful fetch
_last_good_ts:    dict = {}    # {broker: monotonic}
_degraded_since:  dict = {}    # {broker: monotonic of first failure in streak}
_last_error:      dict = {}    # {broker: str}
_STALE_CARRY_MAX_S: float = 300.0


# ── Zerodha dead-token backoff ───────────────────────────────────────────────
# A Kite access token dies early in the morning, but the KiteTicker socket from
# the previous day can stay up on it for hours, so KiteBroker.is_connected()
# (which reads app_state.ticker_connected) keeps saying True and every 2.5 s
# poll calls kite.positions() with a dead token.
#
# Only a NEW token fixes a TokenException, so once Kite rejects the token we
# stop asking: 30 s, doubling, max 5 min. The broker still shows as degraded.
# The block lifts as soon as settings.KITE_ACCESS_TOKEN changes (any login
# path), so a fresh login is picked up on the next poll. Zerodha-only and
# display-only: SL/Target monitoring is tick-driven and unaffected.
_KITE_AUTH_BACKOFF_START_S: float = 30.0
_KITE_AUTH_BACKOFF_MAX_S:   float = 300.0
_kite_auth_block_until: float = 0.0
_kite_auth_backoff_s:   float = 0.0
_kite_auth_block_fp:    Optional[str] = None
_kite_auth_suppressed:  int = 0
_kite_auth_rejections:  int = 0


def _kite_token_fp() -> str:
    try:
        from config import settings
        tok = settings.KITE_ACCESS_TOKEN or ""
    except Exception:
        tok = ""
    return hashlib.sha256(tok.encode()).hexdigest()[:8] if tok else ""


def _is_kite_auth_error(err: BaseException) -> bool:
    try:
        from kiteconnect import exceptions as _kex
        if isinstance(err, _kex.TokenException):
            return True
    except Exception:
        pass
    return "incorrect `api_key` or `access_token`" in str(err).lower()


def _reset_kite_auth_backoff() -> None:
    global _kite_auth_block_until, _kite_auth_backoff_s, _kite_auth_block_fp
    global _kite_auth_suppressed, _kite_auth_rejections
    _kite_auth_block_until = 0.0
    _kite_auth_backoff_s   = 0.0
    _kite_auth_block_fp    = None
    _kite_auth_suppressed  = 0
    _kite_auth_rejections  = 0


def _kite_auth_blocked(now: float) -> bool:
    """True while a Kite dead-token backoff is in force (and the token is unchanged)."""
    global _kite_auth_suppressed
    if _kite_auth_block_fp is None:
        return False
    if _kite_token_fp() != _kite_auth_block_fp:
        logger.info("positions_poller: Zerodha access token changed — "
                    "lifting dead-token backoff (%d fetches skipped)", _kite_auth_suppressed)
        _reset_kite_auth_backoff()
        return False
    if now < _kite_auth_block_until:
        _kite_auth_suppressed += 1
        return True
    return False


def _note_kite_auth_rejection(err: BaseException, now: float) -> None:
    global _kite_auth_block_until, _kite_auth_backoff_s, _kite_auth_block_fp
    global _kite_auth_rejections
    first = _kite_auth_block_fp is None
    _kite_auth_rejections += 1
    _kite_auth_backoff_s = (_KITE_AUTH_BACKOFF_START_S if first
                            else min(_kite_auth_backoff_s * 2, _KITE_AUTH_BACKOFF_MAX_S))
    _kite_auth_block_fp    = _kite_token_fp()
    _kite_auth_block_until = now + _kite_auth_backoff_s
    msg = (f"positions_poller: Zerodha rejected the access token ({err}) — "
           f"pausing Zerodha position fetches for {_kite_auth_backoff_s:.0f}s "
           f"(rejection #{_kite_auth_rejections}; resumes at once on a new login)")
    if first:
        logger.warning(msg)
    else:
        logger.debug(msg)


async def _fetch_broker_positions(broker_name: str, broker_obj) -> tuple:
    """Fetch + normalise positions for one broker.

    Returns (rows, ok). `ok` is False when the broker could not be reached at
    all — which is NOT the same as the broker reporting an empty book, and the
    caller must not treat it as such. See the _last_good_rows note above.
    """
    rows = []
    if broker_name == "zerodha" and _kite_auth_blocked(_time.monotonic()):
        _last_error[broker_name] = (_last_error.get(broker_name)
                                    or "Zerodha access token rejected — waiting for login")
        return [], False
    try:
        raw = await asyncio.to_thread(broker_obj.get_positions)
        for p in raw:
            qty      = int(p.get("quantity")     or p.get("net_qty")      or 0)
            buy_qty  = int(p.get("buy_quantity")  or p.get("buy_qty")      or 0)
            sell_qty = int(p.get("sell_quantity") or p.get("sell_qty")     or 0)
            product  = p.get("product", "")
            if qty == 0 and buy_qty == 0 and sell_qty == 0:
                continue
            is_sold_holding = (qty < 0 and buy_qty == 0 and product in ("CNC", "MTF"))
            is_squared_off  = (qty == 0) or is_sold_holding

            # Broker isolation: the token comes only from this broker's own
            # response. Dhan rows carry instrument_token=None on purpose (set in
            # dhan_client), so never resolve a Zerodha token for a Dhan position
            # to borrow Zerodha's day-change % — Dhan rows use their own value.
            token = p.get("instrument_token")

            day_pct = (app_state.day_change_cache.get(token, None) if token else None)
            if day_pct is None:
                day_pct = p.get("day_change_percentage", 0) or 0

            rows.append({
                "tradingsymbol":    p.get("tradingsymbol"),
                "exchange":         p.get("exchange", "NSE"),
                "product":          product,
                "quantity":         qty,
                "average_price":    p.get("average_price", 0),
                "last_price":       p.get("last_price", 0),
                "instrument_token": token,
                "pnl":              p.get("pnl", 0),
                "unrealised":       p.get("unrealised", 0),
                "realised":         p.get("realised", 0),
                "day_change":       p.get("day_change", 0),
                "day_change_pct":   day_pct,
                "value":            p.get("value", 0),
                "buy_quantity":     buy_qty,
                "sell_quantity":    sell_qty,
                "buy_price":        p.get("buy_price", 0),
                "sell_price":       p.get("sell_price", 0),
                "is_squared_off":   is_squared_off,
                "broker":           broker_name,
                # Dhan-native security id of the actual traded contract (empty for
                # Zerodha). Used to pin LTP to the exact instrument instead of
                # re-resolving from a month-granular option symbol.
                "security_id":      p.get("security_id") or "",
            })
    except Exception as err:
        _last_error[broker_name] = str(err)[:200]
        if broker_name == "zerodha" and _is_kite_auth_error(err):
            _note_kite_auth_rejection(err, _time.monotonic())
            return [], False
        logger.warning(f"positions_poller: fetch failed for '{broker_name}': {err}")
        return [], False
    if broker_name == "zerodha" and _kite_auth_block_fp is not None:
        logger.info("positions_poller: Zerodha positions recovered after %d token "
                    "rejection(s), %d fetches skipped", _kite_auth_rejections,
                    _kite_auth_suppressed)
        _reset_kite_auth_backoff()
    return rows, True


def _reconcile_broker(broker_name: str, rows: list, ok: bool, now: float) -> list:
    """Apply the last-good/stale policy for one broker. Returns rows to display."""
    if ok:
        _last_good_rows[broker_name] = list(rows)
        _last_good_ts[broker_name]   = now
        _degraded_since.pop(broker_name, None)
        _last_error.pop(broker_name, None)
        return rows

    _degraded_since.setdefault(broker_name, now)
    age  = now - _last_good_ts.get(broker_name, 0.0)
    held = _last_good_rows.get(broker_name)
    if held and age <= _STALE_CARRY_MAX_S:
        return [dict(r, stale=True, stale_age_s=round(age, 1)) for r in held]
    # Past the carry window (or nothing cached at all): show nothing for this
    # broker, but positions_degraded still names it so the UI does not read the
    # gap as a flat book.
    return []


# This chain (_heal_dhan_ltp_cache -> _overlay_dhan_ltp / _heal_dhan_pending_ltp
# -> fetch_positions_snapshot) is async so the Dhan REST LTP call can run in a
# thread; a blocking call here would stall WS tick delivery and SL/Target
# evaluation for every other trade.
async def _heal_dhan_ltp_cache(sid: int, exchange: str, tradingsymbol: str) -> Optional[float]:
    """Core tiered Dhan LTP resolver for a single security_id.

    Dhan-only, both tiers: (1) app_state.dhan_ltp_by_sid, populated by Dhan's
    own WebSocket ticks; (2) dhan_client.get_ltp(), Dhan's own REST endpoint.
    Never reads app_state.latest_ticks (Zerodha/Kite feed) — see module
    docstring. Returns the resolved LTP (refreshing the cache if it fell back
    to REST), or None if both tiers are empty/failed — in which case a
    rate-limited warning is logged so a stuck price is visible in logs
    instead of a silent blank/stale value on screen.

    Shared by _overlay_dhan_ltp() (live broker positions) and
    _heal_dhan_pending_ltp() (WAITING_ENTRY trades) so both self-heal
    identically when the Dhan WS feed is degraded or down.
    """
    now        = _time.monotonic()
    cached_ltp = app_state.dhan_ltp_by_sid.get(sid)
    cached_ts  = app_state.dhan_ltp_ts.get(sid, 0.0)
    cache_age  = now - cached_ts

    if cached_ltp and cached_ltp > 0 and cache_age <= app_state._DHAN_LTP_STALE_SECS:
        return cached_ltp

    if cached_ltp and cache_age > app_state._DHAN_LTP_STALE_SECS:
        app_state.dhan_ltp_by_sid.pop(sid, None)
        app_state.dhan_ltp_ts.pop(sid, None)

    # ── Two brakes before touching Dhan's REST API ──────────────────────────
    # Silent: a missing price is a display concern; the caller keeps its last_price.
    if not _rest_ltp_allowed():
        return None                      # market closed — no REST price exists
    if _no_price_recently(sid):
        return None                      # asked recently, Dhan had nothing

    rest_exc = None
    try:
        # Pin the REST LTP to the exact contract via the resolved security_id
        # (sid) — never let get_ltp re-derive it from the month-granular option
        # symbol, which collides weekly↔monthly on expiry day.
        rest_ltp = await asyncio.to_thread(dhan_client.get_ltp, exchange, tradingsymbol, security_id=str(sid))
        if rest_ltp and rest_ltp > 0:
            app_state.dhan_ltp_by_sid[sid] = rest_ltp
            app_state.dhan_ltp_ts[sid]     = _time.monotonic()
            _clear_no_price(sid)
            return rest_ltp
    except Exception as exc:
        rest_exc = exc

    # REST produced nothing usable — do not ask again for _NO_PRICE_TTL_S.
    _mark_no_price(sid)

    # Both tiers failed (or REST returned 0/None). Log once per
    # _ZERO_LTP_WARN_INTERVAL per symbol so a stuck price is visible in logs.
    last_warn = _last_zero_ltp_warn_ts.get(sid, 0.0)
    if now - last_warn > _ZERO_LTP_WARN_INTERVAL:
        _last_zero_ltp_warn_ts[sid] = now
        reason = f"REST error: {rest_exc}" if rest_exc else "REST returned 0/None (market closed?)"
        logger.warning(
            f"positions_poller: Dhan LTP unavailable for {tradingsymbol} ({exchange}, sid={sid}) "
            f"— WS cache miss and {reason}. [further warnings for this symbol "
            f"suppressed {_ZERO_LTP_WARN_INTERVAL:.0f}s]"
        )
    return None


async def _overlay_dhan_ltp(result: list) -> None:
    """Apply Dhan WebSocket tick-cache LTP over REST snapshot prices (in-place).

    A row that fails both tiers keeps whatever last_price the raw Dhan
    positions REST response gave (commonly 0 for F&O legs — a documented
    Dhan API quirk). See _heal_dhan_ltp_cache() for the tiered resolver.
    """
    has_dhan = any(r.get("broker") == "dhan" for r in result)
    if not has_dhan:
        return

    for row in result:
        if row.get("broker") != "dhan":
            continue
        sym     = row.get("tradingsymbol") or ""
        exch    = row.get("exchange") or "NSE"
        # Source of truth: the position's own Dhan security_id. Only fall back to
        # symbol resolution when it is absent (should be rare). Symbol resolution
        # is lossy for options — weekly and monthly share a month-granular symbol
        # on expiry day, so it can return the wrong (monthly) contract's LTP.
        sid_str = row.get("security_id") or dhan_instruments.get_security_id(exch, sym)
        if not sid_str:
            continue
        try:
            sid = int(sid_str)
        except (ValueError, TypeError):
            continue

        ltp = await _heal_dhan_ltp_cache(sid, exch, sym)
        if ltp is not None:
            row["last_price"] = ltp


async def _heal_dhan_pending_ltp() -> None:
    """Extends the REST-healing tier to WAITING_ENTRY (pending) Dhan trades.

    _overlay_dhan_ltp() only sees live broker *positions*. A pending synthetic
    trigger isn't a position yet, so without this its dhan_ltp_by_sid entry
    would freeze at the last WS tick while the Dhan feed is down, and the
    Pending tab would show a stale price.

    Dhan-only. Cheap: returns at once with no pending Dhan trades, and
    deduplicates by (exchange, tradingsymbol) — one REST call per instrument.

    Display only: whether the trigger fires is a separate, tick-driven path in
    synthetic_engine.py (see its Dhan pending-trade REST poll safety net).
    """
    pending = [
        t for t in get_cached_active_trades()
        if t.status == "WAITING_ENTRY"
        and (getattr(t, "broker", "zerodha") or "zerodha").lower() == "dhan"
    ]
    if not pending:
        return

    seen: set = set()
    for t in pending:
        exch = t.exchange or "NSE"
        sym  = t.tradingsymbol or ""
        key  = (exch, sym)
        if key in seen:
            continue
        seen.add(key)

        sid_str = dhan_instruments.get_security_id(exch, sym)
        if not sid_str:
            continue
        try:
            sid = int(sid_str)
        except (ValueError, TypeError):
            continue

        await _heal_dhan_ltp_cache(sid, exch, sym)


def _sync_kite_subscription(supervisor) -> None:
    """
    Resubscribe the Kite ticker only when the active token set changed since the
    last successful sync, or when _KITE_RESUB_BACKSTOP_S has passed. While the
    ticker is not connected nothing is recorded, so the first poll after it is
    up re-checks (and _on_connect subscribes the full set by itself anyway).
    """
    global _last_kite_token_set, _last_kite_resubscribe_ts
    ticker = getattr(supervisor, "_ticker", None)
    try:
        connected = bool(ticker and ticker.is_connected())
    except Exception:
        connected = False
    if not connected:
        return
    try:
        tokens = frozenset(get_active_instrument_tokens())
    except Exception as exc:
        # Fail open: if the set can't be read, behave as before (resubscribe).
        logger.debug(f"positions_poller: active-token read failed ({exc}); resubscribing")
        supervisor.resubscribe()
        return
    now = _time.monotonic()
    if tokens == _last_kite_token_set and now - _last_kite_resubscribe_ts < _KITE_RESUB_BACKSTOP_S:
        return
    if tokens != _last_kite_token_set:
        added   = tokens - _last_kite_token_set
        removed = _last_kite_token_set - tokens
        logger.info(f"positions_poller: Kite token set changed (+{len(added)} -{len(removed)}) — resubscribing")
    supervisor.resubscribe()
    _last_kite_token_set      = tokens
    _last_kite_resubscribe_ts = now


def _sync_dhan_subscription(result: list) -> None:
    """
    Ensure the Dhan WebSocket feed is subscribed to every currently-live Dhan
    position's security_id. Dhan-only — reads/writes no Zerodha state.

    The supervisor's subscription map already covers terminal trades AND raw
    Dhan positions, but it is only rebuilt when a feed thread starts (boot,
    reconnect, resubscribe()). A position that appears while a feed thread is
    running (opened outside the terminal, or missed around a reconnect) would
    stay unsubscribed until something bumps the generation counter.

    Diffs the live (non-squared-off) Dhan security_id set every poll and calls
    dhan_supervisor.resubscribe() only when it changed, at most once per
    _DHAN_RESUB_MIN_INTERVAL so a flapping position can't hammer Dhan's WS
    control channel.
    """
    global _last_dhan_sid_set, _last_dhan_resubscribe_ts

    current_sids = set()
    for row in result:
        if row.get("broker") != "dhan" or row.get("is_squared_off"):
            continue
        # Use the position's own security_id (consistent with the subscription
        # map and the LTP overlay); fall back to symbol resolution only if absent.
        sid_str = row.get("security_id") or dhan_instruments.get_security_id(
            row.get("exchange") or "NSE", row.get("tradingsymbol") or ""
        )
        if sid_str:
            try:
                current_sids.add(int(sid_str))
            except (ValueError, TypeError):
                pass

    current_sids = frozenset(current_sids)
    if current_sids == _last_dhan_sid_set:
        return

    now = _time.monotonic()
    if now - _last_dhan_resubscribe_ts < _DHAN_RESUB_MIN_INTERVAL:
        return  # throttled — the still-outstanding diff is picked up next cycle

    added   = current_sids - _last_dhan_sid_set
    removed = _last_dhan_sid_set - current_sids
    logger.info(
        f"positions_poller: live Dhan position set changed "
        f"(+{len(added)} -{len(removed)}) — requesting Dhan feed resubscribe"
    )
    dhan_supervisor.resubscribe()
    _last_dhan_sid_set        = current_sids
    _last_dhan_resubscribe_ts = now


async def fetch_positions_snapshot() -> list:
    """
    Public helper: build a fresh merged positions snapshot from all connected brokers.
    Called by the poller loop AND by /api/positions on a cache miss (cold start).
    """
    from ticker_supervisor import supervisor

    connected = [
        (name, b)
        for name, b in app_state.broker_registry.items()
        if b.is_connected()
    ]
    if not connected:
        return []

    outcomes = await asyncio.gather(
        *[_fetch_broker_positions(name, b) for name, b in connected],
        return_exceptions=False,
    )

    now      = _time.monotonic()
    result   = []
    degraded = []
    for (name, _b), (rows, ok) in zip(connected, outcomes):
        shown = _reconcile_broker(name, rows, ok, now)
        result.extend(shown)
        if not ok:
            since = _degraded_since.get(name, now)
            degraded.append({
                "broker":       name,
                "degraded_for_s": round(now - since, 1),
                "stale_age_s":  (round(now - _last_good_ts[name], 1)
                                 if name in _last_good_ts else None),
                "rows_shown":   len(shown),
                "rows_dropped": bool(not shown),
                "error":        _last_error.get(name, ""),
            })
    app_state.positions_degraded = degraded
    p_tokens = [r["instrument_token"] for r in result
                if r.get("instrument_token") and not r.get("is_squared_off")]

    set_position_tokens(p_tokens)
    _sync_kite_subscription(supervisor)

    _sync_dhan_subscription(result)
    await _overlay_dhan_ltp(result)
    await _heal_dhan_pending_ltp()
    return result


async def run_positions_poll_loop() -> None:
    """
    Background task: refresh positions every _POLL_INTERVAL seconds,
    write to cache, and broadcast to all WebSocket clients.
    """
    logger.info("Positions poller started")
    while not app_state.shutdown_requested:
        try:
            snapshot = await fetch_positions_snapshot()
            # Atomic cache update
            app_state.cached_positions    = snapshot
            app_state.cached_positions_ts = _time.monotonic()
            # Also push an empty snapshot when a broker is DEGRADED — "blank
            # because we can't reach the broker" is the state the user most
            # needs to see.
            if snapshot or app_state.positions_degraded:
                await broadcast_positions_update(
                    snapshot, app_state.positions_degraded)
        except Exception as exc:
            logger.warning(f"Positions poller error: {exc}")

        await asyncio.sleep(_POLL_INTERVAL)

    logger.info("Positions poller stopped")
