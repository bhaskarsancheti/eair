"""Regression 2026-10-18: dhan_ltp_ts holds time.monotonic() stamps. The LTP poll
loop and DhanBroker compared them with time.time(), so a healthy WebSocket feed
looked dead and REST marketfeed/ltp was hit every 3 s all session."""
import time
import pytest
import app_state
from loops import ltp_poll


@pytest.fixture(autouse=True)
def _clean():
    app_state.dhan_ltp_ts.clear(); app_state.dhan_ltp_by_sid.clear()
    yield
    app_state.dhan_ltp_ts.clear(); app_state.dhan_ltp_by_sid.clear()


def test_fresh_monotonic_tick_means_feed_live():
    app_state.dhan_ltp_ts[1] = time.monotonic()
    assert ltp_poll._broker_feed_is_live("dhan") is True


def test_stale_tick_means_feed_dead():
    app_state.dhan_ltp_ts[1] = time.monotonic() - ltp_poll._DHAN_FEED_STALE_SECS - 5
    assert ltp_poll._broker_feed_is_live("dhan") is False


def test_no_ticks_means_dead():
    assert ltp_poll._broker_feed_is_live("dhan") is False


def test_broker_batch_uses_tick_cache_without_rest(monkeypatch):
    import dhan_broker, dhan_instruments, dhan_client
    monkeypatch.setattr(dhan_instruments, "exchange_to_segment", lambda e: "NSE_EQ")
    monkeypatch.setattr(dhan_instruments, "get_security_id", lambda s, t: "1333")
    app_state.dhan_ltp_by_sid[1333] = 101.5
    app_state.dhan_ltp_ts[1333] = time.monotonic()
    def boom(*a, **k): raise AssertionError("REST must not be called")
    monkeypatch.setattr(dhan_client, "get_ltps", boom)
    monkeypatch.setattr(dhan_client, "get_ltp", boom)
    b = dhan_broker.DhanBroker.__new__(dhan_broker.DhanBroker)
    assert b.get_ltps_batch(["NSE:HDFCBANK"]) == {"NSE:HDFCBANK": 101.5}
    assert b.get_ltp("NSE", "HDFCBANK") == 101.5


def test_broker_batch_falls_back_to_rest_when_stale(monkeypatch):
    import dhan_broker, dhan_instruments, dhan_client
    monkeypatch.setattr(dhan_instruments, "exchange_to_segment", lambda e: "NSE_EQ")
    monkeypatch.setattr(dhan_instruments, "get_security_id", lambda s, t: "1333")
    app_state.dhan_ltp_by_sid[1333] = 101.5
    app_state.dhan_ltp_ts[1333] = time.monotonic() - 120
    monkeypatch.setattr(dhan_client, "get_ltps", lambda misses: {"NSE:HDFCBANK": 99.0})
    b = dhan_broker.DhanBroker.__new__(dhan_broker.DhanBroker)
    assert b.get_ltps_batch(["NSE:HDFCBANK"]) == {"NSE:HDFCBANK": 99.0}
