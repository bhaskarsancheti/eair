"""
firstock_auth.py — Firstock Developer API automated login + shared session store.

THIS FILE IS BYTE-IDENTICAL IN THREE REPOS (keep it that way — copy, never fork):
    kite-terminal   backend/firstock_auth.py
    a sibling app            backend/app/brokers/firstock_auth.py
    sibling app             backend/firstock_auth.py
It imports nothing but the standard library and nothing from any other broker,
so it can sit in any of them unchanged. App-specific wiring (where credentials
live, background loop, HTTP routes, UI) is in each repo's own glue module.

API FACTS (from FIRSTOCK_API_DOCS.md, downloaded 2026-10-10)
------------------------------------------------------------
* POST https://api.firstock.in/V1/login, JSON body:
      userId, password (SHA-256 hex of the plain password), TOTP (6 digits,
      required when TOTP is enabled), vendorCode, apiKey
  -> {"status":"success","data":{"actid","userName","susertoken","email"}}
  The `susertoken` is the session key every other call sends as `jKey`.
* POST /V1/userDetails {userId, jKey} — cheapest auth-gated call; used as the
  session probe (never a login).
* POST /V1/logout {userId, jKey} — invalidates that jKey.
* Failures: {"status":"failed","code":"401","name":"INVALID_JKEY",
  "error":{"field","message"}}. 401/INVALID_JKEY/INVALID_USERID = dead session.
  429 = rate limit. 5xx/503 = server trouble. 403 = forbidden (on this API most
  likely a non-whitelisted IP — SEBI IP whitelisting is mandatory since
  2026-04-01; max two IPs per API key).
* API key (and vendor code) expire after 365 days.
* The docs do NOT state the session lifetime, and do NOT say whether a new
  login invalidates an existing susertoken. Both are treated as unknown, which
  is why this module adopts a sibling's token before ever logging in itself.

WHY A SHARED STORE (lesson paid for on Dhan, 2026-07-31)
-------------------------------------------------------
Several apps on one VPS log into ONE Firstock account. If a login invalidates
earlier sessions, independent re-logins destroy each other's tokens forever (the
Dhan "mint war"). So a login is a CLAIM: verify current -> adopt the shared
token if valid -> take a cross-process lock -> RE-READ the store -> only then
log in, and publish. If logins turn out NOT to invalidate each other, this
costs nothing.

FAIL-OPEN: a missing, corrupt or locked store degrades to "log in yourself";
it never blocks login. Blocking calls (HTTP, lock) — callers on an asyncio loop
must run ensure_session()/login()/verify() via asyncio.to_thread().
"""
from __future__ import annotations

import base64
import calendar
import hashlib
import hmac
import json
import logging
import os
import re
import secrets as _secrets
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional, Tuple

logger = logging.getLogger("firstock_auth")

MODULE_VERSION = "2026-10-10.2"

API_BASE = os.environ.get("FIRSTOCK_API_BASE", "https://api.firstock.in/V1").rstrip("/")
HTTP_TIMEOUT_S = 15.0

# ── verify verdicts ───────────────────────────────────────────────────────────
VERIFY_VALID = "valid"        # Firstock accepted the jKey
VERIFY_INVALID = "invalid"    # Firstock explicitly rejected it (401 / INVALID_JKEY)
VERIFY_UNKNOWN = "unknown"    # could not tell (network, 5xx, 429, 403, odd body)
# UNKNOWN means DO NOTHING. Never read it as "probably dead" — that misreading
# cost the Dhan integration a dozen sessions of self-inflicted re-logins.

# Measured live 2026-10-10 from the VPS: a dead jKey on /userDetails returns
# HTTP 401 {"name":"INVALID_TOKEN","error":{"message":"Session not found or expired"}}
# (the docs say INVALID_JKEY). Any 401 already counts; names are belt-and-braces.
_AUTH_DEAD_NAMES = {"INVALID_JKEY", "INVALID_TOKEN", "INVALID_USERID", "UNAUTHORIZED",
                    "INVALID_SESSION", "SESSION_EXPIRED"}

