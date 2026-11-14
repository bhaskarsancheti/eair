"""
2026-10-30 — Kite heartbeat watchdog stops at the 15:30 equity close.

Before: _is_market_hours() ran to 15:35, so after the 15:30 close the watchdog
saw >90 s with no tick and force-reconnected a healthy ticker (15:32:58 and
15:34:58 on 30-Oct), logging TICKER_ZOMBIE_DETECTED + a "Ticker crashed" ERROR.
"""
import datetime

import pytest

import ticker_supervisor as ts


def _at(monkeypatch, hh, mm, ss=0, day=30):
    ist = datetime.datetime(2026, 10, day, hh, mm, ss)       # 30-Oct-2026 = Friday
    utc = ist - datetime.timedelta(hours=5, minutes=30)

    class _DT(datetime.datetime):
        @classmethod
        def utcnow(cls):
            return utc
    monkeypatch.setattr(ts.datetime, "datetime", _DT)


@pytest.mark.parametrize("hh,mm,ss,expect", [
    (9, 14, 59, False), (9, 15, 0, True), (12, 0, 0, True),
    (15, 29, 59, True), (15, 30, 0, False), (15, 32, 58, False),
    (15, 34, 58, False), (15, 35, 0, False),
])
def test_window(monkeypatch, hh, mm, ss, expect):
    _at(monkeypatch, hh, mm, ss)
    assert ts._is_market_hours() is expect


def test_weekend_closed(monkeypatch):
    _at(monkeypatch, 11, 0, day=31)                            # Saturday
    assert ts._is_market_hours() is False
