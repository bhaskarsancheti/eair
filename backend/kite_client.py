"""
kite_client.py — Thread-safe singleton wrapper around KiteConnect.

All broker communication passes through this module. The singleton is
refreshed whenever a new access token is set (daily re-auth flow).

Market Protection:
  Zerodha blocks plain MARKET orders through the API, so "market" entries and
  exits are sent as LIMIT at LTP ± MARKET_PROTECTION_PCT (default 1%), which
  fills immediately like a market order.

Async broker calls:
  kiteconnect is synchronous (~150 ms per HTTP call), which would block tick
  processing. Order-management functions (place_entry_order,
  place_exit_order, cancel_order, modify_order, modify_to_market) are `async`
  and run the call via asyncio.to_thread(); callers must `await` them.
  Read-only helpers (get_ltp, get_orders, get_quote, …) stay synchronous.
"""
import asyncio
import time
from metrics import order_placed_total, order_latency_seconds
import logging
from typing import Optional

from kiteconnect import KiteConnect

from broker_interface import Token
from config import settings

logger = logging.getLogger("kite_client")

_kite: Optional[KiteConnect] = None

# ── Instruments cache ─────────────────────────────────────────────────────────
# kite.instruments(exchange) downloads a large CSV; uncached, every search
# keystroke would call it and hit Zerodha's 3 req/s limit (429). Cached per
# exchange for 1 h (instruments don't change intraday).

_instruments_cache: dict = {}   # { "NSE": {"data": list, "ts": float} }
_INSTRUMENTS_TTL   = 3600       # seconds — refresh at most once per hour


def _get_instruments_cached(exchange: str) -> list:
    """
    Returns the full instruments list for *exchange*, served from memory if
    the cache is less than _INSTRUMENTS_TTL seconds old.  Downloads fresh data
    from Zerodha only on the first call per session or after the TTL expires.
    """
    now    = time.time()
    cached = _instruments_cache.get(exchange)
    if cached and (now - cached["ts"]) < _INSTRUMENTS_TTL:
        return cached["data"]
    kite = get_kite()
    data = kite.instruments(exchange)
    if not data:
        # Empty usually means the session is missing/expired (the endpoint
        # returns nothing rather than raising). Never cache it, or every symbol
        # looks "not found" for the whole TTL.
        logger.warning(
            f"Instruments fetch for {exchange} returned 0 rows — not caching. "
            f"The Zerodha session is likely expired; re-login and retry."
        )
        return data
    _instruments_cache[exchange] = {"data": data, "ts": now}
    logger.info(f"Instruments cache refreshed for {exchange}: {len(data)} rows")
    return data


def invalidate_instruments_cache(exchange: str = None):
    """
    Drop cached instruments data so the next lookup forces a fresh download.
    Pass exchange="NSE" to drop only that exchange, or None to drop all.
    Called automatically on set_access_token() / set_credentials() so a fresh
    login always sees the up-to-date master.
    """
    global _instruments_cache
    if exchange:
        _instruments_cache.pop(exchange, None)
        logger.info(f"Instruments cache invalidated for {exchange}")
    else:
        _instruments_cache.clear()
        logger.info("Instruments cache fully invalidated")


# ── Singleton access ──────────────────────────────────────────────────────────

def get_kite() -> KiteConnect:
    global _kite
    if _kite is None:
        if not settings.KITE_API_KEY:
            raise RuntimeError("KITE_API_KEY is not configured. Check your .env file.")
        _kite = KiteConnect(api_key=settings.KITE_API_KEY)
        if settings.KITE_ACCESS_TOKEN:
            _kite.set_access_token(settings.KITE_ACCESS_TOKEN)
    return _kite


def get_api_key() -> str:
    """Returns the currently configured API key (empty string if not set)."""
    return settings.KITE_API_KEY or ""


def get_api_secret() -> str:
    """Returns the currently configured API secret (empty string if not set)."""
    return settings.KITE_API_SECRET or ""


