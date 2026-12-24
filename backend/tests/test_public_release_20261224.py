"""Promises made in the README: no third parties, no passwordless start."""
import re
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auth
import kite_client
import main
from config import settings

STATIC = Path(main.STATIC_DIR)


def _set(**kw):
    for k, v in kw.items():
        object.__setattr__(settings, k, v)


def test_page_loads_nothing_from_other_sites():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for tag in re.findall(r"<(?:script|link|img|iframe)\b[^>]*>", html):
        assert not re.search(r"""(?:src|href)=["']?(?:https?:)?//""", tag), tag
    assert (STATIC / "vendor" / "lightweight-charts.js").stat().st_size > 100_000


def test_every_response_carries_the_security_policy():
    client = TestClient(main.app)          # no lifespan: startup is not under test
    for path in ("/login", "/api/health", "/static/app.js"):
        csp = client.get(path).headers["content-security-policy"]
        assert "default-src 'self'" in csp and "connect-src 'self'" in csp
        assert "http:" not in csp and "https:" not in csp
        assert "'unsafe-inline'" not in csp.split("style-src")[0]


def test_public_api_docs_are_off():
    client = TestClient(main.app)
    assert client.get("/redoc").status_code == 404
    assert client.get("/docs").status_code == 404


@pytest.fixture
def creds(monkeypatch):
    saved = {}
    old = (settings.TERMINAL_PASSWORD, settings.ALLOW_NO_PASSWORD)
    monkeypatch.setattr(auth, "_save_to_env", saved.update)
    yield saved
    _set(TERMINAL_PASSWORD=old[0], ALLOW_NO_PASSWORD=old[1])


def test_blank_password_is_replaced_and_locks_the_api(creds, capsys, caplog):
    _set(TERMINAL_PASSWORD="", ALLOW_NO_PASSWORD=False)
    assert auth._ensure_terminal_password() is True
    pw = settings.TERMINAL_PASSWORD
    assert len(pw) >= 20 and creds == {"TERMINAL_PASSWORD": pw}
    assert pw in capsys.readouterr().out
    assert pw not in caplog.text                      # never in the log files
    assert TestClient(main.app).get("/api/trades").status_code == 401
    assert auth._ensure_terminal_password() is False  # an existing password is kept
    assert settings.TERMINAL_PASSWORD == pw


def test_demo_flag_skips_the_password(creds):
    _set(TERMINAL_PASSWORD="", ALLOW_NO_PASSWORD=True)
    assert auth._ensure_terminal_password() is False and creds == {}


def test_dead_kite_token_pauses_price_polls(monkeypatch):
    # Other tests replace the kiteconnect module with a stub, so bring our own.
    class TokenException(Exception):
        pass
    exc = types.ModuleType("kiteconnect.exceptions")
    exc.TokenException = TokenException
    monkeypatch.setitem(sys.modules, "kiteconnect.exceptions", exc)

    class Kite:
        access_token, calls, dead = "old", 0, True

        def ltp(self, keys):
            self.calls += 1
            if self.dead:
                raise TokenException("expired")
            return {k: {"last_price": 10.0} for k in keys}

    k = Kite()
    monkeypatch.setattr(kite_client, "_kite", k)
    monkeypatch.setattr(kite_client, "get_kite", lambda: k)
    monkeypatch.setattr(kite_client, "_ltp_token_backoff", {"token": None, "until": 0.0, "skipped": 0, "last_log": 0.0})
    for _ in range(5):
        assert kite_client.get_ltps_by_symbol(["NSE:INFY"]) == {}
    assert k.calls == 1
    k.access_token, k.dead = "new", False             # a new login retries at once
    assert kite_client.get_ltps_by_symbol(["NSE:INFY"]) == {"NSE:INFY": 10.0}
