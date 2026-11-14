"""
dhan_auth.py — Dhan session/token lifecycle: singleton client, access-token
storage, verification, auth-failure classification, and self-healing
(re-mint / re-login) machinery.

Uses dhan_quota for REST backpressure bookkeeping, and dhan_quota calls back
into this module (_log_auth_event, get_dhan, _maybe_heal_sustained_rejection).
The two are mutually dependent, so they import each other by module only
(never `from dhan_quota import x`).
"""
import asyncio
import logging
import time
import random
from typing import Optional

from dhanhq import dhanhq as DhanHQ
from dhanhq.dhan_context import DhanContext
from dhanhq.auth import DhanLogin

from config import settings
import dhan_quota

logger = logging.getLogger("dhan_client")


_dhan: Optional[DhanHQ] = None
_client_id: str = ""


# ── Singleton access ──────────────────────────────────────────────────────────

def get_dhan() -> DhanHQ:
    """Return the active dhanhq singleton. Raises if not initialised."""
    global _dhan
    if _dhan is None:
        cid = settings.DHAN_CLIENT_ID
        tok = settings.DHAN_ACCESS_TOKEN
        if not cid:
            raise RuntimeError("DHAN_CLIENT_ID is not configured. Set it in Settings.")
        if not tok:
            raise RuntimeError("Dhan is not logged in. Use Settings → Dhan Login.")
        ctx = DhanContext(cid, tok)
        _dhan = DhanHQ(ctx)
        dhan_quota._install_http_diagnostics(_dhan)
    return _dhan


def get_client_id() -> str:
    return settings.DHAN_CLIENT_ID or ""


def get_access_token() -> str:
    return settings.DHAN_ACCESS_TOKEN or ""


def is_connected() -> bool:
    """
    True only when a Dhan login has been completed in the current server session.

    Uses the runtime app_state.dhan_authenticated flag (set by set_access_token,
    cleared by clear_access_token and on server start) rather than token presence
    in .env, so a stale token from yesterday never shows as connected.
    """
    import app_state
    return app_state.dhan_authenticated


# ── Mint circuit breaker ──────────────────────────────────────────────────────
#
# Minting a Dhan access token is DESTRUCTIVE: Dhan invalidates the previous one.
# A wrong "the token is dead" diagnosis therefore makes itself true for anything
# still holding the old token, and the symptom recreates itself (a
# fail → heal → fail flap every few minutes).
#
# Every successful mint funnels through set_access_token(), the one place to
# count them. Past _MINT_CIRCUIT_MAX in a rolling hour we stop healing, say so
# once, and wait for a human. A healer that cannot fix something must STOP:
# repeated failed self-healing hides the fault behind noise and burns Dhan's
# TOTP/token rate limits.
_MINT_WINDOW_S:    float = 3600.0
_MINT_CIRCUIT_MAX: int   = 3       # mints per rolling hour before the circuit opens
_mint_times:       list  = []      # [float] epoch seconds, pruned to the window
_circuit_alerted:  bool  = False


def _prune_mints(now: float = None) -> float:
    global _mint_times
    now = now or time.time()
    _mint_times = [t for t in _mint_times if now - t < _MINT_WINDOW_S]
    return now


def note_token_minted() -> None:
    """Record a successful mint. Called from set_access_token()."""
    now = _prune_mints()
    _mint_times.append(now)


def heal_circuit_open() -> bool:
    """True when too many mints have happened in the last hour — stop healing."""
    _prune_mints()
    return len(_mint_times) >= _MINT_CIRCUIT_MAX


def mints_in_window() -> int:
    _prune_mints()
    return len(_mint_times)


def heal_allowed(source: str) -> bool:
    """
    Gate every automated re-login. Returns False (and alerts ONCE) when the
    circuit is open. Manual operator logins bypass this by calling
    reset_heal_circuit() first — a human intervening is the signal to re-arm.
    """
    global _circuit_alerted
    # The short-lived-token detector (note_token_death) is DIAGNOSTIC ONLY and
    # must not suspend healing here: when tokens are being killed early, the
    # healers may be the only thing restoring service, and switching them off
    # takes availability to zero. The hard brake is the mint circuit
    # (_MINT_CIRCUIT_MAX per rolling hour), which bounds destruction directly.
    if not heal_circuit_open():
        return True
    n = mints_in_window()
    if not _circuit_alerted:
        _circuit_alerted = True
        logger.error(
            f"Dhan heal circuit OPEN: {n} token mints in the last hour and the "
            f"problem persists. Automated re-login is now SUSPENDED "
            f"(trigger: {source}). Manual login from Settings re-arms it."
        )
        try:
            from database import log_event as _le
            _le(None, "DHAN_HEAL_CIRCUIT_OPEN", {
                "mints_in_window": n,
                "window_s":        int(_MINT_WINDOW_S),
                "trigger":         source,
            })
        except Exception:
            pass
        try:
            import asyncio as _a, telegram_alerts as _ta
            _a.get_running_loop().create_task(_ta.alert_dhan_heal_circuit_open(n))
        except Exception:
            pass
    else:
        logger.info(f"Dhan heal suppressed (circuit open) — trigger: {source}.")
    return False


def reset_heal_circuit() -> None:
    """Re-arm automated healing. Called when a human logs in manually."""
    global _mint_times, _circuit_alerted, _short_life_fps, _external_invalidation
    if _mint_times or _circuit_alerted or _external_invalidation:
        logger.info("Dhan heal circuit re-armed (manual login).")
    _mint_times = []
    _circuit_alerted = False
    _short_life_fps        = []
    _external_invalidation = False


# ── Token lifetime ────────────────────────────────────────────────────────────
#
# "How long did the token live?" separates two worlds:
#   • ~24 h  → ordinary expiry (Dhan tokens live 86400 s from mint); the
#     refresh loops are the right answer.
#   • minutes → something is INVALIDATING it. Dhan issues one token per client
#     and a new mint kills the previous one, so a token dying minutes after
#     minting means a token was minted somewhere else.
# Dhan also refuses re-mints for a few minutes after the last one ("Token can be
# generated once every 2 minutes"; in practice up to ~4-5 min), so a token dying
# faster than that cannot be out-healed. We measure it and report it.
_SHORT_LIFE_S:        float = 600.0   # a token dead inside 10 min did not expire
_SHORT_LIFE_DEATHS_N: int   = 2       # two DISTINCT tokens is a pattern, not a blip
_token_minted_ts:       float = 0.0
_token_fp:              str   = ""
_prev_token_fp:         str   = ""
_short_life_fps:        list  = []    # fingerprints of DISTINCT short-lived tokens
_counted_death_fps:     set   = set() # deaths already counted, so re-reports are free
_external_invalidation: bool  = False


_last_token_expiry: str = ""


def last_token_expiry() -> str:
    """Dhan's `expiryTime` from the most recent mint in this process ("" if
    unknown). Stored in the shared token store so other processes and the
    pre-market refresh need not guess from the clock."""
    return _last_token_expiry


def token_fingerprint(token: str = None) -> str:
    """sha256[:8] of an access token. Never the token itself — this goes in the
    event log. Also shows whether consecutive mints return a NEW token: if two
    share a fingerprint, re-minting refreshes nothing."""
    import hashlib
    tok = token if token is not None else (settings.DHAN_ACCESS_TOKEN or "")
    return hashlib.sha256(tok.encode()).hexdigest()[:8] if tok else ""


def token_age_s() -> float:
    """Seconds since the live token was minted (0.0 if we never minted it —
    e.g. restored from .env at startup)."""
    return (time.monotonic() - _token_minted_ts) if _token_minted_ts else 0.0


def external_invalidation_suspected() -> bool:
    return _external_invalidation


def _store_path_for_log() -> str:
    try:
        import dhan_token_store as _store
        return _store.STORE_PATH
    except Exception:
        return "the shared Dhan token store"


