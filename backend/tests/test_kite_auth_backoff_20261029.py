"""
2026-10-29 — Zerodha dead-token backoff in the positions poller.

Before: from ~04:30 (Kite token dead) to ~07:06 (ticker socket finally drops)
KiteBroker.is_connected() stayed True and kite.positions() was called every
2.5 s with a dead token: ~3,700 rejected calls + WARNING lines a day.

After: a TokenException pauses Zerodha position fetches (30 s, doubling, max
300 s), the broker stays reported as failed (ok=False), and the pause lifts the
moment settings.KITE_ACCESS_TOKEN changes. Non-auth errors are unchanged.
"""
import asyncio

import pytest

import loops.positions_poller as pp
from config import settings


class _TokenException(Exception):
    """Stand-in for kiteconnect.exceptions.TokenException (other tests stub the
    kiteconnect package in sys.modules, so we rely on the message match)."""


class _Broker:
    def __init__(self):
        self.calls = 0
        self.mode = "dead"            # dead | ok | network
    def get_positions(self):
        self.calls += 1
        if self.mode == "dead":
            raise _TokenException("Incorrect `api_key` or `access_token`.")
        if self.mode == "network":
            raise ConnectionError("Remote end closed connection without response")
        return []


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    pp._reset_kite_auth_backoff()
    clock = {"t": 1000.0}
    monkeypatch.setattr(pp._time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(settings, "KITE_ACCESS_TOKEN", "tok-old", raising=False)
    yield clock
    pp._reset_kite_auth_backoff()
    pp._last_error.pop("zerodha", None)


def _poll(b, name="zerodha"):
    return asyncio.run(pp._fetch_broker_positions(name, b))


def test_dead_token_is_polled_rarely(_env):
    clock, b = _env, _Broker()
    # 2.7 hours at the real 2.5 s cadence
    n = int(2.7 * 3600 / 2.5)
    for _ in range(n):
        rows, ok = _poll(b)
        assert ok is False and rows == []
        clock["t"] += 2.5
    # 30+60+120+240 then every 300 s  ->  well under 50, versus ~3,900 before
    assert b.calls < 50, b.calls


def test_backoff_doubles_and_caps(_env):
    clock, b = _env, _Broker()
    _poll(b)
    assert pp._kite_auth_backoff_s == 30
    for expect in (60, 120, 240, 300, 300):
        clock["t"] = pp._kite_auth_block_until + 0.1
        _poll(b)
        assert pp._kite_auth_backoff_s == expect


def test_new_token_lifts_backoff_immediately(_env, monkeypatch):
    clock, b = _env, _Broker()
    _poll(b)
    assert b.calls == 1
    clock["t"] += 5
    _poll(b)
    assert b.calls == 1                       # still blocked
    monkeypatch.setattr(settings, "KITE_ACCESS_TOKEN", "tok-new", raising=False)
    b.mode = "ok"
    rows, ok = _poll(b)
    assert ok is True and b.calls == 2
    assert pp._kite_auth_block_fp is None


def test_success_after_backoff_resets(_env):
    clock, b = _env, _Broker()
    _poll(b)
    clock["t"] = pp._kite_auth_block_until + 1
    b.mode = "ok"
    _, ok = _poll(b)
    assert ok is True and pp._kite_auth_block_fp is None and pp._kite_auth_backoff_s == 0


def test_network_errors_are_not_backed_off(_env):
    clock, b = _env, _Broker()
    b.mode = "network"
    for _ in range(5):
        _, ok = _poll(b)
        assert ok is False
        clock["t"] += 2.5
    assert b.calls == 5
    assert pp._kite_auth_block_fp is None


def test_dhan_never_gated(_env):
    clock, b = _env, _Broker()
    _poll(b)                                   # zerodha blocked now
    d = _Broker(); d.mode = "ok"
    for _ in range(3):
        _, ok = _poll(d, "dhan")
        assert ok is True
    assert d.calls == 3


def test_blocked_poll_reports_degraded_not_flat(_env):
    clock, b = _env, _Broker()
    _poll(b)
    clock["t"] += 2.5
    rows, ok = _poll(b)
    assert ok is False                          # never looks like a flat book
    assert pp._last_error.get("zerodha")
