"""
dhan_market_data.py — Dhan market-data access: LTP quotes, historical candles,
security-id resolution, and per-symbol "unpriceable" suppression.

Calls into dhan_auth (get_dhan, _log_auth_event) and dhan_quota (REST
success/failure accounting, rest_gate_open, rate-limit and data-API-rejection
checks). The only call back into this module is dhan_quota.reset_rest_backoff,
which clears `_ltp_miss` in place when a fresh token is installed.
"""
import logging
import threading
import time
from typing import Optional

import dhan_instruments
import dhan_auth
import dhan_quota

logger = logging.getLogger("dhan_client")


# Symbols already warned for "parsed price=0"; cleared on the next valid LTP,
# so each condition (e.g. market closed) is reported once, not every poll.
_warned_zero_ltp: set = set()


# ── Per-symbol LTP suppression ───────────────────────────────────────────────
#
# An instrument the feed never ticks makes every LTP path fall back to REST
# every few seconds for a price that never arrives; that quickly earns a 429
# ("may result in the user being blocked"). All REST LTP paths funnel through
# this module, so the suppression lives here where no caller can skip it.
#
# Two tiers, because "no price right now" and "cannot be priced" differ:
#   MISS_TTL           — ordinary miss; do not re-ask for 30 s
#   UNPRICEABLE_AFTER  — still failing after 5 minutes of continuous misses:
#                        a subscription/instrument problem, not a transient.
#                        Back off hard (30 min) and say so ONCE.
_LTP_MISS_TTL_S:        float = 30.0
_LTP_UNPRICEABLE_AFTER: float = 300.0
_LTP_UNPRICEABLE_TTL_S: float = 1800.0

_ltp_miss: dict = {}   # {key: {"since": mono, "until": mono, "count": int, "flagged": bool}}


def _ltp_key(exchange: str, tradingsymbol: str, sid) -> str:
    return f"{sid or ''}|{exchange}:{tradingsymbol}"


def ltp_suppressed(key: str) -> bool:
    rec = _ltp_miss.get(key)
    return bool(rec and time.monotonic() < rec["until"])


def _note_ltp_miss(key: str, label: str, sid=None, seg=None) -> None:
    """Record a failed price lookup and decide how long to stay quiet.

    Skipped while the client is rate-limited or the DATA API is rejecting us
    on entitlement grounds: then no instrument can be priced, the miss says
    nothing about this symbol, and recording it would bench a healthy symbol
    for 30 minutes and mislabel an account problem as an instrument problem.
    """
    if dhan_quota._rate_limit_active("data"):
        logger.debug(f"Dhan: ignoring LTP miss for {label} — client is rate-limited.")
        return
    if dhan_quota.data_api_rejected():
        logger.debug(
            f"Dhan: ignoring LTP miss for {label} — the Dhan DATA API is "
            f"currently rejecting us ({dhan_quota.data_api_reject_detail()})."
        )
        return
    now = time.monotonic()
    rec = _ltp_miss.setdefault(key, {"since": now, "until": 0.0, "count": 0, "flagged": False})
    rec["count"] += 1
    failing_for = now - rec["since"]
    if failing_for >= _LTP_UNPRICEABLE_AFTER:
        rec["until"] = now + _LTP_UNPRICEABLE_TTL_S
        if not rec["flagged"]:
            rec["flagged"] = True
            logger.error(
                f"Dhan: {label} has produced no price via WebSocket OR REST for "
                f"{failing_for/60:.0f} min ({rec['count']} attempts). Treating it as "
                f"UNPRICEABLE and suppressing REST lookups for "
                f"{_LTP_UNPRICEABLE_TTL_S/60:.0f} min. This is an instrument or "
                f"subscription problem, not a transient — polling it harder is how "
                f"rate-limit storms start."
            )
            # security_id + segment are what's needed to answer WHY a symbol
            # cannot be priced (wrong sid, wrong segment, or a Data-API
            # entitlement gap), so they must be in the event.
            dhan_auth._log_auth_event("DHAN_INSTRUMENT_UNPRICEABLE", {
                "instrument":    label,
                "security_id":   str(sid) if sid is not None else None,
                "segment":       seg,
                "attempts":      rec["count"],
                "failing_for_s": round(failing_for),
                "suppressed_s":  _LTP_UNPRICEABLE_TTL_S,
            })
    else:
        rec["until"] = now + _LTP_MISS_TTL_S


