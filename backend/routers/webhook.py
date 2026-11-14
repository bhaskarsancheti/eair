"""
routers/webhook.py — Webhook receiver for external trading signals.

Accepts POST /api/webhook/signal from TradingView or any signal source that
can send an HTTP POST with a JSON body.

Security
────────
Every request must carry the header:
    X-Webhook-Token: <value matching WEBHOOK_SECRET in .env>

(or a "secret" body field if WEBHOOK_ALLOW_BODY_SECRET is on). If
WEBHOOK_SECRET is blank the endpoint returns 403, so an exposed port never
accepts unauthenticated signals.

Also (0 disables either): a per-IP sliding-window rate limit
(WEBHOOK_RATE_LIMIT / WEBHOOK_RATE_WINDOW_SECS, default 30/60 s), and an
idempotency window (WEBHOOK_IDEMPOTENCY_TTL_SECS, default 30 s): senders
retry timeouts/5xx with an identical body, and a duplicate gets the first
call's response instead of placing a second real order.

TradingView Pine Script alert message (JSON format):
────────────────────────────────────────────────────
{
  "symbol":      "RELIANCE",
  "exchange":    "NSE",
  "direction":   "BUY",
  "quantity":    10,
  "entry_price": 2450.0,
  "sl_price":    2400.0,
  "target_price": 2550.0,
  "product":     "CNC",
  "broker":      "zerodha",
  "note":        "TV breakout signal"
}

All fields except symbol, direction and quantity are optional.
entry_price omitted → immediate MARKET order; given → WAITING_ENTRY trigger
                      (ABOVE for BUY, BELOW for SELL).
sl_price omitted    → No stop-loss (use with caution).
target_price omitted → No target.
product omitted     → defaults to active broker default ("CNC").
broker omitted      → uses currently active broker.
"""
import hashlib
import logging
import time

from fastapi import APIRouter, HTTPException, Request

import app_state
from broadcaster import broadcast_log
from config import settings
from database import log_event

router = APIRouter()
logger = logging.getLogger("routers.webhook")


# ── Rate limiter ────────────────────────────────────────────────────────────
# In-memory sliding window { client_ip: [timestamp, ...] }, like auth.py's
# login limiter: resets on restart, bounded sweep under a scan.
_webhook_attempts: dict = {}


def _check_webhook_rate_limit(client_ip: str) -> bool:
    """Return True if the IP is within budget, False if it should be rejected."""
    limit = settings.WEBHOOK_RATE_LIMIT
    if limit <= 0:
        return True  # rate limiting disabled
    window = settings.WEBHOOK_RATE_WINDOW_SECS
    now = time.time()
    window_start = now - window
    if len(_webhook_attempts) > 500:
        stale = [ip for ip, ts_list in _webhook_attempts.items()
                 if not any(t > window_start for t in ts_list)]
        for ip in stale:
            del _webhook_attempts[ip]
    attempts = [t for t in _webhook_attempts.get(client_ip, []) if t > window_start]
    attempts.append(now)
    _webhook_attempts[client_ip] = attempts
    return len(attempts) <= limit


# ── Idempotency cache ───────────────────────────────────────────────────────
# { body_sha256: (expiry_timestamp, cached_response_dict) } — see module docstring.
_webhook_seen: dict = {}


def _idempotency_lookup(body_hash: str):
    """Return the cached response dict if body_hash was seen within the TTL,
    pruning expired entries as a side effect. None on a fresh hash."""
    ttl = settings.WEBHOOK_IDEMPOTENCY_TTL_SECS
    if ttl <= 0:
        return None
    now = time.time()
    if len(_webhook_seen) > 500:
        for h in [h for h, (exp, _r) in _webhook_seen.items() if exp <= now]:
            del _webhook_seen[h]
    entry = _webhook_seen.get(body_hash)
    if entry and entry[0] > now:
        return entry[1]
    return None


def _idempotency_store(body_hash: str, response: dict) -> None:
    ttl = settings.WEBHOOK_IDEMPOTENCY_TTL_SECS
    if ttl <= 0:
        return
    _webhook_seen[body_hash] = (time.time() + ttl, response)


_IN_FLIGHT = {"status": "in_flight"}


def _body_secret(raw_body: bytes) -> str:
    """`secret` field from a JSON body, or "" (never raises)."""
    try:
        import json as _json
        obj = _json.loads(raw_body or b"{}")
        val = obj.get("secret") if isinstance(obj, dict) else None
        return str(val).strip() if val is not None else ""
    except Exception:
        return ""


