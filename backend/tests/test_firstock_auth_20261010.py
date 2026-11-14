"""Tests for firstock_auth.py (shared module). Stdlib + pytest only; no network.

Copied into each repo's test folder. Run: pytest -q test_firstock_auth.py
"""
import json
import multiprocessing as mp
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
_UP = os.path.dirname(HERE)
for cand in (HERE, _UP, os.path.join(_UP, "app", "brokers"),            # kite-terminal, a sibling app
             os.path.join(os.path.dirname(_UP), "backend")):             # sibling app (tests/unit/)
    if os.path.exists(os.path.join(cand, "firstock_auth.py")) and cand not in sys.path:
        sys.path.insert(0, cand)
import firstock_auth as fa  # noqa: E402

SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # RFC 6238 SHA1 test key "12345678901234567890"


# ── pure helpers ──────────────────────────────────────────────────────────────

def test_totp_matches_rfc6238_vectors():
    # RFC 6238 Appendix B (SHA1), truncated to the last 6 digits.
    assert fa.totp_now(SEED, at=59) == "287082"
    assert fa.totp_now(SEED, at=1111111109) == "081804"
    assert fa.totp_now(SEED, at=1234567890) == "005924"
    assert fa.totp_now(SEED.lower(), at=59) == "287082"            # case-insensitive
    assert fa.totp_now("GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ", at=59) == "287082"  # spaces


def test_password_hashing_accepts_plain_or_hash():
    h = fa.sha256_hex("Password@123")
    assert fa.password_to_sha256("Password@123") == h
    assert fa.password_to_sha256(h.upper()) == h
    assert len(h) == 64


def test_totp_secret_validation():
    assert fa.validate_totp_secret(SEED) is None
    assert fa.validate_totp_secret("not base32 !!") is not None
    assert fa.validate_totp_secret("ABC") is not None


# ── fake Firstock server ──────────────────────────────────────────────────────

class _Fake:
    valid_tokens: set = set()
    login_calls: list = []
    login_reply = None      # (http_status, body) override


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Content-Type"] == "application/json"
        if self.path == "/V1/login":
            _Fake.login_calls.append(body)
            if _Fake.login_reply:
                return self._send(*_Fake.login_reply)
            for k in ("userId", "password", "TOTP", "vendorCode", "apiKey"):
                if not body.get(k):
                    return self._send(400, {"status": "failed", "code": "400", "name": "MISSING_FIELD",
                                            "error": {"field": k, "message": f"{k} cannot be empty"}})
            tok = f"tok{len(_Fake.login_calls)}"
            _Fake.valid_tokens.add(tok)
            return self._send(200, {"status": "success", "message": "Login successful",
                                    "data": {"actid": body["userId"], "userName": "DEMO",
                                             "susertoken": tok, "email": "x@y"}})
        if self.path in ("/V1/userDetails", "/V1/logout"):
            if body.get("jKey") in _Fake.valid_tokens:
                if self.path == "/V1/logout":
                    _Fake.valid_tokens.discard(body["jKey"])
                    return self._send(200, {"status": "success", "message": "Successfully logged out"})
                return self._send(200, {"status": "success", "data": {"actid": body["userId"],
                                                                     "userName": "DEMO NAME"}})
            if body.get("jKey") == "boom":
                return self._send(503, {"status": "failed", "code": "503", "name": "SERVICE_UNAVAILABLE"})
            return self._send(401, {"status": "failed", "code": "401", "name": "INVALID_JKEY",
                                    "error": {"field": "jKey", "message": "jKey parameter is invalid"}})
        self._send(404, {})


@pytest.fixture()
def server(tmp_path, monkeypatch):
    _Fake.valid_tokens = set()
    _Fake.login_calls = []
    _Fake.login_reply = None
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(fa, "API_BASE", f"http://127.0.0.1:{srv.server_port}/V1")
    fa.set_store_path(str(tmp_path / "store" / "token.json"))
    yield srv
    srv.shutdown()


CREDS = fa.Credentials("AB1234", fa.sha256_hex("pw"), SEED, "AB1234_API", "key123")