def _clear_ltp_miss(key: str) -> None:
    # A real price is proof the DATA bus is serving us, so it also clears any
    # account-level rejection we were holding.
    dhan_quota._clear_data_api_rejected()
    _ltp_miss.pop(key, None)


def unpriceable_instruments() -> list:
    """Currently-suppressed instruments, for diagnostics."""
    now = time.monotonic()
    return [k for k, r in _ltp_miss.items() if r.get("flagged") and now < r["until"]]


def _resolve_security_id(exchange: str, tradingsymbol: str, explicit_id: str = None) -> str:
    """
    Resolve the Dhan security_id for an instrument.

    Priority:
      1. Explicit security_id passed by the caller (trusted, no lookup needed).
      2. Instrument master lookup via dhan_instruments (loaded at startup).
      3. Fallback to the tradingsymbol string. Dhan rejects it, but as a clear
         broker error rather than a silent wrong order; a WARNING is logged so
         the operator knows to fix the instrument master.
    """
    if explicit_id:
        return explicit_id

    dhan_segment = dhan_instruments.exchange_to_segment(exchange)
    sid = dhan_instruments.get_security_id(dhan_segment, tradingsymbol)

    if sid:
        return sid

    logger.warning(
        f"_resolve_security_id: no Dhan security_id found for "
        f"{exchange}:{tradingsymbol} (dhan_segment={dhan_segment}). "
        f"Falling back to tradingsymbol — order will likely be rejected. "
        f"Run POST /api/instruments/dhan/refresh to reload the instrument master."
    )
    return tradingsymbol


def get_security_id_as_token(exchange: str, tradingsymbol: str) -> Optional[int]:
    """
    Returns the Dhan security_id as an integer (used as the instrument_token
    for Dhan trades in the terminal).  Returns None if not found in the
    instrument master so callers can fall back to the Zerodha token.

    Used by main.py execute_trade() when broker == "dhan".
    """
    dhan_segment = dhan_instruments.exchange_to_segment(exchange)
    sid = dhan_instruments.get_security_id(dhan_segment, tradingsymbol)
    if sid:
        try:
            return int(sid)
        except (ValueError, TypeError):
            return None
    return None


# ── Historical OHLC (charts) ──────────────────────────────────────────────────

_DHAN_INTRADAY_INTERVAL = {"5m": "5", "15m": "15", "1h": "60"}


def _zip_dhan_candles(data) -> list:
    """Dhan returns columnar arrays (open/high/low/close/volume/timestamp) -> candles."""
    if not isinstance(data, dict):
        return []
    o = data.get("open") or []
    h = data.get("high") or []
    lo = data.get("low") or []
    c = data.get("close") or []
    v = data.get("volume") or []
    t = data.get("timestamp") or data.get("start_Time") or []
    out = []
    for i in range(min(len(o), len(h), len(lo), len(c), len(t))):
        try:
            ts = int(t[i])
        except (ValueError, TypeError):
            continue
        out.append({
            "time":   ts,
            "open":   float(o[i]),
            "high":   float(h[i]),
            "low":    float(lo[i]),
            "close":  float(c[i]),
            "volume": int(v[i]) if i < len(v) and v[i] is not None else 0,
        })
    return out


# Valid values for the charts APIs' "instrument" field, per Dhan's Annexure
# (https://dhanhq.co/docs/v2/annexure/#instrument). A wrong value (e.g.
# "EQUITY" for an index or F&O contract) is rejected with DH-905 "Missing
# required fields, bad values for parameters", which wastes data-bucket quota
# and silently pushes charts onto the Zerodha fallback.
_DHAN_VALID_INSTRUMENT_TYPES = frozenset({
    "INDEX", "FUTIDX", "OPTIDX", "EQUITY", "FUTSTK", "OPTSTK",
    "FUTCOM", "OPTFUT", "FUTCUR", "OPTCUR",
})


def _resolve_dhan_instrument_type(exchange: str, tradingsymbol: str) -> str:
    """
    Look up the real Dhan instrument type for the charts API's "instrument"
    field. Falls back to "EQUITY" (right for cash equities) when the type
    can't be resolved or isn't in Dhan's Annexure; the fallback is quiet
    (debug, not warning).
    """
    itype = dhan_instruments.get_instrument_type(exchange, tradingsymbol)
    if itype and itype in _DHAN_VALID_INSTRUMENT_TYPES:
        return itype
    if itype:
        logger.debug(
            f"get_historical({exchange}:{tradingsymbol}): unrecognised Dhan "
            f"instrument type {itype!r} from the instrument master -- "
            f"falling back to EQUITY."
        )
    return "EQUITY"


