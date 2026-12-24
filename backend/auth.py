"""
auth.py — Terminal password middleware + JWT/session helpers.

Extracted from main.py so that PasswordAuthMiddleware and the auth
helper functions can be imported by main.py without circular imports.

Imports allowed:
  • Standard library only + FastAPI/Starlette types
  • config.settings
  • utils._save_to_env
  • kite_client (for _clear_kite_session)
  • supervisor (for stop on logout)

NOT imported here (avoid circular):
  • app_state, database, broadcaster, synthetic_engine, etc.
"""
import datetime
import hashlib
import hmac as _hmac_mod
import logging
import secrets

from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from config import settings
from utils import _save_to_env, patch_settings

logger = logging.getLogger("auth")


# ── Cookie + public paths ─────────────────────────────────────────────────────

_AUTH_COOKIE = "kt_auth"

_PUBLIC_PATHS = {
    "/login", "/auth/callback",
    "/api/auth/login", "/api/auth/login-url",
    "/api/health", "/favicon.ico",
    # Only the OAuth redirect target is public (Dhan redirects here with no
    # session cookie). Credential saves, login-url generation and logout MUST
    # stay authenticated, or anyone reaching the host could overwrite broker
    # credentials or kill sessions.
    "/api/auth/dhan/callback",
    # The webhook is for external senders (e.g. TradingView alerts) that
    # can't send a session cookie. It is not unauthenticated: the handler
    # requires a valid WEBHOOK_SECRET token on every request (403 if unset).
    "/api/webhook/signal",
    # Never make /api/auth/auto-login public: it runs a real headless broker
    # login with stored credentials, and repeated unsolicited logins risk
    # broker throttling/lockout. Unattended logins call
    # perform_zerodha_auto_login() directly, not this endpoint.
}


# ── Login rate limiter ─────────────────────────────────────────────────────────
# In-memory { ip: [timestamp, ...] }, pruned on each check; resets on restart.

_login_attempts: dict = {}    # { client_ip: [float_timestamp, ...] }
_RATE_WINDOW_SECS = 600       # 10 minutes
_MAX_ATTEMPTS     = settings.LOGIN_MAX_ATTEMPTS   # default 5


def _check_rate_limit(client_ip: str) -> bool:
    """Return True if the IP is within the allowed attempt budget, False if locked out."""
    if _MAX_ATTEMPTS <= 0:
        return True   # rate limiting disabled
    now = datetime.datetime.now().timestamp()
    window_start = now - _RATE_WINDOW_SECS
    # Above 500 IPs, evict stale ones so a distributed scan can't grow memory unbounded.
    if len(_login_attempts) > 500:
        stale = [ip for ip, ts_list in _login_attempts.items()
                 if not any(t > window_start for t in ts_list)]
        for ip in stale:
            del _login_attempts[ip]
    attempts = [t for t in _login_attempts.get(client_ip, []) if t > window_start]
    _login_attempts[client_ip] = attempts
    return len(attempts) < _MAX_ATTEMPTS


def _record_failed_attempt(client_ip: str) -> None:
    now = datetime.datetime.now().timestamp()
    _login_attempts.setdefault(client_ip, []).append(now)


def _clear_rate_limit(client_ip: str) -> None:
    _login_attempts.pop(client_ip, None)


# ── .env permission check ─────────────────────────────────────────────────────

def _check_env_permissions() -> None:
    """Warn if .env is readable by group or others.

    On Windows the POSIX mode bits are a synthesized approximation that does
    not reflect NTFS ACLs, so the check is skipped there and the user is
    pointed at `icacls` instead. We deliberately don't parse icacls output: a
    security diagnostic that guesses wrong is worse than "verify manually".
    """
    import platform as _platform
    from utils import ENV_PATH
    if not ENV_PATH.exists():
        return
    if _platform.system() == "Windows":
        logger.info(
            f"{ENV_PATH} permission check: skipped (POSIX mode bits aren't "
            f"meaningful on Windows). Verify manually with: icacls \"{ENV_PATH}\" "
            f"— only the service account, SYSTEM, and Administrators should have "
            f"access. Lock it down with: icacls \"{ENV_PATH}\" /inheritance:r "
            f"/grant:r \"%USERNAME%:F\" \"SYSTEM:F\" \"Administrators:F\""
        )
        return
    import stat as _stat
    try:
        mode = ENV_PATH.stat().st_mode
        if mode & (_stat.S_IRGRP | _stat.S_IROTH | _stat.S_IWGRP | _stat.S_IWOTH):
            logger.warning(
                f"SECURITY: {ENV_PATH} is readable/writable by group or others "
                f"(mode {oct(mode)}). Run: chmod 600 {ENV_PATH}"
            )
    except Exception as _perm_exc:
        logger.debug(f"Could not check .env permissions: {_perm_exc}")


# ── First-start password ──────────────────────────────────────────────────────

def _ensure_terminal_password() -> bool:
    """
    Generate a login password if none is set, save it to .env and print it once.

    Printed to the console only, never through `logging`, so it does not end up
    in the log files or the Logs tab. ALLOW_NO_PASSWORD=True (used by demo mode)
    skips this. Returns True when a password was created.
    """
    if settings.TERMINAL_PASSWORD or settings.ALLOW_NO_PASSWORD:
        return False
    password = secrets.token_urlsafe(18)
    _save_to_env({"TERMINAL_PASSWORD": password})
    patch_settings(TERMINAL_PASSWORD=password)
    line = "─" * 62
    print(
        f"{line}\n EAIR first start: your terminal password is:  {password}\n"
        " It is saved as TERMINAL_PASSWORD in your .env file. Leave the\n"
        " username empty unless you set one. This message is shown only once.\n"
        f"{line}", flush=True,
    )
    return True


