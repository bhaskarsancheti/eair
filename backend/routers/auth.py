"""
routers/auth.py — Login/logout, Zerodha OAuth, Dhan OAuth, broker management,
                  settings, position-size calculator.

Routes (all prefixed here — no router prefix so paths remain unchanged):
    GET  /login                          — login page (HTML)
    POST /api/auth/login                 — password login (form + JSON)
    GET  /logout                         — browser logout
    POST /api/auth/logout                — programmatic logout
    GET  /api/auth/login-url             — Zerodha OAuth URL
    GET  /auth/callback                  — Zerodha OAuth callback
    POST /api/auth/set-token             — legacy manual token paste
    POST /api/auth/auto-login            — headless browser auto-login
    POST /api/auth/credentials           — set Zerodha credentials
    POST /api/auth/dhan/credentials      — save Dhan credentials
    POST /api/auth/dhan/login           — Dhan direct PIN+TOTP login (no browser)
    POST /api/auth/dhan/auto-login       — Dhan unattended login (stored PIN+TOTP seed)
    GET  /api/auth/dhan/login-url        — Dhan OAuth URL
    GET  /api/auth/dhan/callback         — Dhan OAuth callback
    POST /api/auth/dhan/logout           — clear Dhan session
    GET  /api/broker/status              — broker connection status
    POST /api/broker/switch              — switch active broker
    GET  /api/instruments/dhan/status    — Dhan instrument cache status
    POST /api/instruments/dhan/refresh   — trigger Dhan instrument reload
    GET  /api/settings                   — get current settings
    POST /api/settings/save              — save settings to .env
    POST /api/settings/test-telegram     — test Telegram alert
    GET  /api/util/position-size         — position sizing calculator
"""
import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import app_state
import kite_client
import dhan_client
import dhan_instruments
import telegram_alerts
from auth import (
    _AUTH_COOKIE,
    _SESSION_MAX_AGE_SECS,
    _check_rate_limit,
    _clear_rate_limit,
    _record_failed_attempt,
    _login_attempts,
    _RATE_WINDOW_SECS,
    _MAX_ATTEMPTS,
    _make_session_token,
    _ensure_jwt_secret,
    _create_jwt,
    _clear_kite_session,
)
from broadcaster import broadcast, broadcast_log
from config import settings
from database import log_event
from models import (
    SetTokenRequest,
    CredentialsRequest,
    DhanCredentialsRequest,
    DhanLoginRequest,
)
from ticker_supervisor import supervisor
from utils import _save_to_env
import threading as _threading

router = APIRouter()

# ── Thread-safe settings patcher ─────────────────────────────────────────────
# Settings are mutated via object.__setattr__; _patch_settings() serialises
# all mutations through one lock so concurrent saves/switches can't interleave.
_settings_lock = _threading.Lock()

def _patch_settings(**kwargs) -> None:
    """Thread-safe wrapper: delegates to the single shared settings lock in utils
    so auth.py and this router can never interleave a settings mutation."""
    from utils import patch_settings as _shared_patch
    _shared_patch(**kwargs)
logger = logging.getLogger("routers.auth")

# Prevents multiple browser auto-login flows from running concurrently.
_auto_login_lock = asyncio.Lock()

# ── Login page HTML template ──────────────────────────────────────────────────

_LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<title>Kite Terminal — Sign in</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;display:flex;align-items:center;justify-content:center;
       min-height:100vh;background:#0a0a0a;font-family:system-ui,sans-serif}
  .card{background:#111;border:1px solid #1e1e1e;border-radius:12px;
        padding:36px 40px 28px;width:320px}
  .logo{text-align:center;margin-bottom:6px;font-size:28px;color:#3b82f6}
  .app-name{text-align:center;font-size:15px;font-weight:600;color:#e2e2e2;
             margin-bottom:4px}
  .subtitle{text-align:center;font-size:11px;color:#555;margin-bottom:24px;
             letter-spacing:0.04em}
  label{display:block;font-size:11px;color:#888;margin-bottom:5px;
        letter-spacing:0.04em}
  input{width:100%;padding:9px 12px;border-radius:6px;
        border:1px solid #2a2a2a;background:#1a1a1a;color:#e2e2e2;
        font-size:13px;margin-bottom:12px;outline:none}
  input:focus{border-color:#3b82f6;box-shadow:0 0 0 2px rgba(59,130,246,.18)}
  button{width:100%;padding:10px;border-radius:6px;border:none;
         background:#1d4ed8;color:#fff;font-size:13px;font-weight:600;
         cursor:pointer;margin-top:4px;letter-spacing:0.02em}
  button:hover{background:#2563eb}
  .err{color:#f87171;font-size:.8rem;margin-top:10px;text-align:center}
  .notice{color:#555;font-size:10px;text-align:center;margin-top:16px}
  {username_setup_notice}
</style></head><body>
<div class="card">
  <div class="logo">&#913;</div>
  <div class="app-name">Kite Terminal</div>
  <div class="subtitle">Sign in to continue</div>
  <form method="POST" action="/api/auth/login">
    <label for="f-user">Username</label>
    <input id="f-user" type="text" name="username" placeholder="Your username"
           autofocus autocomplete="username">
    <label for="f-pass">Password</label>
    <input id="f-pass" type="password" name="password" placeholder="••••••••••••"
           autocomplete="current-password">
    <button type="submit">Sign in</button>
    {error}
  </form>
  <div class="notice">Private terminal — authorised access only</div>
</div></body></html>"""


# ── Login / Logout ────────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
async def login_page(error: str = ""):
    err_html = f'<p class="err">{error}</p>' if error else ""
    # Show a setup notice if password is set but username hasn't been configured yet.
    if settings.TERMINAL_PASSWORD and not settings.TERMINAL_USERNAME:
        notice_style = (
            ".setup-notice{background:#1a1a0a;border:1px solid #3d3000;border-radius:6px;"
            "padding:8px 12px;margin-top:14px;font-size:10px;color:#a08030;line-height:1.5}"
        )
        notice_block = (
            '<div class="setup-notice">'
            "No username set yet. Enter any value above and your password to sign in, "
            "then go to Settings &rsaquo; Security to set a permanent username."
            "</div>"
        )
    else:
        notice_style = ""
        notice_block = ""
    html = (
        _LOGIN_HTML
        .replace("{username_setup_notice}", notice_style)
        .replace("{error}", err_html + notice_block)
    )
    return HTMLResponse(html)


@router.post("/api/auth/login")
async def do_login(request: Request):
    """
    Handles both form (browser) and JSON (API/curl) logins.

    On success — browser (form): redirect to / with session cookie.
    On success — API (JSON body): return {"token": "<jwt>", "status": "ok"}.
    On rate-limit exceeded: 429 response with retry window info.
    """
    client_ip = request.client.host if request.client else "unknown"

    # ── Rate limit check ──────────────────────────────────────────────────────
    if not _check_rate_limit(client_ip):
        logger.warning(f"Login rate limit exceeded for IP {client_ip}")
        content_type = request.headers.get("content-type", "")
        if "json" in content_type:
            return JSONResponse(
                {"detail": f"Too many login attempts. Try again in {_RATE_WINDOW_SECS // 60} minutes."},
                status_code=429,
            )
        return HTMLResponse(
            _LOGIN_HTML.replace(
                "{error}",
                f'<p class="err">Too many attempts. Wait {_RATE_WINDOW_SECS // 60} min.</p>',
            ),
            status_code=429,
        )

    # ── Parse credentials — accept both form and JSON ─────────────────────────
    content_type = request.headers.get("content-type", "")
    if "json" in content_type:
        body = await request.json()
        username = body.get("username", "")
        password = body.get("password", "")
    else:
        form = await request.form()
        username = form.get("username", "")
        password = form.get("password", "")

    # ── Validate credentials ──────────────────────────────────────────────────
    # Username AND password must match; if TERMINAL_USERNAME is empty only the
    # password is checked (the login page then shows a setup notice).
    import hmac as _hmac
    stored_username = settings.TERMINAL_USERNAME or ""
    username_ok = (not stored_username) or (username == stored_username)
    password_ok = _hmac.compare_digest(
        (password or "").encode(), (settings.TERMINAL_PASSWORD or "").encode()
    )

    if username_ok and password_ok:
        _clear_rate_limit(client_ip)
        session_token = _make_session_token()
        jwt_secret    = _ensure_jwt_secret()
        jwt_token     = _create_jwt(jwt_secret)

        if "json" in content_type:
            # API caller — return JWT in JSON body
            return JSONResponse({"status": "ok", "token": jwt_token})

        # Browser — set cookie and redirect. `secure` when the request came over
        # HTTPS (or X-Forwarded-Proto says so); max_age = 7-day session;
        # samesite=strict blocks cross-site sends.
        _proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        _secure = (_proto == "https")
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            _AUTH_COOKIE, session_token,
            httponly=True, samesite="strict", secure=_secure,
            max_age=_SESSION_MAX_AGE_SECS,
        )
        return response

    # ── Failed login ──────────────────────────────────────────────────────────
    _record_failed_attempt(client_ip)
    remaining = max(0, _MAX_ATTEMPTS - len(_login_attempts.get(client_ip, [])))
    logger.warning(f"Failed login attempt from {client_ip} — {remaining} attempts remaining")

    if "json" in content_type:
        return JSONResponse(
            {"detail": f"Incorrect password. {remaining} attempts remaining."},
            status_code=401,
        )
    return RedirectResponse(url="/login?error=Incorrect+password", status_code=303)


@router.get("/logout")
async def logout_get(request: Request):
    """GET /logout — browser navigation / href logout."""
    # Ends the BROWSER session only. Never clear the Zerodha token or stop the
    # ticker here: that would silently switch off SL/target monitoring on open
    # trades. (Deliberate disconnect: POST /api/auth/kite/disconnect.) No
    # AUTH_LOGOUT broadcast, which would kick every other device to login.
    response = RedirectResponse(url="/login")
    response.delete_cookie(_AUTH_COOKIE)
    return response


@router.post("/api/auth/logout")
async def logout_post(request: Request):
    """POST /api/auth/logout — programmatic logout from the Header button."""
    # Browser session only — same rules as GET /logout above.
    response = JSONResponse({"status": "logged_out"})
    response.delete_cookie(_AUTH_COOKIE)
    return response


# ── Zerodha Auth / OAuth ──────────────────────────────────────────────────────

@router.get("/api/auth/login-url")
async def get_login_url():
    """Returns the Zerodha OAuth login URL. API key must be configured."""
    try:
        url = kite_client.get_login_url()
        return {"login_url": url}
    except Exception as e:
        raise HTTPException(400, str(e))


@router.get("/auth/callback", response_class=HTMLResponse)
async def auth_callback(request_token: str = Query(None)):
    """
    Zerodha redirects here after login with ?request_token=xxx
    We exchange it for an access_token and write it to .env automatically.
    """
    if not request_token:
        return HTMLResponse("<h1>Error: missing request_token</h1>", status_code=400)
    try:
        access_token = kite_client.exchange_token(request_token)
        _save_to_env({"KITE_ACCESS_TOKEN": access_token})
        _patch_settings(KITE_ACCESS_TOKEN=access_token)
        log_event(None, "AUTH_SUCCESS", {})
        await broadcast({"type": "AUTH_SUCCESS"})
        return HTMLResponse("""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Login Successful</title>
<style>
  body { font-family: 'Inter', sans-serif; background: #020202; color: #eee;
         display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
  .box { text-align: center; }
  h2 { font-size: 18px; font-weight: 400; letter-spacing: 0.1em; margin-bottom: 12px; }
  p  { font-size: 12px; color: #666; }
</style></head>
<body><div class="box">
  <h2>✓ &nbsp;Login Successful</h2>
  <p>Access token saved. Closing this tab…</p>
  <script>
    if (window.opener) { window.opener.postMessage('kite-auth-success', '*'); }
    setTimeout(() => { try { window.close(); } catch(e) { window.location.href = '/'; } }, 1800);
  </script>
</div></body></html>""")
    except Exception as e:
        return HTMLResponse(f"<h1>Auth error: {e}</h1>", status_code=400)


@router.post("/api/auth/set-token")
async def set_token(req: SetTokenRequest):
    """Legacy: directly set an access token (for manual paste flow)."""
    kite_client.set_access_token(req.access_token)
    _save_to_env({"KITE_ACCESS_TOKEN": req.access_token})
    _patch_settings(KITE_ACCESS_TOKEN=req.access_token)
    log_event(None, "AUTH_SUCCESS", {})
    await broadcast_log("AUTH", "Login successful — market data feed connecting…", level="INFO")
    supervisor.restart()
    return {"status": "ok"}


async def perform_zerodha_auto_login(timeout: float = 90.0) -> dict:
    """
    Run the headless Playwright Zerodha login and persist the resulting token.

    Shared by POST /api/auth/auto-login and the unattended logins. The
    server's /auth/callback does the token exchange; this drives the browser,
    waits for the token, restarts the ticker and broadcasts AUTH_SUCCESS.
    Serialised via _auto_login_lock.

    Returns {"status": "success", ...}.  Raises asyncio.TimeoutError if the
    browser flow exceeds `timeout`, or RuntimeError on any other failure.
    """
    async with _auto_login_lock:
        import auto_login as _auto_login_module

        current_token = settings.KITE_ACCESS_TOKEN or ""
        # Skip the browser ONLY on proof (a live profile() call) that the token
        # works — never on a flag: the daily loop treats a skip as success for
        # the whole day. An inconclusive probe falls through and logs in, the
        # safe default before the open.
        if current_token and app_state.ticker_connected:
            _state = await asyncio.to_thread(kite_client.verify_session_state)
            if _state == kite_client.VERIFY_VALID:
                logger.info(
                    "Auto-login: Zerodha token verified good and ticker connected "
                    "— skipping browser."
                )
                await broadcast_log(
                    "AUTH", "Already logged in — market data feed is active.", level="INFO"
                )
                return {"status": "success", "message": "Already logged in", "skipped": True}
            logger.info(
                f"Auto-login: ticker_connected was True but token probe returned "
                f"{_state!r} — not trusting the flag, running the browser login."
            )
            log_event(None, "ZERODHA_SKIP_GATE_OVERRIDDEN", {"verify_state": _state})

        old_token = current_token
        await broadcast_log("AUTH", "Auto-login started — launching headless browser…", level="INFO")

        # Browser flow is bounded by `timeout`; TimeoutError propagates to caller.
        await asyncio.wait_for(_auto_login_module.auto_login(), timeout=timeout)

        new_token = settings.KITE_ACCESS_TOKEN or ""
        if not new_token or new_token == old_token:
            for _ in range(20):
                await asyncio.sleep(0.5)
                new_token = settings.KITE_ACCESS_TOKEN or ""
                if new_token and new_token != old_token:
                    break

        if not new_token:
            raise RuntimeError(
                "Browser login flow completed but no access token was received. "
                "Check that the Kite Connect app's redirect URL contains 'auth/callback' "
                "and that server logs show the /auth/callback request being processed."
            )
        if new_token == old_token:
            logger.info(
                "Auto-login: browser completed — token unchanged but set "
                "(same session or callback race). Treating as success."
            )

        log_event(None, "AUTH_SUCCESS", {"method": "auto_login"})
        await broadcast_log("AUTH", "Auto-login successful — market data feed connecting…", level="INFO")
        supervisor.restart()
        return {"status": "success", "message": "Login successful"}


@router.post("/api/auth/auto-login")
async def auto_login_endpoint():
    """
    One-click automated login using stored credentials from .env.
    Launches a headless Playwright browser and completes the Zerodha auth flow.
    Concurrency: _auto_login_lock ensures only ONE browser flow runs at a time.
    """
    if _auto_login_lock.locked():
        logger.info("Auto-login: another login already in progress — waiting for it to complete…")
        await broadcast_log("AUTH", "Auto-login: waiting for concurrent login to complete…", level="INFO")

    try:
        return await perform_zerodha_auto_login(timeout=90.0)
    except asyncio.TimeoutError:
        logger.error("Auto-login timed out after 90 s — browser may be stuck.")
        await broadcast_log(
            "AUTH",
            "Auto-login timed out after 90 s — browser did not complete in time. "
            "Check credentials and network, then try again.",
            level="ERROR",
        )
        raise HTTPException(
            status_code=504,
            detail="Auto-login timed out (90 s). The headless browser did not complete. "
                   "Check your credentials and network connectivity.",
        )
    except HTTPException:
        raise
    except RuntimeError as exc:
        logger.error(f"Auto-login failed (config/credentials): {exc}")
        await broadcast_log("AUTH", f"Auto-login failed: {exc}", level="ERROR")
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error(f"Auto-login unexpected error: {exc}", exc_info=True)
        await broadcast_log("AUTH", f"Auto-login error: {exc}", level="ERROR")
        raise HTTPException(status_code=500, detail=f"Login failed: {exc}")


@router.post("/api/auth/credentials")
async def set_credentials(req: CredentialsRequest):
    kite_client.set_credentials(req.api_key, req.api_secret)
    if req.access_token:
        kite_client.set_access_token(req.access_token)
        _patch_settings(KITE_ACCESS_TOKEN=req.access_token)
        _save_to_env({
            "KITE_API_KEY": req.api_key, "KITE_API_SECRET": req.api_secret,
            "KITE_ACCESS_TOKEN": req.access_token,
        })
        log_event(None, "AUTH_SUCCESS", {})
        await broadcast_log("AUTH", "Login successful — market data feed connecting…", level="INFO")
        supervisor.restart()
    else:
        _save_to_env({"KITE_API_KEY": req.api_key, "KITE_API_SECRET": req.api_secret})
    return {"status": "ok"}


# ── Dhan Auth (OAuth) ─────────────────────────────────────────────────────────

@router.post("/api/auth/dhan/credentials")
async def dhan_save_credentials(req: DhanCredentialsRequest):
    """Save Dhan app credentials to .env. Does NOT trigger a login."""
    client_id  = req.client_id.strip()
    app_id     = req.app_id.strip()
    app_secret = req.app_secret.strip()

    if not client_id:
        raise HTTPException(400, "client_id is required.")
    if not app_id:
        raise HTTPException(400, "app_id (API Key) is required.")
    if not app_secret:
        raise HTTPException(400, "app_secret (API Secret) is required.")

    _patch_settings(
        DHAN_CLIENT_ID=client_id,
        DHAN_APP_ID=app_id,
        DHAN_APP_SECRET=app_secret,
    )
    _save_to_env({
        "DHAN_CLIENT_ID":  client_id,
        "DHAN_APP_ID":     app_id,
        "DHAN_APP_SECRET": app_secret,
    })
    return {"status": "saved"}


@router.post("/api/auth/dhan/login")
async def dhan_direct_login(req: DhanLoginRequest):
    """
    Direct PIN + TOTP login for Dhan — no browser redirect required.

    Calls POST https://auth.dhan.co/app/generateAccessToken with the stored
    client_id, user-supplied pin and totp.  On success the access token is
    written to .env and the in-memory singleton is updated exactly like the
    OAuth callback path.

    Requires: DHAN_CLIENT_ID already saved via POST /api/auth/dhan/credentials.
    """
    client_id = settings.DHAN_CLIENT_ID
    if not client_id:
        raise HTTPException(400, "DHAN_CLIENT_ID not configured. Save credentials first.")

    pin  = req.pin.strip()
    totp = req.totp.strip()
    if not pin:
        raise HTTPException(400, "pin is required.")
    if not totp:
        raise HTTPException(400, "totp is required.")

    # Direct PIN+TOTP login uses ONLY client_id + pin + totp (DhanHQ v2 docs);
    # app_id / app_secret belong to the OAuth flow and are not required.
    try:
        result = await asyncio.to_thread(
            lambda: dhan_client.DhanLogin_direct(client_id, pin, totp)
        )
    except Exception as exc:
        logger.error(f"Dhan direct login failed: {exc}", exc_info=True)
        # Surface Dhan's own message (e.g. "Invalid TOTP").
        raise HTTPException(400, f"Dhan login failed: {exc}")

    # Extract access token from the SDK response dict
    access_token = None
    if isinstance(result, dict):
        access_token = (
            result.get("access-token")
            or result.get("accessToken")
            or result.get("access_token")
        )
        if not access_token and isinstance(result.get("data"), dict):
            d = result["data"]
            access_token = d.get("access-token") or d.get("accessToken") or d.get("access_token")
    elif isinstance(result, str) and len(result) > 10:
        access_token = result

    if not access_token:
        _dhan_msg = result.get("message") if isinstance(result, dict) else None
        logger.error(
            f"Dhan direct login: no accessToken in response. "
            f"Keys={list(result.keys()) if isinstance(result, dict) else type(result)} "
            f"message={_dhan_msg!r}"
        )
        raise HTTPException(
            400,
            "Dhan did not return an access token"
            + (f" — Dhan says: {_dhan_msg}." if _dhan_msg else ".")
            + " If this persists, enable TOTP on Dhan Web -> DhanHQ Trading APIs -> Setup TOTP.",
        )

    dhan_client.set_access_token(client_id, access_token)
    _save_to_env({"DHAN_ACCESS_TOKEN": access_token})
    log_event(None, "DHAN_AUTH_SUCCESS", {"method": "direct_pin_totp"})
    await broadcast_log("AUTH", f"Dhan direct login successful — client {client_id}.", level="INFO")
    await broadcast({"type": "DHAN_AUTH_SUCCESS"})
    logger.info(f"Dhan direct login: access token stored for client {client_id}.")

    return {"status": "ok", "client_id": client_id}



# Prevents concurrent Dhan auto-login attempts (startup + manual click racing).
_dhan_auto_login_lock = asyncio.Lock()


async def perform_dhan_auto_login(force: bool = False) -> dict:
    """
    Shared Dhan unattended login (manual endpoint, startup, daily loop).
    Mints via dhan_client.auto_login() (PIN + live TOTP), then updates the
    in-memory client, encrypts the token into .env, logs the event and
    broadcasts DHAN_AUTH_SUCCESS.

    THE CLAIM PROTOCOL
    ------------------
    Dhan issues ONE access token per client id and each mint invalidates the
    previous one, so apps sharing an account would kill each other's tokens.
    A mint is therefore a claim:

        1. adopt   — if the shared store holds a different valid token, take it
        2. lock    — cross-process mutex
        3. RE-READ — if someone minted while we waited, adopt that instead
                     (double-checked lock; this step prevents the mint war)
        4. cooldown— inside Dhan's ~120 s window a mint is refused anyway
        5. mint    — and publish, so other apps adopt it

    `force=True` (a human clicking "Login Now") ALWAYS mints — an explicit
    request must never silently no-op — but still locks and publishes.

    Returns {"status": "ok", "client_id": ...} on success.
    Raises RuntimeError (surfaced by callers) on any failure.
    """
    # If the token store can't be imported (e.g. partial deploy), degrade to
    # minting unconditionally rather than breaking Dhan login.
    try:
        import dhan_token_store as _store
    except Exception as _store_exc:      # pragma: no cover - deployment guard
        logger.warning(
            f"dhan_token_store unavailable ({_store_exc}) — falling back to "
            f"unshared minting. Copy backend/dhan_token_store.py to the VPS."
        )
        _store = None

    async with _dhan_auto_login_lock:
        client_id = settings.DHAN_CLIENT_ID

        # ── 1. Adopt without locking: the cheap, common case ──────────────────
        if _store is not None and not force and await asyncio.to_thread(
                dhan_client.adopt_from_store):
            _state = await asyncio.to_thread(dhan_client.verify_session_state)
            if _state != dhan_client.VERIFY_INVALID:
                logger.info("Dhan: adopted the shared token — no mint needed.")
                log_event(None, "DHAN_AUTH_SUCCESS", {"method": "adopted"})
                await broadcast({"type": "DHAN_AUTH_SUCCESS"})
                return {"status": "ok", "client_id": client_id, "adopted": True}
            logger.info("Dhan: shared token did not verify — minting instead.")

        # ── 2-5. Claim ───────────────────────────────────────────────────────
        # acquire() polls a file lock: always run it in a thread, never on the
        # event loop (a contended lock would stall tick processing).
        _held = await asyncio.to_thread(_store.acquire) if _store is not None else False
        try:
            if not _held:
                # Fail-open: losing the lock's guarantee for one cycle is
                # better than refusing to mint and losing a session.
                logger.warning("Dhan: minting without the shared lock (fail-open).")

            if not force and _store is not None:
                # 3. Re-read under the lock.
                if await asyncio.to_thread(dhan_client.adopt_from_store):
                    _state = await asyncio.to_thread(dhan_client.verify_session_state)
                    if _state != dhan_client.VERIFY_INVALID:
                        logger.info(
                            "Dhan: another process minted while we waited for the "
                            "lock — adopted theirs instead of minting a second."
                        )
                        log_event(None, "DHAN_AUTH_SUCCESS", {"method": "adopted_under_lock"})
                        await broadcast({"type": "DHAN_AUTH_SUCCESS"})
                        return {"status": "ok", "client_id": client_id, "adopted": True}

                # 4. Dhan's cooldown — a mint here is refused anyway.
                _rec = _store.read()
                if _rec and _store.cooldown_active(_rec):
                    _left = _store.cooldown_remaining_s(_rec)
                    log_event(None, "DHAN_MINT_DEFERRED",
                              {"cooldown_remaining_s": round(_left, 1),
                               "store_fp": _rec.get("fingerprint")})
                    raise RuntimeError(
                        f"Dhan issued a token {_store.age_s(_rec):.0f}s ago and will "
                        f"not issue another for {_left:.0f}s. Not minting — the "
                        f"existing token will be retried automatically."
                    )

            # 5. Mint.
            # Offload the blocking HTTP login to a thread so the event loop stays free.
            access_token = await asyncio.to_thread(dhan_client.auto_login)
            _expiry = getattr(dhan_client, "last_token_expiry", lambda: "")() or ""
            dhan_client.set_access_token(client_id, access_token, expiry=_expiry)
            # Verify after login, but REJECT only on a confirmed-invalid verdict:
            # discarding a fresh token because a probe timed out (UNKNOWN) means
            # minting again, which invalidates it in turn — a flap.
            _state = await asyncio.to_thread(dhan_client.verify_session_state)
            if _state == dhan_client.VERIFY_INVALID:
                dhan_client.clear_access_token()
                raise RuntimeError(
                    "Dhan auto-login minted a token but verify_session() rejected it "
                    "(token not accepted by Dhan's API). Treating as a failed login."
                )
            if _state != dhan_client.VERIFY_VALID:
                logger.warning(
                    "Dhan auto-login: post-login verification was inconclusive "
                    f"({_state}) — keeping the new token. The auth watchdog will "
                    "re-check shortly."
                )
            _save_to_env({"DHAN_ACCESS_TOKEN": access_token})
            # The Data-API plan is deliberately not checked automatically.
            log_event(None, "DHAN_AUTH_SUCCESS", {"method": "auto_login"})
            await broadcast_log(
                "AUTH", f"Dhan auto-login successful — client {client_id}.", level="INFO"
            )
            await broadcast({"type": "DHAN_AUTH_SUCCESS"})
            logger.info(f"Dhan auto-login: access token stored for client {client_id}.")
            return {"status": "ok", "client_id": client_id}
        finally:
            if _held and _store is not None:
                await asyncio.to_thread(_store.release)


@router.post("/api/auth/dhan/auto-login")
async def dhan_auto_login_endpoint():
    """
    Trigger an unattended Dhan login on demand using the stored Trading PIN and
    BASE32 TOTP seed (no 6-digit code typed by hand).  Mirrors the Zerodha
    POST /api/auth/auto-login button.

    Requires DHAN_CLIENT_ID, DHAN_PIN and DHAN_TOTP_SECRET to be configured
    (Settings → Dhan).  Returns 400 with Dhan's own message on failure.
    """
    if not settings.DHAN_CLIENT_ID:
        raise HTTPException(400, "DHAN_CLIENT_ID not configured. Save credentials first.")
    # A human click is the intervention signal: re-arm the heal circuit
    # breaker (dhan_client.heal_allowed) and undo the auto-login disable that
    # /logout sets, so the login sticks.
    if not settings.DHAN_AUTO_LOGIN:
        object.__setattr__(settings, "DHAN_AUTO_LOGIN", True)
        _save_to_env({"DHAN_AUTO_LOGIN": "True"})
        logger.info("Dhan auto-login re-enabled by an explicit Login Now.")
    try:
        dhan_client.reset_heal_circuit()
    except Exception:
        pass
    try:
        # force=True: an explicit request always mints (still locks + publishes).
        return await perform_dhan_auto_login(force=True)
    except RuntimeError as exc:
        logger.error(f"Dhan auto-login failed (config/credentials): {exc}")
        await broadcast_log("AUTH", f"Dhan auto-login failed: {exc}", level="ERROR")
        raise HTTPException(400, str(exc))
    except Exception as exc:
        logger.error(f"Dhan auto-login unexpected error: {exc}", exc_info=True)
        await broadcast_log("AUTH", f"Dhan auto-login error: {exc}", level="ERROR")
        raise HTTPException(500, f"Dhan auto-login failed: {exc}")


@router.get("/api/auth/dhan/login-url")
async def dhan_login_url():
    """Step 1 of Dhan OAuth: generate consentAppId and return partner-login URL."""
    client_id  = settings.DHAN_CLIENT_ID
    app_id     = settings.DHAN_APP_ID
    app_secret = settings.DHAN_APP_SECRET

    if not client_id:
        raise HTTPException(400, "DHAN_CLIENT_ID not set. Save credentials first.")
    if not app_id:
        raise HTTPException(400, "DHAN_APP_ID not set. Save credentials first.")
    if not app_secret:
        raise HTTPException(400, "DHAN_APP_SECRET not set. Save credentials first.")

    try:
        url = await asyncio.to_thread(
            dhan_client.generate_login_url, client_id, app_id, app_secret
        )
        logger.info(f"Dhan login URL generated: {url}")
        return {"url": url}
    except Exception as exc:
        logger.error(f"Dhan generate_login_url failed: {exc}", exc_info=True)
        raise HTTPException(500, f"Could not generate Dhan login URL: {exc}")


@router.get("/api/auth/dhan/callback")
async def dhan_callback(request: Request):
    """
    Step 3 of Dhan OAuth: Dhan redirects the user's browser here after login.
    Exchanges tokenId for the real access token, saves to .env.
    """
    params   = dict(request.query_params)
    logger.info(f"Dhan OAuth callback received. Query params: {params}")

    token_id = (
        params.get("tokenId")
        or params.get("token_id")
        or params.get("token")
        or params.get("access-token")
        or params.get("accessToken")
    )

    def _html(title: str, body: str, colour: str = "#22c55e") -> Response:
        html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<title>{title}</title>
<style>
  body{{font-family:system-ui,sans-serif;display:flex;align-items:center;
       justify-content:center;min-height:100vh;margin:0;
       background:#0f172a;color:#f8fafc}}
  .card{{background:#1e293b;border:1px solid #334155;border-radius:12px;
         padding:40px 48px;text-align:center;max-width:420px}}
  h2{{color:{colour};margin:0 0 12px}}
  p{{color:#94a3b8;margin:8px 0}}
  .close{{margin-top:24px;font-size:0.8em;color:#64748b}}
</style>
</head>
<body>
  <div class="card">
    <h2>{title}</h2>
    {body}
    <p class="close">You can close this tab and return to the terminal.</p>
  </div>
  <script>setTimeout(()=>window.close(),4000)</script>
</body></html>"""
        return Response(content=html, media_type="text/html")

    if not token_id:
        logger.warning(
            f"Dhan callback: tokenId not found in params. "
            f"Full params: {params}. "
            f"Check server log and update dhan_callback() with the correct key name."
        )
        return _html(
            "⚠ Token ID Missing",
            "<p>tokenId was not found in the callback URL.</p>"
            "<p>Check the server log for the full parameter list — "
            "the correct key name may differ.</p>",
            colour="#f59e0b",
        )

    client_id  = settings.DHAN_CLIENT_ID
    app_id     = settings.DHAN_APP_ID
    app_secret = settings.DHAN_APP_SECRET

    if not all([client_id, app_id, app_secret]):
        return _html(
            "⚠ Credentials Missing",
            "<p>Dhan credentials (Client ID / App ID / App Secret) are not configured.</p>"
            "<p>Save them in Settings first, then try logging in again.</p>",
            colour="#ef4444",
        )

    try:
        access_token = await asyncio.to_thread(
            dhan_client.exchange_token, token_id, client_id, app_id, app_secret
        )
    except Exception as exc:
        logger.error(f"Dhan token exchange failed: {exc}", exc_info=True)
        return _html(
            "✗ Login Failed",
            f"<p>{exc}</p>",
            colour="#ef4444",
        )

    dhan_client.set_access_token(client_id, access_token)
    _save_to_env({"DHAN_ACCESS_TOKEN": access_token})
    log_event(None, "DHAN_AUTH_SUCCESS", {"method": "oauth_callback"})
    await broadcast_log("AUTH", f"Dhan OAuth login successful — client {client_id}.", level="INFO")
    await broadcast({"type": "DHAN_AUTH_SUCCESS"})
    logger.info(f"Dhan access token stored for client {client_id}.")

    return _html(
        "✓ Dhan Connected",
        f"<p>Logged in as client <strong>{client_id}</strong>.</p>"
        "<p>The terminal has been updated automatically.</p>",
    )


@router.get("/api/auth/dhan/diagnostics")
async def dhan_diagnostics():
    """One-shot answer to "why will Dhan not price anything?".

    Dhan's TRADING APIs (orders, positions, holdings, fundlimit) are free and
    lenient; its DATA APIs (/marketfeed, /optionchain, /charts) are a PAID
    add-on checked far more strictly. A token can be valid for trading and
    still be refused market data. Read `data_plan_active` first.
    """
    info = await asyncio.to_thread(dhan_client.check_data_plan)
    live = dhan_client.data_api_rejected()
    return {
        "configured_client_id": str(settings.DHAN_CLIENT_ID or ""),
        "actual_client_id":     info.get("client_id", ""),
        "client_id_mismatch":   bool(
            info.get("client_id")
            and str(info["client_id"]) != str(settings.DHAN_CLIENT_ID or "")
        ),
        "data_plan":            info.get("plan", ""),
        "data_plan_active":     info.get("active"),
        "data_validity":        info.get("validity", ""),
        "token_validity":       info.get("token_validity", ""),
        "active_segment":       info.get("active_segment", ""),
        "data_api_currently_rejected": live,
        "data_api_reject_detail":      dhan_client.data_api_reject_detail(),
        "token_fingerprint":    dhan_client.token_fingerprint(),
        "authenticated_flag":   bool(app_state.dhan_authenticated),
        # Read SECOND. A 429/DH-904 is a quota event, not a token event, and
        # Dhan's hour/day counters survive a restart of this server.
        "quota":                dhan_client.quota_report(),
    }


@router.post("/api/auth/dhan/logout")
async def dhan_logout():
    """Log this terminal out of Dhan. LOCAL only — other apps sharing the
    account keep working.

    Also switches DHAN_AUTO_LOGIN off, which is what makes the logout stick:
    otherwise the next background check would adopt the shared token again.
    "Login Now" (or re-enabling auto-login) turns it back on.

    The shared token store is deliberately NOT cleared — that would log out
    other apps too.
    """
    dhan_client.clear_access_token()
    object.__setattr__(settings, "DHAN_AUTO_LOGIN", False)
    _save_to_env({"DHAN_ACCESS_TOKEN": "", "DHAN_AUTO_LOGIN": "False"})
    log_event(None, "DHAN_AUTH_LOGOUT", {"scope": "local", "auto_login": "disabled"})
    await broadcast_log(
        "AUTH",
        "Dhan session cleared on this terminal (auto-login disabled so it stays "
        "cleared). Other terminals are unaffected.",
        level="INFO",
    )
    return {"status": "logged_out", "scope": "local", "auto_login_disabled": True}


@router.post("/api/auth/kite/disconnect")
async def kite_disconnect():
    """
    Disconnect the Zerodha / KiteConnect API session without logging out of
    the terminal itself.  Clears KITE_ACCESS_TOKEN from memory and .env and
    stops the ticker WebSocket.  The terminal session cookie is preserved so
    the user does not have to re-enter their terminal password.
    """
    _clear_kite_session()
    log_event(None, "AUTH", {"message": "Zerodha API disconnected by user.", "level": "INFO"})
    await broadcast({"type": "AUTH_LOGOUT"})
    await broadcast_log("AUTH", "Zerodha API session disconnected.", level="INFO")
    return {"status": "disconnected"}


# ── Broker Management ─────────────────────────────────────────────────────────

@router.get("/api/broker/status")
async def broker_status():
    """Returns connection status for every registered broker plus which one is active.

    `connected` reflects a LIVE broker session — not mere token presence in .env.
    It calls each adapter's is_connected():
      • Zerodha → API key + access token + app_state.ticker_connected (live KiteTicker WS)
      • Dhan    → app_state.dhan_authenticated (set only after a successful login this session)
    So a stale token in .env never shows green. Same signal as /api/health
    and /api/settings.
    """
    def _broker_live(_name: str) -> bool:
        try:
            _b = app_state.broker_registry.get(_name)
            return bool(_b and _b.is_connected())
        except Exception:
            return False

    brokers = {
        "zerodha": {
            "display_name":    "Zerodha",
            "connected":       _broker_live("zerodha"),
            "has_credentials": bool(settings.KITE_API_KEY and settings.KITE_ACCESS_TOKEN),
        },
        "dhan": {
            "display_name":    "Dhan",
            "connected":       _broker_live("dhan"),
            "has_credentials": bool(settings.DHAN_CLIENT_ID and settings.DHAN_ACCESS_TOKEN),
        },
    }
    return {
        "active":  app_state.active_broker_name,
        "brokers": brokers,
    }


@router.post("/api/broker/switch")
async def broker_switch(data: dict):
    """Switch the active broker in-memory. Body: { "broker": "zerodha" | "dhan" }"""
    target = (data.get("broker") or "").lower().strip()

    if target not in app_state.broker_registry:
        raise HTTPException(400, f"Unknown broker '{target}'. Known: {list(app_state.broker_registry)}")

    if target == "zerodha" and not settings.KITE_ACCESS_TOKEN:
        raise HTTPException(400, "Zerodha is not logged in. Login first via the Kite auth flow.")
    if target == "dhan" and not settings.DHAN_ACCESS_TOKEN:
        raise HTTPException(400, "Dhan is not logged in. Login via Settings → Dhan first.")

    if target == app_state.active_broker_name:
        return {"status": "ok", "active": target, "message": f"{target.title()} is already active."}

    previous = app_state.active_broker_name
    app_state.broker             = app_state.broker_registry[target]
    app_state.active_broker_name = target
    _patch_settings(ACTIVE_BROKER=target)
    _save_to_env({"ACTIVE_BROKER": target})

    display = {"zerodha": "Zerodha", "dhan": "Dhan"}.get(target, target.title())
    log_event(None, "BROKER_SWITCHED", {"from": previous, "to": target})
    await broadcast_log("BROKER", f"Active broker switched: {previous.title()} → {display}", level="INFO")
    await broadcast({"type": "BROKER_SWITCHED", "data": {"active": target, "previous": previous}})

    logger.info(f"Active broker switched from {previous} to {target}")
    return {"status": "ok", "active": target, "message": f"Switched to {display}."}


# ── Dhan Instrument Master ────────────────────────────────────────────────────

@router.get("/api/instruments/dhan/status")
async def dhan_instruments_status():
    """Returns the current state of the Dhan instrument master cache."""
    return {
        "loaded":      dhan_instruments.is_loaded(),
        "count":       dhan_instruments.instrument_count(),
        "last_loaded": dhan_instruments.last_loaded_at(),
        "error":       dhan_instruments.last_error(),
    }


@router.post("/api/instruments/dhan/refresh")
async def dhan_instruments_refresh():
    """Re-download the Dhan scrip master CSV and rebuild the security_id lookup."""
    asyncio.create_task(dhan_instruments.async_load(), name="dhan_instruments_refresh_manual")
    return {
        "status":  "refresh started",
        "note":    "Poll GET /api/instruments/dhan/status for the updated count.",
    }


# ── Settings ──────────────────────────────────────────────────────────────────

@router.get("/api/settings")
async def get_settings():
    """Returns non-secret settings (for the UI to pre-fill). Credentials never returned."""
    def _cred_ok(v: str) -> bool:
        return bool(v) and not v.startswith("YOUR_")

    z_user = _cred_ok(settings.ZERODHA_USER_ID)
    z_pwd  = _cred_ok(settings.ZERODHA_PASSWORD)
    from crypto import get_totp_key as _get_totp_key
    z_totp = bool(_get_totp_key(settings))

    # Live session state, not mere token presence (same as /api/health).
    import app_state as _app_state
    def _broker_live(_name):
        try:
            _b = _app_state.broker_registry.get(_name)
            return bool(_b and _b.is_connected())
        except Exception:
            return False
    _z_connected_live = _broker_live("zerodha")
    _d_connected_live = _broker_live("dhan")

    return {
        "api_key_configured":      bool(kite_client.get_api_key()),
        "api_secret_configured":   bool(kite_client.get_api_secret()),
        "access_token_configured": bool(settings.KITE_ACCESS_TOKEN),
        "zerodha_connected":       _z_connected_live,
        "telegram_configured":     bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID),
        # Bot token / chat id are secrets: only "configured" booleans are returned.
        "telegram_chat_id_set":    bool(settings.TELEGRAM_CHAT_ID),
        "market_protection_pct":   settings.MARKET_PROTECTION_PCT,
        # Risk limits (0 = disabled)
        "daily_loss_limit":        _app_state.circuit_breaker_limit or settings.DAILY_LOSS_LIMIT,
        "max_order_quantity":      settings.MAX_ORDER_QUANTITY,
        "max_order_value":         settings.MAX_ORDER_VALUE,
        "automation_enabled":      bool(settings.AUTOMATION_ENABLED),
        "zerodha_user_id_set":     z_user,
        "zerodha_password_set":    z_pwd,
        "zerodha_totp_set":        z_totp,
        "zerodha_configured":      z_user and z_pwd and z_totp,
        "zerodha_auto_login":       bool(settings.ZERODHA_AUTO_LOGIN),
        "zerodha_auto_login_ready": bool(z_user and z_pwd and z_totp),
        "dhan_client_id_set":  _cred_ok(settings.DHAN_CLIENT_ID),
        "dhan_app_id_set":     _cred_ok(settings.DHAN_APP_ID),
        "dhan_app_secret_set": _cred_ok(settings.DHAN_APP_SECRET),
        "dhan_connected":      _d_connected_live,
        "dhan_ready":          bool(settings.DHAN_CLIENT_ID and settings.DHAN_APP_ID and settings.DHAN_APP_SECRET),
        "dhan_pin_set":         bool(settings.DHAN_PIN),
        "dhan_totp_secret_set": bool(settings.DHAN_TOTP_SECRET),
        "dhan_auto_login":      bool(settings.DHAN_AUTO_LOGIN),
        "dhan_auto_login_ready": bool(
            settings.DHAN_CLIENT_ID and settings.DHAN_PIN and settings.DHAN_TOTP_SECRET
        ),
        # Terminal login — username is not a secret, return it for the Settings UI to pre-fill.
        "terminal_username":          settings.TERMINAL_USERNAME or "",
        "terminal_password_set":      bool(settings.TERMINAL_PASSWORD),
        "terminal_username_set":      bool(settings.TERMINAL_USERNAME),
    }


@router.post("/api/settings/save")
async def save_settings(data: dict):
    """Save credentials and/or settings to backend/.env. Applies at runtime immediately."""
    try:
        updates = {}
        if data.get("api_key"):    updates["KITE_API_KEY"]    = data["api_key"].strip()
        if data.get("api_secret"): updates["KITE_API_SECRET"] = data["api_secret"].strip()
        if "telegram_bot_token" in data:
            updates["TELEGRAM_BOT_TOKEN"] = data["telegram_bot_token"].strip()
            _patch_settings(TELEGRAM_BOT_TOKEN=data["telegram_bot_token"].strip())
        if "telegram_chat_id" in data:
            updates["TELEGRAM_CHAT_ID"] = data["telegram_chat_id"].strip()
            _patch_settings(TELEGRAM_CHAT_ID=data["telegram_chat_id"].strip())
        if "market_protection_pct" in data:
            try:
                pct = float(data["market_protection_pct"])
                if 0.1 <= pct <= 5.0:
                    updates["MARKET_PROTECTION_PCT"] = str(pct)
                    _patch_settings(MARKET_PROTECTION_PCT=pct)
            except (ValueError, TypeError):
                pass

        # Risk limits, editable from Settings (0 = disabled).
        if "daily_loss_limit" in data:
            try:
                dll = -abs(float(data["daily_loss_limit"] or 0))
                updates["DAILY_LOSS_LIMIT"] = str(dll)
                _patch_settings(DAILY_LOSS_LIMIT=dll)
                import app_state as _as_risk
                _as_risk.circuit_breaker_limit = dll
                _as_risk.refresh_day_pnl("limit_changed")
            except (ValueError, TypeError):
                pass
        if "max_order_quantity" in data:
            try:
                mq = max(0, int(float(data["max_order_quantity"] or 0)))
                updates["MAX_ORDER_QUANTITY"] = str(mq)
                _patch_settings(MAX_ORDER_QUANTITY=mq)
            except (ValueError, TypeError):
                pass
        if "max_order_value" in data:
            try:
                mv = max(0.0, float(data["max_order_value"] or 0))
                updates["MAX_ORDER_VALUE"] = str(mv)
                _patch_settings(MAX_ORDER_VALUE=mv)
            except (ValueError, TypeError):
                pass
        if "automation_enabled" in data:
            ae = bool(data["automation_enabled"])
            updates["AUTOMATION_ENABLED"] = "True" if ae else "False"
            _patch_settings(AUTOMATION_ENABLED=ae)

        if "terminal_username" in data:
            val = data["terminal_username"].strip()
            updates["TERMINAL_USERNAME"] = val
            _patch_settings(TERMINAL_USERNAME=val)

        if data.get("terminal_password"):
            val = data["terminal_password"].strip()
            if val:
                updates["TERMINAL_PASSWORD"] = val
                _patch_settings(TERMINAL_PASSWORD=val)

        if data.get("zerodha_user_id"):
            val = data["zerodha_user_id"].strip()
            updates["ZERODHA_USER_ID"] = val
            _patch_settings(ZERODHA_USER_ID=val)
        if data.get("zerodha_password"):
            val = data["zerodha_password"].strip()
            updates["ZERODHA_PASSWORD"] = val
            _patch_settings(ZERODHA_PASSWORD=val)
        if "zerodha_auto_login" in data:
            val = bool(data["zerodha_auto_login"])
            updates["ZERODHA_AUTO_LOGIN"] = str(val)
            _patch_settings(ZERODHA_AUTO_LOGIN=val)
        if data.get("zerodha_totp_key"):
            val = data["zerodha_totp_key"].strip()
            # Never write the plaintext seed: store ZERODHA_TOTP_KEY_ENC and
            # clear ZERODHA_TOTP_KEY.
            try:
                from crypto import encrypt as _enc
                encrypted = _enc(val)
                updates["ZERODHA_TOTP_KEY_ENC"] = encrypted
                updates["ZERODHA_TOTP_KEY"]     = ""   # wipe any legacy plaintext
                _patch_settings(
                    ZERODHA_TOTP_KEY_ENC=encrypted,
                    ZERODHA_TOTP_KEY="",
                )
            except Exception as _enc_exc:
                # Encryption failed (missing key file?): plaintext + warning.
                logger.warning(
                    f"TOTP key encryption failed ({_enc_exc}); "
                    "storing in plaintext as fallback — check ~/.kite-terminal/.secret_key"
                )
                updates["ZERODHA_TOTP_KEY"] = val
                _patch_settings(ZERODHA_TOTP_KEY=val)

        # ── Dhan unattended auto-login credentials ────────────────────────────
        # In crypto.SECRET_ENV_KEYS, so _save_to_env() encrypts them; the
        # running Settings is patched too so auto-login works without a restart.
        if data.get("dhan_pin"):
            val = data["dhan_pin"].strip()
            updates["DHAN_PIN"] = val
            _patch_settings(DHAN_PIN=val)
        if data.get("dhan_totp_secret"):
            val = data["dhan_totp_secret"].strip()
            updates["DHAN_TOTP_SECRET"] = val
            _patch_settings(DHAN_TOTP_SECRET=val)
        if "dhan_auto_login" in data:
            val = bool(data["dhan_auto_login"])
            updates["DHAN_AUTO_LOGIN"] = str(val)
            _patch_settings(DHAN_AUTO_LOGIN=val)

        if updates:
            _save_to_env(updates)
            if updates.get("KITE_API_KEY") and updates.get("KITE_API_SECRET"):
                kite_client.set_credentials(updates["KITE_API_KEY"], updates["KITE_API_SECRET"])

        return {"status": "saved"}

    except Exception as exc:
        logger.error(f"save_settings failed: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to save settings: {exc}")


@router.post("/api/settings/test-telegram")
async def test_telegram(data: dict):
    token   = data.get("token", "").strip()
    chat_id = data.get("chat_id", "").strip()
    if not token or not chat_id:
        raise HTTPException(400, "token and chat_id required")
    ok = await telegram_alerts.test_connection(token, chat_id)
    if not ok:
        raise HTTPException(400, "Telegram test failed — check token and chat ID")
    return {"status": "ok"}


# ── Position Sizing Calculator ────────────────────────────────────────────────

@router.get("/api/util/position-size")
async def position_size_calculator(
    entry: float = Query(..., gt=0,  description="Planned entry price (₹)"),
    sl:    float = Query(..., gt=0,  description="Stop-loss price (₹)"),
    risk:  float = Query(..., gt=0,  description="Capital to risk on this trade (₹)"),
    price: Optional[float] = Query(None, gt=0, description="Optional: override capital-required calc"),
):
    """
    Returns the maximum position size (whole lots) for a given risk budget.
    Formula: quantity = floor(risk / abs(entry - sl))
    """
    import math

    risk_per_unit = abs(entry - sl)
    if risk_per_unit < 0.01:
        raise HTTPException(
            status_code=400,
            detail="entry and sl are too close (risk_per_unit < ₹0.01). "
                   "Check your prices — a zero risk-per-unit implies infinite position size.",
        )

    quantity    = int(math.floor(risk / risk_per_unit))
    ref_price   = price if price else entry
    capital_req = round(quantity * ref_price, 2)

    return {
        "entry":            entry,
        "sl":               sl,
        "risk_budget":      risk,
        "risk_per_unit":    round(risk_per_unit, 4),
        "quantity":         quantity,
        "capital_required": capital_req,
        "actual_risk":      round(quantity * risk_per_unit, 2),
        "note": (
            "Actual risk may be slightly less than budget due to floor rounding. "
            "Add target price in the UI to compute the R-multiple."
        ),
    }