def get_historical(exchange, tradingsymbol, interval, from_dt, to_dt) -> list:
    """Return normalised OHLC candles via the Dhan charts API.

    interval : neutral token. Dhan native intraday = 5m/15m/1h; daily = 1D.
    30m is NOT requested here (the orchestrator resamples 15m -> 30m).
    Returns [] on any failure so the orchestrator can fall back to Zerodha.
    Requires the Dhan Data APIs to be enabled on the account.
    """
    # Data-bucket call (5/sec, 100k/day). Gated so a chart-heavy UI session
    # cannot starve the quote bus that SL/Target evaluation depends on.
    if not dhan_quota.rest_gate_open("data"):
        dhan_quota.note_rest_suppressed()
        return []
    try:
        seg = dhan_instruments.exchange_to_segment(exchange)
        sid = _resolve_security_id(exchange, tradingsymbol)
        if not sid:
            return []
        instrument = _resolve_dhan_instrument_type(exchange, tradingsymbol)
        dhan   = dhan_auth.get_dhan()
        from_s = from_dt.strftime("%Y-%m-%d")
        to_s   = to_dt.strftime("%Y-%m-%d")
        if interval == "1D":
            resp = dhan.dhan_http.post("/charts/historical", {
                "securityId":      str(sid),
                "exchangeSegment": seg,
                "instrument":      instrument,
                "expiryCode":      0,
                "fromDate":        from_s,
                "toDate":          to_s,
            })
        else:
            dhan_int = _DHAN_INTRADAY_INTERVAL.get(interval)
            if not dhan_int:
                return []
            resp = dhan.dhan_http.post("/charts/intraday", {
                "securityId":      str(sid),
                "exchangeSegment": seg,
                "instrument":      instrument,
                "interval":        dhan_int,
                "fromDate":        from_s,
                "toDate":          to_s,
            })
        # Dhan error responses (DH-905 etc.) arrive as a dict with errorCode and
        # no "data"; the code below degrades to [] either way. Log the REQUEST
        # here, because DHAN_HTTP_ERROR only records the response and a failure
        # is undiagnosable without knowing which request caused it.
        if isinstance(resp, dict) and resp.get("errorCode"):
            logger.warning(
                f"Dhan chart request failed: {exchange}:{tradingsymbol} "
                f"(sid={sid}, seg={seg}, instrument={instrument}, "
                f"interval={interval}, {from_s}..{to_s}) — {resp.get('errorCode')} {resp.get('errorMessage')}"
            )
            dhan_auth._log_auth_event("DHAN_CHART_REQUEST_FAILED", {
                "exchange":         exchange,
                "tradingsymbol":    tradingsymbol,
                "security_id":      str(sid),
                "exchange_segment": seg,
                "instrument":       instrument,
                "interval":         interval,
                "from_date":        from_s,
                "to_date":          to_s,
                "error_code":       resp.get("errorCode"),
                "error_message":    resp.get("errorMessage"),
            })

        data = resp.get("data", resp) if isinstance(resp, dict) else {}
        return _zip_dhan_candles(data)
    except Exception as exc:
        logger.warning(f"get_historical({exchange}:{tradingsymbol},{interval}) failed: {exc}")
        return []


# ── Market Data ───────────────────────────────────────────────────────────────
#
# Dhan's documented quota for /marketfeed/{ltp,ohlc,quote}:
#
#     "You can fetch upto 1000 instruments in single API request with rate
#      limit of 1 request per second."
#
# Looping a per-symbol request over N symbols breaches 1/sec by construction.
# Two independent safeguards, because either alone is insufficient:
#   1. get_ltps() sends ONE request for all instruments (it is a batch endpoint);
#   2. this limiter makes the quota unbreachable even if a future caller loops
#      per symbol again. Politeness is not a mechanism; a gate is.
_MARKETFEED_MIN_INTERVAL_S: float = 1.05    # 1/sec + margin for clock jitter
_marketfeed_lock = threading.Lock()
_marketfeed_last_ts: float = 0.0


