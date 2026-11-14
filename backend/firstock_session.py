"""
firstock_session.py — Kite Terminal glue for the Firstock automated login.

LOGIN ONLY. Firstock is not a trading broker in this terminal yet: it is NOT in
app_state.broker_registry, /api/broker/status or the broker switcher, and no
order/position/LTP code reads from it. That is deliberate — wiring a third
broker into order routing is a separate, much larger change. This module gives
the terminal a live, self-maintaining Firstock session (jKey) that the future
adapter will use via get_session().

Broker isolation: imports nothing Zerodha or Dhan. All Firstock HTTP, TOTP and
the cross-app token store live in firstock_auth.py (byte-identical in
kite-terminal, other apps on this server).

Where things live
  credentials : backend/.env — FIRSTOCK_USER_ID, FIRSTOCK_VENDOR_CODE (plain);
                FIRSTOCK_API_KEY, FIRSTOCK_PASSWORD_SHA256, FIRSTOCK_TOTP_SECRET,
                FIRSTOCK_SESSION_TOKEN (encrypted *_ENC via crypto.SECRET_ENV_KEYS)
  shared token: firstock_auth.STORE_PATH (/srv/shared/firstock-token/token.json
                on the Linux VPS; override FIRSTOCK_TOKEN_STORE_PATH)
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional, Tuple

import firstock_auth as fa
from config import settings

logger = logging.getLogger("firstock_session")

SOURCE = "kite-terminal"
CHECK_INTERVAL_S = 300          # background verify cadence
STARTUP_DELAY_S = 8             # let the server finish booting first
FRESH_AFTER_HHMM = "07:00"      # a session created today after this counts as fresh

_lock: Optional[asyncio.Lock] = None
_gov = fa.LoginGovernor()
_state = {
    "connected": False,
    "user_name": "",
    "token_fp": "",
    "obtained_at": 0.0,
    "last_verified_at": 0.0,
    "last_login_at": 0.0,
    "last_action": "",
    "last_detail": "",
    "last_daily_refresh": "",
    "alerted_failure": False,
}


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def credentials() -> fa.Credentials:
    return fa.Credentials(
        user_id=(settings.FIRSTOCK_USER_ID or "").strip(),
        password_sha256=(settings.FIRSTOCK_PASSWORD_SHA256 or "").strip(),
        totp_secret=(settings.FIRSTOCK_TOTP_SECRET or "").strip(),
        vendor_code=(settings.FIRSTOCK_VENDOR_CODE or "").strip(),
        api_key=(settings.FIRSTOCK_API_KEY or "").strip(),
    )


def is_configured() -> bool:
    return not credentials().missing()


def is_connected() -> bool:
    return bool(_state["connected"] and settings.FIRSTOCK_SESSION_TOKEN)


def get_session() -> Tuple[str, str]:
    """(userId, jKey) for any future Firstock API caller. jKey is '' when not logged in."""
    return (settings.FIRSTOCK_USER_ID or "").strip(), (settings.FIRSTOCK_SESSION_TOKEN or "")


def _persist_token(token: str) -> None:
    from utils import _save_to_env, patch_settings
    patch_settings(FIRSTOCK_SESSION_TOKEN=token)
    try:
        _save_to_env({"FIRSTOCK_SESSION_TOKEN": token})   # encrypted at rest
    except Exception as exc:
        logger.warning("Firstock: could not persist session token to .env (%s)", exc)


def _event(event_type: str, payload: dict) -> None:
    try:
        from database import log_event
        log_event(None, event_type, payload)
    except Exception:
        pass


async def _ui_log(msg: str, level: str = "INFO") -> None:
    try:
        from broadcaster import broadcast_log
        await broadcast_log("AUTH", msg, level=level)
    except Exception:
        pass


async def _telegram(msg: str) -> None:
    try:
        import telegram_alerts
        await telegram_alerts.send(msg)
    except Exception:
        pass


async def ensure(force: bool = False, automatic: bool = False, reason: str = "") -> dict:
    """THE one path that obtains a Firstock session — used by the manual
    button, the startup restore, the daily refresh and the 5-min check, so
    "works when I click it, fails at 6 am" drift is impossible."""
    async with _get_lock():
        creds = credentials()
        missing = creds.missing()
        if missing:
            _state.update(connected=False, last_action="skipped",
                          last_detail=f"not configured (missing {', '.join(missing)})")
            return status()
        current = settings.FIRSTOCK_SESSION_TOKEN or ""
        login_fn = _gov.gated_login if automatic else fa.login
        res = await asyncio.to_thread(fa.ensure_session, creds, current, source=SOURCE,
                                      force=force, login_fn=login_fn)
        _gov.record(res, automatic=automatic)
        now = time.time()
        _state.update(last_action=res.action, last_detail=res.detail)

        if res.ok:
            if res.token != current:
                _persist_token(res.token)
            _state.update(connected=True, token_fp=res.fp, last_verified_at=now)
            if res.user_name:
                _state["user_name"] = res.user_name
            if res.obtained_at:
                _state["obtained_at"] = res.obtained_at
            if res.action in ("logged_in", "adopted"):
                if res.action == "logged_in":
                    _state["last_login_at"] = now
                _event("FIRSTOCK_AUTH_SUCCESS", {"action": res.action, "reason": reason,
                                                 "token_fp": res.fp, "detail": res.detail})
                await _ui_log(f"Firstock session {res.action.replace('_', ' ')} ({reason or 'manual'}).")
                if _state["alerted_failure"]:
                    _state["alerted_failure"] = False
                    await _telegram("✅ <b>[F] Firstock session recovered</b>")
        elif res.error_kind == fa.KIND_DEFERRED:
            _state["connected"] = False if not current else _state["connected"]
        else:
            # A non-forced attempt only reaches login after the current token
            # was proven INVALID, so the session is gone. A forced attempt may
            # have failed while the old token still works — keep that state.
            if not force:
                _state["connected"] = False
            _event("FIRSTOCK_AUTH_FAILED", {"reason": reason, "kind": res.error_kind,
                                            "detail": res.detail, "automatic": automatic})
            await _ui_log(f"Firstock login failed: {res.detail}", level="ERROR")
            if automatic and not _state["alerted_failure"]:
                _state["alerted_failure"] = True
                halted = " Automatic retries are stopped until you fix the credentials." \
                    if res.error_kind == fa.KIND_CONFIG else ""
                await _telegram(f"\U0001F534 <b>[F] FIRSTOCK LOGIN FAILED</b>\n{res.detail}{halted}\n"
                                "Open <b>Settings → Firstock</b>.")
        return status()


async def logout(everywhere: bool = False) -> dict:
    """Local logout (default): forget the session here and switch
    FIRSTOCK_AUTO_LOGIN off so the next check doesn't silently adopt it back.
    The shared session keeps working for other apps on this server.

    everywhere=True: also call Firstock /logout, which invalidates the jKey for
    EVERY app sharing it, and clears the shared store."""
    from utils import _save_to_env, patch_settings
    async with _get_lock():
        uid, token = get_session()
        remote = None
        if everywhere and token:
            remote = await asyncio.to_thread(fa.logout, uid, token)
            try:
                rec = fa.store_read()
                if rec and rec.get("susertoken") == token:
                    import os
                    os.unlink(fa.STORE_PATH)
            except Exception:
                pass
        patch_settings(FIRSTOCK_SESSION_TOKEN="", FIRSTOCK_AUTO_LOGIN=False)
        _save_to_env({"FIRSTOCK_SESSION_TOKEN": "", "FIRSTOCK_AUTO_LOGIN": "False"})
        _state.update(connected=False, token_fp="", last_action="logged_out",
                      last_detail="everywhere" if everywhere else "local")
        _event("FIRSTOCK_AUTH_LOGOUT", {"everywhere": everywhere, "remote_ok": remote})
        await _ui_log("Firstock logged out" + (" everywhere." if everywhere else " on this terminal "
                                               "(auto-login disabled so it stays logged out)."))
        return status()


def credentials_changed() -> None:
    """Call after saving credentials: lifts a config-error halt."""
    _gov.reset()
    _state["alerted_failure"] = False


def status() -> dict:
    c = credentials()
    return {
        "configured": not c.missing(),
        "missing": c.missing(),
        "connected": is_connected(),
        "user_id": c.user_id,
        "user_name": _state["user_name"],
        "vendor_code_set": bool(c.vendor_code),
        "api_key_set": bool(c.api_key),
        "password_set": bool(c.password_sha256),
        "totp_secret_set": bool(c.totp_secret),
        "auto_login": bool(settings.FIRSTOCK_AUTO_LOGIN),
        "relogin_time": settings.FIRSTOCK_RELOGIN_TIME,
        "token_fp": _state["token_fp"],
        "last_verified_at": _state["last_verified_at"] or None,
        "last_login_at": _state["last_login_at"] or None,
        "session_obtained_at": _state["obtained_at"] or None,
        "last_action": _state["last_action"],
        "last_detail": _state["last_detail"],
        "governor": _gov.snapshot(),
        "store_path": fa.STORE_PATH,
        "module_version": fa.MODULE_VERSION,
    }


async def run_firstock_session_loop() -> None:
    """Restore at startup, then every 5 min: verify (adopt/re-login only if the
    session is dead) and, once per weekday at FIRSTOCK_RELOGIN_TIME, make sure
    the session was created this morning. Never raises."""
    await asyncio.sleep(STARTUP_DELAY_S)
    first = True
    while True:
        try:
            if is_configured() and (settings.FIRSTOCK_AUTO_LOGIN or (first and settings.FIRSTOCK_SESSION_TOKEN)):
                automatic = bool(settings.FIRSTOCK_AUTO_LOGIN)
                if automatic and fa.is_daily_refresh_due(settings.FIRSTOCK_RELOGIN_TIME,
                                                         _state["last_daily_refresh"]):
                    if fa.obtained_today_after(_state["obtained_at"], FRESH_AFTER_HHMM) and is_connected():
                        _state["last_daily_refresh"] = fa.ist_today()
                    else:
                        st = await ensure(force=True, automatic=True, reason="daily_refresh")
                        if st["connected"] and fa.obtained_today_after(_state["obtained_at"], FRESH_AFTER_HHMM):
                            _state["last_daily_refresh"] = fa.ist_today()
                elif automatic:
                    await ensure(force=False, automatic=True, reason="startup" if first else "check")
                else:
                    # Auto-login off: only re-check a token restored from .env
                    # at startup — never log in on our own.
                    await _verify_only()
            first = False
        except Exception as exc:   # auth trouble must never kill the loop
            logger.warning("Firstock session loop error (non-fatal): %s", exc, exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL_S)


async def _verify_only() -> None:
    uid, token = get_session()
    if not token:
        return
    state, detail = await asyncio.to_thread(fa.verify, uid, token)
    if state == fa.VERIFY_VALID:
        _state.update(connected=True, token_fp=fa.fingerprint(token),
                      last_verified_at=time.time(), user_name=detail or _state["user_name"])
    elif state == fa.VERIFY_INVALID:
        _state.update(connected=False, last_detail="session expired (auto-login is off)")