def _auth(request: Request, raw_body: bytes = b"") -> None:
    """Raise 403 if the webhook secret is missing or wrong.

    The X-Webhook-Token header always works. TradingView alerts cannot set
    custom headers, so when WEBHOOK_ALLOW_BODY_SECRET is on (default OFF) a
    `"secret"` body field is accepted instead. Same constant-time compare;
    the header wins when both are present.
    """
    expected = (settings.WEBHOOK_SECRET or "").strip()
    if not expected:
        raise HTTPException(
            status_code=403,
            detail="Webhook endpoint is disabled — set WEBHOOK_SECRET in .env",
        )
    import hmac as _hmac
    provided = request.headers.get("X-Webhook-Token", "").strip()
    if not provided and getattr(settings, "WEBHOOK_ALLOW_BODY_SECRET", False):
        provided = _body_secret(raw_body)
    if not provided or not _hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=403,
            detail="Invalid or missing X-Webhook-Token header",
        )


@router.post("/api/webhook/signal")
async def receive_signal(request: Request):
    """
    Receive an external trading signal and create a terminal trade.

    Returns the trade_ref and id of the newly created trade.
    All errors (missing fields, circuit breaker, market hours) are returned
    as structured JSON with a non-2xx status code so the signal sender can
    detect failures.
    """
    if not getattr(settings, "AUTOMATION_ENABLED", False):
        raise HTTPException(
            403,
            "Webhook signals are an automated order feature, which is turned off. "
            "Turn on 'Automated order features' in Settings → Risk limits.",
        )
    # Rate limit BEFORE auth, so failed token guesses are throttled too.
    client_ip = request.client.host if request.client else "unknown"
    if not _check_webhook_rate_limit(client_ip):
        raise HTTPException(
            429,
            f"Webhook rate limit exceeded ({settings.WEBHOOK_RATE_LIMIT} requests / "
            f"{settings.WEBHOOK_RATE_WINDOW_SECS}s). Raise WEBHOOK_RATE_LIMIT in .env "
            f"if this source legitimately sends signals faster than that.",
        )

    raw_body = await request.body()
    _auth(request, raw_body)
    body_hash = hashlib.sha256(raw_body).hexdigest()
    _cached = _idempotency_lookup(body_hash)
    if _cached is not None:
        if _cached is _IN_FLIGHT or _cached.get("status") == "in_flight":
            # The first copy of this signal is still being placed: 409, never
            # a duplicate order.
            logger.warning(f"[Webhook] Duplicate signal while first is in flight "
                           f"(body hash={body_hash[:12]}…) — rejected, no order placed")
            raise HTTPException(409, "Identical signal is already being processed — not placed twice")
        if _cached.get("status") == "failed":
            raise HTTPException(
                409,
                f"An identical signal failed moments ago ({_cached.get('detail')}). "
                f"Not retried automatically — check the broker before resending.",
            )
        logger.info(f"[Webhook] Duplicate signal (body hash={body_hash[:12]}…) — returning cached response, no new trade created")
        return {**_cached, "status": "duplicate_ignored"}

    # Claim this body BEFORE any await: with no await between lookup and
    # store, the check-and-set is atomic on the single event loop. Released on
    # pre-broker validation failures.
    _idempotency_store(body_hash, _IN_FLIGHT)
    try:
        return await _process_signal(raw_body, body_hash)
    except _PreBrokerReject:
        _webhook_seen.pop(body_hash, None)
        raise
    finally:
        if _webhook_seen.get(body_hash, (0, None))[1] is _IN_FLIGHT:
            # Should not happen (every exit path replaces the marker), but a
            # marker must never outlive its request for the whole TTL.
            _webhook_seen.pop(body_hash, None)


class _PreBrokerReject(HTTPException):
    """A validation failure raised before any broker call was attempted."""


