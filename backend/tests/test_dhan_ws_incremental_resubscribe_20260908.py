"""
Regression tests — 2026-09-08 Dhan WebSocket incremental-resubscribe fix.

Background (see docs/ARCHITECTURE.md Fix history 2026-09-08 and the 2026-09-08 kitelogs
investigation): the Dhan account is shared by three separate applications
(Kite Terminal, a sibling app, AlgoTest), each holding its own WebSocket connection
to the SAME Dhan client_id. Dhan's live-market-feed docs
(https://dhanhq.co/docs/v2/live-market-feed/) cap this at 5 concurrent
connections per client_id and evict the OLDEST connection (code 805, "No.
of active websocket connections exceeded") once a 6th is opened. AlgoTest
connects once each morning and holds its socket open all day, so it is
usually the oldest — and therefore the one Dhan evicts.

Root cause: resubscribe() (called from routers/trades.py, routers/holdings.py,
loops/reconciliation.py, loops/positions_poller.py, main.py, routers/system.py
on every Dhan trade add/remove) used to bump `_generation`, which forces the
supervisor to tear down its OWN WebSocket and open a brand-new one — spending
one of the shared account's 5 connection slots for every single trade change,
all day, needlessly. That churn is what was very likely pushing the account
over its connection cap and knocking AlgoTest off.

The fix: resubscribe() now only sets a flag (`_resub_pending`); the feed
thread's existing 0.3s poll loop applies the change as a delta on the LIVE
socket via the Dhan SDK's own subscribe_symbols()/unsubscribe_symbols()
(confirmed present and thread-safe in dhanhq/marketfeed.py) — no teardown,
no new connection, so ordinary trade churn no longer touches Dhan's
5-connection budget at all. This only changes what happens for an ALREADY
open, healthy socket — the pre-existing full-reconnect behaviour is kept,
unchanged, as the fallback for when there's no live open socket to update
incrementally (e.g. between connections during a genuine outage), so all of
the existing dead-connection / cycling-detection / forced-relogin logic is
untouched.

These tests exercise resubscribe()'s new flag-only behaviour and
_apply_incremental_resubscribe()'s diff-and-push logic directly — they do
not spin up the real feed thread (covered structurally elsewhere).
"""
from typing import Dict

import pytest

import dhan_ticker_supervisor as sup
from config import settings


def _make_supervisor():
    """A fresh, isolated instance — the module also keeps a live singleton
    (`sup.dhan_supervisor`) used elsewhere; tests must not touch that one."""
    return sup.DhanTickerSupervisor()


@pytest.fixture
def _dhan_creds(monkeypatch):
    """resubscribe() no-ops entirely when Dhan isn't configured at all —
    satisfy that gate so tests exercise the new flag-setting logic itself."""
    monkeypatch.setattr(settings, "DHAN_CLIENT_ID", "test-client", raising=False)
    monkeypatch.setattr(settings, "DHAN_ACCESS_TOKEN", "test-token", raising=False)


class _FakeFeed:
    """Stands in for the dhanhq MarketFeed instance held in
    DhanTickerSupervisor._active_feed. Only implements what
    _apply_incremental_resubscribe() actually touches."""

    def __init__(self, ws_closed: bool = False, raise_on: str = None):
        self.ws = object()          # truthy — "a socket object exists"
        self._ws_closed = ws_closed
        self._raise_on = raise_on
        self.subscribed = []
        self.unsubscribed = []

    def _is_ws_closed(self):
        return self._ws_closed

    def subscribe_symbols(self, symbols):
        if self._raise_on == "subscribe":
            raise RuntimeError("simulated SDK failure")
        self.subscribed.append(list(symbols))

    def unsubscribe_symbols(self, symbols):
        if self._raise_on == "unsubscribe":
            raise RuntimeError("simulated SDK failure")
        self.unsubscribed.append(list(symbols))


