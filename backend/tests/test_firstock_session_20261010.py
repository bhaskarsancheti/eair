"""Kite Terminal Firstock login glue: firstock_session + routers/firstock.py,
driven end-to-end against a fake Firstock server (no network)."""
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock

_kc_stub = types.ModuleType("kiteconnect")
_kc_stub.KiteConnect = MagicMock
_kc_stub.KiteTicker = MagicMock
sys.modules.setdefault("kiteconnect", _kc_stub)

import httpx  # noqa: E402
import pytest  # noqa: E402

import firstock_auth as fa  # noqa: E402
import firstock_session as fs  # noqa: E402
import utils  # noqa: E402
from config import settings  # noqa: E402

SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


class _H(BaseHTTPRequestHandler):
    valid: set = set()
    logins: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/V1/login":
            _H.logins.append(b)
            if b["password"] != fa.sha256_hex("right-pw"):
                return self._send(400, {"status": "failed", "code": "400", "name": "INVALID_CREDENTIALS",
                                        "error": {"field": "password", "message": "Invalid password"}})
            tok = f"jk{len(_H.logins)}"
            _H.valid.add(tok)
            return self._send(200, {"status": "success", "data": {"susertoken": tok, "userName": "DEMO"}})
        if b.get("jKey") in _H.valid:
            if self.path == "/V1/logout":
                _H.valid.discard(b["jKey"])
            return self._send(200, {"status": "success", "data": {"userName": "DEMO"}})
        return self._send(401, {"status": "failed", "code": "401", "name": "INVALID_JKEY",
                                "error": {"field": "jKey", "message": "jKey parameter is invalid"}})


@pytest.fixture()
def env(tmp_path, monkeypatch):
    _H.valid, _H.logins = set(), []
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(fa, "API_BASE", f"http://127.0.0.1:{srv.server_port}/V1")
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    fa.set_store_path(str(tmp_path / "store" / "token.json"))
    saved = {}
    monkeypatch.setattr(utils, "_save_to_env", lambda d: saved.update(d))
    import routers.firstock as rf      # bound its own reference at import time
    monkeypatch.setattr(rf, "_save_to_env", lambda d: saved.update(d))
    new = dict(FIRSTOCK_USER_ID="AB1234", FIRSTOCK_VENDOR_CODE="AB1234_API", FIRSTOCK_API_KEY="k",
                     FIRSTOCK_PASSWORD_SHA256=fa.sha256_hex("right-pw"), FIRSTOCK_TOTP_SECRET=SEED,
                     FIRSTOCK_SESSION_TOKEN="", FIRSTOCK_AUTO_LOGIN=False, TERMINAL_PASSWORD="")
    orig = {k: getattr(settings, k, None) for k in new}
    for k, v in new.items():
        object.__setattr__(settings, k, v)
    fs._gov.reset()
    fs._state.update(connected=False, token_fp="", alerted_failure=False, obtained_at=0.0)
    yield saved
    srv.shutdown()
    for k, v in orig.items():
        object.__setattr__(settings, k, v)


@pytest.mark.asyncio
async def test_manual_login_persists_encrypted_token_and_reports_status(env):
    st = await fs.ensure(force=True, reason="manual")
    assert st["connected"] and st["last_action"] == "logged_in"
    assert settings.FIRSTOCK_SESSION_TOKEN == "jk1"
    assert env["FIRSTOCK_SESSION_TOKEN"] == "jk1"          # handed to _save_to_env (encrypts it)
    assert "jk1" not in json.dumps(fs.status())            # status never leaks the token
    st = await fs.ensure(force=False, automatic=True, reason="check")
    assert st["last_action"] == "kept" and len(_H.logins) == 1


@pytest.mark.asyncio
async def test_dead_session_adopts_sibling_before_logging_in(env):
    object.__setattr__(settings, "FIRSTOCK_SESSION_TOKEN", "expired")
    _H.valid.add("from-sibling")
    fa.store_publish("from-sibling", "AB1234", "sibling")
    st = await fs.ensure(force=False, automatic=True, reason="check")
    assert st["last_action"] == "adopted" and settings.FIRSTOCK_SESSION_TOKEN == "from-sibling"
    assert _H.logins == []


@pytest.mark.asyncio
async def test_bad_password_halts_automatic_retries(env):
    object.__setattr__(settings, "FIRSTOCK_PASSWORD_SHA256", fa.sha256_hex("wrong"))
    st = await fs.ensure(force=False, automatic=True)
    assert not st["connected"] and st["governor"]["halted"]
    st = await fs.ensure(force=False, automatic=True)
    assert len(_H.logins) == 1                              # halted: no second attempt
    fs.credentials_changed()
    object.__setattr__(settings, "FIRSTOCK_PASSWORD_SHA256", fa.sha256_hex("right-pw"))
    st = await fs.ensure(force=False, automatic=True)
    assert st["connected"]


@pytest.mark.asyncio
async def test_routes(env):
    # Firstock is hidden by default (FIRSTOCK_ENABLED=False, 2026-11-14), so the
    # main app does not mount these routes; test the router on its own app.
    from fastapi import FastAPI
    from routers import firstock as _firstock_router
    app = FastAPI()
    app.include_router(_firstock_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/auth/firstock/credentials",
                         json={"user_id": "ab1234", "password": "right-pw", "totp_secret": SEED.lower()})
        assert r.status_code == 200
        assert env["FIRSTOCK_PASSWORD_SHA256"] == fa.sha256_hex("right-pw")   # only the hash is stored
        assert env["FIRSTOCK_USER_ID"] == "AB1234"
        r = await c.post("/api/auth/firstock/credentials", json={"totp_secret": "!!bad!!"})
        assert r.status_code == 400
        r = await c.post("/api/auth/firstock/login")
        assert r.status_code == 200 and r.json()["connected"]
        r = await c.get("/api/auth/firstock/status")
        body = r.json()
        assert body["connected"] and body["configured"] and "password" not in json.dumps(body).replace("password_set", "")
        r = await c.post("/api/auth/firstock/logout", json={"everywhere": False})
        assert not r.json()["connected"] and settings.FIRSTOCK_AUTO_LOGIN is False
        assert "jk1" in _H.valid                                # local logout leaves the shared session alive
        await c.post("/api/auth/firstock/login")
        r = await c.post("/api/auth/firstock/logout", json={"everywhere": True})
        assert not _H.valid & {settings.FIRSTOCK_SESSION_TOKEN or "x"}


@pytest.mark.asyncio
async def test_hidden_by_default():
    """With FIRSTOCK_ENABLED off (the default) the main app answers 404, so the UI hides it."""
    from main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/auth/firstock/status")
    assert r.status_code == 404
