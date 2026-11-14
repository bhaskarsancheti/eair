"""
dhan_orders.py — Dhan order/trade/position/holding/profile/funds access and
order placement, cancellation, and modification.

Owns get_orders/get_trade_book, get_positions/get_holdings,
get_profile/get_fund_limits, and the async order-placement/cancel/modify calls.
It calls into dhan_auth (get_dhan, _is_benign_empty, _note_auth_failure),
dhan_quota (note_rest_*, rest_gate_open, rest_backoff_remaining) and
dhan_market_data (_resolve_security_id). dhan_quota calls back into this module
(invalidate_orders_cache) from its HTTP hook, so the two are circular: always
import dhan_quota by module, never `from dhan_quota import x`.
"""
import asyncio
import logging
import time

from config import settings
import dhan_auth
import dhan_quota
import dhan_market_data

logger = logging.getLogger("dhan_client")



# ── Market Protection Helper ──────────────────────────────────────────────────

def _market_protection_price(ltp: float, transaction_type: str, pct: float = None,
                             tick_size: float = None) -> float:
    """
    Same logic as kite_client — LIMIT at LTP ± pct% for guaranteed fill.
    BUY  → round up (pay a little more to ensure fill)
    SELL → round down (accept a little less to ensure fill)
    """
    if pct is None:
        pct = settings.MARKET_PROTECTION_PCT
    if transaction_type.upper() in ("BUY", "B"):
        raw = ltp * (1 + pct / 100)
    else:
        raw = ltp * (1 - pct / 100)
    # When the tick size is known, round AWAY from the market onto a valid tick
    # (never narrows the band, never an off-tick price). 1-decimal rounding only
    # when the tick is unknown.
    if tick_size:
        from utils import round_to_tick_away
        return round_to_tick_away(raw, tick_size, transaction_type)
    return round(raw, 1)


# ── Exchange / Product mapping (Zerodha → Dhan) ───────────────────────────────

_EXCHANGE_MAP = {
    "NSE":  "NSE_EQ",
    "BSE":  "BSE_EQ",
    "NFO":  "NSE_FNO",
    "BFO":  "BSE_FNO",
    "CDS":  "NSE_CURRENCY",
    "MCX":  "MCX_COMM",
}

_PRODUCT_MAP = {
    "CNC":   "CNC",       # delivery equity
    "MIS":   "INTRADAY",  # intraday
    "NRML":  "MARGIN",    # F&O carry
    "CO":    "CO",
    "BO":    "BO",
}

def _map_exchange(exchange: str) -> str:
    return _EXCHANGE_MAP.get(exchange.upper(), exchange.upper())

def _map_product(product: str) -> str:
    return _PRODUCT_MAP.get(product.upper(), product.upper())


