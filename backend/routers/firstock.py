"""
routers/firstock.py — Firstock login endpoints (Kite Terminal).

    GET  /api/auth/firstock/status        — session + credential status (no secrets)
    POST /api/auth/firstock/credentials   — save credentials (partial update)
    POST /api/auth/firstock/login         — log in now (adopts a sibling app's fresh session first)
    POST /api/auth/firstock/logout        — {"everywhere": false} local; true = Firstock /logout for all apps
    POST /api/auth/firstock/auto-login    — {"enabled": bool}

All behind PasswordAuthMiddleware like every other /api route.
"""
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import firstock_auth as fa
import firstock_session
from utils import _save_to_env, patch_settings

router = APIRouter()
logger = logging.getLogger("routers.firstock")


class FirstockCredentialsIn(BaseModel):
    user_id: Optional[str] = None
    password: Optional[str] = None        # plain password OR its SHA-256 hex; only the hash is stored
    totp_secret: Optional[str] = None
    vendor_code: Optional[str] = None
    api_key: Optional[str] = None
    relogin_time: Optional[str] = None    # HH:MM IST
    auto_login: Optional[bool] = None


class FirstockLogoutIn(BaseModel):
    everywhere: bool = False


class FirstockAutoLoginIn(BaseModel):
    enabled: bool


@router.get("/api/auth/firstock/status")
async def firstock_status():
    return firstock_session.status()


@router.post("/api/auth/firstock/credentials")
async def firstock_save_credentials(req: FirstockCredentialsIn):
    updates: dict = {}
    if req.user_id is not None and req.user_id.strip():
        updates["FIRSTOCK_USER_ID"] = req.user_id.strip().upper()
    if req.vendor_code is not None and req.vendor_code.strip():
        updates["FIRSTOCK_VENDOR_CODE"] = req.vendor_code.strip()
    if req.api_key is not None and req.api_key.strip():
        updates["FIRSTOCK_API_KEY"] = req.api_key.strip()
    if req.password:
        updates["FIRSTOCK_PASSWORD_SHA256"] = fa.password_to_sha256(req.password)
    if req.totp_secret is not None and req.totp_secret.strip():
        problem = fa.validate_totp_secret(req.totp_secret)
        if problem:
            raise HTTPException(400, problem)
        updates["FIRSTOCK_TOTP_SECRET"] = req.totp_secret.strip().replace(" ", "").upper()
    if req.relogin_time:
        t = req.relogin_time.strip()
        try:
            hh, mm = (int(x) for x in t.split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception:
            raise HTTPException(400, "relogin_time must be HH:MM (24h, IST)")
        updates["FIRSTOCK_RELOGIN_TIME"] = f"{hh:02d}:{mm:02d}"
    if req.auto_login is not None:
        updates["FIRSTOCK_AUTO_LOGIN"] = req.auto_login
    if not updates:
        return {"updated": [], "status": firstock_session.status()}

    typed = {k: v for k, v in updates.items()}
    patch_settings(**typed)
    _save_to_env({k: (str(v) if isinstance(v, bool) else v) for k, v in updates.items()})
    firstock_session.credentials_changed()
    friendly = [k.replace("FIRSTOCK_", "").lower() for k in updates]
    logger.info("Firstock credentials updated: %s", ", ".join(friendly))
    return {"updated": friendly, "status": firstock_session.status()}


@router.post("/api/auth/firstock/login")
async def firstock_login():
    st = await firstock_session.ensure(force=True, automatic=False, reason="manual")
    if not st["connected"]:
        raise HTTPException(502, st.get("last_detail") or "Firstock login failed")
    return st


@router.post("/api/auth/firstock/logout")
async def firstock_logout(req: FirstockLogoutIn = FirstockLogoutIn()):
    return await firstock_session.logout(everywhere=req.everywhere)


@router.post("/api/auth/firstock/auto-login")
async def firstock_auto_login(req: FirstockAutoLoginIn):
    patch_settings(FIRSTOCK_AUTO_LOGIN=req.enabled)
    _save_to_env({"FIRSTOCK_AUTO_LOGIN": str(req.enabled)})
    if req.enabled:
        firstock_session.credentials_changed()
    return firstock_session.status()