def set_credentials(api_key: str, api_secret: str):
    """Updates API key + secret at runtime, resets the KiteConnect singleton."""
    global _kite
    object.__setattr__(settings, "KITE_API_KEY",    api_key)
    object.__setattr__(settings, "KITE_API_SECRET", api_secret)
    # Reset singleton so next call to get_kite() uses the new key
    _kite = None
    invalidate_instruments_cache()
    logger.info("Credentials updated — KiteConnect singleton reset.")


def set_access_token(access_token: str):
    """Called after the daily login flow. Updates the singleton."""
    global _kite
    kite = KiteConnect(api_key=settings.KITE_API_KEY)
    kite.set_access_token(access_token)
    _kite = kite
    # Persist in settings so the ticker supervisor can read it
    object.__setattr__(settings, "KITE_ACCESS_TOKEN", access_token)
    # New session = fresh instruments master (token lists change daily)
    invalidate_instruments_cache()
    logger.info("Access token updated successfully.")


def get_login_url() -> str:
    """Returns the Kite login URL the user must visit."""
    kite = KiteConnect(api_key=settings.KITE_API_KEY)
    return kite.login_url()


def exchange_token(request_token: str) -> str:
    """Exchanges a request_token for an access_token. Returns the access_token."""
    kite = KiteConnect(api_key=settings.KITE_API_KEY)
    session = kite.generate_session(request_token, api_secret=settings.KITE_API_SECRET)
    access_token = session["access_token"]
    set_access_token(access_token)
    return access_token


# ── Market Protection Helper ──────────────────────────────────────────────────

def _market_protection_price(ltp: float, transaction_type: str, pct: float = None,
                             tick_size: float = None) -> float:
    """
    Returns a limit price that gives pct% slippage room so the order fills
    immediately like a market order, satisfying Zerodha's API requirement.

    BUY  -> round up by pct%   (willing to pay a little more to ensure fill)
    SELL -> round down by pct% (willing to accept a little less to ensure fill)

    pct defaults to settings.MARKET_PROTECTION_PCT. With a known tick size the
    price is rounded onto the tick; otherwise to 1 decimal.
    """
    if pct is None:
        pct = settings.MARKET_PROTECTION_PCT
    if transaction_type.upper() in ("BUY", "B"):
        raw = ltp * (1 + pct / 100)
    else:
        raw = ltp * (1 - pct / 100)
    # With a known tick, round AWAY from the market onto a valid tick (never
    # narrows the band, never off-tick). 1-decimal rounding only if unknown.
    if tick_size:
        from utils import round_to_tick_away
        return round_to_tick_away(raw, tick_size, transaction_type)
    return round(raw, 1)


# ── Market Data ───────────────────────────────────────────────────────────────

def get_ltp(exchange: str, tradingsymbol: str) -> float:
    """Returns the Last Traded Price for a symbol."""
    kite = get_kite()
    key = f"{exchange}:{tradingsymbol}"
    data = kite.ltp([key])
    return data[key]["last_price"]


def get_quote(exchange: str, tradingsymbol: str) -> dict:
    kite = get_kite()
    key = f"{exchange}:{tradingsymbol}"
    return kite.quote([key])[key]


def search_instruments(query: str, exchange: str = "NSE"):
    """Searches instruments by tradingsymbol OR company name.
    Sorted exact match, then prefix, then substring, so a stock ranks above
    the many ETFs whose names contain it. Served from the instruments cache.
    """
    results = _get_instruments_cached(exchange)
    q = query.upper()

    matched = []
    for r in results:
        sym  = (r.get("tradingsymbol") or "").upper()
        name = (r.get("name") or "").upper()
        if q in sym or q in name:
            matched.append(r)

    def sort_key(r):
        sym = (r.get("tradingsymbol") or "").upper()
        if sym == q:            return 0   # exact symbol match → first
        if sym.startswith(q):   return 1   # prefix match
        return 2                            # substring / name match

    matched.sort(key=sort_key)
    return matched[:20]