def get_orders() -> list:
    """
    Returns the full Dhan order book normalised to the same field shape used
    by the Zerodha /api/orders/kite endpoint so the UI can render both without
    special-casing.

    Dhan raw field → normalised field:
      orderId          → order_id
      orderStatus      → status  (mapped via _normalise_dhan_status)
      tradingSymbol    → tradingsymbol
      exchangeSegment  → exchange (NSE_EQ→NSE, BSE_FNO→BFO, etc.)
      transactionType  → transaction_type
      quantity         → quantity
      price            → price
      triggerPrice     → trigger_price
      productType      → product  (INTRADAY→MIS, MARGIN→NRML)
      orderType        → order_type
      filledQty        → filled_quantity
      averagePrice     → average_price
      remarks          → status_message
      createTime       → placed_at
    """
    _seg = {
        "NSE_EQ": "NSE", "BSE_EQ": "BSE",
        "NSE_FNO": "NFO", "BSE_FNO": "BFO",
        "NSE_CURRENCY": "CDS", "MCX_COMM": "MCX",
    }
    _prod = {"INTRADAY": "MIS", "MARGIN": "NRML", "CNC": "CNC", "CO": "CO", "BO": "BO"}
    _otype = {
        "LIMIT": "LIMIT", "MARKET": "MARKET",
        "STOP_LOSS": "SL", "STOP_LOSS_MARKET": "SL-M",
    }

    # ── Brake: cache + attempt throttle + REST gate (as get_positions).
    # get_orders is the busiest Dhan Trading API call.
    now = time.monotonic()
    _o_ttl = _effective_ttl(_orders_cache)
    if (_orders_cache["data"] is not None
            and now - _orders_cache["ts"] < _o_ttl):
        return [dict(o) for o in _orders_cache["data"]]
    if now - _orders_cache["attempt_ts"] < _o_ttl:
        dhan_quota.note_rest_suppressed()
        return ([dict(o) for o in _orders_cache["data"]]
                if _orders_cache["data"] is not None else [])
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return ([dict(o) for o in _orders_cache["data"]]
                if _orders_cache["data"] is not None else [])

    _orders_cache["attempt_ts"] = now
    try:
        dhan = dhan_auth.get_dhan()
        raw = dhan.get_order_list()
    except Exception as exc:
        dhan_quota.note_rest_failure("orders", exc)
        return ([dict(o) for o in _orders_cache["data"]]
                if _orders_cache["data"] is not None else [])
    orders = raw.get("data", raw) if isinstance(raw, dict) else raw
    if not isinstance(orders, list):
        if isinstance(raw, dict) and str(raw.get("status", "")).lower() == "failure":
            dhan_quota.note_rest_failure("orders", raw.get("remarks"))
        return ([dict(o) for o in _orders_cache["data"]]
                if _orders_cache["data"] is not None else [])
    dhan_quota.note_rest_success("orders")

    normalised = []
    for o in orders:
        seg      = (o.get("exchangeSegment") or "").upper()
        prod_raw = (o.get("productType") or "").upper()
        otype_raw= (o.get("orderType") or "").upper()
        normalised.append({
            "order_id":         str(o.get("orderId") or o.get("order_id") or ""),
            "tradingsymbol":    o.get("tradingSymbol") or o.get("tradingsymbol") or "",
            "exchange":         _seg.get(seg, seg),
            "transaction_type": (o.get("transactionType") or o.get("transaction_type") or "").upper(),
            "quantity":         int(o.get("quantity") or 0),
            "pending_quantity": int(o.get("remainingQuantity") or 0),
            "filled_quantity":  int(o.get("filledQty") or o.get("filled_quantity") or 0),
            "price":            float(o.get("price") or 0),
            "average_price":    float(o.get("averagePrice") or o.get("average_price") or 0),
            "trigger_price":    float(o.get("triggerPrice") or o.get("trigger_price") or 0),
            "product":          _prod.get(prod_raw, prod_raw),
            "order_type":       _otype.get(otype_raw, otype_raw),
            "variety":          "regular",
            "status":           _normalise_dhan_status(o.get("orderStatus") or o.get("status") or ""),
            "status_message":   o.get("remarks") or o.get("status_message") or "",
            "placed_at":        str(o.get("createTime") or o.get("placed_at") or ""),
            "exchange_timestamp": str(o.get("exchangeTime") or ""),
            "fills":            [],  # populated from the trade book below
            "broker":           "dhan",
        })

    # ── Merge executed prices from the trade book ────────────────────────────
    # Dhan's order list reports averagePrice=0 even for fully TRADED orders; the
    # real price is the trade book's tradedPrice. Without this a filled order
    # syncs entry_price as ₹0.00. Matched strictly by orderId so a fill price is
    # never attributed to the wrong order.
    #
    # Only fetch the trade book for orders that can still gain a price:
    #   - REJECTED / CANCELLED / OPEN orders also show averagePrice=0 forever, so
    #     "any order with average_price 0" would fetch on every refresh;
    #   - COMPLETE orders keep averagePrice=0 PERMANENTLY too, so their resolved
    #     fills are memoised (a completed order's fills can't change) — without
    #     the memo the trade book is re-fetched with every order-book refresh,
    #     24 h a day, at the 5 s active TTL.
    _now_m = time.monotonic()
    _apply_fills_memo(normalised)
    _needs_fills = [o for o in normalised
                    if not o["average_price"] and o["status"] in _FILLABLE_STATUSES
                    and not _fills_retry_suppressed(o, _now_m)]
    # Poll the trade book fast ONLY while a filled order is still missing its
    # price — that is the only state in which it can tell us something new.
    _tradebook_cache["ttl"] = (_ORDERS_TTL_ACTIVE if _needs_fills
                               else _idle_ttl())
    if _needs_fills:
        try:
            _tb = get_trade_book()
        except Exception as _tb_exc:
            logger.warning(f"get_orders: trade-book merge skipped — {_tb_exc}")
            _tb = []
        if _tb:
            _by_oid: dict = {}
            for _t in _tb:
                _oid = str(_t.get("order_id") or "")
                if _oid:
                    _by_oid.setdefault(_oid, []).append(_t)
            for _o in normalised:
                _fills = _by_oid.get(_o["order_id"])
                if not _fills:
                    continue
                _o["fills"] = _fills
                _qty = sum(int(_f.get("quantity") or 0) for _f in _fills)
                _val = sum(float(_f.get("fill_price") or 0) * int(_f.get("quantity") or 0)
                           for _f in _fills)
                if _qty > 0 and _val > 0:
                    if not _o["average_price"]:
                        _o["average_price"] = round(_val / _qty, 4)
                    if not _o["filled_quantity"]:
                        _o["filled_quantity"] = _qty
        # Book the outcome: resolved COMPLETE orders go in the memo (never
        # re-fetched); unresolved ones count an attempt so a fill the trade book
        # never reports can't keep us polling forever.
        for _o in _needs_fills:
            _record_fills_outcome(_o, _now_m)
    _prune_fills_memo(normalised)

    # Adaptive TTL: poll fast only while something can actually change.
    _active = any(o["status"] in _OPEN_ORDER_STATUSES for o in normalised)
    _orders_cache["ttl"]  = _ORDERS_TTL_ACTIVE if _active else _idle_ttl()
    _orders_cache["data"] = [dict(o) for o in normalised]
    _orders_cache["ts"]   = time.monotonic()
    return normalised


def get_trade_book() -> list:
    """
    Returns today's executed trades from Dhan (trade book), normalised to the
    same fill shape used by Zerodha's kite_client.get_trades().

    Dhan raw field → normalised field:
      orderId          → order_id
      tradingSymbol    → tradingsymbol
      exchangeSegment  → exchange
      transactionType  → transaction_type
      tradedQuantity   → quantity
      tradedPrice      → fill_price
      exchangeTradeId  → trade_id
      createTime       → fill_time
    """
    _seg = {
        "NSE_EQ": "NSE", "BSE_EQ": "BSE",
        "NSE_FNO": "NFO", "BSE_FNO": "BFO",
        "NSE_CURRENCY": "CDS", "MCX_COMM": "MCX",
    }
    # Shares the orders cache's adaptive TTL — the trade book cannot change
    # while the order book is flat, and invalidate_orders_cache() clears both.
    now = time.monotonic()
    _ttl = _effective_ttl(_tradebook_cache)
    if (_tradebook_cache["data"] is not None
            and now - _tradebook_cache["ts"] < _ttl):
        return [dict(t) for t in _tradebook_cache["data"]]
    if now - _tradebook_cache["attempt_ts"] < _ttl:
        dhan_quota.note_rest_suppressed()
        return [dict(t) for t in (_tradebook_cache["data"] or [])]
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return [dict(t) for t in (_tradebook_cache["data"] or [])]
    _tradebook_cache["attempt_ts"] = now

    try:
        dhan = dhan_auth.get_dhan()
        raw  = dhan.get_trade_book()
        items = raw.get("data", raw) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            if isinstance(raw, dict) and str(raw.get("status", "")).lower() == "failure":
                dhan_quota.note_rest_failure("trades", raw.get("remarks"))
            return [dict(t) for t in (_tradebook_cache["data"] or [])]
        result = []
        for t in items:
            seg = (t.get("exchangeSegment") or "").upper()
            result.append({
                "order_id":         str(t.get("orderId") or ""),
                "tradingsymbol":    t.get("tradingSymbol") or t.get("tradingsymbol") or "",
                "exchange":         _seg.get(seg, seg),
                "transaction_type": (t.get("transactionType") or "").upper(),
                "product":          t.get("productType") or "",
                "trade_id":         str(t.get("exchangeTradeId") or t.get("tradeId") or ""),
                "quantity":         int(t.get("tradedQuantity") or t.get("quantity") or 0),
                "fill_price":       float(t.get("tradedPrice") or t.get("price") or 0),
                "fill_time":        str(t.get("createTime") or t.get("updateTime") or ""),
            })
        dhan_quota.note_rest_success("trades")
        _tradebook_cache["data"] = [dict(t) for t in result]
        _tradebook_cache["ts"]   = time.monotonic()
        return result
    except Exception as exc:
        # Report the failure to the brake (don't silently return []).
        dhan_quota.note_rest_failure("trades", exc)
        logger.warning(f"get_trade_book failed: {exc}")
        return [dict(t) for t in (_tradebook_cache["data"] or [])]