def test_login_sends_documented_body(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    data = fa.login(CREDS)
    assert data["susertoken"] == "tok1"
    sent = _Fake.login_calls[0]
    assert set(sent) == {"userId", "password", "TOTP", "vendorCode", "apiKey"}
    assert sent["password"] == fa.sha256_hex("pw")
    assert len(sent["TOTP"]) == 6 and sent["TOTP"].isdigit()


def test_login_failure_kinds(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    cases = [
        ((400, {"status": "failed", "code": "400", "name": "INVALID_CREDENTIALS",
                "error": {"message": "Invalid password"}}), fa.KIND_CONFIG),
        ((400, {"status": "failed", "code": "400", "name": "BAD_REQUEST",
                "error": {"field": "TOTP", "message": "Invalid TOTP"}}), fa.KIND_TOTP),
        ((429, {"status": "failed", "code": "429", "name": "RATE_LIMIT_EXCEEDED"}), fa.KIND_RATE),
        ((500, {"status": "failed", "code": "500", "name": "INTERNAL_SERVER_ERROR"}), fa.KIND_TRANSIENT),
        ((403, {"status": "failed", "code": "403", "name": "FORBIDDEN",
                "error": {"message": "IP not whitelisted"}}), fa.KIND_CONFIG),
    ]
    for reply, kind in cases:
        _Fake.login_reply = reply
        with pytest.raises(fa.FirstockAuthError) as ei:
            fa.login(CREDS)
        assert ei.value.kind == kind, (reply, ei.value)


def test_login_refuses_incomplete_creds_without_network(server):
    with pytest.raises(fa.FirstockAuthError) as ei:
        fa.login(fa.Credentials("AB1234", "", SEED, "v", "k"))
    assert ei.value.kind == fa.KIND_CONFIG
    assert _Fake.login_calls == []


def test_network_error_is_transient(monkeypatch):
    monkeypatch.setattr(fa, "API_BASE", "http://127.0.0.1:9/V1")
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    with pytest.raises(fa.FirstockAuthError) as ei:
        fa.login(CREDS)
    assert ei.value.kind == fa.KIND_TRANSIENT
    assert fa.verify("AB1234", "x")[0] == fa.VERIFY_UNKNOWN


def test_verify_tristate(server):
    _Fake.valid_tokens.add("good")
    assert fa.verify("AB1234", "good") == (fa.VERIFY_VALID, "DEMO NAME")
    assert fa.verify("AB1234", "dead")[0] == fa.VERIFY_INVALID
    assert fa.verify("AB1234", "boom")[0] == fa.VERIFY_UNKNOWN     # 503 is never "dead"
    assert fa.verify("AB1234", "")[0] == fa.VERIFY_INVALID


def test_logout(server):
    _Fake.valid_tokens.add("good")
    assert fa.logout("AB1234", "good") is True
    assert fa.verify("AB1234", "good")[0] == fa.VERIFY_INVALID


# ── ensure_session decision logic ─────────────────────────────────────────────

def test_keeps_valid_current_and_unknown(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.valid_tokens.add("cur")
    r = fa.ensure_session(CREDS, "cur", source="t")
    assert (r.ok, r.action, r.token) == (True, "kept", "cur")
    r = fa.ensure_session(CREDS, "boom", source="t")              # inconclusive probe
    assert r.action == "kept" and _Fake.login_calls == []


def test_dead_current_adopts_sibling_then_logs_in(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.valid_tokens.add("sib")
    fa.store_publish("sib", "AB1234", "other-app")
    r = fa.ensure_session(CREDS, "dead", source="t")
    assert (r.action, r.token) == ("adopted", "sib") and _Fake.login_calls == []
    _Fake.valid_tokens.clear()                                     # sibling's token dies too
    r = fa.ensure_session(CREDS, "sib", source="me")
    assert r.action == "logged_in" and len(_Fake.login_calls) == 1
    assert fa.store_read()["susertoken"] == r.token and fa.store_read()["logged_in_by"] == "me"


def test_never_adopts_other_users_token(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.valid_tokens.add("theirs")
    fa.store_publish("theirs", "ZZ9999", "other")
    r = fa.ensure_session(CREDS, "", source="t")
    assert r.action == "logged_in"


def test_force_adopts_only_recent_logins(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.valid_tokens.add("fresh")
    fa.store_publish("fresh", "AB1234", "other")
    r = fa.ensure_session(CREDS, "fresh", source="t", force=True)
    assert r.action == "adopted" and _Fake.login_calls == []      # collapses simultaneous refreshes
    monkeypatch.setattr(fa, "store_age_s", lambda rec: fa.RECENT_LOGIN_S + 1)
    r = fa.ensure_session(CREDS, "fresh", source="t", force=True)
    assert r.action == "logged_in"                                  # old token -> real refresh


def test_failed_login_reports_kind_and_keeps_current(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.login_reply = (401, {"status": "failed", "code": "401", "name": "INVALID_CREDENTIALS",
                               "error": {"message": "bad password"}})
    r = fa.ensure_session(CREDS, "dead", source="t")
    assert (r.ok, r.action, r.error_kind, r.token) == (False, "failed", fa.KIND_CONFIG, "dead")


def test_corrupt_store_fails_open(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    os.makedirs(os.path.dirname(fa.STORE_PATH), exist_ok=True)
    with open(fa.STORE_PATH, "w") as fh:
        fh.write("{not json")
    r = fa.ensure_session(CREDS, "", source="t")
    assert r.action == "logged_in"


# ── governor ──────────────────────────────────────────────────────────────────

def test_governor_halts_on_config_and_backs_off_on_transient():
    g = fa.LoginGovernor()
    assert g.may_attempt()[0]
    g.record(fa.SessionResult(False, action="failed", detail="bad pw", error_kind=fa.KIND_CONFIG), automatic=True)
    ok, why = g.may_attempt()
    assert not ok and "halted" in why
    g.reset()
    g.record(fa.SessionResult(False, action="failed", detail="503", error_kind=fa.KIND_TRANSIENT), automatic=True)
    assert not g.may_attempt()[0] and 100 < g.snapshot()["next_retry_in_s"] <= 120
    g.next_allowed_at = 0
    g.record(fa.SessionResult(True, "t", "logged_in"), automatic=True)
    assert g.may_attempt()[0] and g.snapshot()["consecutive_failures"] == 0


def test_governor_daily_cap():
    g = fa.LoginGovernor()
    for _ in range(g.MAX_AUTO_LOGINS_PER_DAY):
        g.record(fa.SessionResult(True, "t", "logged_in"), automatic=True)
    assert not g.may_attempt()[0]


# ── the race this module exists to win ────────────────────────────────────────

def _racer(store_path, counter_path, barrier):
    import firstock_auth as m
    m.set_store_path(store_path)
    tokens = {}

    def fake_login(c):
        with open(counter_path, "a") as fh:
            fh.write("x")
        time.sleep(0.3)
        tok = f"tok-{os.getpid()}"
        with open(counter_path + ".valid", "a") as fh:
            fh.write(tok + "\n")
        return {"susertoken": tok}

    def fake_verify(uid, tok):
        try:
            with open(counter_path + ".valid") as fh:
                ok = tok in fh.read().split()
        except FileNotFoundError:
            ok = False
        return (m.VERIFY_VALID if ok else m.VERIFY_INVALID), ""

    barrier.wait()
    r = m.ensure_session(CREDS, "", source=f"p{os.getpid()}", verify_fn=fake_verify, login_fn=fake_login)
    assert r.ok


@pytest.mark.parametrize("n", [6])
def test_concurrent_apps_produce_exactly_one_login(tmp_path, n):
    store = str(tmp_path / "s" / "token.json")
    counter = str(tmp_path / "logins")
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(n)
    procs = [ctx.Process(target=_racer, args=(store, counter, barrier)) for _ in range(n)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    with open(counter) as fh:
        assert len(fh.read()) == 1


def test_governor_deferral_is_not_a_failure(monkeypatch):
    g = fa.LoginGovernor()
    g.halted_reason = "x"
    with pytest.raises(fa.FirstockAuthError) as ei:
        g.gated_login(CREDS)
    assert ei.value.kind == fa.KIND_DEFERRED
    g.halted_reason = ""
    g.record(fa.SessionResult(False, action="failed", error_kind=fa.KIND_DEFERRED), automatic=True)
    assert g.snapshot()["consecutive_failures"] == 0 and g.snapshot()["auto_logins_today"] == 0


def test_obtained_today_after():
    now = time.time()
    ist = time.gmtime(now + 19800)
    assert fa.obtained_today_after(now, "00:00")
    assert not fa.obtained_today_after(now - 2 * 86400, "00:00")
    assert not fa.obtained_today_after(0, "00:00")
    later = f"{min(23, ist.tm_hour + 1):02d}:59"
    if ist.tm_hour < 23:
        assert not fa.obtained_today_after(now, later)


# Exact bodies captured live from api.firstock.in on 2026-10-10 (VPS, before IP whitelisting).
def test_live_captured_response_shapes(server, monkeypatch):
    monkeypatch.setattr(fa, "_seconds_left_in_window", lambda step=30: 20)
    _Fake.login_reply = (401, {"status": "failed", "code": "401", "name": "INVALID_USER",
                               "error": {"field": "userId", "message": "Invalid user"}})
    with pytest.raises(fa.FirstockAuthError) as ei:
        fa.login(CREDS)
    assert ei.value.kind == fa.KIND_CONFIG          # halts automatic retries
    assert fa._err_fields({"status": "failed", "code": "401", "name": "INVALID_TOKEN",
                           "error": {"field": "jKey", "message": "Session not found or expired"}})[1] in fa._AUTH_DEAD_NAMES