def note_token_death(detected_by: str) -> None:
    """
    Record a CONFIRMED token death and judge whether it expired or was killed.

    Called only from the paths that already hold a VERIFY_INVALID — this adds a
    measurement to an existing conclusion, it never reaches one of its own.
    """
    global _short_life_fps, _external_invalidation
    try:
        age = token_age_s()
        fp  = _token_fp or token_fingerprint()

        # Idempotent per TOKEN. A single death is reported by more than one path
        # (the detecting worker thread and the heal it dispatches), and a count
        # that grows with the number of REPORTS rather than the number of TOKENS
        # is not measuring what the breaker claims to measure.
        already = fp in _counted_death_fps

        # near_24h_ttl: an ordinary flat-24h expiry (Dhan tokens live exactly
        # 86400 s from mint), not something killing the token early.
        # market_hours: a death during the live session. The pre-market daily
        # refresh (loops/dhan_relogin.py) re-anchors the 24 h clock so both
        # being True should be impossible; if seen, that refresh has regressed.
        _near_24h_ttl = bool(age and abs(age - 86400.0) < 300.0)
        try:
            from datetime import time as _dt_time
            from utils import ist_now as _ist_now
            _t = _ist_now().time()
            _market_hours = (_t >= _dt_time(9, 15)) and (_t <= _dt_time(15, 30))
        except Exception:
            _market_hours = None

        _log_auth_event("DHAN_TOKEN_LIFETIME", {
            "detected_by":  detected_by,
            "token_fp":     fp,
            "token_age_s":  round(age, 1),
            "short_lived":  bool(age and age < _SHORT_LIFE_S),
            # Seconds past the nearest 5-minute wall-clock mark. Deaths that
            # cluster at one offset point to another process minting on a fixed
            # 5-minute loop; with the shared token store working they scatter.
            "grid_offset_s": round(time.time() % 300.0, 1),
            "near_24h_ttl":  _near_24h_ttl,
            "market_hours":  _market_hours,
            "counted":      not already,
            "distinct_short_lived_tokens": len(_short_life_fps) + (
                0 if already or not (age and age < _SHORT_LIFE_S) else 1),
        })
        if already:
            return
        if fp:
            _counted_death_fps.add(fp)

        if not age or age >= _SHORT_LIFE_S:
            # Either we did not mint this token (nothing to measure) or it lived
            # a plausible life. Either way the pattern is broken.
            _short_life_fps = []
            return

        if fp and fp in _short_life_fps:
            return
        _short_life_fps.append(fp)
        logger.warning(
            f"Dhan token {fp} died {age:.0f}s after it was minted "
            f"({len(_short_life_fps)}/{_SHORT_LIFE_DEATHS_N} distinct short-lived "
            f"tokens) — far too short to be an expiry."
        )
        if len(_short_life_fps) < _SHORT_LIFE_DEATHS_N or _external_invalidation:
            return

        # Pattern established. REPORT it; do not suspend healing (see
        # heal_allowed). With the shared token store working this should not
        # happen; if it does, processes are minting over each other again.
        _external_invalidation = True
        logger.error(
            "Dhan: %d DISTINCT tokens (%s) each stopped working within %.0fs of "
            "being minted. If the shared token store is deployed on both "
            "terminals this should not happen — check that %s exists and that "
            "both services can write it. Healing is NOT suspended; the mint "
            "circuit remains the brake.",
            len(_short_life_fps), ", ".join(_short_life_fps), _SHORT_LIFE_S,
            _store_path_for_log(),
        )
        _log_auth_event("DHAN_TOKEN_SHORT_LIVED", {
            "distinct_tokens":  len(_short_life_fps),
            "token_fps":        list(_short_life_fps),
            "last_token_age_s": round(age, 1),
            "threshold_s":      _SHORT_LIFE_S,
            "client_id":        str(settings.DHAN_CLIENT_ID),
            "action":           "reported only — healing NOT suspended",
        })
        try:
            import asyncio as _a, telegram_alerts as _ta
            _a.get_running_loop().create_task(_ta.alert_dhan_login_failed(
                f"{len(_short_life_fps)} separate Dhan tokens each stopped "
                f"working within ~{age:.0f}s of being minted "
                f"(client {settings.DHAN_CLIENT_ID}).",
                context=("Expected cause: another process is minting Dhan "
                         "tokens for the same client id. Check the shared token "
                         "store is deployed on BOTH terminals. Auto-recovery is "
                         "still running."),
            ))
        except Exception:
            pass
    except Exception as exc:
        logger.warning(f"note_token_death swallowed {type(exc).__name__}: {exc}")


def _apply_token(client_id: str, access_token: str) -> None:
    """Install a token into this process. The MECHANICAL half only.

    Separate from set_access_token so ADOPTING a token minted by another
    process is not counted as a mint. Minting is destructive, and every budget,
    circuit breaker and lifetime clock here exists to bound that; adoption
    destroys nothing, so it must not be charged against any of them.
    """
    global _dhan, _client_id, _token_fp, _prev_token_fp
    _prev_token_fp, _token_fp = _token_fp, token_fingerprint(access_token)
    _client_id = client_id
    object.__setattr__(settings, "DHAN_CLIENT_ID",     client_id)
    object.__setattr__(settings, "DHAN_ACCESS_TOKEN",  access_token)
    ctx  = DhanContext(client_id, access_token)
    _dhan = DhanHQ(ctx)
    dhan_quota._install_http_diagnostics(_dhan)
    # A fresh token plausibly resets whatever Dhan-side limit we were hitting, so
    # give the REST layer a clean slate rather than making it serve out a backoff
    # earned by the previous token.
    # Guarded: the token is ALREADY installed by this point, so a cleanup step
    # throwing must never stop app_state.dhan_authenticated from being set, or
    # a successful mint gets reported as a failed login.
    try:
        dhan_quota.reset_rest_backoff("new access token")
    except Exception as exc:
        logger.warning(f"reset_rest_backoff failed after token install ({exc}) — continuing anyway.")
    import app_state
    app_state.dhan_authenticated = True


def set_access_token(client_id: str, access_token: str, expiry: str = "",
                     publish: bool = True):
    """Record a MINT: install the token, charge the budgets, publish it for
    other processes. Every successful generateAccessToken funnels through here."""
    global _token_minted_ts
    note_token_minted()
    _token_minted_ts = time.monotonic()   # starts the lifetime clock
    _apply_token(client_id, access_token)
    # Pairs with DHAN_TOKEN_LIFETIME to tie a token to its death.
    # `same_as_previous` True would mean re-minting refreshes nothing.
    _log_auth_event("DHAN_TOKEN_MINTED", {
        "token_fp":         _token_fp,
        "previous_fp":      _prev_token_fp,
        "same_as_previous": bool(_prev_token_fp and _token_fp == _prev_token_fp),
    })
    logger.info(f"Dhan access token updated for client {client_id}.")
    # Publish so other processes adopt instead of minting their own. Failure
    # is non-fatal: the worst case is that they mint.
    if publish:
        try:
            import dhan_token_store as _store
            _store.publish(access_token, client_id, expiry, minted_by="kite-terminal")
        except Exception as exc:
            logger.warning(f"Dhan token store: publish skipped ({exc}).")


def adopt_from_store() -> bool:
    """Take the token another process minted, instead of minting our own.

    Returns True only when a genuinely different token was installed. Never
    raises: if the store is missing, corrupt or holds a foreign client_id, the
    caller falls through to its normal mint path.
    """
    global _token_minted_ts
    try:
        import dhan_token_store as _store
        rec = _store.newer_than(_token_fp)
        if not rec:
            return False
        tok = rec.get("access_token")
        cid = str(rec.get("client_id") or "") or settings.DHAN_CLIENT_ID
        if not tok:
            return False
        if (settings.DHAN_CLIENT_ID and rec.get("client_id")
                and str(rec["client_id"]) != str(settings.DHAN_CLIENT_ID)):
            logger.warning(
                "Dhan token store holds a different client_id "
                f"({rec['client_id']} vs {settings.DHAN_CLIENT_ID}) — ignoring it."
            )
            return False
        age = _store.age_s(rec)
        _apply_token(cid, tok)
        # Date the lifetime clock from the REAL mint, not from now, so
        # DHAN_TOKEN_LIFETIME keeps measuring the token rather than our
        # possession of it.
        _token_minted_ts = time.monotonic() - (age if age != float("inf") else 0.0)
        _log_auth_event("DHAN_TOKEN_ADOPTED", {
            "token_fp":    rec.get("fingerprint"),
            "minted_by":   rec.get("minted_by"),
            "token_age_s": round(age, 1) if age != float("inf") else None,
            "expiry":      rec.get("expiry"),
        })
        logger.info(
            f"Dhan: adopted token {rec.get('fingerprint')} minted by "
            f"{rec.get('minted_by')} {age:.0f}s ago — no mint needed."
        )
        return True
    except Exception as exc:
        logger.warning(f"Dhan token store: adopt failed ({exc}) — will mint instead.")
        return False