# Login failure kinds
KIND_CONFIG = "config"        # bad credentials / missing field / IP not whitelisted — retrying won't help
KIND_TOTP = "totp"            # TOTP rejected — retry after the next 30 s window
KIND_RATE = "rate_limit"      # 429
KIND_TRANSIENT = "transient"  # network / 5xx / unparseable
KIND_DEFERRED = "deferred"    # the caller's governor declined to log in right now (not a failure)


class FirstockAuthError(Exception):
    def __init__(self, kind: str, message: str, *, code: str = "", name: str = ""):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.name = name


@dataclass
class Credentials:
    user_id: str
    password_sha256: str
    totp_secret: str
    vendor_code: str
    api_key: str

    def missing(self) -> list:
        return [k for k in ("user_id", "password_sha256", "totp_secret", "vendor_code", "api_key")
                if not str(getattr(self, k) or "").strip()]


# ── small helpers ─────────────────────────────────────────────────────────────

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def sha256_hex(plain: str) -> str:
    return hashlib.sha256((plain or "").encode("utf-8")).hexdigest()


def password_to_sha256(value: str) -> str:
    """Firstock wants the SHA-256 hex of the password. Accept either the plain
    password or an already-hashed 64-hex string (what the docs' online converter
    produces), and always return the lowercase hash. Store only this."""
    v = (value or "").strip()
    if _HEX64.match(v):
        return v.lower()
    return sha256_hex(value or "")


def fingerprint(token: str) -> str:
    """sha256[:8] of a token — safe for logs, never the token itself."""
    return hashlib.sha256((token or "").encode()).hexdigest()[:8] if token else ""


def _normalise_b32(seed: str) -> bytes:
    s = re.sub(r"[\s\-]", "", seed or "").upper()
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s, casefold=True)


def totp_now(seed: str, at: Optional[float] = None, step: int = 30, digits: int = 6) -> str:
    """RFC 6238 TOTP (HMAC-SHA1, 30 s, 6 digits) — what every authenticator app
    produces. Stdlib only so no repo needs pyotp just for this."""
    key = _normalise_b32(seed)
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def validate_totp_secret(seed: str) -> Optional[str]:
    """None if usable, else a human-readable problem."""
    try:
        if len(_normalise_b32(seed)) < 10:
            return "TOTP secret looks too short — paste the full base32 key shown when enabling TOTP."
        return None
    except Exception:
        return "TOTP secret is not valid base32 (letters A-Z and digits 2-7)."


def _post(path: str, body: dict, timeout: float = HTTP_TIMEOUT_S) -> Tuple[int, Optional[dict], str]:
    """(http_status, parsed_json_or_None, error_text). Never raises."""
    url = f"{API_BASE}/{path.lstrip('/')}"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:     # 4xx/5xx still carry Firstock's JSON body
        status = exc.code
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"
    try:
        return status, json.loads(raw.decode("utf-8") or "null"), ""
    except Exception:
        return status, None, f"non-JSON response (HTTP {status}): {raw[:200]!r}"


def _err_fields(js: Optional[dict]) -> Tuple[str, str, str]:
    """(code, name, message) from a Firstock failure envelope."""
    if not isinstance(js, dict):
        return "", "", ""
    err = js.get("error") if isinstance(js.get("error"), dict) else {}
    msg = err.get("message") or js.get("message") or ""
    return str(js.get("code") or ""), str(js.get("name") or ""), str(msg)


# ── REST calls ────────────────────────────────────────────────────────────────

def _seconds_left_in_window(step: int = 30) -> float:
    return step - (time.time() % step)