def _marketfeed_gate(max_wait_s: float = 0.0) -> bool:
    """Claim the next /marketfeed slot. True = go, False = skip this call.

    NON-BLOCKING BY DEFAULT, deliberately: most callers (positions_poller's
    LTP overlay/healer, loops/ltp_poll) run synchronously on the asyncio event
    loop, so a time.sleep() here would stall the whole loop. Shedding beats
    queueing: every LTP path degrades to the last cached price, and under a
    1 req/sec quota load-shedding IS correct. With get_ltps() batching, a 3 s
    poll needs one slot per cycle, so this should rarely refuse.

    Pass max_wait_s > 0 only from a real worker thread that can afford to wait.
    """
    global _marketfeed_last_ts
    if not _marketfeed_lock.acquire(timeout=0.25):
        return False
    try:
        now  = time.monotonic()
        wait = _MARKETFEED_MIN_INTERVAL_S - (now - _marketfeed_last_ts)
        if wait > 0:
            if wait > max_wait_s:
                return False
            time.sleep(wait)
        _marketfeed_last_ts = time.monotonic()
        return True
    finally:
        _marketfeed_lock.release()


def get_ltps(items) -> dict:
    """
    Batch LTP fetch — ONE POST /v2/marketfeed/ltp for every instrument.

    `items`: iterable of (exchange, tradingsymbol, security_id_or_None).
    Returns {"EXCHANGE:SYMBOL": ltp} for instruments that priced successfully.
    Never raises: a batch failure returns {} and reports into the shared
    backoff, like the per-symbol path.

    Request shape  : {"NSE_EQ": [11536], "NSE_FNO": [49081, 49082]}
    Response shape : {"data": {"NSE_EQ": {"11536": {"last_price": 4520}}},
                      "status": "success"}
    """
    out: dict = {}
    by_seg: dict = {}        # {segment: [int sid, ...]}
    sid_to_key: dict = {}    # {(segment, "sid"): "EXCH:SYM"}

    for entry in items or []:
        try:
            exchange, tradingsymbol, security_id = entry
        except Exception:
            continue
        try:
            seg = dhan_instruments.exchange_to_segment(exchange)
            sid = str(security_id) if security_id else _resolve_security_id(
                exchange, tradingsymbol)
            if not seg or not sid:
                continue
            key  = f"{exchange}:{tradingsymbol}"
            # A known-unpriceable instrument must not be re-added to every batch.
            if ltp_suppressed(_ltp_key(exchange, tradingsymbol, sid)):
                continue
            by_seg.setdefault(seg, []).append(int(sid))
            sid_to_key[(seg, str(int(sid)))] = key
        except Exception:
            continue

    if not by_seg:
        return out
    if not dhan_quota.rest_gate_open("data"):
        dhan_quota.note_rest_suppressed()
        return out
    if not _marketfeed_gate():
        dhan_quota.note_rest_suppressed()
        return out

    try:
        dhan = dhan_auth.get_dhan()
        resp = dhan.dhan_http.post("/marketfeed/ltp", by_seg)
        data = resp.get("data", {}) if isinstance(resp, dict) else {}
        if not isinstance(data, dict):
            data = {}
        # Double-wrapped envelope (see get_ltp): unwrap once more only when none
        # of the requested segments are top-level keys, so a single-level
        # response is left untouched.
        if not any(s in data for s in by_seg) and isinstance(data.get("data"), dict):
            data = data["data"]

        for seg, seg_data in data.items():
            if not isinstance(seg_data, dict):
                continue
            for sid, payload in seg_data.items():
                if not isinstance(payload, dict):
                    continue
                price = (payload.get("last_price") or payload.get("LTP")
                         or payload.get("ltp") or payload.get("lastTradedPrice"))
                key = sid_to_key.get((seg, str(sid)))
                if key and price:
                    out[key] = float(price)

        # ── Transport health vs instrument health ───────────────────────────
        # Dhan answers HTTP 200 with a valid envelope for an instrument it has
        # no quote for, so an empty `out` is NOT a REST failure. Counting it as
        # one lets a single unpriceable symbol raise DHAN_REST_DEGRADED against
        # a healthy API and grow the shared backoff the auth watchdog relies on.
        # "This symbol has no quote" and "Dhan is rejecting our calls" are
        # different facts and must not share a counter.
        _status_ok = (isinstance(resp, dict)
                      and str(resp.get("status", "")).lower() == "success")

        if dhan_quota._is_rate_limited(resp):
            dhan_quota.note_rate_limited("marketfeed_ltp", resp)
        elif out or _status_ok:
            # The transport demonstrably works — it answered. Per-symbol gaps are
            # recorded below as LTP misses, which is the mechanism built for them.
            dhan_quota.note_rest_success("marketfeed_ltp")
        else:
            dhan_quota.note_rest_failure("marketfeed_ltp",
                              resp.get("remarks") if isinstance(resp, dict) else resp)

        if out:
            # Populate the SAME cache the WebSocket feed writes to, so one batch
            # call serves the poller, the healer and the broadcaster; otherwise
            # each would fall through to its own get_ltp() and hit the 1/sec gate.
            # dhan_ltp_ts holds time.monotonic() stamps — never mix in time.time().
            try:
                import app_state as _as
                _now = time.monotonic()
                for (seg, sid), key in sid_to_key.items():
                    if key in out:
                        _as.dhan_ltp_by_sid[int(sid)] = out[key]
                        _as.dhan_ltp_ts[int(sid)]     = _now
            except Exception as _cexc:
                logger.debug(f"Dhan get_ltps: tick-cache update skipped — {_cexc}")
            # Clear with the SAME key _note_ltp_miss() writes, INCLUDING the
            # security_id. A mismatched key means a success never clears its
            # miss record, `since` keeps ageing, and an intermittently-missing
            # symbol eventually gets benched as UNPRICEABLE while pricing fine.
            for (seg, sid), key in sid_to_key.items():
                if key not in out:
                    continue
                try:
                    exch, sym = key.split(":", 1)
                    _warned_zero_ltp.discard(key)
                    _clear_ltp_miss(_ltp_key(exch, sym, sid))
                except Exception:
                    pass

        # Anything we asked for but did not get back is a genuine per-symbol miss.
        for (seg, sid), key in sid_to_key.items():
            if key in out:
                continue
            try:
                exch, sym = key.split(":", 1)
                _note_ltp_miss(_ltp_key(exch, sym, sid), key, sid=sid, seg=seg)
            except Exception:
                pass
    except Exception as exc:
        logger.warning(f"Dhan get_ltps batch failed: {exc}")
        dhan_quota.note_rest_failure("marketfeed_ltp", exc)
    return out