def clear_access_token():
    """Wipe stored token, destroy singleton, and clear runtime auth flag."""
    global _dhan
    _dhan = None
    object.__setattr__(settings, "DHAN_ACCESS_TOKEN", "")
    import app_state
    app_state.dhan_authenticated = False
    logger.info("Dhan access token cleared.")


def verify_session() -> bool:
    """
    True only when the stored token is CONFIRMED good.

    Thin wrapper over verify_session_state(). Deliberately maps VERIFY_UNKNOWN to
    False so conservative callers (startup session restore, verify-after-login)
    keep their existing "only proceed on proof" semantics. Anything that takes a
    DESTRUCTIVE action on the answer — clearing the auth flag, forcing a token
    re-mint — must call verify_session_state() instead and act only on
    VERIFY_INVALID: treating UNKNOWN as "dead" makes it dead, because minting a
    new token invalidates the old one.
    """
    return verify_session_state() == VERIFY_VALID


# ── OAuth helpers ─────────────────────────────────────────────────────────────

def generate_login_url(client_id: str, app_id: str, app_secret: str) -> str:
    """
    Step 1 of the Dhan OAuth flow.

    Calls POST https://auth.dhan.co/app/generate-consent with the app credentials,
    receives a consentAppId, and returns the partner-login URL that the user
    must open in their browser.

    Parameters
    ----------
    client_id  : Dhan trading account / client ID
    app_id     : API Key from the Dhan portal app
    app_secret : API Secret from the Dhan portal app

    Returns
    -------
    str — the full login URL, e.g.
          https://auth.dhan.co/login/consentApp-login?consentAppId=<uuid>
    """
    login = DhanLogin(client_id)
    consent_app_id = login.generate_login_session(app_id, app_secret)
    return f"https://auth.dhan.co/login/consentApp-login?consentAppId={consent_app_id}"


def exchange_token(token_id: str, client_id: str, app_id: str, app_secret: str) -> str:
    """
    Step 3 of the Dhan OAuth flow.

    Exchanges the tokenId received in the redirect URL callback for the
    real access token.

    Parameters
    ----------
    token_id   : value of ?tokenId= in the callback redirect URL
    client_id  : Dhan trading account / client ID
    app_id     : API Key
    app_secret : API Secret

    Returns
    -------
    str — the access token to store in DHAN_ACCESS_TOKEN

    Raises RuntimeError if the token cannot be extracted from Dhan's response.
    """
    login  = DhanLogin(client_id)
    result = login.consume_token_id(token_id, app_id, app_secret)

    logger.debug(f"Dhan consume_token_id raw response: {result}")

    # Dhan's response format is not documented with certainty — try all known keys.
    if isinstance(result, dict):
        token = (
            result.get("access-token")
            or result.get("accessToken")
            or result.get("access_token")
            or result.get("tokenId")
        )
        # Some versions nest inside a "data" key
        if not token and isinstance(result.get("data"), dict):
            d = result["data"]
            token = (
                d.get("access-token")
                or d.get("accessToken")
                or d.get("access_token")
            )
        if token:
            return str(token)
        raise RuntimeError(
            f"access token not found in Dhan response. "
            f"Raw response logged at DEBUG level. Keys received: {list(result.keys())}"
        )

    # Some SDK versions may return the token string directly
    if isinstance(result, str) and len(result) > 10:
        return result

    raise RuntimeError(f"Unexpected Dhan token response type {type(result)}: {result}")


# ── Reactive auth-expiry self-heal ────────────────────────────────────────────
#
# When a Dhan REST call returns a CONFIRMED auth-expiry failure, stop pretending
# Dhan is connected: (a) clear app_state.dhan_authenticated (the header badge,
# otherwise only cleared by logout), and (b) if DHAN_AUTO_LOGIN is on, schedule
# ONE debounced unattended re-login so the session self-heals.
#
# Keys STRICTLY on auth-expiry signatures, never rate-limit/transient failures
# (callers handle those with a short-TTL last-good cache). A rate-limit must not
# clear the auth flag or trigger a re-login storm.

_AUTH_HEAL_DEBOUNCE: float = 120.0   # seconds — min gap between reactive heals.
                                     # Enforced via the SHARED slot on
                                     # dhan_ticker_supervisor (see
                                     # _claim_relogin_slot), so this healer
                                     # coordinates with the daily loop and the
                                     # auth watchdog.

# ── Failure classification ────────────────────────────────────────────────────
#
# Classification is STRUCTURAL: the error_code is authoritative; text is used
# only when Dhan gave no code at all. Dhan can return
#   {'error_code': 'DH-906', 'error_type': 'Order_Error',
#    'error_message': 'Invalid Token'}
# where the text says "token" but DH-906 is the ORDER_ERROR class. Matching on
# text there clears a working session and forces a re-mint, which (since a mint
# invalidates the previous token) recreates the symptom: a self-sustaining flap.
#
# Dhan's error taxonomy (from their docs):
#   DH-901 Invalid Authentication   ← auth
#   DH-902 Invalid Access
#   DH-903 User Account
#   DH-904 Rate Limit
#   DH-905 Input Exception
#   DH-906 Order Error              ← NOT auth, whatever the message says
#   DH-907 Data Error
_AUTH_ERROR_CODES = ("dh-901", "dh-808", "dh-809")
_AUTH_ERROR_TYPES = ("invalid_authentication", "invalid authentication")

# Codes that are explicitly NOT authentication problems, even when their
# error_message contains auth-sounding words. Listed rather than inferred so a
# future Dhan message change cannot silently reopen the flap described above.
# New Dhan codes are added to these tables, not to the text-marker list.
_NON_AUTH_ERROR_CODES = ("dh-902", "dh-903", "dh-904", "dh-905", "dh-906", "dh-907")

# Codes that are not failures at all — Dhan reports an EMPTY result as a failure
# envelope, e.g. an empty demat book on /v2/holdings:
#   {'error_code': 'DH-1111', 'error_type': 'HOLDING_ERROR',
#    'error_message': 'No holdings available'}
# Counting it as a failure grows the shared REST backoff, which in turn makes
# verify_session_state() return UNKNOWN and stalls every healer.
_BENIGN_EMPTY_ERROR_CODES = ("dh-1111",)


def _is_benign_empty(remarks) -> bool:
    """True when Dhan's failure envelope actually means 'no rows'."""
    try:
        code, _etype, _msg = _remarks_fields(remarks)
        return bool(code) and any(c in code for c in _BENIGN_EMPTY_ERROR_CODES)
    except Exception:
        return False

# Text fallback — used ONLY when the envelope carries no structured error_code.
# Deliberately narrow: no "unauthorized" (Dhan uses it for data-API entitlement
# problems) and no bare "invalid token" (that is the DH-906 text above).
_AUTH_EXPIRY_MARKERS = (
    "invalid_authentication",
    "invalid authentication",
    "token is expired",
    "token expired",
    "access token is expired",
    "dh-901",
    "dh-808",
    "dh-809",
)

# Classification results
AUTH_FAILURE     = "auth"       # the token is genuinely rejected
NOT_AUTH_FAILURE = "not_auth"   # a real failure, but nothing to do with the token
UNKNOWN_FAILURE  = "unknown"    # we cannot tell — MUST be treated as "do nothing"
# DH-906 whose error_message names the token. Dhan reuses DH-906 as a
# catch-all, so this signature is genuinely ambiguous: it is what a rejected
# token looks like on /fundlimit, AND what some order rejections look like on
# /orders. It is therefore NOT a synonym for AUTH_FAILURE — callers decide,
# based on which endpoint they are, whether it is credible:
#   • /fundlimit, /positions, /holdings — no order to get wrong, so an
#     "Order_Error" here is a lie and the token is the only live hypothesis;
#   • order placement/modify — a genuine order error is entirely plausible,
#     so treat as NOT_AUTH and never re-mint on it.
AUTH_SUSPECTED   = "auth_suspected"

# Endpoints that cannot, even in principle, produce a genuine "Order_Error":
# they take no order arguments. A DH-906 here is structurally impossible as an
# order rejection.
_ORDERLESS_CALLS = ("fundlimit", "positions", "holdings", "profile", "funds")

# Corroboration window: distinct ORDERLESS endpoints seeing a token-flavoured
# DH-906 close together. One endpoint is ambiguous; several unrelated ones
# failing inside two minutes points at the token.
_DH906_CORROBORATE_S: float = 120.0
_dh906_seen: dict = {}          # {call: monotonic ts of last token-ish DH-906}


def _note_dh906(call: str) -> None:
    """Record a token-flavoured DH-906 against an endpoint."""
    try:
        _dh906_seen[str(call)] = time.monotonic()
    except Exception:
        pass