_warned_unmapped_status: set = set()


def _normalise_dhan_status(dhan_status: str) -> str:
    """Map Dhan order statuses → Kite-compatible uppercase status strings."""
    mapping = {
        "TRANSIT":           "OPEN",
        "PENDING":           "OPEN",
        "OPEN":              "OPEN",
        "PART_FILLED":       "PART_TRADED",
        "PART_TRADED":       "PART_TRADED",
        "PARTIALLY_TRADED":  "PART_TRADED",
        "TRADED":            "COMPLETE",
        # Defensive: accept other "filled" spellings some Dhan responses use so a
        # completed order is never left as OPEN and failing to sync to MONITORING.
        "COMPLETE":          "COMPLETE",
        "COMPLETED":         "COMPLETE",
        "FILLED":            "COMPLETE",
        "EXECUTED":          "COMPLETE",
        "REJECTED":          "REJECTED",
        "CANCELLED":         "CANCELLED",
        "EXPIRED":           "CANCELLED",
        "PENDING_CANCEL":    "OPEN",
        "MODIFY_PENDING":    "OPEN",
        "TRIGGER_PENDING":   "TRIGGER PENDING",
    }
    key = (dhan_status or "").upper()
    if key and key not in mapping and key not in _warned_unmapped_status:
        _warned_unmapped_status.add(key)
        logger.warning(
            f"Dhan order status {key!r} not in status map — passing through as-is. "
            f"If this is a fill status, add it to _normalise_dhan_status so the order "
            f"syncs to MONITORING."
        )
    return mapping.get(key, key)


# ── Live-state fetch hardening (rate-limit + failure envelopes) ────────────────
#
# On a rate-limit / transient / mid-re-auth failure Dhan returns an envelope
# {"status":"failure", "data":"...", "remarks":...}. Treating that as [] makes a
# FAILED fetch look like "you hold nothing" (blank Holdings, false DRIFT
# alerts). So we:
#   • raise on a failure envelope so callers can tell "failed" from "empty", and
#   • serve a short-TTL cache of the last SUCCESSFUL fetch so the many pollers
#     (drift 5 min, ltp_poll 3 s, positions_poller 2.5 s, reconcile 30-60 s)
#     don't each hit Dhan and trip its rate limit.

_DHAN_STATE_CACHE_TTL: float = 15.0  # seconds — reuse last good fetch within window.
                                     # The WebSocket is the real-time path
                                     # (SL/Target); REST positions are a
                                     # reconciliation snapshot. 5 s let the
                                     # 2.5 s poller alone drive ~12 calls/min.
# How long a FAILED positions fetch may keep serving the previous good snapshot.
# Deliberately short: a blip absorber (a couple of poll cycles), not a cache —
# stale positions on a live account are worse than an honest error.
_STALE_POSITIONS_GRACE: float = 30.0

# ── Orders / trade book: ADAPTIVE TTL ────────────────────────────────────────
# Both are high-frequency calls in Dhan's Order bucket (published ceiling
# 1,000/hour, 7,000/day, shared with placement/cancel/reconcile), so they need
# cache + gate + failure reporting like positions. Adaptive: near-real-time
# while an order is live; when the book is flat nothing changes unless we place
# something, and invalidate_orders_cache() covers that transition.
_ORDERS_TTL_ACTIVE: float = 5.0    # any OPEN / PART_TRADED / TRIGGER PENDING order
_ORDERS_TTL_IDLE:   float = 30.0   # book is flat
_OPEN_ORDER_STATUSES = frozenset({"OPEN", "PART_TRADED", "TRIGGER PENDING"})
# Only these can gain a fill price, so only these justify a trade-book fetch.
_FILLABLE_STATUSES   = frozenset({"COMPLETE", "PART_TRADED"})

_orders_cache: dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0,
                       "ttl": _ORDERS_TTL_IDLE}
# The trade book gets its OWN ttl: order STATUS churns while a position is
# worked, but the trade book only grows when something FILLS. Tying it to the
# 5 s active ttl roughly doubles this pair's cost for no information gain and
# leaves no headroom in the Order bucket.
_tradebook_cache: dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0,
                          "ttl": _ORDERS_TTL_IDLE}
# Off-hours idle TTL. With no live order and the market closed, nothing changes
# except through us (placing/cancelling invalidates the cache via dhan_quota's
# http wrapper) or the Dhan app. _effective_ttl caps it back to the normal idle
# TTL once the market opens, so a long TTL set pre-open can't hide the open.
_ORDERS_TTL_OFFHOURS: float = 300.0


def _market_open_safe() -> bool:
    try:
        from utils import is_market_open
        return bool(is_market_open())
    except Exception:
        return True      # unknown -> behave as market hours (the short TTL)


def _idle_ttl() -> float:
    return _ORDERS_TTL_IDLE if _market_open_safe() else _ORDERS_TTL_OFFHOURS


def _effective_ttl(cache: dict) -> float:
    ttl = cache["ttl"]
    if ttl > _ORDERS_TTL_IDLE and _market_open_safe():
        return _ORDERS_TTL_IDLE
    return ttl


# Resolved fills of COMPLETE orders. A completed order's fills cannot change, so
# once the trade book has told us the price we never ask again. PART_TRADED
# orders are NOT memoised (their fills still grow).
_fills_memo: dict = {}       # order_id -> {"average_price","filled_quantity","fills"}
_fills_attempts: dict = {}   # order_id -> [failed_attempts, next_try_monotonic]
_FILLS_QUICK_TRIES: int = 12     # unresolved attempts before backing off
_FILLS_RETRY_S: float = 300.0    # then retry only this often