def get_instrument_token(exchange: str, tradingsymbol: str) -> Optional[Token]:
    """Look up the instrument_token, wrapped as a broker-tagged
    Token(broker="zerodha") (see broker_interface.Token). Served from the
    instruments cache.

    Internal Zerodha-only callers that need the bare int use
    get_instrument_token_raw() instead of unwrapping this Token.
    """
    raw = get_instrument_token_raw(exchange, tradingsymbol)
    if raw is None:
        return None
    return Token(value=raw, broker="zerodha")


def get_instrument_token_raw(exchange: str, tradingsymbol: str) -> Optional[int]:
    """Low-level lookup returning the bare Kite instrument_token int (or None).

    For internal use inside the Zerodha adapter (raw Kite SDK calls). Anything
    crossing the BaseBroker interface must use get_instrument_token(), which
    returns a broker-tagged Token.
    """
    instruments = _get_instruments_cached(exchange)
    for inst in instruments:
        if inst["tradingsymbol"] == tradingsymbol.upper():
            return inst["instrument_token"]
    return None


def get_instrument_tick_size(exchange: str, tradingsymbol: str) -> float:
    """Returns the tick size for an instrument from the instruments cache.
    Falls back to 0.05 (standard NSE equity tick) if not found.
    """
    instruments = _get_instruments_cached(exchange)
    for inst in instruments:
        if inst["tradingsymbol"] == tradingsymbol.upper():
            return float(inst.get("tick_size") or 0.05)
    return 0.05


# ── Historical OHLC (charts) ──────────────────────────────────────────────────

_KITE_INTERVAL = {
    "5m": "5minute", "15m": "15minute", "30m": "30minute",
    "1h": "60minute", "1D": "day",
}


def get_historical(instrument_token, interval, from_dt, to_dt) -> list:
    """Return normalised OHLC candles for a chart.

    interval : neutral timeframe token ("5m","15m","30m","1h","1D").
    Returns [] on any failure so the orchestrator can fall back to another broker.
    Requires the Zerodha Historical Data API add-on on the account.
    """
    kite_interval = _KITE_INTERVAL.get(interval)
    if not kite_interval or not instrument_token:
        return []
    try:
        kite = get_kite()
        rows = kite.historical_data(int(instrument_token), from_dt, to_dt, kite_interval)
    except Exception as exc:
        logger.warning(f"get_historical({instrument_token},{interval}) failed: {exc}")
        return []
    out = []
    for r in rows:
        d  = r.get("date")
        ts = int(d.timestamp()) if hasattr(d, "timestamp") else None
        if ts is None:
            continue
        out.append({
            "time":   ts,
            "open":   float(r.get("open")   or 0),
            "high":   float(r.get("high")   or 0),
            "low":    float(r.get("low")    or 0),
            "close":  float(r.get("close")  or 0),
            "volume": int(r.get("volume")   or 0),
        })
    return out


# ── Order Management ──────────────────────────────────────────────────────────