# ── JWT helpers ───────────────────────────────────────────────────────────────

def _ensure_jwt_secret() -> str:
    """Return the JWT signing secret, generating and persisting one if absent."""
    secret = settings.TERMINAL_JWT_SECRET
    if not secret:
        secret = secrets.token_hex(32)
        patch_settings(TERMINAL_JWT_SECRET=secret)
        _save_to_env({"TERMINAL_JWT_SECRET": secret})
        logger.info("JWT secret auto-generated and saved to .env")
    return secret


def _create_jwt(secret: str) -> str:
    """Issue a 24-hour signed JWT for terminal API access."""
    import jwt as _jwt
    payload = {
        "sub": "terminal",
        "iat": datetime.datetime.utcnow(),
        "exp": datetime.datetime.utcnow() + datetime.timedelta(hours=24),
    }
    return _jwt.encode(payload, secret, algorithm="HS256")


def _verify_jwt(token: str, secret: str) -> bool:
    """Return True if the token is valid and unexpired."""
    import jwt as _jwt
    try:
        _jwt.decode(token, secret, algorithms=["HS256"])
        return True
    except Exception:
        return False


# ── Session helpers ───────────────────────────────────────────────────────────

# A cookie older than this is rejected even with a valid signature, so a
# leaked cookie is not usable indefinitely.
_SESSION_MAX_AGE_SECS = 7 * 24 * 3600   # 7 days


def _session_credential() -> bytes:
    """HMAC key derived from the terminal username + password.

    Changing either credential invalidates every existing session.
    """
    return (
        (settings.TERMINAL_USERNAME or "") + ":" +
        (settings.TERMINAL_PASSWORD or "no-password")
    ).encode()


def _sign_session(issued: int) -> str:
    """HMAC-SHA256 over the issued-at timestamp, keyed by the credential."""
    msg = b"kt-session-v3:" + str(issued).encode()
    return _hmac_mod.new(_session_credential(), msg, hashlib.sha256).hexdigest()


def _make_session_token() -> str:
    """
    Mint a fresh session token of the form "<issued_ts>.<hmac>".

    The issued timestamp is bound into the signature, giving the token a
    7-day rolling expiry while remaining stateless (valid across restarts
    until it expires or the credentials change).
    """
    issued = int(datetime.datetime.now().timestamp())
    return f"{issued}.{_sign_session(issued)}"


def _is_valid_session(cookie: str) -> bool:
    """Validate a "<issued_ts>.<hmac>" cookie: signature + age, constant-time."""
    if not cookie or "." not in cookie:
        return False
    try:
        issued_str, sig = cookie.split(".", 1)
        issued = int(issued_str)
    except (ValueError, AttributeError):
        return False
    # Reject expired or implausibly future-dated cookies.
    age = int(datetime.datetime.now().timestamp()) - issued
    if age < -300 or age > _SESSION_MAX_AGE_SECS:
        return False
    try:
        return _hmac_mod.compare_digest(sig, _sign_session(issued))
    except Exception:
        return False


def _is_valid_bearer(authorization: str) -> bool:
    """Validate a JWT Bearer token from the Authorization header."""
    if not authorization or not authorization.startswith("Bearer "):
        return False
    token = authorization[7:]
    secret = settings.TERMINAL_JWT_SECRET
    if not secret:
        return False
    return _verify_jwt(token, secret)


# ── Password auth middleware ───────────────────────────────────────────────────
# Sessions are stateless HMAC tokens keyed by the credentials, so they survive
# restarts and die on a credential change or expiry. JWT Bearer tokens are a
# parallel path for API clients (curl, scripts); both are always checked.

# ── Kite session teardown ─────────────────────────────────────────────────────

def _clear_kite_session() -> None:
    """
    Clear the Zerodha access token on logout.

    Does three things so all consumers see the cleared state:
      1. Blanks settings.KITE_ACCESS_TOKEN in memory so new API calls fail fast.
      2. Persists "" to .env so the token doesn't auto-restore on next restart.
      3. Stops the ticker supervisor WebSocket — it will reconnect when a new
         token is set (avoids stale-feed bugs after a fresh login).
    """
    try:
        patch_settings(KITE_ACCESS_TOKEN="")
    except Exception:
        pass
    _save_to_env({"KITE_ACCESS_TOKEN": ""})
    try:
        from ticker_supervisor import supervisor
        supervisor.stop()
    except Exception:
        pass
    logger.info("Kite session cleared.")


class PasswordAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not settings.TERMINAL_PASSWORD:
            return await call_next(request)
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        # Accept either cookie session OR JWT Bearer token
        cookie        = request.cookies.get(_AUTH_COOKIE, "")
        authorization = request.headers.get("Authorization", "")
        if _is_valid_session(cookie) or _is_valid_bearer(authorization):
            return await call_next(request)
        if path.startswith("/api/") or path.startswith("/ws"):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return RedirectResponse(url="/login")
