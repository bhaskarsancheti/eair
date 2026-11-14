"""
dhan_quota.py — Dhan REST backpressure, quota ledger, rate-limit detection,
data-plan/entitlement checks, and HTTP-layer diagnostics.

Owns the REST gate (rest_gate_open/note_rest_success/note_rest_failure), the
per-call failure streaks, the quota-usage ledger, 429 rate-limit tracking, the
Data-API entitlement/rejection state, and the requests-level HTTP diagnostics
hook.

Circular imports: dhan_quota <-> dhan_auth and dhan_quota <-> dhan_orders call
each other, so they import each other by module only (never
`from dhan_quota import x`). reset_rest_backoff also clears
dhan_market_data's `_ltp_miss` cache in place (`.clear()`, not a rebind).
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time

from config import settings
import dhan_auth
import dhan_market_data
import dhan_orders

logger = logging.getLogger("dhan_client")

# note_rate_limited / note_rest_success / note_rest_failure do read-modify-write
# on the shared _rate_limited_until / _consecutive_rate_limit_hits /
# _rest_blocked_until dicts from several worker threads at once. The GIL does
# not make that atomic: concurrent calls could lose an escalation step or land
# writes out of order and REGRESS the backoff deadline. A plain threading.Lock
# (callers are worker threads, not the event loop) serializes them.
_rate_limit_lock = threading.Lock()



# ── Dhan REST health: backpressure, throttling, diagnostics ───────────────────
#
# Without backpressure, a failing Dhan REST API gets hammered harder exactly
# when it is refusing us (and response caches written only on success never
# suppress anything during an outage). Three deliberately independent
# mechanisms:
#   1. per-endpoint ATTEMPT throttle — one network call per TTL, whatever the
#      outcome;
#   2. a global failure-streak BACKOFF — after repeated failures, stop calling
#      Dhan altogether for a growing interval;
#   3. HTTP-level DIAGNOSTICS — record the real status code, URL and body, which
#      the SDK throws away. 401 vs 429 vs 400 is what tells auth, rate-limit and
#      malformed request apart.
#
# Auth calls are deliberately NOT gated: login must always be possible, and a
# fresh token resets the backoff (a new token plausibly resets a per-token quota).

_REST_BACKOFF_BASE_S: float = 1.0
_REST_BACKOFF_MAX_S:  float = 60.0
_REST_DEGRADED_AT:    int   = 8      # consecutive failures before we alert
_rest_fail_streak:    int   = 0
_rest_degraded:       bool  = False
_rest_suppressed:     int   = 0      # calls skipped while backed off (for logging)

# ── Per-endpoint failure streaks ─────────────────────────────────────────────
#
# The shared _rest_fail_streak drives BACKPRESSURE (any endpoint failing is a
# reason to ease off). It is wrong for ALERTING, because any success resets it:
# a healthy LTP call could zero it while /v2/positions fails continuously. So
# endpoints keep their own streaks, which the degraded alert and the
# sustained-rejection heal read.
_call_fail_streak: dict = {}   # {call: consecutive failures}
_call_fail_since:  dict = {}   # {call: monotonic ts of the first failure in the streak}
_call_degraded:    set  = set()   # calls we have already announced


def call_fail_streak(call: str) -> int:
    return _call_fail_streak.get(call, 0)


def call_failing_for(call: str) -> float:
    """Seconds the current failure streak for `call` has lasted (0.0 if healthy)."""
    since = _call_fail_since.get(call)
    return (time.monotonic() - since) if since else 0.0


# ── Quota families ───────────────────────────────────────────────────────────
#
# Dhan meters these INDEPENDENTLY. A price-feed quota breach must never blind
# the position book (a single shared brake once made a live position vanish
# from the Positions tab while only marketfeed was rate-limited).
#
#   data     — /v2/marketfeed/*, /v2/charts/*, /v2/optionchain
#              PAID subscription, tight quota; the bus that gets rate-limited.
#   trading  — /v2/orders, /v2/positions, /v2/holdings, /v2/fundlimit,
#              /v2/trades. Free and lenient.
#
# Backpressure MAGNITUDE stays shared (_rest_fail_streak: any endpoint failing
# is evidence about Dhan's overall health). Backpressure APPLICATION is per
# family, so one family's penalty can never gate the other.
_FAMILIES = ("data", "trading")

_rest_blocked_until: dict = {"data": 0.0, "trading": 0.0}   # time.monotonic()


# ── Dhan's PUBLISHED quota buckets ───────────────────────────────────────────
#
# Dhan publishes four rate-limit buckets; the order bucket has HOURLY and
# DAILY caps:
#
#     bucket        per-sec  per-min  per-hour  per-day
#     order            10      250      1000      7000
#     quote             1        -         -         -
#     data              5        -         -    100000
#     non_trading      20        -         -         -
#
#     https://docs.dhanhq.co/api/v2/guides/rate-limits
#
# The hour/day counters live SERVER-SIDE against the client id (shared by every
# app on the account) and do NOT reset when this process restarts. A 429 /
# DH-904 seconds after a cold start is therefore an hour/day bucket, not a
# per-second burst and not a token problem.
_QUOTA_LIMITS = {
    "order":       {"sec": 10, "min": 250, "hour": 1000, "day": 7000},
    "quote":       {"sec": 1},
    "data":        {"sec": 5,  "day": 100000},
    "non_trading": {"sec": 20},
}

# First match wins — order matters. Checked against the label _url_to_call()
# derives from the request URL.
_BUCKET_MARKERS = (
    ("marketfeed",  "quote"),
    ("ohlc",        "quote"),
    ("quote",       "quote"),
    ("chart",       "data"),
    ("historical",  "data"),
    ("intraday",    "data"),
    ("optionchain", "data"),
    ("order",       "order"),   # orders, order_list, super/forever orders
    ("trade",       "order"),   # /v2/trades/ — the TRADE BOOK is an Order API
                                # (it has been rejected with DH-904)
)


def _quota_bucket(call) -> str:
    """Map an endpoint label to the Dhan quota bucket that meters it.

    Unrecognised endpoints deliberately fall to 'non_trading' (uncapped):
    guessing 'order' would invent an hourly ceiling and throttle correct
    behaviour. Unknown calls are still COUNTED, just not ceiling-checked.
    """
    c = str(call or "").lower()
    for marker, bucket in _BUCKET_MARKERS:
        if marker in c:
            return bucket
    return "non_trading"


# The brake works in two families; Dhan meters in four buckets. One is derived
# from the other so there is exactly one classification of record.
_BUCKET_TO_FAMILY = {"quote": "data", "data": "data",
                     "order": "trading", "non_trading": "trading"}


def _call_family(call) -> str:
    """Map an endpoint label ('marketfeed_ltp', 'positions') to its brake family.

    Defaults to 'trading' for anything unrecognised: mislabelling a data call
    as trading costs an unnecessary pause on the lenient bus, while the reverse
    would let a paid-quota storm run free.
    """
    return _BUCKET_TO_FAMILY[_quota_bucket(call)]


def rest_gate_open(family: str = "trading") -> bool:
    """False while this family's Dhan REST brake is on — do not touch the network.

    Callers must name their family. The default is 'trading' so an un-updated
    caller errs toward the bus that is cheap to pause, never the reverse.
    """
    return time.monotonic() >= _rest_blocked_until.get(family, 0.0)


def rest_backoff_remaining(family: str = "trading") -> float:
    return max(0.0, _rest_blocked_until.get(family, 0.0) - time.monotonic())


def note_rest_success(call: str = None) -> None:
    """A Dhan REST call succeeded — clear the backoff immediately.

    `call` clears that endpoint's own streak and unblocks ONLY its quota family
    (/v2/positions answering says nothing about the marketfeed quota). Passing
    nothing clears both families but leaves every per-endpoint streak intact,
    so one endpoint's health can never vouch for another's.
    """
    global _rest_fail_streak, _rest_degraded, _rest_suppressed
    if call:
        _call_fail_streak.pop(call, None)
        _call_fail_since.pop(call, None)
        if call in _call_degraded:
            _call_degraded.discard(call)
            dhan_auth._log_auth_event("DHAN_REST_RECOVERED", {"call": call})
            try:
                import asyncio as _a, telegram_alerts as _ta
                _a.get_running_loop().create_task(_ta.alert_dhan_rest_recovered())
            except Exception:
                pass
    if _rest_fail_streak or _rest_suppressed:
        logger.info(
            f"Dhan REST recovered after {_rest_fail_streak} consecutive failure(s) "
            f"({_rest_suppressed} call(s) suppressed while backed off)."
        )
    was_degraded = _rest_degraded
    _rest_fail_streak   = 0
    # A 429 is a quota verdict for the whole FAMILY: one endpoint answering
    # does not refill it. Never unblock below the rate-limit floor, or a single
    # lucky success reopens the flood. Locked: see _rate_limit_lock.
    with _rate_limit_lock:
        for _f in ((_call_family(call),) if call else _FAMILIES):
            _rest_blocked_until[_f] = (_rate_limited_until[_f]
                                       if _rate_limit_active(_f) else 0.0)
            # Only a GENUINE recovery (the rate-limit floor itself has lifted)
            # resets the consecutive-hit counter; a success inside a still-active
            # window must not erase the escalation.
            if not _rate_limit_active(_f):
                _consecutive_rate_limit_hits[_f] = 0
                # Also reset re-alert bookkeeping, so the next storm starts its
                # own clean re-alert cadence.
                _last_rate_limit_alert_ts.pop(_f, None)
                _rate_limit_streak_started_ts.pop(_f, None)
    _rest_degraded      = False
    _rest_suppressed    = 0
    if was_degraded:
        dhan_auth._log_auth_event("DHAN_REST_RECOVERED", {})
        try:
            import asyncio as _a, telegram_alerts as _ta
            _a.get_running_loop().create_task(_ta.alert_dhan_rest_recovered())
        except Exception:
            pass


def note_rest_failure(call: str, detail=None) -> None:
    """
    A Dhan REST call failed. Grow the backoff so we stop hammering an API that is
    already refusing us.
    """
    global _rest_fail_streak, _rest_degraded
    now = time.monotonic()
    fam = _call_family(call)
    _rest_fail_streak += 1
    # Per-endpoint bookkeeping — see the _call_fail_streak comment above.
    _call_fail_streak[call] = _call_fail_streak.get(call, 0) + 1
    _call_fail_since.setdefault(call, now)
    wait = min(_REST_BACKOFF_BASE_S * (2 ** (_rest_fail_streak - 1)), _REST_BACKOFF_MAX_S)
    # max(), not assignment: note_rate_limited() may have just set a 300 s
    # pause for this same failing call, and a plain assignment would cut it to
    # a couple of seconds. Locked, since max() is still read-then-write.
    with _rate_limit_lock:
        _rest_blocked_until[fam] = max(_rest_blocked_until[fam], now + wait)
    logger.warning(
        f"Dhan REST failure #{_rest_fail_streak} on {call} "
        f"(#{_call_fail_streak[call]} for this endpoint) — pausing Dhan "
        f"{fam.upper()} REST calls for {wait:.0f}s. The other family is "
        f"unaffected (Dhan meters them as separate quotas)."
    )
    # Degraded is announced PER ENDPOINT (see _call_fail_streak).
    if _call_fail_streak[call] == _REST_DEGRADED_AT and call not in _call_degraded:
        _call_degraded.add(call)
        _rest_degraded = True
        dhan_auth._log_auth_event("DHAN_REST_DEGRADED", {
            "consecutive_failures": _call_fail_streak[call],
            "call":                 call,
            "family":               fam,
            "backoff_s":            round(wait, 1),
            "detail":               str(detail)[:200] if detail is not None else None,
        })
        try:
            import asyncio as _a, telegram_alerts as _ta
            _a.get_running_loop().create_task(
                _ta.alert_dhan_rest_degraded(_call_fail_streak[call],
                                             str(detail)[:180] if detail else "")
            )
        except Exception:
            pass

    # A rejection that persists is different in kind from one that repeats —
    # see _maybe_heal_sustained_rejection().
    dhan_auth._maybe_heal_sustained_rejection(call, detail)


def note_rest_suppressed() -> None:
    global _rest_suppressed
    _rest_suppressed += 1


# ── Rate-limit (HTTP 429 / Dhan code 805) ─────────────────────────────────────
#
# Dhan's 805: "Too many requests. Further requests may result in the user being
# blocked." Every caller that checks the gate must also report failures here,
# or the gate never closes.
#
# A 429 is treated more harshly than an ordinary failure: it says "you will be
# blocked if you continue", so it jumps straight to the top of the ladder.
_RATE_LIMIT_BACKOFF_S: float = 300.0    # hard pause after a confirmed 429/805
_RATE_LIMIT_BACKOFF_MAX_S: float = 3600.0  # escalation ceiling
_rate_limited_until:   dict  = {"data": 0.0, "trading": 0.0}
_rate_limit_hits:      int   = 0
_last_rate_limit_alert_ts:     dict = {}  # {family: monotonic ts of last Telegram}
_rate_limit_streak_started_ts: dict = {}  # {family: monotonic ts current unbroken streak began}
_RATE_LIMIT_REALERT_S: float = 1800.0   # re-nag every 30 min while still blocked
# Consecutive 429s on the SAME family with no genuine recovery in between.
# Drives an escalating pause (300s, 600s, 1200s, ... capped) instead of a flat
# 300s forever when the wall isn't clearing (e.g. a Dhan account shared with
# another app consuming the quota).
_consecutive_rate_limit_hits: dict = {"data": 0, "trading": 0}


def _rate_limit_active(family: str = None) -> bool:
    """True while a hard 429 pause is in force (for `family`, or any family)."""
    now = time.monotonic()
    if family is None:
        return any(now < v for v in _rate_limited_until.values())
    return now < _rate_limited_until.get(family, 0.0)


def rate_limited(family: str = None) -> bool:
    """Public: are we currently serving a Dhan rate-limit penalty?"""
    return _rate_limit_active(family)


def _is_rate_limited(resp) -> bool:
    """True when a Dhan response envelope is a rate-limit rejection.

    Dhan's 805 payload is {"data": {"805": "Too many requests…"},
    "status": "failed"} — the code is a KEY inside data, not an error_code
    field, so classify_failure() cannot see it.

    IMPORTANT: by the time a caller holds `resp`, the dhanhq SDK has usually
    DESTROYED this evidence: dhan_http._parse_response() sets data='' on every
    non-2xx and builds remarks from errorCode/errorType/errorMessage, which a
    429 body lacks. The authoritative detection is in _log_http_error(), which
    sees the raw requests.Response; this is only a secondary net.
    """
    try:
        if not isinstance(resp, dict):
            return False
        data = resp.get("data")
        if isinstance(data, dict) and any(str(k) == "805" for k in data):
            return True
        # data may be the SDK's empty-string sentinel; str() it too.
        blob = " ".join(str(x) for x in (resp.get("remarks", ""),
                                         resp.get("message", ""),
                                         data)).lower()
        return ("too many requests" in blob or "rate limit" in blob
                or "'805'" in blob or '"805"' in blob)
    except Exception:
        return False


def note_rate_limited(call: str, detail=None) -> None:
    """Record a confirmed Dhan rate-limit rejection and stop that bus hard.

    Scoped to the rejected endpoint's quota FAMILY: a marketfeed 429 must not
    pause /v2/positions, which is metered separately.
    """
    global _rate_limit_hits
    _rate_limit_hits += 1
    now = time.monotonic()
    fam = _call_family(call)
    # Locked (see _rate_limit_lock). The max() on _rate_limited_until is
    # defense in depth on top of the lock, not a substitute for it.
    with _rate_limit_lock:
        # Escalate on CONSECUTIVE hits for this family: a fresh 429 with no
        # genuine success in between means the wall isn't clearing, so double
        # the pause instead of retrying at a flat 300s forever.
        _was_streak_zero = _consecutive_rate_limit_hits.get(fam, 0) == 0
        _consecutive_rate_limit_hits[fam] = _consecutive_rate_limit_hits.get(fam, 0) + 1
        # When this unbroken streak began, so re-alerts can report how long the
        # family has been blocked.
        if _was_streak_zero:
            _rate_limit_streak_started_ts[fam] = now
        backoff = min(
            _RATE_LIMIT_BACKOFF_S * (2 ** (_consecutive_rate_limit_hits[fam] - 1)),
            _RATE_LIMIT_BACKOFF_MAX_S,
        )
        _rate_limited_until[fam] = max(_rate_limited_until.get(fam, 0.0), now + backoff)
        # Close this family's gate so every caller ON THAT QUOTA backs off,
        # but not the other family.
        _rest_blocked_until[fam] = max(_rest_blocked_until[fam],
                                       _rate_limited_until[fam])
    logger.error(
        f"Dhan RATE LIMITED on {call} (hit #{_rate_limit_hits}, "
        f"{_consecutive_rate_limit_hits[fam]} consecutive on {fam}) — pausing "
        f"Dhan {fam.upper()} REST calls for {backoff:.0f}s. Dhan warns that "
        f"continued volume can get the account blocked. The other quota "
        f"family stays open."
    )
    dhan_auth._log_auth_event("DHAN_RATE_LIMITED", {
        "call":                     call,
        "family":                   fam,
        "hits":                     _rate_limit_hits,
        "consecutive_family_hits":  _consecutive_rate_limit_hits[fam],
        "backoff_s":                backoff,
        "detail":                   str(detail)[:200] if detail is not None else None,
    })
    # Re-alert every _RATE_LIMIT_REALERT_S while this family stays blocked
    # (not once then silence). Time-based and per family; a token mint does
    # not re-arm it.
    _blocked_for_s = now - _rate_limit_streak_started_ts.get(fam, now)
    if now - _last_rate_limit_alert_ts.get(fam, -_RATE_LIMIT_REALERT_S) >= _RATE_LIMIT_REALERT_S:
        _last_rate_limit_alert_ts[fam] = now
        try:
            import asyncio as _a, telegram_alerts as _ta
            _a.get_running_loop().create_task(
                _ta.alert_dhan_rate_limited(
                    _rate_limit_hits, call, fam,
                    consecutive_hits=_consecutive_rate_limit_hits[fam],
                    blocked_for_s=_blocked_for_s,
                )
            )
        except Exception:
            pass


def rate_limit_hits() -> int:
    return _rate_limit_hits


# ── Rolling quota ledger ─────────────────────────────────────────────────────
#
# Count what we spend against Dhan's published ceilings and warn BEFORE the
# 429, rather than learning about quota only by being rejected (which is easily
# misread as a token problem). Only THIS process's calls are counted; other
# apps on the same account are invisible here.
#
# Minute-bucketed (1,440 ints per bucket per day) so it persists cheaply.
#
# PERSISTED, deliberately: Dhan's hour/day counters are server-side and survive
# our restart; an in-memory ledger would give a fresh and WRONG picture of a
# budget that is still spent.
_QUOTA_ALERT_AT: float = 0.70          # fraction of the hourly ceiling
_QUOTA_PERSIST_EVERY_S: float = 30.0

_quota_minutes: dict = {}   # {bucket: {epoch_minute:int -> count:int}}
_quota_recent:  dict = {}   # {bucket: [monotonic, ...]} in-memory, per-second only
_quota_alerted: dict = {}   # {(bucket, epoch_hour): True} — one alert per hour
_quota_day_alerted: dict = {}   # {(bucket, ist_day): True} -- one alert per day
_quota_last_persist: float = 0.0
_quota_loaded: bool = False


def _quota_store_path() -> str:
    """Same convention as dhan_token_store: env override, else ProgramData on
    Windows, else the OS temp dir.

    The `os.name == "nt"` guard matters: without it, non-Windows runs create a
    literal "C:\\ProgramData" directory under the cwd, which also breaks SFTP
    deploy syncs (':' and '\\' are invalid in a remote path segment).
    """
    env = os.environ.get("DHAN_QUOTA_STORE_PATH")
    if env:
        return env
    if os.name == "nt":
        base = os.environ.get("ProgramData", r"C:\ProgramData")
        return os.path.join(base, "dhan-token", "quota.json")
    return os.path.join(tempfile.gettempdir(), "dhan-token", "quota.json")


def _quota_load() -> None:
    """Restore minute buckets written by a previous process."""
    global _quota_minutes
    try:
        path = _quota_store_path()
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        cutoff = int(time.time() // 60) - 1440
        restored = {}
        for bucket, minutes in (raw.get("minutes") or {}).items():
            kept = {int(m): int(c) for m, c in minutes.items() if int(m) >= cutoff}
            if kept:
                restored[bucket] = kept
        _quota_minutes = restored
        if restored:
            logger.info(
                "Dhan quota ledger restored: "
                + ", ".join(f"{b}={quota_used(b, 'day')}/day" for b in restored)
                + " — these are Dhan's server-side counters, which a restart "
                  "does NOT reset."
            )
    except Exception as exc:
        logger.debug(f"Dhan quota ledger not restored: {exc}")


def _quota_persist(force: bool = False) -> None:
    global _quota_last_persist
    now = time.monotonic()
    if not force and now - _quota_last_persist < _QUOTA_PERSIST_EVERY_S:
        return
    _quota_last_persist = now
    try:
        path = _quota_store_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"minutes": {b: {str(m): c for m, c in mins.items()}
                                   for b, mins in _quota_minutes.items()}}, fh)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug(f"Dhan quota ledger not persisted: {exc}")


_IST_OFFSET_S = 19800  # IST = UTC+5:30


def _ist_day_epoch(ts: float = None) -> int:
    """Calendar-day key in IST, not a raw UTC epoch-day.

    A UTC day (`minute // 1440`) rolls over at 05:30 IST, so a "once per day"
    alert keyed on it would straddle two real trading days. Used only for the
    daily alert dedup; quota_used()'s trailing-24h accounting is unaffected.
    """
    if ts is None:
        ts = time.time()
    return int((ts + _IST_OFFSET_S) // 86400)


def note_quota_call(call: str) -> None:
    """Record ONE outgoing Dhan REST call. Called from the http wrapper, so no
    caller can forget it."""
    global _quota_loaded
    try:
        if not _quota_loaded:
            _quota_loaded = True      # set first: a failed load must not retry forever
            _quota_load()
        bucket = _quota_bucket(call)
        now_w  = time.time()
        minute = int(now_w // 60)
        mins   = _quota_minutes.setdefault(bucket, {})
        mins[minute] = mins.get(minute, 0) + 1
        cutoff = minute - 1440
        if len(mins) > 1500:
            for m in [m for m in mins if m < cutoff]:
                del mins[m]

        rec = _quota_recent.setdefault(bucket, [])
        now_m = time.monotonic()
        rec.append(now_m)
        if len(rec) > 64:
            _quota_recent[bucket] = [t for t in rec if now_m - t < 1.0]

        _maybe_alert_quota(bucket, minute)
        _maybe_alert_quota_day(bucket, _ist_day_epoch(now_w))
        _quota_persist()
    except Exception:
        pass


def quota_used(bucket: str, window: str) -> int:
    """Calls made in the trailing window: 'sec' | 'min' | 'hour' | 'day'."""
    if window == "sec":
        now_m = time.monotonic()
        return sum(1 for t in _quota_recent.get(bucket, []) if now_m - t < 1.0)
    spans = {"min": 1, "hour": 60, "day": 1440}
    span  = spans.get(window)
    if not span:
        return 0
    minute = int(time.time() // 60)
    mins   = _quota_minutes.get(bucket, {})
    return sum(c for m, c in mins.items() if minute - span < m <= minute)


_ORDER_BUCKET_SOFT_LIMIT: float = 0.80   # fraction of hour/day ceiling that
                                          # triggers non-essential backoff


def order_bucket_near_cap() -> bool:
    """True when the 'order' REST bucket (orders + trade book; 1000/hour,
    7000/day, shared account-wide by every app on the client_id) is past
    _ORDER_BUCKET_SOFT_LIMIT of its hourly or daily ceiling.

    Non-essential pollers (iceberg_executor's full-order-book poll,
    order_sync's fill-price backfill sweep) check this and skip a cycle under
    pressure, resuming the moment it clears. order_sync's PRIMARY pending-order
    sync is deliberately NOT gated: it drives trade.status transitions and must
    never be delayed by a shared quota squeeze.
    """
    limits = _QUOTA_LIMITS.get("order", {})
    hour_limit = limits.get("hour")
    day_limit  = limits.get("day")
    if hour_limit and quota_used("order", "hour") >= hour_limit * _ORDER_BUCKET_SOFT_LIMIT:
        return True
    if day_limit and quota_used("order", "day") >= day_limit * _ORDER_BUCKET_SOFT_LIMIT:
        return True
    return False


def quota_report() -> dict:
    """Full ledger for /api/auth/dhan/diagnostics."""
    out = {}
    for bucket, limits in _QUOTA_LIMITS.items():
        used = {w: quota_used(bucket, w) for w in ("sec", "min", "hour", "day")}
        pct  = {w: (round(100.0 * used[w] / limits[w], 1) if limits.get(w) else None)
                for w in used}
        out[bucket] = {"used": used, "limits": limits, "pct_of_limit": pct,
                       "breached": [w for w in used
                                    if limits.get(w) and used[w] > limits[w]]}
    return out


def _maybe_alert_quota(bucket: str, minute: int) -> None:
    """Warn once per hour, per bucket, at _QUOTA_ALERT_AT of the hourly ceiling."""
    ceiling = _QUOTA_LIMITS.get(bucket, {}).get("hour")
    if not ceiling:
        return
    used = quota_used(bucket, "hour")
    if used < ceiling * _QUOTA_ALERT_AT:
        return
    key = (bucket, minute // 60)
    if _quota_alerted.get(key):
        return
    _quota_alerted.clear()
    _quota_alerted[key] = True
    logger.error(
        f"Dhan {bucket} quota at {used}/{ceiling} per hour "
        f"({100.0 * used / ceiling:.0f}%). Day: {quota_used(bucket, 'day')}/"
        f"{_QUOTA_LIMITS[bucket].get('day')}. Throttle now — Dhan's hour/day "
        f"counters are server-side and a restart will NOT clear them."
    )
    dhan_auth._log_auth_event("DHAN_QUOTA_WARNING", {
        "bucket":     bucket,
        "used_hour":  used,
        "limit_hour": ceiling,
        "used_day":   quota_used(bucket, "day"),
        "limit_day":  _QUOTA_LIMITS[bucket].get("day"),
        "pct_hour":   round(100.0 * used / ceiling, 1),
    })
    try:
        import asyncio as _a, telegram_alerts as _ta
        if hasattr(_ta, "alert_dhan_quota_warning"):
            _a.get_running_loop().create_task(
                _ta.alert_dhan_quota_warning(bucket, used, ceiling,
                                             quota_used(bucket, "day"),
                                             _QUOTA_LIMITS[bucket].get("day"))
            )
    except Exception:
        pass


def _maybe_alert_quota_day(bucket: str, day_epoch: int) -> None:
    """Warn once per day, per bucket, at _QUOTA_ALERT_AT of the DAILY ceiling.

    Independent of the hourly check: steady usage below 70% of every hourly
    ceiling (e.g. ~500/hour against 1000/hour) can still breach 7000/day, and
    the hourly check alone would never fire.
    """
    ceiling = _QUOTA_LIMITS.get(bucket, {}).get("day")
    if not ceiling:
        return
    used = quota_used(bucket, "day")
    if used < ceiling * _QUOTA_ALERT_AT:
        return
    key = (bucket, day_epoch)
    if _quota_day_alerted.get(key):
        return
    _quota_day_alerted.clear()
    _quota_day_alerted[key] = True
    logger.error(
        f"Dhan {bucket} quota at {used}/{ceiling} per day "
        f"({100.0 * used / ceiling:.0f}%) -- on track to breach its daily "
        f"ceiling before this bucket's next reset."
    )
    dhan_auth._log_auth_event("DHAN_QUOTA_DAY_WARNING", {
        "bucket":    bucket,
        "used_day":  used,
        "limit_day": ceiling,
        "pct_day":   round(100.0 * used / ceiling, 1),
    })
    try:
        import asyncio as _a, telegram_alerts as _ta
        if hasattr(_ta, "alert_dhan_quota_day_warning"):
            _a.get_running_loop().create_task(
                _ta.alert_dhan_quota_day_warning(bucket, used, ceiling)
            )
    except Exception:
        pass


def reset_rest_backoff(reason: str = "") -> None:
    """Clear the failure backoff — called when a fresh token is installed.

    Never clears below a live 429 floor: a new token does not refill a quota,
    and releasing a rate-limit pause early re-opens the flood into a live
    quota breach, which is how Dhan blocks an account.
    """
    global _rest_fail_streak, _rest_suppressed
    if _rest_fail_streak:
        logger.info(f"Dhan REST backoff cleared ({reason}).")
    _rest_fail_streak   = 0
    # Locked for the same reason as note_rest_success (see _rate_limit_lock).
    with _rate_limit_lock:
        for _f in _FAMILIES:
            _rest_blocked_until[_f] = (_rate_limited_until[_f]
                                       if _rate_limit_active(_f) else 0.0)
    _rest_suppressed    = 0
    _call_fail_streak.clear()
    _call_fail_since.clear()
    _call_degraded.clear()
    # A new token may fix a symbol that was failing on the old one, but only
    # in-progress (not yet flagged) miss streaks get a clean slate. Entries
    # already flagged UNPRICEABLE keep their cooldown: they were never shown to
    # be the old token's fault, and re-discovering them would burn REST budget
    # right when the mint needs it most.
    # _ltp_miss is mutated concurrently by worker threads. dict(...) is a
    # single C-level copy (no per-item Python code, so no GIL switch mid-copy),
    # avoiding "dictionary changed size during iteration"; filtering then runs
    # on the private snapshot. An exception here would make a successful mint
    # (called from _apply_token) look like a failed login.
    _now = time.monotonic()
    _ltp_miss_snapshot = dict(dhan_market_data._ltp_miss)
    for _k, _r in _ltp_miss_snapshot.items():
        if not (_r.get("flagged") and _now < _r.get("until", 0.0)):
            dhan_market_data._ltp_miss.pop(_k, None)
    # Rate-limit re-alert state is deliberately NOT touched here: a mint does
    # not end a quota block, so alerting follows the block, not mint timing.


# ── HTTP-level diagnostics ────────────────────────────────────────────────────
# dhanhq's _parse_response() keeps errorCode/errorType/errorMessage and DISCARDS
# response.status_code and response.url, which are exactly what distinguishes
# "token rejected" (401) from "over quota" (429) from "malformed request" (400).
_HTTP_DIAG_THROTTLE_S: float = 60.0
_last_http_diag_ts:    float = 0.0


def _url_to_call(url: str) -> str:
    """'https://api.dhan.co/v2/marketfeed/ltp' -> 'marketfeed_ltp'. Best effort."""
    try:
        path = str(url).split("?", 1)[0].rstrip("/")
        parts = [p for p in path.split("/") if p]
        if "v2" in parts:
            parts = parts[parts.index("v2") + 1:]
        return "_".join(parts[-2:]) if parts else "unknown"
    except Exception:
        return "unknown"


# ── Data-plan visibility ─────────────────────────────────────────────────────
#
# Dhan's Data APIs are a PAID subscription with an expiry. GET /v2/profile
# reports it:
#
#   {"dhanClientId": "...", "tokenValidity": "30/03/2025 15:37",
#    "activeSegment": "Equity, Derivative, ...", "ddpi": "Active",
#    "mtf": "Active", "dataPlan": "Active", "dataValidity": "2024-12-05 09:37:52.0"}
#
# Without this, a lapsed subscription looks like "an instrument will not
# price". Checked at startup and after every mint.
_DATA_PLAN_WARN_DAYS = 7
_last_data_plan: dict = {}


def data_plan() -> dict:
    """Last known data-plan state — empty until first checked."""
    return dict(_last_data_plan)


def check_data_plan() -> dict:
    """GET /v2/profile and record the Data API subscription state.

    Never raises: this is a diagnostic, and a diagnostic that can break startup
    is worse than no diagnostic. Returns {} when it could not be determined.
    """
    global _last_data_plan
    try:
        raw = None
        try:
            dhan = dhan_auth.get_dhan()
            for meth in ("get_user_profile", "profile", "get_profile"):
                fn = getattr(dhan, meth, None)
                if callable(fn):
                    raw = fn()
                    break
        except Exception:
            raw = None
        # Accept the payload if it carries ANY recognisable profile field (don't
        # require dhanClientId: the data-plan fields are what matter).
        _PROFILE_KEYS = ("dhanClientId", "dataPlan", "dataValidity",
                         "tokenValidity", "activeSegment")
        def _looks_like_profile(d) -> bool:
            if not isinstance(d, dict):
                return False
            inner = d.get("data") if isinstance(d.get("data"), dict) else d
            return any(k in inner for k in _PROFILE_KEYS)

        if not _looks_like_profile(raw):
            import requests as _req
            resp = _req.get(
                "https://api.dhan.co/v2/profile",
                headers={"access-token": settings.DHAN_ACCESS_TOKEN,
                         "client-id":    str(settings.DHAN_CLIENT_ID)},
                timeout=10,
            )
            raw = resp.json() if resp.status_code == 200 else None
        if not isinstance(raw, dict):
            return {}
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        plan     = str(data.get("dataPlan") or "")
        validity = str(data.get("dataValidity") or "")
        info = {
            "plan":           plan,
            "active":         plan.lower() == "active",
            "validity":       validity,
            "token_validity": str(data.get("tokenValidity") or ""),
            "active_segment": str(data.get("activeSegment") or ""),
            "client_id":      str(data.get("dhanClientId") or ""),
        }
        _last_data_plan = info
        dhan_auth._log_auth_event("DHAN_DATA_PLAN", info)
        if plan and not info["active"]:
            logger.error(
                "Dhan Data API subscription is NOT active (dataPlan=%r, "
                "dataValidity=%r). Market data — LTP, quotes, the live feed — "
                "will be refused. Trading APIs are unaffected. No re-login can "
                "fix this; renew the Data API plan on Dhan Web.",
                plan, validity,
            )
            _fire_alert_threadsafe(
                "alert_dhan_data_plan_inactive", plan, validity)
        else:
            _warn_if_data_plan_expiring(validity)
        return info
    except Exception as exc:
        logger.warning(f"Dhan data-plan check failed ({exc}) — continuing.")
        return {}


def _fire_alert_threadsafe(alert_fn_name: str, *args) -> None:
    """Schedule a telegram_alerts coroutine from wherever we happen to be
    running — including a plain worker thread with no event loop of its own.

    check_data_plan() runs via asyncio.to_thread(), where get_running_loop()
    raises, so a bare create_task() would silently drop the alert. Use the
    running loop if there is one, else app_state.main_loop (captured at startup)
    via run_coroutine_threadsafe. Never raises: a diagnostic must not be able
    to break the caller.
    """
    try:
        import telegram_alerts as _ta
        fn = getattr(_ta, alert_fn_name)
        coro = fn(*args)
    except Exception as exc:
        logger.warning(f"Dhan data-plan alert dispatch failed to build ({exc}).")
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is not None:
            loop.create_task(coro)
            return
        import app_state
        main_loop = getattr(app_state, "main_loop", None)
        if main_loop is not None and not main_loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, main_loop)
            return
        logger.warning(
            f"Dhan data-plan alert ({alert_fn_name}) dropped — no running "
            f"loop and no app_state.main_loop available yet."
        )
        coro.close()
    except Exception as exc:
        logger.warning(f"Dhan data-plan alert dispatch failed ({exc}).")
        try:
            coro.close()
        except Exception:
            pass


_last_expiry_alert_date: str = ""


def _warn_if_data_plan_expiring(validity: str) -> None:
    """A subscription that lapses mid-session is the same outage arriving on a
    timer. Warn while there is still time to renew."""
    global _last_expiry_alert_date
    try:
        import datetime as _dt
        v = (validity or "").split(".")[0].strip()
        if not v:
            return
        exp = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
            try:
                exp = _dt.datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
        if exp is None:
            return
        days = (exp - _dt.datetime.now()).days
        if days <= _DATA_PLAN_WARN_DAYS:
            logger.warning(
                f"Dhan Data API subscription expires in {days} day(s) "
                f"({validity}). Market data stops when it does."
            )
            dhan_auth._log_auth_event("DHAN_DATA_PLAN_EXPIRING",
                            {"days_left": days, "validity": validity})
            # Telegram deduped to once/day: check_data_plan() runs after every
            # mint, and a bad day can mint several times.
            today = _dt.date.today().isoformat()
            if today != _last_expiry_alert_date:
                _last_expiry_alert_date = today
                _fire_alert_threadsafe(
                    "alert_dhan_data_plan_expiring", days, validity)
    except Exception:
        pass


# ── Data API rejection ───────────────────────────────────────────────────────
#
# Dhan splits its API into two classes with DIFFERENT auth strictness:
#
#   Trading APIs (/orders, /positions, /holdings, /fundlimit) — free, and they
#       do not strictly validate the client-id header.
#   Data APIs (/marketfeed/*, /optionchain, /charts)          — a PAID add-on
#       with its own `dataPlan` and `dataValidity`, and a stricter check.
#
# 401s on the data bus while trading endpoints still answer are the signature
# of a data-plan/entitlement problem, not a token problem. A 401 there says
# nothing about the instrument requested, so _note_ltp_miss() must not blame
# it (with one subscribed instrument, an account-wide rejection otherwise
# looks like one unpriceable symbol).
_DATA_API_REJECT_TTL_S: float = 300.0
_data_api_rejected_until: float = 0.0
_data_api_reject_detail:  str   = ""
_data_api_alerted:        bool  = False


def _is_data_api_url(url: str) -> bool:
    u = (url or "").lower()
    return any(seg in u for seg in ("/marketfeed", "/optionchain", "/charts"))


def data_api_rejected() -> bool:
    """True while Dhan is refusing our market-data calls on entitlement grounds."""
    return time.monotonic() < _data_api_rejected_until


def data_api_reject_detail() -> str:
    return _data_api_reject_detail


def note_data_api_rejected(status: int, url: str, body: str) -> None:
    """A Data API answered 401/403. Record it as an ACCOUNT-level condition.

    Deliberately does NOT touch the auth flag or trigger a re-login: the token
    is fine for trading, and re-minting cannot buy a data subscription. The one
    correct response is to stop blaming instruments and tell the operator.
    """
    global _data_api_rejected_until, _data_api_reject_detail, _data_api_alerted
    _data_api_rejected_until = time.monotonic() + _DATA_API_REJECT_TTL_S
    _data_api_reject_detail  = f"HTTP {status} on {url}: {body[:200]}"
    if _data_api_alerted:
        return
    _data_api_alerted = True
    logger.error(
        "Dhan DATA API rejected: HTTP %s on %s. Trading APIs are unaffected. "
        "This is an entitlement/subscription condition, not a bad token — a "
        "re-login cannot fix it. Check Dhan Web -> DhanHQ Trading APIs -> Data "
        "APIs subscription (dataPlan / dataValidity), then /api/auth/dhan/"
        "diagnostics. Body: %s",
        status, url, body[:200],
    )
    dhan_auth._log_auth_event("DHAN_DATA_API_REJECTED", {
        "status_code": status,
        "url":         url,
        "body":        body[:300],
        "note":        "account-level; instruments are NOT at fault",
    })
    try:
        import asyncio as _a, telegram_alerts as _ta
        _a.get_running_loop().create_task(_ta.alert_dhan_data_api_rejected(status, url))
    except Exception:
        pass


def _clear_data_api_rejected() -> None:
    """A successful market-data call proves the entitlement is back."""
    global _data_api_rejected_until, _data_api_reject_detail, _data_api_alerted
    if _data_api_rejected_until:
        logger.info("Dhan data API recovered — market-data calls are being served again.")
        dhan_auth._log_auth_event("DHAN_DATA_API_RECOVERED", {})
    _data_api_rejected_until = 0.0
    _data_api_reject_detail  = ""
    _data_api_alerted        = False


def _log_http_error(response) -> None:
    """Record a real HTTP error, and act on a 429 immediately.

    This hook is the ONLY place that sees the raw requests.Response: dhanhq's
    _parse_response() discards status_code and replaces the body with data=''
    before any caller or classifier sees it. So the 429 verdict is taken HERE,
    from status_code, before the evidence is destroyed. 429s also bypass the
    diagnostic throttle: a sampled-away rate-limit event leaves you unable to
    measure your own breach.
    """
    global _last_http_diag_ts, _rate_limit_hits
    try:
        status = getattr(response, "status_code", None)
        url    = str(getattr(response, "url", ""))[:200]
        body   = ""
        try:
            body = response.content.decode("utf-8", "replace")[:300]
        except Exception:
            body = str(getattr(response, "text", ""))[:300]

        _blob   = (body or "").lower()
        is_429  = (status == 429) or ("805" in _blob and "too many requests" in _blob) \
                  or ("too many requests" in _blob)

        # A 401/403 on the DATA bus is an entitlement verdict about the ACCOUNT,
        # not the instrument. Taken here for the same reason as the 429 verdict.
        if status in (401, 403) and _is_data_api_url(url):
            note_data_api_rejected(int(status), url, body)

        now = time.monotonic()
        if not is_429 and now - _last_http_diag_ts < _HTTP_DIAG_THROTTLE_S:
            return
        _last_http_diag_ts = now

        logger.error(f"Dhan HTTP {status} on {url} — body: {body}")
        dhan_auth._log_auth_event("DHAN_HTTP_ERROR", {
            "status_code": status,
            "url":         url,
            "body":        body,
        })

        if is_429:
            # Apply the hard pause from the raw verdict. Guarded so a burst of
            # 429s inside one penalty window does not re-alert on every packet.
            _call = _url_to_call(url)
            if not _rate_limit_active(_call_family(_call)):
                note_rate_limited(_call, {"status_code": status,
                                          "body": body[:200]})
            else:
                _rate_limit_hits += 1
    except Exception:
        pass


def _install_http_diagnostics(dhan_obj) -> None:
    """
    Wrap this DhanHQ instance's http layer so non-2xx responses are recorded with
    their status code, URL and body before the SDK discards them.

    Instance-level wrap (not a class monkey-patch) so nothing outside this
    module's own client is affected and `pip install -U dhanhq` cannot revert it.
    """
    try:
        http = getattr(dhan_obj, "dhan_http", None)
        if http is None or getattr(http, "_kt_diag_installed", False):
            return
        _orig_parse = http._parse_response

        def _wrapped(response):
            try:
                # A WRITE to an order endpoint means the book just changed, so
                # the adaptive TTL must not serve a pre-write snapshot. Done in
                # the wrapper because a call site can forget; a wrapper cannot.
                _req = getattr(response, "request", None)
                _m   = (getattr(_req, "method", "") or "").upper()
                if _m in ("POST", "PUT", "DELETE"):
                    if _quota_bucket(_url_to_call(getattr(response, "url", ""))) == "order":
                        dhan_orders.invalidate_orders_cache(f"{_m} order write")
            except Exception:
                pass
            try:
                # Count EVERY response, 2xx included: this is the only place
                # that sees all Dhan REST traffic, so metering cannot be
                # forgotten by an individual caller.
                note_quota_call(_url_to_call(getattr(response, "url", "")))
            except Exception:
                pass
            try:
                code = getattr(response, "status_code", None)
                if code is not None and not (200 <= int(code) <= 299):
                    _log_http_error(response)
            except Exception:
                pass
            return _orig_parse(response)

        http._parse_response = _wrapped
        http._kt_diag_installed = True
        logger.info("Dhan HTTP diagnostics installed.")
    except Exception as exc:
        logger.debug(f"Dhan HTTP diagnostics not installed: {exc}")