def login(creds: Credentials, *, totp_edge_guard_s: float = 3.0) -> dict:
    """One login attempt. Returns data dict (with 'susertoken'). Raises
    FirstockAuthError(kind=...) on failure. No internal retries — the caller's
    retry/back-off policy decides, so a broken credential can never loop here."""
    missing = creds.missing()
    if missing:
        raise FirstockAuthError(KIND_CONFIG, f"Firstock credentials incomplete: missing {', '.join(missing)}")
    problem = validate_totp_secret(creds.totp_secret)
    if problem:
        raise FirstockAuthError(KIND_CONFIG, problem)
    # Don't send a code that will roll over in flight.
    left = _seconds_left_in_window()
    if left < totp_edge_guard_s:
        time.sleep(left + 0.5)
    body = {
        "userId": creds.user_id.strip(),
        "password": password_to_sha256(creds.password_sha256),
        "TOTP": totp_now(creds.totp_secret),
        "vendorCode": creds.vendor_code.strip(),
        "apiKey": creds.api_key.strip(),
    }
    status, js, err = _post("login", body)
    if status == 0:
        raise FirstockAuthError(KIND_TRANSIENT, f"Firstock login: network error — {err}")
    if isinstance(js, dict) and js.get("status") == "success":
        data = js.get("data") or {}
        token = (data.get("susertoken") or data.get("jKey") or data.get("userToken") or "").strip()
        if token:
            data = dict(data)
            data["susertoken"] = token
            return data
        raise FirstockAuthError(KIND_TRANSIENT, "Firstock login said success but returned no susertoken")
    code, name, msg = _err_fields(js)
    text = f"{name or 'error'} {('(' + code + ')') if code else ''}: {msg or err or 'no message'}".strip()
    low = f"{name} {msg}".lower()
    if status == 429 or code == "429" or "RATE" in name.upper():
        raise FirstockAuthError(KIND_RATE, f"Firstock login rate-limited — {text}", code=code, name=name)
    if status >= 500 or code.startswith("5"):
        raise FirstockAuthError(KIND_TRANSIENT, f"Firstock server error — {text}", code=code, name=name)
    if "totp" in low or "otp" in low:
        raise FirstockAuthError(KIND_TOTP, f"Firstock rejected the TOTP — {text}. "
                                           "Check the TOTP secret and the server clock.", code=code, name=name)
    if status == 403 or code == "403" or "ip" in low.split() or "whitelist" in low:
        raise FirstockAuthError(KIND_CONFIG, f"Firstock refused this machine — {text}. "
                                             "Is this server's public IP whitelisted on firstock.in/api?",
                                code=code, name=name)
    if js is None:
        raise FirstockAuthError(KIND_TRANSIENT, f"Firstock login: {err}")
    raise FirstockAuthError(KIND_CONFIG, f"Firstock login failed — {text}", code=code, name=name)


def verify(user_id: str, jkey: str) -> Tuple[str, str]:
    """(VERIFY_*, detail). One /userDetails call."""
    if not user_id or not jkey:
        return VERIFY_INVALID, "no session"
    status, js, err = _post("userDetails", {"userId": user_id, "jKey": jkey})
    if status == 0:
        return VERIFY_UNKNOWN, err
    if isinstance(js, dict) and js.get("status") == "success":
        return VERIFY_VALID, str((js.get("data") or {}).get("userName") or "")
    code, name, msg = _err_fields(js)
    if status == 401 or code == "401" or name.upper() in _AUTH_DEAD_NAMES:
        return VERIFY_INVALID, f"{name or code}: {msg}"
    return VERIFY_UNKNOWN, f"HTTP {status} {name or code}: {msg or err}"


def user_details(user_id: str, jkey: str) -> Optional[dict]:
    status, js, _ = _post("userDetails", {"userId": user_id, "jKey": jkey})
    if isinstance(js, dict) and js.get("status") == "success":
        return js.get("data") or {}
    return None


def logout(user_id: str, jkey: str) -> bool:
    if not user_id or not jkey:
        return False
    status, js, _ = _post("logout", {"userId": user_id, "jKey": jkey})
    return bool(isinstance(js, dict) and js.get("status") == "success")


# ── shared store (cross-process) ──────────────────────────────────────────────

def _default_store_path() -> str:
    env = os.environ.get("FIRSTOCK_TOKEN_STORE_PATH")
    if env:
        return env
    if os.name == "nt":
        return os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "firstock-token", "token.json")
    # The Linux VPS already shares /srv/shared between the apps (dhan-token lives
    # there). Prefer it whenever it exists — even if /srv/shared itself is
    # root-owned — so all three apps agree on ONE path. If the subfolder can't be
    # created, every store call fails open (log in without sharing) and logs a
    # warning; create it once:  sudo install -d -o apps -g apps -m 2770 /srv/shared/firstock-token
    if os.path.isdir("/srv/shared"):
        return "/srv/shared/firstock-token/token.json"
    return os.path.join(tempfile.gettempdir(), "firstock-token", "token.json")