def _apply_fills_memo(normalised: list) -> None:
    for o in normalised:
        m = _fills_memo.get(o["order_id"])
        if m and o["status"] == "COMPLETE":
            if not o["average_price"]:
                o["average_price"] = m["average_price"]
            if not o["filled_quantity"]:
                o["filled_quantity"] = m["filled_quantity"]
            o["fills"] = [dict(f) for f in m["fills"]]


def _fills_retry_suppressed(o: dict, now_m: float) -> bool:
    if o["status"] != "COMPLETE":
        return False
    att = _fills_attempts.get(o["order_id"])
    return bool(att and att[0] >= _FILLS_QUICK_TRIES and now_m < att[1])


def _record_fills_outcome(o: dict, now_m: float) -> None:
    oid = o["order_id"]
    if o["status"] != "COMPLETE":
        return
    if o.get("average_price") and o.get("fills"):
        _fills_memo[oid] = {
            "average_price":   o["average_price"],
            "filled_quantity": o["filled_quantity"],
            "fills":           [dict(f) for f in o["fills"]],
        }
        _fills_attempts.pop(oid, None)
        return
    att = _fills_attempts.setdefault(oid, [0, 0.0])
    att[0] += 1
    if att[0] >= _FILLS_QUICK_TRIES:
        att[1] = now_m + _FILLS_RETRY_S


def _prune_fills_memo(normalised: list) -> None:
    live = {o["order_id"] for o in normalised}
    for d in (_fills_memo, _fills_attempts):
        for k in [k for k in d if k not in live]:
            del d[k]


_profile_cache: dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0}
_funds_cache:   dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0}
_PROFILE_TTL: float = 300.0   # dataPlan/validity change on the order of days
_FUNDS_TTL:   float = 5.0     # margin moves with every fill; keep it short


def invalidate_orders_cache(reason: str = "") -> None:
    """Force the next get_orders()/get_trade_book() to hit Dhan.

    Called when we KNOW the book just changed (order placed, cancelled, or a
    status transition observed by order_sync). Without this the 30 s idle TTL
    would hide a fill for up to 30 s on a flat book — the one case where the
    adaptive TTL would otherwise be wrong.
    """
    _orders_cache["ts"] = 0.0
    _orders_cache["attempt_ts"] = 0.0
    _orders_cache["ttl"] = _ORDERS_TTL_ACTIVE
    _tradebook_cache["ts"] = 0.0
    _tradebook_cache["attempt_ts"] = 0.0
    _tradebook_cache["ttl"] = _ORDERS_TTL_ACTIVE
    if reason:
        logger.debug(f"Dhan orders cache invalidated ({reason}).")
# `ts` = when the DATA was last refreshed successfully (governs staleness).
# `attempt_ts` = when we last CALLED Dhan, success or failure (governs load).
# They must stay separate, or a failing endpoint can't be throttled.
_positions_cache: dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0}
_holdings_cache:  dict = {"data": None, "ts": 0.0, "attempt_ts": 0.0}


def _unwrap_dhan_payload(raw, call: str) -> list:
    """
    Return the `data` list from a Dhan REST envelope.

    Raises RuntimeError on a failure envelope or an unexpected (non-list) payload
    so callers can distinguish a failed fetch from a genuinely empty result. A
    real success with no rows is {"status":"success","data":[]} → returns [].
    """
    if isinstance(raw, dict):
        status = raw.get("status")
        if status is not None and str(status).lower() != "success":
            _detail = raw.get("remarks") or raw.get("data")
            if dhan_auth._is_benign_empty(_detail):
                # Not a failure: an empty book. Return it as such so the caller
                # records a SUCCESS (clearing, not growing, the REST backoff).
                logger.info(
                    f"Dhan {call}: empty result reported as a failure envelope "
                    f"({_detail!r}) — treating as zero rows."
                )
                return []
            # Pass _detail through UNSTRINGIFIED: dhanhq gives a dict with
            # error_code / error_type / error_message, and the code is the only
            # trustworthy signal (DH-906 says "Invalid Token" but is not an
            # auth failure). _note_auth_failure() classifies it and is always
            # safe to call.
            dhan_auth._note_auth_failure(f"{call} fetch", _detail)
            raise RuntimeError(
                f"Dhan {call} failed: status={status!r} remarks={_detail!r}"
            )
        data = raw.get("data", [])
    else:
        data = raw
    if data is None or isinstance(data, (str, bytes)):
        # A success envelope never carries a string/None here — treat as transient
        # failure, NOT as "no rows".
        raise RuntimeError(f"Dhan {call}: unexpected payload {data!r}")
    if not isinstance(data, list):
        raise RuntimeError(f"Dhan {call}: non-list data ({type(data).__name__})")
    return data


def _positions_fallback(now: float, why: str) -> list:
    """
    What to return when we deliberately did NOT call Dhan (throttled or backed
    off). Serves the last-good snapshot only inside _STALE_POSITIONS_GRACE;
    beyond that it raises, exactly as a real failure would. Suppressing a network
    call must never quietly turn into serving stale positions on a live book.
    """
    age = now - _positions_cache["ts"]
    if _positions_cache["data"] is not None and age < _STALE_POSITIONS_GRACE:
        return list(_positions_cache["data"])
    raise RuntimeError(
        f"Dhan positions unavailable ({why}); last good snapshot is "
        f"{age:.0f}s old, past the {_STALE_POSITIONS_GRACE:.0f}s grace."
    )