def dh906_corroboration() -> int:
    """How many DISTINCT endpoints have reported a token-flavoured DH-906 inside
    the corroboration window. >= 2 is strong evidence the token, not the
    request, is the problem."""
    now = time.monotonic()
    stale = [k for k, ts in _dh906_seen.items() if now - ts > _DH906_CORROBORATE_S]
    for k in stale:
        _dh906_seen.pop(k, None)
    return len(_dh906_seen)


def _is_orderless_call(call: str) -> bool:
    c = str(call or "").lower()
    return any(x in c for x in _ORDERLESS_CALLS)


def _remarks_fields(remarks) -> tuple:
    """Return (error_code, error_type, error_message) lowercased, from a Dhan
    `remarks` value that may be a dict (HTTP error) or a bare string (network
    exception, per dhanhq.dhan_http._parse_response)."""
    if isinstance(remarks, dict):
        return (
            str(remarks.get("error_code")   or "").lower(),
            str(remarks.get("error_type")   or "").lower(),
            str(remarks.get("error_message") or "").lower(),
        )
    return ("", "", str(remarks or "").lower())


def classify_failure(remarks) -> str:
    """
    Classify a Dhan failure envelope's `remarks` as AUTH / NOT_AUTH / UNKNOWN.

    Only AUTH may clear the auth flag or trigger a re-login. UNKNOWN explicitly
    means "we could not tell", and the correct response to that is to do
    nothing — re-minting on a guess is destructive (it invalidates the token
    currently in use).
    """
    code, etype, msg = _remarks_fields(remarks)

    # 1. Structured code wins, in both directions.
    if code:
        if any(c in code for c in _AUTH_ERROR_CODES):
            return AUTH_FAILURE
        # DH-906 + a message naming the token: ambiguous by construction, so it
        # gets its own verdict. Forcing it to auth causes a re-mint flap;
        # forcing it to not_auth can leave a dead token unhealed indefinitely.
        # The caller decides based on its endpoint (see AUTH_SUSPECTED).
        if "dh-906" in code and ("token" in msg or "authenticat" in msg):
            return AUTH_SUSPECTED
        if any(c in code for c in _NON_AUTH_ERROR_CODES):
            return NOT_AUTH_FAILURE
    if etype and any(t in etype for t in _AUTH_ERROR_TYPES):
        return AUTH_FAILURE
    if etype and "error" in etype and not code:
        # An error_type with no code at all — e.g. "Order_Error". Not auth.
        if not any(t in etype for t in _AUTH_ERROR_TYPES):
            return NOT_AUTH_FAILURE

    # 2. No usable structure → fall back to the narrow text markers.
    if code or etype:
        # We HAD structure and it matched nothing known: don't guess "auth".
        return UNKNOWN_FAILURE
    blob = " ".join(x for x in (code, etype, msg) if x)
    if any(marker in blob for marker in _AUTH_EXPIRY_MARKERS):
        return AUTH_FAILURE
    return UNKNOWN_FAILURE


def _looks_like_auth_expiry(detail) -> bool:
    """True only when a Dhan failure is a CONFIRMED token-identity failure."""
    return classify_failure(detail) == AUTH_FAILURE


# ── Tri-state session verification ────────────────────────────────────────────
#
# The dhanhq SDK returns the SAME failure envelope for a rejected token, an HTTP
# 5xx, a rate-limit and a socket timeout (dhan_http._parse_response wraps every
# exception as {'status':'failure','remarks':str(e),'data':''}), so a bool probe
# cannot tell "network hiccup" from "token dead". The probe is tri-state and
# only VERIFY_INVALID authorises destructive action.
VERIFY_VALID:   str = "valid"
VERIFY_INVALID: str = "invalid"
VERIFY_UNKNOWN: str = "unknown"


def verify_session_state(force: bool = False) -> str:
    """
    Probe the stored token. Returns VERIFY_VALID / VERIFY_INVALID / VERIFY_UNKNOWN.

    VERIFY_UNKNOWN covers everything we cannot attribute to the token: network
    errors, timeouts, rate limits, 5xx, unparseable payloads, and any failure
    whose error_code is not an authentication code. Callers MUST NOT clear the
    auth flag or re-mint on UNKNOWN.

    `force=True` bypasses the shared REST backoff. Reserved for low-frequency
    diagnostic probes (the auth watchdog, ~one call per 90 s). Without it, a
    dead token's own failures keep the gate shut, high-frequency pollers grab
    every reopening, and the probe returns UNKNOWN (= do nothing) forever: a
    diagnostic suppressed by the condition it diagnoses. High-frequency callers
    must never force: that is how call storms sustain themselves.
    """
    if not (settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN):
        return VERIFY_INVALID          # nothing configured — genuinely not usable
    if not force and not dhan_quota.rest_gate_open("trading"):
        # Backed off: no evidence about the token either way.
        dhan_quota.note_rest_suppressed()
        return VERIFY_UNKNOWN
    try:
        dhan = get_dhan()
        raw = dhan.get_fund_limits() if hasattr(dhan, "get_fund_limits") else {}
        if not isinstance(raw, dict):
            return VERIFY_UNKNOWN
        if str(raw.get("status", "")).lower() == "success":
            dhan_quota.note_rest_success("fundlimit")
            return VERIFY_VALID

        remarks = raw.get("remarks")
        dhan_quota.note_rest_failure("fundlimit", remarks)
        verdict = classify_failure(remarks)
        if verdict == AUTH_FAILURE:
            return VERIFY_INVALID
        if verdict == AUTH_SUSPECTED:
            # This probe IS /fundlimit, an orderless endpoint: an "Order_Error"
            # here is not coherent, so the token is the only live hypothesis
            # (observed: one fresh token fixing /fundlimit, /positions and
            # /orders at once).
            #
            # Still not a licence to re-mint on one response: the watchdog
            # requires WATCHDOG_CONFIRM_FAILS consecutive verdicts 90 s apart,
            # plus the mint circuit breaker, the shared slot and the daily
            # budget. Layered confirmation, not blacklisting the code, is what
            # prevents a flap.
            _note_dh906("fundlimit")
            logger.warning(
                "Dhan verify_session: DH-906 token rejection on /fundlimit "
                f"(an orderless endpoint) — treating as INVALID "
                f"[corroborating endpoints: {dh906_corroboration()}]."
            )
            return VERIFY_INVALID
        if verdict == NOT_AUTH_FAILURE:
            # A real failure that says nothing about the token.
            logger.info(
                f"Dhan verify_session: non-auth failure ({remarks!r}) — "
                f"treating token state as UNKNOWN, not dead."
            )
            return VERIFY_UNKNOWN

        # Some SDK builds return the fund payload directly without a status
        # wrapper; a populated dict there still proves the token works.
        data = raw.get("data", raw)
        if isinstance(data, dict) and data:
            return VERIFY_VALID
        return VERIFY_UNKNOWN
    except Exception as exc:
        logger.warning(f"Dhan session verification errored: {exc}")
        return VERIFY_UNKNOWN


def _log_auth_event(event: str, payload: dict) -> None:
    """Event-log helper that can never break the caller's error path."""
    try:
        from database import log_event as _le
        _le(None, event, payload)
    except Exception:
        pass


# ── Forced probe slot ────────────────────────────────────────────────────────
#
# verify_session_state() returns UNKNOWN whenever the REST gate is shut, and
# during a real outage the gate is ALWAYS shut (the outage shuts it), so an
# ungated reactive confirm could never conclude. The confirming probe also
# calls note_rest_failure() itself, so a first probe shuts the gate on any
# second one. The reactive path therefore gets the same low-frequency
# exemption as the watchdog: one forced probe per _FORCED_PROBE_GAP_S, shared
# across all reactive callers, so the confirm can never become a load source.
_FORCED_PROBE_GAP_S: float = 90.0
_forced_probe_next_ts: float = 0.0


def _claim_forced_probe() -> bool:
    """True when a reactive caller may spend a backoff-bypassing probe."""
    global _forced_probe_next_ts
    now = time.monotonic()
    if now < _forced_probe_next_ts:
        return False
    _forced_probe_next_ts = now + _FORCED_PROBE_GAP_S
    return True


