"""
2026-10-29 — Kite ticker resubscribe guard.

Before: loops/positions_poller.fetch_positions_snapshot() called
supervisor.resubscribe() on every 2.5 s poll (~1,440/hour, 24 h a day): a DB
query + two Kite WS frames + an INFO log line each time, even with nothing new.

After: _sync_kite_subscription() resubscribes only when the FULL active token set
(trades + holdings + positions) changes, or every _KITE_RESUB_BACKSTOP_S as a
backstop; nothing is recorded while the ticker is down.
"""
import pytest

import loops.positions_poller as pp


class _Ticker:
    def __init__(self, connected=True):
        self.connected = connected
    def is_connected(self):
        return self.connected


class _Sup:
    def __init__(self, connected=True):
        self._ticker = _Ticker(connected)
        self.calls = 0
    def resubscribe(self):
        self.calls += 1


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(pp, "_last_kite_token_set", frozenset())
    monkeypatch.setattr(pp, "_last_kite_resubscribe_ts", 0.0)
    clock = {"t": 1000.0}
    monkeypatch.setattr(pp._time, "monotonic", lambda: clock["t"])
    tokens = {"set": [256265, 738561]}
    monkeypatch.setattr(pp, "get_active_instrument_tokens", lambda: list(tokens["set"]))
    return clock, tokens


def test_unchanged_set_resubscribes_once_not_every_poll(_reset):
    clock, _ = _reset
    sup = _Sup()
    for _ in range(1440):            # one hour of 2.5 s polls would be 1,440 calls before
        pp._sync_kite_subscription(sup)
        clock["t"] += 0.1            # stay inside the backstop window
    assert sup.calls == 1


def test_new_token_from_any_path_is_picked_up_next_poll(_reset):
    clock, tokens = _reset
    sup = _Sup()
    pp._sync_kite_subscription(sup)
    tokens["set"] = tokens["set"] + [3045]     # e.g. a trade created by a path that never calls resubscribe()
    clock["t"] += 2.5
    pp._sync_kite_subscription(sup)
    assert sup.calls == 2
    tokens["set"] = [256265]                   # removal is also a change
    clock["t"] += 2.5
    pp._sync_kite_subscription(sup)
    assert sup.calls == 3


def test_backstop_resends_after_300s(_reset):
    clock, _ = _reset
    sup = _Sup()
    pp._sync_kite_subscription(sup)
    clock["t"] += 299
    pp._sync_kite_subscription(sup)
    assert sup.calls == 1
    clock["t"] += 2
    pp._sync_kite_subscription(sup)
    assert sup.calls == 2


def test_ticker_down_records_nothing_then_syncs_when_up(_reset):
    clock, _ = _reset
    sup = _Sup(connected=False)
    for _ in range(5):
        pp._sync_kite_subscription(sup)
    assert sup.calls == 0
    assert pp._last_kite_token_set == frozenset()
    sup._ticker.connected = True
    pp._sync_kite_subscription(sup)
    assert sup.calls == 1


def test_no_ticker_object_is_safe(_reset):
    sup = _Sup()
    sup._ticker = None
    pp._sync_kite_subscription(sup)
    assert sup.calls == 0


def test_token_read_failure_fails_open(_reset, monkeypatch):
    sup = _Sup()
    def boom():
        raise RuntimeError("db locked")
    monkeypatch.setattr(pp, "get_active_instrument_tokens", boom)
    pp._sync_kite_subscription(sup)
    pp._sync_kite_subscription(sup)
    assert sup.calls == 2            # old behaviour: resubscribe every time while the read fails