def get_ltp(exchange: str, tradingsymbol: str, security_id: str = None) -> float:
    """
    Returns the Last Traded Price for a symbol via Dhan quote/LTP API.
    Uses the instrument master to resolve security_id, then calls
    dhan.get_ltp() (a REST call, not WebSocket).

    Prefer app_state.dhan_ltp_by_sid (Dhan's WS-tick cache, keyed by Dhan
    security_id) for monitored symbols; this is a best-effort fallback. Never
    read app_state.latest_ticks here: it is Zerodha-only (broker isolation).
    """
    global _warned_zero_ltp

    dhan     = dhan_auth.get_dhan()
    seg      = dhan_instruments.exchange_to_segment(exchange)
    # Prefer an explicit security_id (the position's own Dhan id): weekly and
    # monthly options can share a month-granular symbol, so symbol resolution
    # can return the WRONG (monthly) contract.
    sid      = str(security_id) if security_id else _resolve_security_id(exchange, tradingsymbol)

    # Per-symbol suppression (see _note_ltp_miss) is checked BEFORE the shared
    # gate, so a known-unpriceable symbol never consumes a gate slot.
    _key = _ltp_key(exchange, tradingsymbol, sid)
    if ltp_suppressed(_key):
        dhan_quota.note_rest_suppressed()
        raise RuntimeError(
            f"Dhan get_ltp: {exchange}:{tradingsymbol} is suppressed after repeated "
            f"empty responses — using the last known price instead."
        )

    # Dhan LTP endpoint: POST /v2/marketfeed/ltp
    # Response shape: {"status":"success","data":{"NSE_EQ":{"<sid>":{"last_price":1338.5,...}}}}
    # seg_data is a dict KEYED by security_id — must iterate .values() to find the price.
    # Respect the shared REST backoff: this is polled every few seconds, so an
    # ungated caller becomes a call storm during an outage.
    if not dhan_quota.rest_gate_open("data"):
        dhan_quota.note_rest_suppressed()
        return 0.0
    # Same 1/sec gate as the batch path; skip rather than queue.
    if not _marketfeed_gate():
        dhan_quota.note_rest_suppressed()
        return 0.0
    try:
        resp = dhan.dhan_http.post("/marketfeed/ltp", {seg: [int(sid)]})
        data = resp.get("data", {}) if isinstance(resp, dict) else {}
        # Dhan returns `data` as a STRING in failure/empty envelopes (market
        # closed, Data API not subscribed, rate limited). Normalise to {} so we
        # reach the graceful "price=0" path instead of crashing on .get().
        if not isinstance(data, dict):
            if isinstance(resp, dict):
                _dhan_msg = resp.get("remarks") or resp.get("message") or data
                logger.debug(
                    f"Dhan get_ltp: non-dict data for {exchange}:{tradingsymbol} "
                    f"(status={resp.get('status')!r}) — {_dhan_msg!r}"
                )
            data = {}
        # Dhan/the SDK sometimes double-wraps the payload: resp["data"] is itself
        # {"data": {seg: {...}}, "status": "success"}. Without unwrapping, a real
        # price is discarded as "price=0". Unwrap once more only when the
        # segment key is missing and a nested "data" dict exists, so the
        # single-level shape (also returned) keeps working.
        if seg not in data and isinstance(data.get("data"), dict):
            data = data["data"]
        seg_data = data.get(seg, {})

        ltp_val = None
        if isinstance(seg_data, dict):
            # Typical shape: {"1333": {"last_price": 1338.50, "security_id": "1333"}}
            for item in seg_data.values():
                if isinstance(item, dict):
                    ltp_val = (item.get("last_price") or item.get("LTP") or
                               item.get("ltp") or item.get("lastTradedPrice"))
                    if ltp_val:
                        break
            if not ltp_val:
                # Flat dict fallback (older SDK versions)
                ltp_val = seg_data.get("last_price") or seg_data.get("LTP")
        elif isinstance(seg_data, list):
            # Defensive: some response shapes return a list whose items are not
            # dicts (e.g. strings) — skip those instead of crashing on .get().
            for item in seg_data:
                if isinstance(item, dict):
                    ltp_val = (item.get("last_price") or item.get("LTP") or item.get("ltp"))
                    if ltp_val:
                        break

        if ltp_val:
            # Re-arm the zero-price warning and clear any miss record.
            _warned_zero_ltp.discard(f"{exchange}:{tradingsymbol}")
            _clear_ltp_miss(_key)
            dhan_quota.note_rest_success("marketfeed_ltp")
            return float(ltp_val)

        # ── Report the failure to the shared backoff ──────────────────────
        # A caller that checks rest_gate_open() must also report outcomes, or
        # the gate can never close however hard Dhan pushes back (429 storm).
        _note_ltp_miss(_key, f"{exchange}:{tradingsymbol}", sid=sid, seg=seg)
        # Transport-vs-instrument distinction, as in get_ltps(): a 2xx with no
        # price is not a REST failure.
        if dhan_quota._is_rate_limited(resp):
            dhan_quota.note_rate_limited("marketfeed_ltp", resp)
        elif isinstance(resp, dict) and str(resp.get("status", "")).lower() == "success":
            dhan_quota.note_rest_success("marketfeed_ltp")
        else:
            dhan_quota.note_rest_failure("marketfeed_ltp",
                              resp.get("remarks") if isinstance(resp, dict) else resp)

        # Price 0/None (typically market closed: empty seg_data) — warn once
        # per symbol, not on every poll.
        warn_key = f"{exchange}:{tradingsymbol}"
        if warn_key not in _warned_zero_ltp:
            _warned_zero_ltp.add(warn_key)
            logger.warning(
                f"Dhan get_ltp: parsed price=0 for {exchange}:{tradingsymbol}; "
                f"seg={seg!r} sid={sid!r} seg_data={seg_data!r} raw_resp={resp!r} "
                f"[further warnings for this symbol suppressed until a valid price is received]"
            )
    except Exception as exc:
        logger.warning(f"Dhan get_ltp({exchange}:{tradingsymbol}) failed: {exc}")
        _note_ltp_miss(_key, f"{exchange}:{tradingsymbol}", sid=sid, seg=seg)
        dhan_quota.note_rest_failure("marketfeed_ltp", exc)

    raise RuntimeError(
        f"Dhan get_ltp: could not fetch LTP for {exchange}:{tradingsymbol}. "
        "Use app_state.dhan_ltp_by_sid cache for monitored symbols."
    )