def _strong_auth_evidence(detail) -> bool:
    """
    True when the failure carries STRUCTURAL proof of a token problem that does
    not depend on a probe succeeding:

      * a real Dhan authentication code (DH-901 / 808 / 809), which is
        unambiguous by construction; or
      * corroboration >= 2 — two or more DISTINCT orderless endpoints
        (/fundlimit, /positions, /holdings) reporting a token-flavoured DH-906
        inside the 120 s window. One is ambiguous. Two unrelated argument-free
        endpoints agreeing is not a coincidence.

    It authorises ESCALATION to the watchdog when a probe was inconclusive,
    never a direct mint: the watchdog still applies every budget,
    circuit-breaker and slot check.
    """
    try:
        code, _etype, _msg = _remarks_fields(detail)
        if code and any(c in code for c in _AUTH_ERROR_CODES):
            return True
        return dh906_corroboration() >= 2
    except Exception:
        return False


def _escalate_to_watchdog(source: str, detail, state: str,
                          strong: bool = False) -> bool:
    """
    An auth failure we could not confirm, but whose structural evidence is
    strong. Rather than dropping the diagnosis, hand it to the auth watchdog
    via the flag it consumes safely: it skips the probe but still passes every
    budget / circuit / shared-slot gate.

    `strong=True` lets a caller assert evidence this function cannot see for
    itself — used by the sustained-rejection path, whose evidence is DURATION
    (N consecutive rejections over S seconds on an argument-free endpoint)
    rather than corroboration across endpoints.

    Returns True when the escalation was raised.
    """
    # VERIFY_VALID is positive proof the token works, not an inconclusive answer.
    # Escalating past it would destroy a live token on the strength of a message
    # string (a flap). Only an INCONCLUSIVE probe may be escalated past.
    if state == VERIFY_VALID:
        logger.info(
            f"Dhan auth-expiry via {source}: probe says the token is VALID — "
            f"no escalation, the failure is not the token."
        )
        return False
    if not (strong or _strong_auth_evidence(detail)):
        return False
    try:
        import app_state
        app_state.dhan_heal_requested = True
    except Exception:
        return False
    logger.warning(
        f"Dhan auth-expiry via {source}: probe was {state!r} but the structural "
        f"evidence is strong (auth code or corroboration "
        f"{dh906_corroboration()}) — escalating to the auth watchdog rather "
        f"than discarding the diagnosis."
    )
    _log_auth_event("DHAN_HEAL_ESCALATED", {
        "source":        source,
        "verify_state":  state,
        "corroboration": dh906_corroboration(),
        "detail":        str(detail)[:300],
    })
    return True


def _note_auth_failure(source: str, detail) -> None:
    """
    React to a SUSPECTED Dhan auth-expiry failure.

    Two hard rules:

    1. CLASSIFY STRUCTURALLY, NOT BY TEXT. `detail` is passed through unchanged
       (dict or string) so classify_failure() can read Dhan's error_code;
       stringifying it loses the code (DH-906 "Invalid Token" would then look
       like a dead token).

    2. ONLY VERIFY_INVALID AUTHORISES ACTION. verify_session_state() returning
       UNKNOWN — a timeout, a rate limit, a 5xx, a non-auth failure — means we do
       NOTHING. Minting a replacement token invalidates the one currently in use,
       so guessing wrong doesn't just waste a call, it manufactures the outage.

    Safe from sync code, a worker thread, or the event loop. Never raises.
    """
    try:
        verdict = classify_failure(detail)
        # The event NAME follows the verdict, so a non-auth rejection is never
        # logged as an auth incident (that sends investigations the wrong way).
        # A token-flavoured DH-906 on an ORDERLESS endpoint is promoted to a
        # real auth suspicion; on an order endpoint it stays not_auth, because
        # there a genuine order rejection is entirely plausible.
        if verdict == AUTH_SUSPECTED:
            if _is_orderless_call(source):
                _note_dh906(source)
                verdict = AUTH_FAILURE
            else:
                verdict = NOT_AUTH_FAILURE

        _log_auth_event(
            "DHAN_AUTH_EXPIRY_DETECTED" if verdict == AUTH_FAILURE
            else "DHAN_REST_REJECTED",
            {
                "source":        source,
                "verdict":       verdict,
                "corroboration": dh906_corroboration(),
                "detail":        str(detail)[:300],
            },
        )
        if verdict != AUTH_FAILURE:
            # Logged for visibility, then dropped (e.g. DH-906 on an order call).
            logger.info(
                f"Dhan failure via {source} classified {verdict!r} "
                f"({str(detail)[:160]!r}) — not an auth problem, ignoring."
            )
            return

        logger.warning(
            f"Dhan possible auth expiry via {source} ({str(detail)[:160]!r}) — "
            f"verifying before acting."
        )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        # ── Worker-thread path: no event loop, so blocking here is fine ───────
        if loop is None:
            # force=True when the slot is free: on a worker thread this is the
            # ONLY probe for this failure, and an ungated one returns UNKNOWN
            # for the whole outage (see the forced probe slot above).
            state = verify_session_state(force=_claim_forced_probe())
            if state != VERIFY_INVALID:
                _note_not_confirmed(source, detail, state)
                _escalate_to_watchdog(source, detail, state)
                return
            import app_state
            if app_state.dhan_authenticated:
                app_state.dhan_authenticated = False
                logger.warning(
                    f"Dhan auth expiry CONFIRMED via {source}; cleared "
                    f"dhan_authenticated so the badge reflects reality."
                )
            _log_auth_event("DHAN_TOKEN_LOST",
                            {"detected_by": f"{source} (worker thread)"})
            note_token_death(f"{source} (worker thread)")

            # We hold real evidence (VERIFY_INVALID), so it must reach the heal
            # rather than be deferred to loops that may be unable to act (the
            # daily loop may have finished for the day; the watchdog may be
            # starved of the REST gate). Primary: schedule onto the main loop
            # captured at startup. Fallback: raise a flag the watchdog consumes
            # without re-probing.
            _loop = getattr(app_state, "main_loop", None)
            if _loop is not None and not _loop.is_closed():
                try:
                    # confirmed=True: never re-prove a VERIFY_INVALID. This
                    # probe just shut the REST gate, so a re-probe returns
                    # UNKNOWN and the heal would be dropped as a false positive.
                    # When a diagnosis is expensive to obtain, hand it over.
                    asyncio.run_coroutine_threadsafe(
                        _confirm_and_heal(f"{source} (worker thread)", detail,
                                          confirmed=True), _loop
                    )
                    logger.info(
                        "Dhan auth-heal: dispatched from worker thread onto the "
                        "main event loop."
                    )
                    return
                except Exception as exc:
                    logger.warning(
                        f"Dhan auth-heal: could not dispatch to the main loop "
                        f"({exc}) — falling back to the watchdog flag."
                    )
            app_state.dhan_heal_requested = True
            logger.warning(
                "Dhan auth-heal: no usable event loop from this thread — flagged "
                "dhan_heal_requested for the auth watchdog to action."
            )
            return

        loop.create_task(_confirm_and_heal(source, detail))

    except Exception as exc:
        # Never let self-heal bookkeeping break the caller's error path.
        logger.warning(
            f"_note_auth_failure swallowed an unexpected error "
            f"({type(exc).__name__}: {exc}).",
            exc_info=True,
        )


def _note_not_confirmed(source: str, detail, state: str) -> None:
    """An auth-looking failure that the probe did not confirm. Change nothing."""
    logger.warning(
        f"Dhan auth-expiry suspected via {source} ({str(detail)[:160]!r}) but "
        f"verify_session_state() returned {state!r} — NOT acting. Only a "
        f"confirmed-invalid token justifies a re-mint."
    )
    _log_auth_event("DHAN_AUTH_EXPIRY_FALSE_POSITIVE", {
        "source":       source,
        "verify_state": state,
        "detail":       str(detail)[:300],
    })


# ── Heal accounting: an attempt is not a destruction ─────────────────────────
#
# The daily caps exist to limit DESTRUCTION: a successful mint invalidates the
# live token. A FAILED mint destroys nothing. Charging failures against the
# destruction budget lets a broken auth endpoint (e.g. "Invalid TOTP") burn
# every healer's allowance early and leave no recovery path for the session.
#
# Two budgets, therefore:
#   • DESTRUCTIVE (per-healer, small, e.g. 2/day) — charged on SUCCESS only.
#   • ATTEMPT (shared, below) — charged on every try, with a minimum gap, so we
#     never spin Dhan's auth API when login itself is broken.
_HEAL_ATTEMPT_MAX_PER_DAY:  int   = 6
_HEAL_ATTEMPT_GAP_S:        float = 120.0   # Dhan rate-limits token generation
_HEAL_ATTEMPT_GAP_TOTP_S:   float = 300.0   # back off harder after Invalid TOTP
_heal_attempt_date:    str   = ""
_heal_attempt_count:   int   = 0
_heal_next_attempt_ts: float = 0.0