def get_positions() -> list:
    """
    Returns positions normalised to Kite-compatible field names so the
    _fetch_broker_positions normaliser in main.py works without changes.

    Dhan field → Kite field mapping:
      tradingSymbol  → tradingsymbol
      exchangeSegment (NSE_EQ) → exchange (NSE)
      productType    → product  (INTRADAY → MIS, MARGIN → NRML)
      netQty         → quantity (+ net_qty)
      buyQty         → buy_quantity
      sellQty        → sell_quantity
      buyAvg / costPrice → buy_price / average_price
      sellAvg        → sell_price
      realizedProfit + unrealizedProfit → pnl
    """
    now = time.monotonic()
    if (_positions_cache["data"] is not None
            and now - _positions_cache["ts"] < _DHAN_STATE_CACHE_TTL):
        return list(_positions_cache["data"])

    # ── Throttle ATTEMPTS, not just successes ───────────────────────────────
    # The cache is only filled on success, so during an outage it suppresses
    # nothing. attempt_ts advances on every try, so at most one network call
    # per TTL happens regardless of outcome.
    if now - _positions_cache["attempt_ts"] < _DHAN_STATE_CACHE_TTL:
        dhan_quota.note_rest_suppressed()
        return _positions_fallback(now, "attempt throttled")

    # ── Global REST backoff ──────────────────────────────────────────────────
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return _positions_fallback(
            now, f"REST backoff {dhan_quota.rest_backoff_remaining('trading'):.0f}s")

    _positions_cache["attempt_ts"] = now
    dhan = dhan_auth.get_dhan()
    raw  = dhan.get_positions()
    try:
        items = _unwrap_dhan_payload(raw, "positions")   # raises on failure envelope
    except RuntimeError:
        # Dhan intermittently answers with DH-906 / Order_Error / "Invalid
        # Token" — a real failure but NOT an auth one (see classify_failure).
        # Ride it out on the last good snapshot so one bad poll doesn't blank
        # positions or fire a false DRIFT alert.
        #
        # STRICTLY BOUNDED to _STALE_POSITIONS_GRACE: past that the exception
        # propagates — minutes-old positions on a live book are worse than an
        # error.
        dhan_quota.note_rest_failure("positions", raw.get("remarks") if isinstance(raw, dict) else None)
        _age = now - _positions_cache["ts"]
        if _positions_cache["data"] is not None and _age < _STALE_POSITIONS_GRACE:
            logger.warning(
                f"Dhan positions fetch failed; serving last-good snapshot "
                f"({_age:.1f}s old, grace {_STALE_POSITIONS_GRACE}s)."
            )
            try:
                from database import log_event as _le
                _le(None, "DHAN_POSITIONS_FETCH_FAILED", {
                    "served_from_cache": True,
                    "cache_age_s":       round(_age, 1),
                    "remarks":           str(raw.get("remarks"))[:200]
                                         if isinstance(raw, dict) else "",
                })
            except Exception:
                pass
            return list(_positions_cache["data"])
        try:
            from database import log_event as _le
            _le(None, "DHAN_POSITIONS_FETCH_FAILED", {
                "served_from_cache": False,
                "cache_age_s":       round(_age, 1) if _positions_cache["data"] is not None else None,
                "remarks":           str(raw.get("remarks"))[:200]
                                     if isinstance(raw, dict) else "",
            })
        except Exception:
            pass
        raise

    _seg_to_exchange = {
        "NSE_EQ":       "NSE",
        "BSE_EQ":       "BSE",
        "NSE_FNO":      "NFO",
        "BSE_FNO":      "BFO",
        "NSE_CURRENCY": "CDS",
        "MCX_COMM":     "MCX",
    }
    _product_map = {
        "INTRADAY": "MIS",
        "MARGIN":   "NRML",
        "CNC":      "CNC",
        "CO":       "CO",
        "BO":       "BO",
    }

    normalised = []
    for p in items:
        exchange = _seg_to_exchange.get(
            (p.get("exchangeSegment") or "").upper(),
            p.get("exchange", "NSE"),
        )
        product_raw = (p.get("productType") or p.get("product") or "").upper()
        product     = _product_map.get(product_raw, product_raw) or "CNC"

        net_qty  = int(p.get("netQty")  or p.get("quantity")  or p.get("net_qty")  or 0)
        buy_qty  = int(p.get("buyQty")  or p.get("buyQuantity")  or p.get("buy_quantity")  or 0)
        sell_qty = int(p.get("sellQty") or p.get("sellQuantity") or p.get("sell_quantity") or 0)

        buy_avg  = float(p.get("buyAvg")  or p.get("buyPrice")  or p.get("buy_price")  or 0)
        sell_avg = float(p.get("sellAvg") or p.get("sellPrice") or p.get("sell_price") or 0)
        cost     = float(p.get("costPrice") or p.get("average_price") or buy_avg or 0)
        ltp_val  = float(p.get("ltp") or p.get("lastTradedPrice") or p.get("last_price") or 0)

        realized   = float(p.get("realizedProfit")   or p.get("realised")   or 0)
        unrealized = float(p.get("unrealizedProfit") or p.get("unrealised") or 0)
        pnl        = realized + unrealized

        normalised.append({
            # Core identity — Kite-compatible names
            "tradingsymbol":  p.get("tradingSymbol") or p.get("tradingsymbol") or "",
            "exchange":       exchange,
            "product":        product,
            # Quantity
            "quantity":       net_qty,
            "net_qty":        net_qty,
            "buy_quantity":   buy_qty,
            "sell_quantity":  sell_qty,
            # Prices
            "average_price":  cost,
            "buy_price":      buy_avg,
            "sell_price":     sell_avg,
            "last_price":     ltp_val,
            # P&L
            "pnl":            pnl,
            "unrealised":     unrealized,
            "realised":       realized,
            # Dhan-native security id of the ACTUAL traded contract. Source of
            # truth for LTP — must NOT be re-derived from the (month-granular)
            # tradingsymbol, which collides weekly↔monthly on expiry day.
            "security_id":    str(p.get("securityId") or p.get("security_id") or ""),
            # Dhan has no Zerodha instrument_token; leave None so LTP from ticks won't match
            "instrument_token": None,
            "day_change":       0,
            "day_change_percentage": 0,
            "value":            net_qty * cost,
            # Pass-through raw fields for debugging
            "_raw": p,
        })
    _positions_cache["data"] = normalised
    _positions_cache["ts"]   = time.monotonic()
    dhan_quota.note_rest_success("positions")
    return list(normalised)


def get_holdings() -> list:
    now = time.monotonic()
    if (_holdings_cache["data"] is not None
            and now - _holdings_cache["ts"] < _DHAN_STATE_CACHE_TTL):
        return list(_holdings_cache["data"])

    # Same brakes as get_positions — see the notes there.
    if now - _holdings_cache["attempt_ts"] < _DHAN_STATE_CACHE_TTL:
        dhan_quota.note_rest_suppressed()
        return list(_holdings_cache["data"] or [])
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return list(_holdings_cache["data"] or [])

    _holdings_cache["attempt_ts"] = now
    dhan = dhan_auth.get_dhan()
    raw = dhan.get_holdings()
    try:
        rows = _unwrap_dhan_payload(raw, "holdings")   # raises on failure envelope
    except RuntimeError:
        dhan_quota.note_rest_failure("holdings", raw.get("remarks") if isinstance(raw, dict) else None)
        raise
    result = [_normalize_dhan_holding(r) for r in rows if isinstance(r, dict)]
    _holdings_cache["data"] = result
    _holdings_cache["ts"]   = time.monotonic()
    dhan_quota.note_rest_success("holdings")
    return list(result)