STORE_PATH: str = _default_store_path()
LOCK_STALE_S = 30.0
LOCK_TIMEOUT_S = 45.0       # > one login (15 s HTTP + TOTP edge wait)
LOCK_HEARTBEAT_S = 5.0
LOCK_MAX_HOLD_S = 120.0
LOCK_POLL_S = 0.05

# A token logged in this recently by ANY app is adopted rather than replaced,
# even by a forced/daily login — this is what stops three apps' 08:45 refreshes
# from each logging in.
RECENT_LOGIN_S = 15 * 60


def set_store_path(path: str) -> None:
    """Tests / unusual deployments only."""
    global STORE_PATH
    STORE_PATH = path


def _lock_path() -> str:
    return STORE_PATH + ".lock"


def _ensure_dir() -> bool:
    try:
        os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
        return True
    except Exception as exc:
        logger.warning("Firstock token store: cannot create directory (%s).", exc)
        return False


def store_read() -> Optional[dict]:
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as fh:
            rec = json.load(fh)
        if not isinstance(rec, dict) or not rec.get("susertoken"):
            return None
        return rec
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("Firstock token store unreadable (%s) — treating as empty.", exc)
        return None


def store_publish(token: str, user_id: str, logged_in_by: str) -> bool:
    if not token or not _ensure_dir():
        return False
    rec = {
        "version": 1,
        "user_id": str(user_id or ""),
        "susertoken": token,
        "fingerprint": fingerprint(token),
        "logged_in_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "logged_in_by": logged_in_by or "unknown",
    }
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STORE_PATH), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=2)
        try:
            os.chmod(tmp, 0o660)   # group-shared with the sibling apps' service user
        except Exception:
            pass
        os.replace(tmp, STORE_PATH)
        tmp = None
        return True
    except Exception as exc:
        logger.warning("Firstock token store: publish failed (%s).", exc)
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def store_age_s(rec: Optional[dict]) -> float:
    if not rec:
        return float("inf")
    try:
        t = calendar.timegm(time.strptime(rec.get("logged_in_at_utc", ""), "%Y-%m-%dT%H:%M:%SZ"))
        return max(0.0, time.time() - t)
    except Exception:
        return float("inf")


_lock_state: dict = {"nonce": None, "stop": None}
_lock_guard = threading.Lock()


def _lock_owner_nonce() -> Optional[str]:
    try:
        with open(_lock_path(), "r", encoding="utf-8") as fh:
            parts = fh.read().split()
        return parts[1] if len(parts) >= 3 else None
    except Exception:
        return None


def _heartbeat(nonce: str, stop: threading.Event) -> None:
    started = time.monotonic()
    while not stop.wait(LOCK_HEARTBEAT_S):
        if time.monotonic() - started > LOCK_MAX_HOLD_S:
            return
        try:
            if _lock_owner_nonce() != nonce:
                return
            os.utime(_lock_path(), None)
        except Exception:
            return


def lock_acquire(timeout_s: float = LOCK_TIMEOUT_S) -> bool:
    """Blocking. True if held; False = proceed without it (fail-open)."""
    if not _ensure_dir():
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    path = _lock_path()
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            nonce = _secrets.token_hex(8)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()} {nonce} {time.time():.0f}")
            stop = threading.Event()
            threading.Thread(target=_heartbeat, args=(nonce, stop),
                             name="firstock-lock-heartbeat", daemon=True).start()
            with _lock_guard:
                _lock_state.update(nonce=nonce, stop=stop)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > LOCK_STALE_S:
                    logger.warning("Firstock token store: breaking a stale lock.")
                    os.unlink(path)
                    continue
            except Exception:
                pass
            if time.monotonic() >= deadline:
                logger.warning("Firstock token store: lock busy for %.0fs — proceeding without it.", timeout_s)
                return False
            time.sleep(LOCK_POLL_S)
        except Exception as exc:
            logger.warning("Firstock token store: locking failed (%s) — proceeding.", exc)
            return False