def _heal_attempt_roll_day() -> None:
    global _heal_attempt_date, _heal_attempt_count
    today = time.strftime("%Y-%m-%d")
    if _heal_attempt_date != today:
        _heal_attempt_date  = today
        _heal_attempt_count = 0


def heal_attempt_allowed(source: str = "") -> bool:
    """True when another unattended login ATTEMPT is permitted right now."""
    _heal_attempt_roll_day()
    if _heal_attempt_count >= _HEAL_ATTEMPT_MAX_PER_DAY:
        logger.info(
            f"Dhan heal attempt refused ({source}): {_heal_attempt_count} login "
            f"attempts already today (cap {_HEAL_ATTEMPT_MAX_PER_DAY})."
        )
        return False
    remaining = _heal_next_attempt_ts - time.monotonic()
    if remaining > 0:
        logger.info(
            f"Dhan heal attempt refused ({source}): {remaining:.0f}s left on the "
            f"inter-attempt gap."
        )
        return False
    return True


def note_heal_attempt(source: str = "") -> None:
    """Charge one login ATTEMPT and arm the minimum gap."""
    global _heal_attempt_count, _heal_next_attempt_ts
    _heal_attempt_roll_day()
    _heal_attempt_count += 1
    _heal_next_attempt_ts = time.monotonic() + _HEAL_ATTEMPT_GAP_S
    _log_auth_event("DHAN_HEAL_ATTEMPT", {
        "source":   source,
        "attempt":  f"{_heal_attempt_count}/{_HEAL_ATTEMPT_MAX_PER_DAY}",
    })


def note_heal_result(source: str, ok: bool, error=None) -> None:
    """Report the outcome. A TOTP rejection widens the gap — repeated auth calls
    are the leading suspect for Dhan answering 'Invalid TOTP' to a valid code."""
    global _heal_next_attempt_ts
    if ok:
        _heal_next_attempt_ts = 0.0
        return
    blob = str(error or "").lower()
    gap  = _HEAL_ATTEMPT_GAP_TOTP_S if "totp" in blob else _HEAL_ATTEMPT_GAP_S
    _heal_next_attempt_ts = time.monotonic() + gap
    logger.warning(
        f"Dhan heal via {source} failed — next attempt not before {gap:.0f}s "
        f"({_heal_attempt_count}/{_HEAL_ATTEMPT_MAX_PER_DAY} attempts used today)."
    )


def heal_attempts_today() -> int:
    _heal_attempt_roll_day()
    return _heal_attempt_count


def _claim_relogin_slot(min_gap_s: float) -> bool:
    """
    Take the re-login debounce slot shared with dhan_ticker_supervisor and the
    auth watchdog, so the three healers can never fire together into Dhan's
    ~2-minute token-generation rate limit. Fails OPEN if the supervisor is
    unavailable — a missing debounce beats a heal that never runs.
    """
    try:
        from dhan_ticker_supervisor import dhan_supervisor
        return dhan_supervisor.claim_relogin_slot(min_gap_s)
    except Exception:
        return True


# ── Sustained rejection: the one case DH-906 SHOULD trigger a re-mint ────────
#
# Dhan can report a dead token as HTTP 400 DH-906 "Invalid Token", which the
# classifier (correctly, for a single response) treats as non-auth. The
# distinction is TIME, not classification:
#
#   • ONE DH-906 says nothing about the token   → never react
#   • DH-906 for minutes straight, on an endpoint with no arguments to get
#     wrong, with the WebSocket still healthy → the token is the only thing
#     left we can change  → one guarded re-mint
#
# Nothing here relaxes the classifier. verify_session_state() is deliberately
# NOT consulted: during such an outage it returns UNKNOWN every time (fundlimit
# fails the same way), which is why the normal heal path cannot fire.
#
# Guarded by: the DHAN_AUTO_LOGIN flag, heal_allowed() (the rolling mint
# circuit breaker), the shared re-login slot, and its own daily cap. Worst case
# it costs two mints in a day and says so on Telegram.
_SUSTAINED_REJECT_N: int   = 8       # consecutive failures on ONE endpoint
_SUSTAINED_REJECT_S: float = 240.0   # …and the streak must have lasted this long
_SUSTAINED_MAX_PER_DAY: int = 2

_sustained_heal_date: str = ""
_sustained_heal_count: int = 0


def _looks_like_persistent_token_rejection(detail) -> bool:
    """Narrow on purpose: a DH-906 whose message mentions the token.
 Deliberately not "any non-auth
    failure" — a malformed request or a Dhan-side outage must NOT be able to
    trigger a re-mint no matter how long it lasts, because minting invalidates
    the token currently in use.
    """
    code, etype, msg = _remarks_fields(detail)
    return bool(code and "dh-906" in code and "token" in (msg or ""))


def _sustained_budget_left() -> bool:
    global _sustained_heal_date, _sustained_heal_count
    today = time.strftime("%Y-%m-%d")
    if _sustained_heal_date != today:
        _sustained_heal_date  = today
        _sustained_heal_count = 0
    return _sustained_heal_count < _SUSTAINED_MAX_PER_DAY


def _log_sustained_rejection(call: str, streak: int, elapsed: float, detail) -> None:
    """One place that builds the DHAN_SUSTAINED_REJECTION payload, so the three
    dispatch paths below cannot report it differently."""
    _log_auth_event("DHAN_SUSTAINED_REJECTION", {
        "call":          call,
        "consecutive":   streak,
        "failing_for_s": round(elapsed),
        "heal":          f"{_sustained_heal_count}/{_SUSTAINED_MAX_PER_DAY}",
        "detail":        str(detail)[:200],
    })
    logger.warning(
        f"Dhan: {call} rejected with DH-906 for {elapsed:.0f}s "
        f"({streak} consecutive) — attempting ONE re-mint "
        f"({_sustained_heal_count}/{_SUSTAINED_MAX_PER_DAY} today)."
    )


def _maybe_heal_sustained_rejection(call: str, detail) -> None:
    """Fire ONE re-mint when a DH-906 rejection has persisted long enough."""
    global _sustained_heal_count
    try:
        if not _looks_like_persistent_token_rejection(detail):
            return
        streak = dhan_quota.call_fail_streak(call)
        elapsed = dhan_quota.call_failing_for(call)
        if streak < _SUSTAINED_REJECT_N or elapsed < _SUSTAINED_REJECT_S:
            return
        if not settings.DHAN_AUTO_LOGIN:
            logger.warning(
                f"Dhan: {call} has been rejected with DH-906 for {elapsed:.0f}s "
                f"({streak} consecutive) — a re-mint would likely fix it, but "
                f"DHAN_AUTO_LOGIN is off."
            )
            return
        if not _sustained_budget_left():
            return
        if not heal_allowed(f"sustained:{call}"):
            return
        if not heal_attempt_allowed(f"sustained:{call}"):
            return
        if not _claim_relogin_slot(_AUTH_HEAL_DEBOUNCE):
            return

        # ── Resolve a dispatch target BEFORE spending anything ───────────────
        # The usual caller path (note_rest_failure ← verify_session_state, run
        # via asyncio.to_thread) has NO running loop. Charging the shared
        # attempt budget before knowing we can dispatch would let undeliverable
        # "attempts" exhaust it and lock out every healer while minting nothing.
        # An attempt that cannot reach the auth API must not be charged.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            # Worker thread: dispatch onto the main loop captured at startup
            # (same pattern as _note_auth_failure()).
            try:
                import app_state
                _main = getattr(app_state, "main_loop", None)
            except Exception:
                _main = None
            if _main is not None and not _main.is_closed():
                note_heal_attempt(f"sustained:{call}")
                _log_sustained_rejection(call, streak, elapsed, detail)
                asyncio.run_coroutine_threadsafe(
                    _heal_sustained(call, streak, elapsed, detail), _main
                )
                return
            # No loop at all. Escalate to the watchdog — sustained DH-906 on an
            # orderless endpoint is exactly the structural evidence it will act
            # on — and charge NOTHING, because nothing was attempted.
            _log_sustained_rejection(call, streak, elapsed, detail)
            # strong=True: reaching here already required the persistent
            # token-rejection signature for _SUSTAINED_REJECT_N failures over
            # _SUSTAINED_REJECT_S seconds on one endpoint. Duration evidence
            # needs no cross-endpoint corroboration on top.
            if not _escalate_to_watchdog(f"sustained:{call}", detail,
                                         "not_probed", strong=True):
                logger.info(
                    "Dhan sustained-rejection heal: no event loop and no "
                    "watchdog escalation available — deferred (budget kept)."
                )
            return

        # NOTE: _sustained_heal_count is NOT incremented here. It is the
        # DESTRUCTIVE budget and is charged in _heal_sustained() only once a
        # mint actually succeeds — see the heal-ledger comment above.
        note_heal_attempt(f"sustained:{call}")
        _log_sustained_rejection(call, streak, elapsed, detail)
        loop.create_task(_heal_sustained(call, streak, elapsed, detail))
    except Exception as exc:
        logger.warning(f"_maybe_heal_sustained_rejection swallowed {type(exc).__name__}: {exc}")