async def place_entry_order(
    tradingsymbol: str,
    exchange: str,
    transaction_type: str,
    quantity: int,
    product: str,
    order_type: str = "MARKET",
    price: float = None,
    ltp: float = None,
) -> str:
    """
    Places the entry order. Returns the Kite order_id string.

    MARKET / MARKET_PROTECTION with an ltp becomes a LIMIT at the protection
    band (Zerodha's API blocks plain MARKET). LIMIT with a price is sent as-is.

    ASYNC: runs in a thread via asyncio.to_thread(); callers must `await`.
    """
    kite = get_kite()

    if order_type in ("MARKET", "MARKET_PROTECTION"):
        if ltp is not None:
            effective_order_type = kite.ORDER_TYPE_LIMIT
            effective_price      = _market_protection_price(ltp, transaction_type)
            logger.info(
                f"Market protection ENTRY: {tradingsymbol} {transaction_type} "
                f"LTP={ltp} -> LIMIT @ {effective_price}"
            )
        else:
            effective_order_type = kite.ORDER_TYPE_MARKET
            effective_price      = None
            logger.warning(
                f"No LTP for {tradingsymbol} ENTRY -- placing plain MARKET order "
                f"(may be rejected by Zerodha)."
            )
    else:
        effective_order_type = kite.ORDER_TYPE_LIMIT
        effective_price      = price

    params = {k: v for k, v in dict(
        variety=kite.VARIETY_REGULAR,
        exchange=exchange,
        tradingsymbol=tradingsymbol,
        transaction_type=transaction_type,
        quantity=quantity,
        product=product,
        order_type=effective_order_type,
        price=effective_price,
    ).items() if v is not None}

    _t0 = time.perf_counter()
    order_id = await asyncio.to_thread(kite.place_order, **params)
    order_latency_seconds.observe(time.perf_counter() - _t0)
    order_placed_total.labels(broker="zerodha", direction=transaction_type).inc()
    logger.info(f"ENTRY order placed: {tradingsymbol} {transaction_type} {quantity} -> {order_id}")
    return str(order_id)


async def place_exit_order(
    tradingsymbol: str,
    exchange: str,
    transaction_type: str,
    quantity: int,
    product: str,
    order_type: str = "MARKET",
    price: float = None,
    ltp: float = None,
    tick_size: float = None,
) -> str:
    """
    Places an exit order (SL hit, target hit, or manual exit).

    Same protection-band conversion as place_entry_order.

    ASYNC: runs in a thread via asyncio.to_thread(); callers must `await`.
    """
    kite = get_kite()

    if order_type in ("MARKET", "MARKET_PROTECTION"):
        if ltp is not None:
            effective_order_type = kite.ORDER_TYPE_LIMIT
            effective_price      = _market_protection_price(ltp, transaction_type,
                                                            tick_size=tick_size)
            logger.info(
                f"Market protection EXIT: {tradingsymbol} {transaction_type} "
                f"LTP={ltp} -> LIMIT @ {effective_price}"
            )
        else:
            effective_order_type = kite.ORDER_TYPE_MARKET
            effective_price      = None
            logger.warning(
                f"No LTP for {tradingsymbol} EXIT -- placing plain MARKET order "
                f"(may be rejected by Zerodha)."
            )
    else:
        effective_order_type = kite.ORDER_TYPE_LIMIT
        effective_price      = price

    params = {k: v for k, v in dict(
        variety=kite.VARIETY_REGULAR,
        exchange=exchange,
        tradingsymbol=tradingsymbol,
        transaction_type=transaction_type,
        quantity=quantity,
        product=product,
        order_type=effective_order_type,
        price=effective_price,
    ).items() if v is not None}

    _t0 = time.perf_counter()
    order_id = await asyncio.to_thread(kite.place_order, **params)
    order_latency_seconds.observe(time.perf_counter() - _t0)
    order_placed_total.labels(broker="zerodha", direction=transaction_type).inc()
    logger.info(f"EXIT order placed: {tradingsymbol} {transaction_type} {quantity} -> {order_id}")
    return str(order_id)


async def cancel_order(kite_order_id: str, variety: str = "regular") -> bool:
    """
    Cancels a pending order. Returns True on success.

    ASYNC: callers must `await`.
    """
    try:
        kite = get_kite()
        await asyncio.to_thread(kite.cancel_order, variety=variety, order_id=kite_order_id)
        logger.info(f"Order cancelled: {kite_order_id}")
        return True
    except Exception as e:
        logger.error(f"Failed to cancel order {kite_order_id}: {e}")
        return False