async def _process_signal(raw_body: bytes, body_hash: str) -> dict:
    try:
        import json as _json
        payload = _json.loads(raw_body)
    except Exception:
        raise _PreBrokerReject(400, "Request body must be valid JSON")
    if isinstance(payload, dict):
        payload.pop("secret", None)   # never log or forward the shared secret

    # ── Field extraction ──────────────────────────────────────────────────────
    symbol   = (payload.get("symbol") or "").strip().upper()
    exchange = (payload.get("exchange") or "NSE").strip().upper()
    direction = (payload.get("direction") or "").strip().upper()
    quantity  = payload.get("quantity")
    note      = payload.get("note") or "Webhook signal"

    if not symbol:
        raise _PreBrokerReject(400, "symbol is required")
    if direction not in ("BUY", "SELL"):
        raise _PreBrokerReject(400, "direction must be BUY or SELL")
    try:
        quantity = int(quantity)
        if quantity <= 0:
            raise ValueError
    except (TypeError, ValueError):
        raise _PreBrokerReject(400, "quantity must be a positive integer")

    entry_price  = payload.get("entry_price")
    sl_price     = payload.get("sl_price")
    target_price = payload.get("target_price")
    product      = (payload.get("product") or "CNC").strip().upper()
    broker_name  = (payload.get("broker") or app_state.active_broker_name or "zerodha").lower()

    if entry_price is not None:
        try:
            entry_price = float(entry_price)
        except (TypeError, ValueError):
            raise _PreBrokerReject(400, "entry_price must be a number")
    if sl_price is not None:
        try:
            sl_price = float(sl_price)
        except (TypeError, ValueError):
            raise _PreBrokerReject(400, "sl_price must be a number")
    if target_price is not None:
        try:
            target_price = float(target_price)
        except (TypeError, ValueError):
            raise _PreBrokerReject(400, "target_price must be a number")

    # ── Circuit breaker gate ──────────────────────────────────────────────────
    if direction == "BUY" and app_state.circuit_breaker_tripped:
        raise _PreBrokerReject(
            409,
            "Circuit breaker is tripped — new entries are blocked. "
            "Reset via POST /api/risk/circuit-breaker/reset",
        )

    # ── Build the ExecuteTradeRequest and delegate to the existing endpoint ───
    # Import here to avoid circular imports at module level.
    from routers.trades import execute_trade, ExecuteTradeRequest

    # Use the model's real field names (`price`, `trigger_direction`):
    # ExecuteTradeRequest silently ignores unknown kwargs, so a wrong name
    # would turn every priced signal into a MARKET order. trigger_direction
    # must be ABOVE/BELOW/EXACT or None.
    req = ExecuteTradeRequest(
        tradingsymbol     = symbol,
        exchange          = exchange,
        direction         = direction,
        quantity          = quantity,
        product           = product,
        price             = entry_price,      # None → MARKET
        sl_price          = sl_price,
        target_price      = target_price,
        broker            = broker_name,
        trigger_direction = None if entry_price is None else (
            "ABOVE" if direction == "BUY" else "BELOW"
        ),
    )

    logger.info(
        f"[Webhook] Signal received: {direction} {quantity} {symbol} "
        f"entry={entry_price} sl={sl_price} target={target_price} broker={broker_name}"
    )

    try:
        result = await execute_trade(req)
    except Exception as exc:
        # The broker MAY have been called: cache the failure for the full TTL
        # so a retry can't place a second real order; a human checks the broker.
        status = exc.status_code if isinstance(exc, HTTPException) else 500
        detail = exc.detail if isinstance(exc, HTTPException) else f"Trade creation failed: {exc}"
        logger.error(f"[Webhook] execute_trade failed ({status}): {detail}")
        _idempotency_store(body_hash, {"status": "failed", "http_status": status, "detail": detail})
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(500, "Trade creation failed — check the broker before resending")

    log_event(
        result.get("id"),
        "WEBHOOK_SIGNAL_RECEIVED",
        {
            "symbol":      symbol,
            "direction":   direction,
            "quantity":    quantity,
            "entry_price": entry_price,
            "sl_price":    sl_price,
            "target_price": target_price,
            "broker":      broker_name,
            "note":        note,
        },
    )
    await broadcast_log(
        "WEBHOOK_SIGNAL",
        f"Webhook signal → {direction} {quantity} {symbol} "
        f"(entry={entry_price or 'MARKET'}, sl={sl_price}, target={target_price})",
        level="INFO",
        trade_id=result.get("id"),
    )

    _response = {
        "status":    "accepted",
        "trade_ref": result.get("trade_ref"),
        "trade_id":  result.get("id"),
        "symbol":    symbol,
        "direction": direction,
        "quantity":  quantity,
        "note":      note,
    }
    _idempotency_store(body_hash, _response)
    return _response