def _normalize_dhan_holding(h: dict) -> dict:
    """
    Normalize a single Dhan holdings row into the same schema that
    /api/holdings returns for Zerodha, so the frontend can render both
    without any special-casing.

    Known Dhan camelCase fields:
      tradingSymbol, securityId, exchangeSegment (NSE_EQ / BSE_EQ),
      totalQty, dpQty (T+2 settled in demat), t1Qty (T+1 unsettled),
      blockedQty, avgCostPrice, lastTradedPrice, profitAndLoss,
      dayChange, dayChangePercentage

    Returns a dict matching the Zerodha-normalised shape produced by
    the /api/holdings endpoint, plus broker="dhan".
    """
    # Exchange: NSE_EQ / BSE_EQ → NSE / BSE
    # 'or' chaining, not dict.get(key, default): the default only applies when
    # the key is ABSENT, not when the value is None.
    raw_exch  = h.get("exchangeSegment") or h.get("exchange") or "NSE"
    exch_part = str(raw_exch).split("_")[0].upper()
    # Dhan returns "ALL" for holdings eligible on both NSE and BSE (CDSL demat).
    # "ALL" is not a valid exchange for instrument lookups or order routing — map to NSE.
    _KNOWN_EXCHANGES = {"NSE", "BSE", "NFO", "BFO", "CDS", "MCX", "IDX"}
    exchange = exch_part if exch_part in _KNOWN_EXCHANGES else "NSE"

    dp_qty  = int(h.get("dpQty", 0) or 0)        # fully settled (T+2) demat qty
    t1_qty  = int(h.get("t1Qty", 0) or 0)        # T+1 unsettled
    blk_qty = int(h.get("blockedQty", 0) or 0)   # blocked qty (for sell orders)
    total   = int(h.get("totalQty", 0) or 0) or (dp_qty + t1_qty)

    avg_price = float(h.get("avgCostPrice", 0) or 0)
    ltp       = float(h.get("lastTradedPrice", 0) or 0)
    pnl       = float(h.get("profitAndLoss", 0) or 0)
    day_chg   = float(h.get("dayChange", 0) or 0)
    day_chg_p = float(h.get("dayChangePercentage", 0) or 0)

    invested = round(avg_price * total, 2)
    current  = round(ltp * total, 2)

    return {
        "tradingsymbol":       h.get("tradingSymbol") or h.get("tradingsymbol", ""),
        "exchange":            exchange,
        "product":             "CNC",
        "instrument_token":    None,   # filled by /api/holdings via kite token lookup
        "security_id":         str(h.get("securityId", "")),
        "quantity":            dp_qty,
        "t1_quantity":         t1_qty,
        "blocked_quantity":    blk_qty,
        "mtf_quantity":        0,
        "collateral_quantity": 0,
        "is_pledged":          False,
        "total_quantity":      total,
        "avg_price":           avg_price,
        "ltp":                 ltp,
        "pnl":                 pnl,
        "day_change":          day_chg,
        "day_change_pct":      day_chg_p,
        "invested_value":      invested,
        "current_value":       current,
        "broker":              "dhan",
    }


def get_profile() -> dict:
    """Dhan profile — also the source of dataPlan / dataValidity.

    Cached at _PROFILE_TTL (5 min): a data subscription's validity changes on
    the order of days, so re-asking every call spent Order-bucket-adjacent
    quota for a field that cannot move.
    """
    now = time.monotonic()
    if (_profile_cache["data"] is not None
            and now - _profile_cache["ts"] < _PROFILE_TTL):
        return dict(_profile_cache["data"])
    if now - _profile_cache["attempt_ts"] < _PROFILE_TTL:
        dhan_quota.note_rest_suppressed()
        return dict(_profile_cache["data"] or {})
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return dict(_profile_cache["data"] or {})
    _profile_cache["attempt_ts"] = now
    try:
        dhan = dhan_auth.get_dhan()
        raw = dhan.get_profile() if hasattr(dhan, 'get_profile') else {}
    except Exception as exc:
        dhan_quota.note_rest_failure("profile", exc)
        return dict(_profile_cache["data"] or {})
    data = raw.get("data", raw) if isinstance(raw, dict) else {}
    if isinstance(data, dict) and data:
        dhan_quota.note_rest_success("profile")
        _profile_cache["data"] = dict(data)
        _profile_cache["ts"]   = time.monotonic()
        return dict(data)
    return dict(_profile_cache["data"] or {})