async def modify_order(
    kite_order_id: str,
    *,
    price: float = None,
    quantity: int = None,
    trigger_price: float = None,
    order_type: str = None,
    validity: str = None,
    variety: str = "regular",
) -> str:
    """
    Modify a working Zerodha order in place.

    Only the fields that are not None are sent — Kite treats an omitted field
    as "leave unchanged", so there is no need to read the order back first.

    ASYNC: offloads the blocking HTTP call via asyncio.to_thread().
    Returns the order-ID (Kite reuses the same ID on modify).
    """
    kite = get_kite()
    params = {"variety": variety, "order_id": kite_order_id}
    if price is not None:
        params["price"] = price
    if quantity is not None:
        params["quantity"] = int(quantity)
    if trigger_price is not None:
        params["trigger_price"] = trigger_price
    if order_type is not None:
        params["order_type"] = order_type
    if validity is not None:
        params["validity"] = validity

    if len(params) == 2:
        raise ValueError("modify_order: nothing to change — all fields were None")

    new_id = await asyncio.to_thread(kite.modify_order, **params)
    logger.info(f"Zerodha order modified: {kite_order_id} {params} -> {new_id}")
    return str(new_id or kite_order_id)


async def modify_to_market(kite_order_id: str, exchange: str, tradingsymbol: str,
                           transaction_type: str, quantity: int, product: str,
                           ltp: float = None) -> str:
    """
    TIF fallback: cancel the pending limit order and re-send it as a
    market-protection LIMIT. Without an ltp it falls back to plain MARKET
    (which Zerodha may reject).

    ASYNC: callers must `await`.
    """
    kite = get_kite()
    # Step 1: cancel the stale limit order (non-blocking)
    await asyncio.to_thread(kite.cancel_order, variety="regular", order_id=kite_order_id)

    # Step 2: re-send as market-protection or plain MARKET (non-blocking)
    if ltp is not None:
        protection_price = _market_protection_price(ltp, transaction_type)
        new_id = await asyncio.to_thread(
            kite.place_order,
            variety=kite.VARIETY_REGULAR,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            product=product,
            order_type=kite.ORDER_TYPE_LIMIT,
            price=protection_price,
        )
        logger.info(
            f"TIF fallback: {kite_order_id} -> LIMIT protection "
            f"@ {protection_price} (LTP={ltp}) new_id={new_id}"
        )
    else:
        new_id = await asyncio.to_thread(
            kite.place_order,
            variety=kite.VARIETY_REGULAR,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=transaction_type,
            quantity=quantity,
            product=product,
            order_type=kite.ORDER_TYPE_MARKET,
        )
        logger.warning(
            f"TIF fallback: {kite_order_id} -> plain MARKET {new_id} "
            f"(no LTP provided, may be rejected by Zerodha)."
        )
    return str(new_id)


def get_order_status(kite_order_id: str) -> dict:
    kite = get_kite()
    history = kite.order_history(kite_order_id)
    return history[-1] if history else {}


def get_positions() -> list:
    return get_kite().positions().get("net", [])


def get_orders() -> list:
    return get_kite().orders()


def get_trades() -> list:
    """Returns the list of trade executions (fills) from Zerodha."""
    return get_kite().trades()


def get_holdings() -> list:
    return get_kite().holdings()