def lock_release() -> None:
    with _lock_guard:
        nonce, stop = _lock_state.get("nonce"), _lock_state.get("stop")
        _lock_state.update(nonce=None, stop=None)
    if stop is not None:
        stop.set()
    if nonce and _lock_owner_nonce() == nonce:
        try:
            os.unlink(_lock_path())
        except Exception:
            pass


# ── the one decision function every app calls ────────────────────────────────

@dataclass
class SessionResult:
    ok: bool
    token: str = ""
    action: str = ""           # kept | adopted | logged_in | failed | skipped
    detail: str = ""
    error_kind: str = ""
    user_name: str = ""
    obtained_at: float = 0.0   # epoch the session was created (0 = unknown, e.g. "kept")
    extra: dict = field(default_factory=dict)

    @property
    def fp(self) -> str:
        return fingerprint(self.token)


def ensure_session(creds: Credentials, current_token: str = "", *, source: str,
                   force: bool = False,
                   verify_fn: Callable[[str, str], Tuple[str, str]] = None,
                   login_fn: Callable[[Credentials], dict] = None) -> SessionResult:
    """Get a usable Firstock session with the fewest possible logins.

    force=False (background check): keep a VALID current token; keep it on
      UNKNOWN too (an inconclusive probe is never a reason to log in).
    force=True (manual "Login now" / daily refresh): skip the keep-current step,
      but STILL adopt a token another app logged in within RECENT_LOGIN_S — so
      simultaneous refreshes collapse into one real login.
    Blocking — run via asyncio.to_thread() from async code.
    """
    verify_fn = verify_fn or verify
    login_fn = login_fn or login
    uid = (creds.user_id or "").strip()
    if not uid:
        return SessionResult(False, action="skipped", detail="no Firstock user id configured",
                             error_kind=KIND_CONFIG)

    cur_fp = fingerprint(current_token)
    if current_token and not force:
        state, detail = verify_fn(uid, current_token)
        if state == VERIFY_VALID:
            return SessionResult(True, current_token, "kept", "current session valid", user_name=detail)
        if state == VERIFY_UNKNOWN:
            return SessionResult(bool(current_token), current_token, "kept",
                                 f"probe inconclusive, keeping current session ({detail})")

    def _adoptable(rec: Optional[dict], require_recent: bool) -> Optional[SessionResult]:
        if not rec or str(rec.get("user_id") or "").strip().upper() != uid.upper():
            return None
        tok = rec.get("susertoken") or ""
        if not tok or (fingerprint(tok) == cur_fp and not require_recent):
            return None
        if require_recent and store_age_s(rec) > RECENT_LOGIN_S:
            return None
        st, det = verify_fn(uid, tok)
        if st == VERIFY_VALID:
            age = store_age_s(rec)
            return SessionResult(True, tok, "adopted",
                                 f"adopted session logged in by {rec.get('logged_in_by', '?')} "
                                 f"{int(age)}s ago", user_name=det,
                                 obtained_at=(time.time() - age) if age != float("inf") else 0.0)
        return None

    # 1) adopt without the lock (cheap, common case)
    got = _adoptable(store_read(), require_recent=force)
    if got:
        return got

    # 2) claim: lock -> re-read -> login -> publish
    held = lock_acquire()
    try:
        got = _adoptable(store_read(), require_recent=force)
        if got:
            return got
        try:
            data = login_fn(creds)
        except FirstockAuthError as exc:
            return SessionResult(False, current_token, "failed", str(exc), error_kind=exc.kind)
        except Exception as exc:   # never let an unexpected error escape the healer
            return SessionResult(False, current_token, "failed", f"{type(exc).__name__}: {exc}",
                                 error_kind=KIND_TRANSIENT)
        token = data["susertoken"]
        store_publish(token, uid, source)
        return SessionResult(True, token, "logged_in", "fresh login",
                             user_name=str(data.get("userName") or ""),
                             obtained_at=time.time(), extra={"lock_held": held})
    finally:
        if held:
            lock_release()


# ── retry / back-off policy shared by every app's background loop ─────────────