class TestResubscribeIsFlagOnly:
    def test_resubscribe_sets_pending_flag_not_generation(self, _dhan_creds):
        s = _make_supervisor()
        gen_before = s._generation

        s.resubscribe()

        assert s._resub_pending is True
        assert s._generation == gen_before, (
            "resubscribe() must not bump _generation any more — that forced "
            "a full reconnect on every trade add/remove, which is the exact "
            "churn that was pushing the shared Dhan account over its "
            "5-connection cap and evicting AlgoTest."
        )

    def test_resubscribe_is_noop_without_dhan_credentials(self, monkeypatch):
        monkeypatch.setattr(settings, "DHAN_CLIENT_ID", "", raising=False)
        monkeypatch.setattr(settings, "DHAN_ACCESS_TOKEN", "", raising=False)
        s = _make_supervisor()

        s.resubscribe()

        assert s._resub_pending is False


class TestApplyIncrementalResubscribe:
    def test_pushes_only_the_delta_on_a_live_open_socket(self, monkeypatch):
        s = _make_supervisor()
        feed = _FakeFeed()
        s._active_feed = feed
        s._current_sub_map = {111: "NSE", 222: "NSE"}
        gen_before = s._generation

        monkeypatch.setattr(
            s, "_build_subscription_map",
            lambda: {111: "NSE", 333: "NSE"},  # 222 dropped, 333 added
        )

        s._apply_incremental_resubscribe(gen_before)

        assert s._generation == gen_before, "a live socket must never be torn down"
        assert len(feed.subscribed) == 1 and len(feed.unsubscribed) == 1
        added_sids = [t[1] for t in feed.subscribed[0]]
        removed_sids = [t[1] for t in feed.unsubscribed[0]]
        assert added_sids == ["333"]
        assert removed_sids == ["222"]
        assert s._current_sub_map == {111: "NSE", 333: "NSE"}

    def test_noop_when_the_subscription_set_did_not_actually_change(self, monkeypatch):
        """resubscribe() can fire for an edit that never touched the Dhan
        symbol set (e.g. a stop-loss price update) — must not call the SDK
        at all in that case."""
        s = _make_supervisor()
        feed = _FakeFeed()
        s._active_feed = feed
        s._current_sub_map = {111: "NSE"}

        monkeypatch.setattr(s, "_build_subscription_map", lambda: {111: "NSE"})

        s._apply_incremental_resubscribe(s._generation)

        assert feed.subscribed == []
        assert feed.unsubscribed == []

    def test_falls_back_to_full_reconnect_when_no_active_feed(self):
        """No live connection at all (e.g. between connections during an
        outage) — must fall back to exactly the pre-fix behaviour."""
        s = _make_supervisor()
        s._active_feed = None
        gen_before = s._generation

        s._apply_incremental_resubscribe(gen_before)

        assert s._generation == gen_before + 1

    def test_falls_back_to_full_reconnect_when_socket_is_closed(self):
        s = _make_supervisor()
        s._active_feed = _FakeFeed(ws_closed=True)
        gen_before = s._generation

        s._apply_incremental_resubscribe(gen_before)

        assert s._generation == gen_before + 1

    def test_falls_back_to_full_reconnect_when_sdk_call_raises(self, monkeypatch):
        """A live socket that rejects the incremental update for any reason
        must not be left in an undiagnosed half-updated state — fall back
        to the reconnect path exactly like a dead/closed socket would."""
        s = _make_supervisor()
        feed = _FakeFeed(raise_on="subscribe")
        s._active_feed = feed
        s._current_sub_map = {}
        gen_before = s._generation

        monkeypatch.setattr(s, "_build_subscription_map", lambda: {111: "NSE"})

        s._apply_incremental_resubscribe(gen_before)

        assert s._generation == gen_before + 1

    def test_does_not_touch_generation_on_successful_incremental_update(self, monkeypatch):
        """Sanity check across several consecutive incremental updates on the
        same live socket — _generation (and therefore the connection itself)
        must stay completely untouched, proving ordinary trade churn no
        longer spends any of Dhan's 5-connection budget."""
        s = _make_supervisor()
        feed = _FakeFeed()
        s._active_feed = feed
        s._current_sub_map = {}
        gen_before = s._generation

        maps = [{111: "NSE"}, {111: "NSE", 222: "NFO"}, {222: "NFO"}]
        for m in maps:
            monkeypatch.setattr(s, "_build_subscription_map", lambda m=m: m)
            s._apply_incremental_resubscribe(gen_before)

        assert s._generation == gen_before
        assert s._current_sub_map == {222: "NFO"}