def get_ltps_by_symbol(keys: list) -> dict:
    """
    Batch LTP fetch. keys is a list of 'EXCHANGE:SYMBOL' strings.
    Returns {key: last_price} for all keys that resolved.
    """
    if not keys:
        return {}
    try:
        kite = get_kite()
        tok = getattr(kite, "access_token", None)
        b = _ltp_token_backoff
        if tok and tok == b["token"] and time.time() < b["until"]:
            b["skipped"] += 1   # token already rejected: don't hammer Kite or flood the log
            return {}
        data = kite.ltp(keys)
        if b["token"] is not None:
            logger.info(f"get_ltps_by_symbol: Kite token accepted again (skipped {b['skipped']} polls while it was dead)")
            b.update(token=None, until=0.0, skipped=0, last_log=0.0)
        return {k: v["last_price"] for k, v in data.items()}
    except Exception as e:
        from kiteconnect.exceptions import TokenException
        if isinstance(e, TokenException):
            # Before the daily login the stored token is dead. Pause polls for that
            # token 60 s at a time; a new token retries at once. Log at most every 10 min.
            b = _ltp_token_backoff
            tok = getattr(_kite, "access_token", None)
            now = time.time()
            if tok != b["token"] or now - b["last_log"] >= 600:
                logger.warning(f"get_ltps_by_symbol: Kite rejected the token ({e}); pausing LTP polls 60 s at a time "
                               f"until a new login (skipped {b['skipped']} so far)")
                b["last_log"] = now
            if tok != b["token"]:
                b["skipped"] = 0
            b.update(token=tok, until=now + 60)
            return {}
        logger.warning(f"get_ltps_by_symbol error: {e}")
        return {}


_ltp_token_backoff = {"token": None, "until": 0.0, "skipped": 0, "last_log": 0.0}


def get_profile() -> dict:
    return get_kite().profile()


def get_margins() -> dict:
    """Returns equity + commodity margin data from Zerodha."""
    return get_kite().margins()


# ── Session verification (tri-state) ──────────────────────────────────────────
# A probe that FAILED is not a token that is DEAD: treating them alike lets a
# timed-out probe trigger a re-mint that kills a good token. Only
# VERIFY_INVALID (Zerodha explicitly rejecting the token) may authorise a
# destructive action. Mirrors dhan_client.verify_session_state().
VERIFY_VALID:   str = "valid"
VERIFY_INVALID: str = "invalid"
VERIFY_UNKNOWN: str = "unknown"


def verify_session_state() -> str:
    """
    Probe the stored Kite token with a cheap profile() call.

    Returns VERIFY_VALID / VERIFY_INVALID / VERIFY_UNKNOWN. Blocking — call via
    asyncio.to_thread() from async code.

    VERIFY_INVALID is returned ONLY when kiteconnect raises TokenException /
    PermissionException, or the error text is unambiguously an auth rejection.
    Network errors, timeouts, 5xx and rate limits are UNKNOWN: they say nothing
    about the token.
    """
    if not (settings.KITE_API_KEY and settings.KITE_ACCESS_TOKEN):
        return VERIFY_INVALID          # nothing configured — genuinely unusable
    try:
        profile = get_kite().profile()
        if isinstance(profile, dict) and profile.get("user_id"):
            return VERIFY_VALID
        # A 200 with an unexpected shape proves the transport works but tells us
        # nothing definitive about the token.
        logger.info(f"Kite verify_session: unexpected profile payload: {profile!r}")
        return VERIFY_UNKNOWN
    except Exception as exc:
        # Import inside the handler so a kiteconnect version without these
        # symbols degrades to text matching instead of breaking the probe.
        try:
            from kiteconnect.exceptions import TokenException, PermissionException
            if isinstance(exc, (TokenException, PermissionException)):
                logger.warning(f"Kite verify_session: token REJECTED by Zerodha: {exc}")
                return VERIFY_INVALID
        except ImportError:
            pass
        text = str(exc).lower()
        if ("token" in text and ("invalid" in text or "expired" in text)) or \
           "incorrect `api_key` or `access_token`" in text:
            logger.warning(f"Kite verify_session: token REJECTED by Zerodha: {exc}")
            return VERIFY_INVALID
        logger.warning(f"Kite session verification inconclusive: {exc}")
        return VERIFY_UNKNOWN


def verify_session() -> bool:
    """
    True only when the stored Kite token is CONFIRMED good.

    Folds UNKNOWN into False, matching dhan_client.verify_session: safe for
    callers that only proceed on proof. Anything taking a DESTRUCTIVE action on
    the answer must call verify_session_state() and act only on VERIFY_INVALID.
    """
    return verify_session_state() == VERIFY_VALID