async def _heal_sustained(call: str, streak: int, elapsed: float, detail) -> None:
    """Mint one fresh token for a rejection that has persisted, then report."""
    global _sustained_heal_count
    import telegram_alerts
    try:
        from routers.auth import perform_dhan_auto_login
        await perform_dhan_auto_login()
        # Charge the destructive budget only now: a token was really minted, so
        # the previous one was really invalidated. That is the cost this cap
        # exists to bound.
        _sustained_heal_count += 1
        note_heal_result(f"sustained:{call}", True)
        logger.info(f"Dhan sustained-rejection heal: re-login succeeded for {call}.")
        _log_auth_event("DHAN_RELOGIN_OK", {"attempt": "sustained_rejection", "call": call,
                                            "heal": f"{_sustained_heal_count}/{_SUSTAINED_MAX_PER_DAY}"})
        try:
            await telegram_alerts.alert_dhan_sustained_rejection_healed(
                call, streak, int(elapsed)
            )
        except Exception:
            pass
    except Exception as exc:
        note_heal_result(f"sustained:{call}", False, exc)
        logger.warning(f"Dhan sustained-rejection heal FAILED: {exc}")
        _log_auth_event("DHAN_RELOGIN_FAILED",
                        {"attempt": "sustained_rejection", "call": call,
                         "budget_kept": True,
                         "error": str(exc)[:300]})
        try:
            await telegram_alerts.alert_dhan_login_failed(
                f"Dhan {call} rejected for {int(elapsed)}s; automatic re-mint FAILED.",
                context=f"error: {str(exc)[:180]}",
            )
        except Exception:
            pass


async def _confirm_and_heal(source: str, detail, confirmed: bool = False) -> None:
    """Confirm the token really is rejected, then clear the flag and re-login.

    `confirmed=True` means the CALLER already obtained a real VERIFY_INVALID and
    this coroutine must not re-probe: the confirming probe itself shut the REST
    gate, so a re-probe returns UNKNOWN and would discard the proof. A confirmed
    diagnosis is consumed, never re-litigated (same as the watchdog's
    dhan_heal_requested path). Every budget, circuit breaker and slot check
    below still applies; only the probe is skipped.
    """
    import app_state
    import telegram_alerts
    try:
        if confirmed:
            state = VERIFY_INVALID
        else:
            state = await asyncio.to_thread(verify_session_state,
                                            _claim_forced_probe())
        if state != VERIFY_INVALID:
            _note_not_confirmed(source, detail, state)
            _escalate_to_watchdog(source, detail, state)
            return

        if app_state.dhan_authenticated:
            app_state.dhan_authenticated = False
            logger.warning(
                f"Dhan auth expiry CONFIRMED via {source}; cleared "
                f"dhan_authenticated so the badge reflects reality."
            )
        # Only report the death if WE established it. When confirmed=True the
        # caller already logged DHAN_TOKEN_LOST and called note_token_death();
        # reporting again would double-count one death (note_token_death is
        # also idempotent per token, as a second guard).
        if not confirmed:
            _log_auth_event("DHAN_TOKEN_LOST", {"detected_by": source})
            note_token_death(source)

        if not settings.DHAN_AUTO_LOGIN:
            return
        if not heal_allowed(f"reactive:{source}"):
            return
        if not _claim_relogin_slot(_AUTH_HEAL_DEBOUNCE):
            logger.info(
                "Dhan reactive auto-heal: another re-login was just attempted — "
                "deferring (the daily loop / watchdog will still recover)."
            )
            return

        try:
            from routers.auth import perform_dhan_auto_login
            await perform_dhan_auto_login()
            # Deliberately NO Telegram on success: a silent self-heal is the
            # system working, and announcing each one is alert spam. Failures
            # and the circuit breaker are what the operator needs to see.
            logger.info("Dhan reactive auto-heal login succeeded.")
            _log_auth_event("DHAN_RELOGIN_OK", {"attempt": "reactive_heal"})
        except Exception as exc:
            logger.warning(f"Dhan reactive auto-heal login failed (non-fatal): {exc}")
            _log_auth_event("DHAN_RELOGIN_FAILED",
                            {"attempt": "reactive_heal", "error": str(exc)[:300]})
            await telegram_alerts.alert_dhan_login_failed(
                "Reactive Dhan auto-heal FAILED.", context=f"error: {str(exc)[:180]}"
            )
    except Exception as exc:
        logger.warning(
            f"_confirm_and_heal swallowed an unexpected error "
            f"({type(exc).__name__}: {exc}) — self-heal did NOT run.",
            exc_info=True,
        )


# ── Direct PIN + TOTP login (no browser redirect) ─────────────────────────────

def DhanLogin_direct(client_id: str, pin: str, totp: str) -> dict:
    """
    Authenticate with Dhan using Trading PIN + 6-digit TOTP (direct login).

    Per the DhanHQ v2 docs, the direct token endpoint takes ONLY query params
    (dhanClientId, pin, totp) and NO headers.  app_id / app_secret belong to the
    SEPARATE OAuth API-key consent flow (generate-consent / consume-consent);
    sending them here makes Dhan return an error envelope with NO token.

      POST https://auth.dhan.co/app/generateAccessToken?dhanClientId=..&pin=..&totp=..

    Prerequisite: TOTP must be enabled on the Dhan account
    (Dhan Web -> DhanHQ Trading APIs -> Setup TOTP).

    Returns the raw response dict (contains 'accessToken' on success).
    Raises RuntimeError on non-200 or a failure envelope, surfacing Dhan's message.
    """
    import requests as _req

    url    = "https://auth.dhan.co/app/generateAccessToken"
    params = {"dhanClientId": client_id, "pin": pin, "totp": totp}

    resp = _req.post(url, params=params, headers={"Accept": "application/json"}, timeout=15)
    try:
        result = resp.json()
    except Exception:
        raise RuntimeError(f"Dhan API {resp.status_code}: non-JSON response {resp.text[:200]!r}")

    logger.debug(f"Dhan generateAccessToken response ({resp.status_code}): {result}")

    if resp.status_code != 200:
        dhan_msg = result.get("message", str(result)) if isinstance(result, dict) else str(result)
        raise RuntimeError(f"Dhan API {resp.status_code}: {dhan_msg}")

    # Dhan returns {"status":"failure","message":"..."} even on HTTP 200 for auth errors
    if isinstance(result, dict) and result.get("status") == "failure":
        dhan_msg = result.get("message", "Unknown Dhan error")
        raise RuntimeError(f"Dhan auth failure: {dhan_msg}")

    return result


def _extract_access_token(result) -> Optional[str]:
    """
    Pull the access token out of a DhanLogin_direct / consume-token response.

    Dhan is inconsistent about the key name and nesting across SDK/API builds,
    so we try every known spelling at the top level and inside a nested "data"
    dict.  Returns None if no token-shaped value is present.
    """
    if isinstance(result, dict):
        token = (
            result.get("access-token")
            or result.get("accessToken")
            or result.get("access_token")
        )
        if not token and isinstance(result.get("data"), dict):
            d = result["data"]
            token = (
                d.get("access-token")
                or d.get("accessToken")
                or d.get("access_token")
            )
        return str(token) if token else None
    if isinstance(result, str) and len(result) > 10:
        return result
    return None