def get_fund_limits() -> dict:
    """
    Returns Dhan fund limits as a raw dict.
    Dhan response fields (camelCase spelling matches Dhan's actual API):
      availabelBalance     : spendable cash (note: Dhan spells it with typo)
      withdrawableBalance  : cash available to withdraw
      utilizedAmount       : margin used
      blockedPayoutAmount  : payout hold
    Never raises — returns {} on any error.
    """
    # DISPLAY path only. verify_session_state() calls fundlimit directly and
    # deliberately bypasses this cache: the auth watchdog must spend a live call.
    now = time.monotonic()
    if (_funds_cache["data"] is not None
            and now - _funds_cache["ts"] < _FUNDS_TTL):
        return dict(_funds_cache["data"])
    if now - _funds_cache["attempt_ts"] < _FUNDS_TTL:
        dhan_quota.note_rest_suppressed()
        return dict(_funds_cache["data"] or {})
    if not dhan_quota.rest_gate_open("trading"):
        dhan_quota.note_rest_suppressed()
        return dict(_funds_cache["data"] or {})
    _funds_cache["attempt_ts"] = now
    try:
        dhan = dhan_auth.get_dhan()
        raw  = dhan.get_fund_limits() if hasattr(dhan, 'get_fund_limits') else {}
        if isinstance(raw, dict):
            data = raw.get("data", raw)
            if isinstance(data, dict) and data:
                dhan_quota.note_rest_success("fundlimit")
                _funds_cache["data"] = dict(data)
                _funds_cache["ts"]   = time.monotonic()
                return dict(data)
            return dict(_funds_cache["data"] or {})
        return dict(_funds_cache["data"] or {})
    except Exception as exc:
        dhan_quota.note_rest_failure("fundlimit", exc)
        logger.warning(f"get_fund_limits failed: {exc}")
        return dict(_funds_cache["data"] or {})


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
    security_id: str = None,
    tick_size: float = None,
) -> str:
    """
    Places an entry order via Dhan API.

    security_id is auto-resolved from the Dhan instrument master (loaded at
    startup via dhan_instruments.py).  Pass an explicit security_id to bypass
    the lookup (useful for iceberg orders where the id was resolved at creation
    time and is already stored on the IcebergOrder row).

    Returns the Dhan orderId string.
    ASYNC: blocking HTTP call offloaded via asyncio.to_thread().
    """
    dhan = dhan_auth.get_dhan()

    dhan_exchange = _map_exchange(exchange)
    dhan_product  = _map_product(product)

    if order_type in ("MARKET", "MARKET_PROTECTION"):
        if ltp is not None:
            # Market-protection LIMIT (mirrors Zerodha): a marketable LIMIT at
            # LTP ± band fills like a market order while capping slippage. The
            # entry price then backfills from the broker fill / the recurring
            # Dhan avg-sync, so the position shows promptly.
            dhan_order_type  = "LIMIT"
            effective_price  = _market_protection_price(ltp, transaction_type,
                                                        tick_size=tick_size)
            logger.info(
                f"Dhan market-protection ENTRY: {tradingsymbol} {transaction_type} "
                f"LTP={ltp} → LIMIT @ {effective_price}"
            )
        else:
            # No LTP available (Dhan price feed unavailable) — fall back to a plain
            # MARKET order so the entry still goes through rather than failing.
            dhan_order_type  = "MARKET"
            effective_price  = 0
            logger.warning(f"Dhan ENTRY: no LTP for {tradingsymbol} — placing plain MARKET order.")
    else:
        dhan_order_type  = "LIMIT"
        effective_price  = float(price) if price else 0

    sid = dhan_market_data._resolve_security_id(exchange, tradingsymbol, security_id)

    result = await asyncio.to_thread(
        dhan.place_order,
        security_id=sid,
        exchange_segment=dhan_exchange,
        transaction_type=transaction_type.upper(),
        quantity=quantity,
        order_type=dhan_order_type,
        product_type=dhan_product,
        price=effective_price,
    )

    # Safe extraction — Dhan error responses return data as a string, not a dict.
    # e.g. {"status": "failure", "remarks": "some msg", "data": "some string"}
    if isinstance(result, dict):
        data = result.get("data")
        if isinstance(data, dict):
            order_id = data.get("orderId") or data.get("order_id") or ""
        else:
            order_id = result.get("orderId") or result.get("order_id") or ""
        if not order_id and result.get("status") == "failure":
            remarks = result.get("remarks") or result.get("errorMessage") or str(data or result)
            raise RuntimeError(f"Dhan order rejected: {remarks}")
    else:
        order_id = str(result) if result else ""

    logger.info(f"Dhan ENTRY order placed: {tradingsymbol} {transaction_type} {quantity} "
                f"(security_id={sid}) → {order_id}")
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
    security_id: str = None,
    tick_size: float = None,
) -> str:
    """
    Places an exit order via Dhan API. Identical logic to place_entry_order;
    kept separate so DhanBroker can override exit-specific behaviour later.
    ASYNC: offloads via asyncio.to_thread().
    """
    return await place_entry_order(
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        transaction_type=transaction_type,
        quantity=quantity,
        product=product,
        order_type=order_type,
        price=price,
        ltp=ltp,
        security_id=security_id,
        tick_size=tick_size,
    )


async def cancel_order(order_id: str, **kwargs) -> bool:
    """
    Cancels a pending Dhan order. Returns True on success.
    The `variety` kwarg (Zerodha-specific) is accepted but ignored.
    ASYNC: offloads via asyncio.to_thread().

    The Dhan SDK does NOT raise on an API-level failure (rejected cancel,
    "order already filled", timeout): it returns {"status": "failure",
    "remarks": ...} (see dhanhq.dhan_http._parse_response/_send_request). The
    response status must be inspected (as in modify_order()), otherwise a
    failed cancel — e.g. the order just filled — looks like success to callers
    such as order_actions.py, which only raises on a False return.
    """
    try:
        dhan = dhan_auth.get_dhan()
        result = await asyncio.to_thread(dhan.cancel_order, order_id)
        if isinstance(result, dict) and str(result.get("status", "")).lower() == "failure":
            remarks = result.get("remarks") or result.get("errorMessage") or str(result)
            logger.error(f"Dhan cancel_order {order_id} rejected by broker: {remarks}")
            return False
        invalidate_orders_cache(reason="cancel_order")
        logger.info(f"Dhan order cancelled: {order_id}")
        return True
    except Exception as e:
        logger.error(f"Dhan cancel_order {order_id} failed: {e}")
        return False


# Reverse of the _otype map in get_orders(): normalised -> Dhan spelling.
_DHAN_ORDER_TYPE_OUT = {
    "LIMIT":  "LIMIT",
    "MARKET": "MARKET",
    "SL":     "STOP_LOSS",
    "SL-M":   "STOP_LOSS_MARKET",
    "STOP_LOSS":        "STOP_LOSS",
    "STOP_LOSS_MARKET": "STOP_LOSS_MARKET",
}