class LoginGovernor:
    """Decides when an automatic (unattended) login attempt may run.

    A healer must be able to STOP: KIND_CONFIG failures halt automatic attempts
    until credentials change (call reset()); everything else backs off
    120 s -> 240 s -> ... -> 30 min, with a hard daily cap. Manual logins bypass
    the governor but report into it.
    """
    BASE_BACKOFF_S = 120.0
    MAX_BACKOFF_S = 1800.0
    MAX_AUTO_LOGINS_PER_DAY = 6

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.next_allowed_at = 0.0
        self.halted_reason = ""
        self._day = ""
        self._attempts_today = 0
        self.last_error = ""
        self.last_error_kind = ""

    def _roll_day(self) -> None:
        d = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))   # IST day
        if d != self._day:
            self._day, self._attempts_today = d, 0

    def may_attempt(self) -> Tuple[bool, str]:
        self._roll_day()
        if self.halted_reason:
            return False, f"halted: {self.halted_reason}"
        if self._attempts_today >= self.MAX_AUTO_LOGINS_PER_DAY:
            return False, f"daily cap of {self.MAX_AUTO_LOGINS_PER_DAY} automatic logins reached"
        wait = self.next_allowed_at - time.time()
        if wait > 0:
            return False, f"backing off {int(wait)}s after: {self.last_error}"
        return True, ""

    def record(self, result: SessionResult, *, automatic: bool) -> None:
        self._roll_day()
        if automatic and result.action in ("logged_in", "failed") and result.error_kind != KIND_DEFERRED:
            self._attempts_today += 1
        if result.ok:
            self.consecutive_failures = 0
            self.next_allowed_at = 0.0
            self.halted_reason = ""
            self.last_error = self.last_error_kind = ""
            return
        if result.action != "failed" or result.error_kind == KIND_DEFERRED:
            return
        self.consecutive_failures += 1
        self.last_error, self.last_error_kind = result.detail, result.error_kind
        if result.error_kind == KIND_CONFIG:
            self.halted_reason = result.detail
            return
        if result.error_kind == KIND_TOTP:
            backoff = 45.0
        else:
            backoff = min(self.MAX_BACKOFF_S, self.BASE_BACKOFF_S * (2 ** (self.consecutive_failures - 1)))
        self.next_allowed_at = time.time() + backoff

    def gated_login(self, creds: Credentials) -> dict:
        """login() for unattended callers: raises KIND_DEFERRED instead of
        logging in when back-off / halt / daily cap says not now. Pass as
        ensure_session(login_fn=governor.gated_login) — verify and adopt still
        run, only a real login is gated."""
        ok, why = self.may_attempt()
        if not ok:
            raise FirstockAuthError(KIND_DEFERRED, f"automatic login deferred — {why}")
        return login(creds)

    def snapshot(self) -> dict:
        self._roll_day()
        return {
            "consecutive_failures": self.consecutive_failures,
            "auto_logins_today": self._attempts_today,
            "next_retry_in_s": max(0, int(self.next_allowed_at - time.time())),
            "halted": bool(self.halted_reason),
            "halted_reason": self.halted_reason,
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
        }


def ist_hhmm_now() -> str:
    return time.strftime("%H:%M", time.gmtime(time.time() + 19800))


def is_daily_refresh_due(relogin_hhmm: str, last_refresh_ist_date: str) -> bool:
    """True once per IST day, at/after relogin_hhmm (HH:MM), weekdays only."""
    now = time.gmtime(time.time() + 19800)
    if now.tm_wday >= 5:
        return False
    today = time.strftime("%Y-%m-%d", now)
    if last_refresh_ist_date == today:
        return False
    try:
        hh, mm = (int(x) for x in (relogin_hhmm or "08:45").split(":"))
    except Exception:
        hh, mm = 8, 45
    return (now.tm_hour, now.tm_min) >= (hh, mm)


def ist_today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))


def obtained_today_after(obtained_at: float, hhmm: str) -> bool:
    """True if a session obtained at epoch `obtained_at` was created today (IST)
    at or after hh:mm IST — i.e. it is already a fresh pre-market session."""
    if not obtained_at:
        return False
    t = time.gmtime(obtained_at + 19800)
    if time.strftime("%Y-%m-%d", t) != ist_today():
        return False
    try:
        hh, mm = (int(x) for x in (hhmm or "07:00").split(":"))
    except Exception:
        hh, mm = 7, 0
    return (t.tm_hour, t.tm_min) >= (hh, mm)