def _emit_totp_diagnostic(seed: str, client_id: str, dhan_msg: str) -> None:
    """
    Log actionable detail when Dhan rejects the TOTP, WITHOUT leaking the seed.
    Distinguishes the two likely causes of a recurring "Invalid TOTP":
      • host clock drift → compare server_utc against real UTC (>15s off ⇒ fix NTP);
      • stale/corrupt in-memory seed → a seed_fp that changes across process
        restarts means the stored TOTP seed is being mangled on decrypt.
    Also writes a DHAN_TOTP_REJECTED event so the failure is visible in the
    event log / TSV export. Never raises.
    """
    import datetime as _dt
    import hashlib as _h
    try:
        seed_clean = (seed or "").strip()
        fp     = _h.sha256(seed_clean.encode()).hexdigest()[:8] if seed_clean else "EMPTY"
        masked = (seed_clean[:2] + "…" + seed_clean[-2:]) if len(seed_clean) >= 6 else "??"
        utc    = _dt.datetime.utcnow().isoformat(timespec="seconds")
        window = int(time.time() // 30)
        logger.warning(
            f"[DhanAutoLogin][TOTP-DIAG] Dhan rejected TOTP for client {client_id}: "
            f"{dhan_msg!r}. server_utc={utc}Z totp_window={window} "
            f"seed_len={len(seed_clean)} seed_fp={fp} seed_masked={masked}. "
            f"If server_utc is off real UTC by >15s the host clock is drifting (fix "
            f"NTP/w32time); if seed_fp changes across restarts the stored TOTP seed "
            f"is being corrupted on decrypt."
        )
        try:
            from database import log_event
            log_event(None, "DHAN_TOTP_REJECTED", {
                "client_id":   client_id,
                "server_utc":  utc,
                "totp_window": window,
                "seed_len":    len(seed_clean),
                "seed_fp":     fp,
                "dhan_msg":    dhan_msg,
            })
        except Exception:
            pass
    except Exception as _diag_exc:
        logger.debug(f"[DhanAutoLogin] TOTP diagnostic failed: {_diag_exc}")


class _DhanTotpRejected(RuntimeError):
    """Dhan rejected the login specifically because of the TOTP code (as
    opposed to missing credentials, a malformed seed, or an unrelated
    failure). auto_login() catches this specifically to retry once (see the
    note there). A plain RuntimeError from the same function is NOT retried."""


def auto_login() -> str:
    """
    Unattended Dhan login — mirror of the Zerodha one-click auto-login, minus
    the headless browser.  Dhan offers a direct PIN+TOTP token endpoint, so we
    just generate a live 6-digit TOTP from the stored BASE32 seed and exchange
    PIN+TOTP for a fresh access token.

    Reads (all from Settings, decrypted at load by config.model_post_init):
        DHAN_CLIENT_ID, DHAN_PIN, DHAN_TOTP_SECRET

    Returns
    -------
    str — the fresh Dhan access token.

    Raises
    ------
    RuntimeError — with a clear, actionable message when credentials are
                   missing/placeholder, pyotp is absent, or Dhan rejects the
                   login.  This function does NOT persist the token; the caller
                   (routers.auth.perform_dhan_auto_login) is responsible for
                   set_access_token() + _save_to_env().
    """
    client_id = (settings.DHAN_CLIENT_ID or "").strip()
    pin       = (settings.DHAN_PIN or "").strip()
    seed      = (settings.DHAN_TOTP_SECRET or "").strip()

    missing = [
        name for name, val in {
            "DHAN_CLIENT_ID":   client_id,
            "DHAN_PIN":         pin,
            "DHAN_TOTP_SECRET": seed,
        }.items()
        if not val or val.startswith("YOUR_")
    ]
    if missing:
        raise RuntimeError(
            f"Cannot Dhan auto-login — missing/placeholder values: {', '.join(missing)}. "
            f"Set the Trading PIN and the BASE32 TOTP seed in Settings → Dhan, "
            f"then enable daily auto-login."
        )

    try:
        import pyotp
    except ImportError as exc:
        raise RuntimeError("pyotp package not installed. Run: pip install pyotp") from exc

    # Dhan can answer a correct TOTP with "Invalid TOTP" when the login lands
    # too close to another login on the same account (another app, or our own
    # prior try): its endpoint appears to throttle rapid successive logins
    # under this generic message. (Observed with an accurate clock and a
    # verified secret.) So: one short, jittered retry. A genuinely wrong secret
    # fails both times and only delays the alert ~20-30 s; a collision usually
    # clears and self-heals.
    _TOTP_RETRY_DELAY_RANGE_S = (20.0, 30.0)

    def _attempt():
        """One PIN+TOTP login try. Returns (token, result_dict). Raises
        _DhanTotpRejected when Dhan blamed the TOTP specifically (retry-
        worthy) or plain RuntimeError for anything else (not retried)."""
        # Generate the live code immediately before the call to avoid a stale 30 s window.
        try:
            _totp = pyotp.TOTP(seed)
            # Boundary guard on BOTH edges: a code about to expire can die in
            # flight, and if our clock LEADS Dhan's, a code generated just after
            # our rollover is one Dhan has not reached yet. Generating mid-window
            # costs at most ~26 s and tolerates several seconds of skew.
            _remaining = _totp.interval - (time.time() % _totp.interval)
            _elapsed   = _totp.interval - _remaining
            if _remaining < 4 or _elapsed < 2:
                _sleep_for = (_remaining + 4.0) if _remaining < 4 else (2.0 - _elapsed)
                logger.info(
                    f"[DhanAutoLogin] TOTP window at {_elapsed:.1f}s/{_totp.interval}s "
                    f"(too close to an edge) — waiting {_sleep_for:.1f}s before generating."
                )
                time.sleep(_sleep_for)
            totp_code = _totp.now()
        except Exception as exc:
            raise RuntimeError(
                f"Could not generate a TOTP from DHAN_TOTP_SECRET ({exc}). "
                f"It must be the permanent BASE32 seed (e.g. JBSWY3DPEHPK3PXP), "
                f"not a live 6-digit code."
            ) from exc

        logger.info(f"[DhanAutoLogin] Generating fresh access token for client {client_id}…")
        try:
            _result = DhanLogin_direct(client_id, pin, totp_code)
        except Exception as exc:
            # Emit an actionable, non-secret-leaking diagnostic for "Invalid TOTP".
            _rejected = "invalid totp" in str(exc).lower()
            if _rejected:
                _emit_totp_diagnostic(seed, client_id, str(exc))
                raise _DhanTotpRejected(str(exc)) from exc
            raise
        _token = _extract_access_token(_result)
        if not _token:
            _msg = _result.get("message") if isinstance(_result, dict) else None
            # The common "Invalid TOTP" path: Dhan answers HTTP 200 with no token
            # and that message, so DhanLogin_direct() returns normally and the
            # except-clause above never runs. The diagnostic must fire here too,
            # or clock skew / seed corruption / Dhan-side throttling stay
            # indistinguishable.
            _rejected = bool(_msg and "totp" in str(_msg).lower())
            if _rejected:
                _emit_totp_diagnostic(seed, client_id, str(_msg))
            _err_cls = _DhanTotpRejected if _rejected else RuntimeError
            raise _err_cls(
                "Dhan auto-login: no access token in response"
                + (f" — Dhan says: {_msg}." if _msg else ".")
                + " Verify the PIN and that TOTP is enabled on Dhan Web → DhanHQ "
                  "Trading APIs → Setup TOTP."
            )
        return _token, _result

    try:
        token, result = _attempt()
    except _DhanTotpRejected:
        # One short, jittered retry — see the note above
        # _TOTP_RETRY_DELAY_RANGE_S. Only reached for a TOTP-specific
        # rejection; missing credentials or a malformed seed raise plain
        # RuntimeError from _attempt() and are never retried here.
        _delay = random.uniform(*_TOTP_RETRY_DELAY_RANGE_S)
        logger.warning(
            f"[DhanAutoLogin] First attempt rejected (Invalid TOTP) — retrying once "
            f"in {_delay:.1f}s in case this was a momentary collision with another "
            f"app's Dhan login rather than a bad secret."
        )
        try:
            from database import log_event
            log_event(None, "DHAN_TOTP_RETRY", {
                "client_id": client_id,
                "delay_s":   round(_delay, 1),
            })
        except Exception:
            pass
        time.sleep(_delay)
        token, result = _attempt()   # a second rejection propagates as-is

    # Capture Dhan's own expiryTime from the response (the authoritative answer
    # to "how long does this token live?").
    global _last_token_expiry
    try:
        _last_token_expiry = str(result.get("expiryTime") or "") if isinstance(result, dict) else ""
    except Exception:
        _last_token_expiry = ""
    logger.info(
        f"[DhanAutoLogin] Fresh access token obtained for client {client_id}"
        + (f", expires {_last_token_expiry}." if _last_token_expiry else ".")
    )
    return token