async def modify_order(
    order_id: str,
    *,
    price: float = None,
    quantity: int = None,
    trigger_price: float = None,
    order_type: str = None,
    validity: str = None,
    **kwargs,
) -> str:
    """
    Modify a working Dhan order in place.

    Unlike Kite, Dhan's PUT /orders/{id} requires the FULL payload — every
    field must be supplied on every call.  So any field the caller left as None
    is read back from the current order book entry, which keeps the BaseBroker
    contract ("None = leave unchanged") intact for callers.

    The read-back uses the cached order book.  That is deliberate: the fields
    being reconstructed (total quantity, order type, validity) do not change
    on their own, and hitting the API here would burn Trading-API quota on
    every modify.  Only `price`/`trigger_price`/`quantity` — the fields the
    caller is explicitly setting — need to be fresh, and those come from the
    caller.

    NOTE on partially filled orders: `quantity` is the order's TOTAL size
    (filled + working), not the residual.  Dhan rejects a modify that takes
    the total below the already-filled quantity.

    ASYNC: offloads via asyncio.to_thread().  Returns the order-ID.
    """
    if price is None and quantity is None and trigger_price is None and order_type is None:
        raise ValueError("modify_order: nothing to change — all fields were None")

    dhan = dhan_auth.get_dhan()

    current = None
    try:
        for o in get_orders():
            if str(o.get("order_id")) == str(order_id):
                current = o
                break
    except Exception as exc:
        logger.warning(f"Dhan modify_order: order book read-back failed: {exc}")

    if current is None and (quantity is None or order_type is None):
        raise RuntimeError(
            f"Dhan modify_order: order {order_id} not found in the order book, "
            f"so the unchanged fields cannot be reconstructed. Supply quantity "
            f"and order_type explicitly, or retry once the order book refreshes."
        )
    current = current or {}

    eff_qty = int(quantity if quantity is not None else current.get("quantity") or 0)
    eff_type_norm = (order_type or current.get("order_type") or "LIMIT").upper()
    eff_type = _DHAN_ORDER_TYPE_OUT.get(eff_type_norm, eff_type_norm)
    eff_price = float(price if price is not None else current.get("price") or 0)
    eff_trigger = float(
        trigger_price if trigger_price is not None else current.get("trigger_price") or 0
    )
    eff_validity = validity or "DAY"

    if eff_qty <= 0:
        raise ValueError(f"Dhan modify_order: refusing to send quantity={eff_qty}")

    # A MARKET modify must not carry a stale limit price.
    if eff_type == "MARKET":
        eff_price = 0

    result = await asyncio.to_thread(
        dhan.modify_order,
        order_id=str(order_id),
        order_type=eff_type,
        leg_name="",              # only meaningful for CO / BO orders
        quantity=eff_qty,
        price=eff_price,
        trigger_price=eff_trigger,
        disclosed_quantity=0,
        validity=eff_validity,
    )

    if isinstance(result, dict) and str(result.get("status", "")).lower() == "failure":
        remarks = result.get("remarks") or result.get("errorMessage") or str(result)
        raise RuntimeError(f"Dhan modify rejected: {remarks}")

    new_id = order_id
    if isinstance(result, dict):
        data = result.get("data")
        if isinstance(data, dict):
            new_id = data.get("orderId") or data.get("order_id") or order_id

    invalidate_orders_cache(reason="modify_order")
    logger.info(
        f"Dhan order modified: {order_id} -> type={eff_type} qty={eff_qty} "
        f"price={eff_price} trigger={eff_trigger} (new_id={new_id})"
    )
    return str(new_id)


async def modify_to_market(
    order_id: str,
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    quantity: int,
    product: str,
    ltp: float = None,
    security_id: str = None,
) -> str:
    """
    TIF fallback: cancel the stale limit order, re-send as market-protection
    LIMIT (or plain MARKET if ltp unavailable).
    ASYNC: both cancel and new placement are offloaded via asyncio.to_thread().
    """
    dhan = dhan_auth.get_dhan()
    # Step 1: cancel stale order.
    # Check the cancel result (as modify_order()/cancel_order() do). If the
    # "stale" order just filled — the race this TIF fallback exists for — the
    # cancel fails, and placing a replacement would double the position. Abort
    # the replacement instead.
    cancel_result = await asyncio.to_thread(dhan.cancel_order, order_id)
    if isinstance(cancel_result, dict) and str(cancel_result.get("status", "")).lower() == "failure":
        remarks = cancel_result.get("remarks") or cancel_result.get("errorMessage") or str(cancel_result)
        logger.error(
            f"Dhan TIF fallback: cancel of stale order {order_id} FAILED "
            f"({remarks}) — refusing to place a replacement order, since the "
            f"original may have just filled. Re-check the order/position "
            f"manually before retrying."
        )
        raise RuntimeError(
            f"Dhan TIF fallback aborted: could not cancel stale order {order_id} "
            f"({remarks}). Not placing a replacement — verify fill status first."
        )

    dhan_exchange = _map_exchange(exchange)
    dhan_product  = _map_product(product)
    sid = dhan_market_data._resolve_security_id(exchange, tradingsymbol, security_id)

    if ltp is not None:
        protection_price = _market_protection_price(ltp, transaction_type)
        result = await asyncio.to_thread(
            dhan.place_order,
            security_id=sid,
            exchange_segment=dhan_exchange,
            transaction_type=transaction_type.upper(),
            quantity=quantity,
            order_type="LIMIT",
            product_type=dhan_product,
            price=protection_price,
        )
        logger.info(f"Dhan TIF fallback: {order_id} → LIMIT protection @ {protection_price}")
    else:
        result = await asyncio.to_thread(
            dhan.place_order,
            security_id=sid,
            exchange_segment=dhan_exchange,
            transaction_type=transaction_type.upper(),
            quantity=quantity,
            order_type="MARKET",
            product_type=dhan_product,
            price=0,
        )
        logger.warning(f"Dhan TIF fallback: {order_id} → plain MARKET (no LTP).")

    # Check the placement result. Dhan can reject (price band, margin, frozen
    # security, ...) with HTTP 200 and no orderId; returning str(None) would
    # look like success to callers (order_actions.convert_to_market,
    # tif_runner.run_tif_job) while the original order is already cancelled and
    # no replacement exists. Raise so their error path alerts the user.
    if isinstance(result, dict):
        data = result.get("data")
        new_id = (data.get("orderId") if isinstance(data, dict) else None) or result.get("orderId")
        if not new_id:
            remarks = result.get("remarks") or result.get("errorMessage") or str(data or result)
            raise RuntimeError(
                f"Dhan TIF fallback: replacement order REJECTED after stale order "
                f"{order_id} was already cancelled ({remarks}). No replacement order "
                f"exists — verify the position manually."
            )
    else:
        new_id = str(result) if result else None
        if not new_id:
            raise RuntimeError(
                f"Dhan TIF fallback: replacement order placement returned no id "
                f"after stale order {order_id} was already cancelled. No "
                f"replacement order exists — verify the position manually."
            )
    return str(new_id)
