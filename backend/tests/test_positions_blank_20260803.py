"""
Regression tests for the 2026-08-03 "Positions tab blank while a live position
existed" bug.

Reconstructed timeline from kite-logs-2026-08-03.tsv:

    09:21:56.388  429/805 on /v2/marketfeed/ltp
                  -> note_rate_limited() set a CLIENT-WIDE 300 s pause
                  -> /v2/positions (a different, lenient quota) was gated too
    ~09:22:26     30 s _STALE_POSITIONS_GRACE expired
                  -> get_positions() began raising
                  -> _fetch_broker_positions() swallowed it into []
                  -> Positions tab rendered "No open positions"
    09:25:05.892  RELIANCE entry fired -> order 23126080313801
    09:25:06.086  ORDER_UPDATE COMPLETE @ 1314.0
                  -> Monitors > Active updated instantly (DB-driven, no REST)
    09:25:34.254  DHAN_TOKEN_MINTED -> reset_rest_backoff() zeroed the brake
                  -> the 300 s quota pause was released ~90 s early
                  -> next poll succeeded and the position "suddenly appeared"

Three defects, one test group each.
"""
import asyncio
import sys
import time
import types

import pytest

import app_state
import dhan_client as dc
import dhan_quota
import loops.positions_poller as pp


class _Resp429Marketfeed:
    status_code = 429
    url = "https://api.dhan.co/v2/marketfeed/ltp"
    content = (b'{"data":{"805":"Too many requests. Further requests may result '
               b'in the user being blocked."},"status":"failed"}')


class _Resp429Positions:
    status_code = 429
    url = "https://api.dhan.co/v2/positions"
    content = b'{"data":{"805":"Too many requests."},"status":"failed"}'


@pytest.fixture(autouse=True)
def _isolate():
    saved_rl  = dict(dc._rate_limited_until)
    saved_blk = dict(dc._rest_blocked_until)
    saved_consec = dict(dc._consecutive_rate_limit_hits)
    saved_streak = dc._rest_fail_streak
    saved_diag   = dc._last_http_diag_ts
    # [2026-09-07 FIX] _rate_limit_alerted (a bare bool) was replaced by two
    # per-family dicts -- save/reset/restore them the same way as the other
    # per-family state just above.
    saved_alert_ts  = dict(dc._last_rate_limit_alert_ts)
    saved_streak_ts = dict(dc._rate_limit_streak_started_ts)
    for f in dc._FAMILIES:
        dc._rate_limited_until[f] = 0.0
        dc._rest_blocked_until[f] = 0.0
        dc._consecutive_rate_limit_hits[f] = 0
    dc._last_rate_limit_alert_ts.clear()
    dc._rate_limit_streak_started_ts.clear()
    dhan_quota._rest_fail_streak   = 0
    dhan_quota._last_http_diag_ts  = 0.0

    pp._last_good_rows.clear()
    pp._last_good_ts.clear()
    pp._degraded_since.clear()
    pp._last_error.clear()
    app_state.positions_degraded = []
    yield
    dc._rate_limited_until.clear(); dc._rate_limited_until.update(saved_rl)
    dc._rest_blocked_until.clear(); dc._rest_blocked_until.update(saved_blk)
    dc._consecutive_rate_limit_hits.clear(); dc._consecutive_rate_limit_hits.update(saved_consec)
    dhan_quota._rest_fail_streak   = saved_streak
    dhan_quota._last_http_diag_ts  = saved_diag
    dc._last_rate_limit_alert_ts.clear();     dc._last_rate_limit_alert_ts.update(saved_alert_ts)
    dc._rate_limit_streak_started_ts.clear(); dc._rate_limit_streak_started_ts.update(saved_streak_ts)
    pp._last_good_rows.clear(); pp._last_good_ts.clear()
    pp._degraded_since.clear(); pp._last_error.clear()
    app_state.positions_degraded = []


# ── Defect 1: cross-quota bleed ─────────────────────────────────────────────

def test_call_family_classification():
    assert dc._call_family("marketfeed_ltp")   == "data"
    assert dc._call_family("marketfeed_quote") == "data"
    assert dc._call_family("charts_historical") == "data"
    assert dc._call_family("optionchain")      == "data"
    assert dc._call_family("positions")        == "trading"
    assert dc._call_family("orders")           == "trading"
    assert dc._call_family("holdings")         == "trading"
    assert dc._call_family("fundlimit")        == "trading"
    # Unknown must fall to the bus that is cheap to pause, never the paid one.
    assert dc._call_family("something_new")    == "trading"
    assert dc._call_family(None)               == "trading"


def test_marketfeed_429_does_not_gate_positions():
    """THE BUG. 09:21:56 on 2026-08-03, reduced to three lines."""
    dc._log_http_error(_Resp429Marketfeed())
    assert dc.rest_gate_open("data") is False, "the rejected bus must be paused"
    assert dc.rest_gate_open("trading") is True, (
        "a marketfeed quota breach must NOT gate /v2/positions — separate "
        "quotas, and gating them together blanked the Positions tab for 3 min"
    )


def test_positions_429_does_not_gate_the_price_feed():
    """The mirror image: don't lose live prices because the order book is sore."""
    dc._log_http_error(_Resp429Positions())
    assert dc.rest_gate_open("trading") is False
    assert dc.rest_gate_open("data") is True


def test_ordinary_failure_is_also_family_scoped():
    dc.note_rest_failure("marketfeed_ltp", "boom")
    assert dc.rest_gate_open("data") is False
    assert dc.rest_gate_open("trading") is True


def test_success_on_one_family_does_not_unblock_the_other():
    dc._log_http_error(_Resp429Marketfeed())
    dc.note_rest_success("positions")
    assert dc.rest_gate_open("data") is False, (
        "a healthy /v2/positions says nothing about the marketfeed quota"
    )


# ── Defect 2: reset_rest_backoff released a live quota pause ────────────────

def test_token_mint_cannot_release_a_live_rate_limit():
    """09:25:34.254 DHAN_TOKEN_MINTED wiped a 300 s penalty ~90 s early.

    That day it happened to restore the Positions tab. On another day it
    re-opens the flood into a live quota breach, which is how Dhan blocks an
    account. A new token does not refill a quota.
    """
    dc._log_http_error(_Resp429Marketfeed())
    floor = dc._rate_limited_until["data"]
    dc.reset_rest_backoff("new access token")
    assert dc.rest_gate_open("data") is False, "the 429 floor must survive a mint"
    assert dc._rest_blocked_until["data"] == pytest.approx(floor, abs=0.5)


def test_token_mint_still_clears_an_ordinary_failure_backoff():
    """The mint SHOULD clear a plain failure streak — that's what it's for."""
    for _ in range(4):
        dc.note_rest_failure("positions", "DH-906")
    assert dc.rest_gate_open("trading") is False
    dc.reset_rest_backoff("new access token")
    assert dc.rest_gate_open("trading") is True
    assert dc._rest_fail_streak == 0


# ── Defect 3: a failed fetch rendered as a flat book ────────────────────────

class _OkBroker:
    def __init__(self, rows):
        self._rows = rows

    def get_positions(self):
        return self._rows


class _DeadBroker:
    def get_positions(self):
        raise RuntimeError(
            "Dhan positions unavailable (REST backoff 268s); last good "
            "snapshot is 41s old, past the 30s grace."
        )


_RELIANCE = {
    "tradingsymbol": "RELIANCE", "exchange": "NSE", "product": "MIS",
    "quantity": 1, "buy_quantity": 1, "sell_quantity": 0,
    "average_price": 1314.0, "last_price": 1314.2, "pnl": 0.2,
    "security_id": "2885", "instrument_token": 738561,
}


def _fetch(name, broker):
    return asyncio.get_event_loop().run_until_complete(
        pp._fetch_broker_positions(name, broker))


def test_failed_fetch_is_not_reported_as_ok():
    rows, ok = asyncio.run(pp._fetch_broker_positions("dhan", _DeadBroker()))
    assert rows == []
    assert ok is False, (
        "returning a bare [] is what made 'broker unreachable' and 'flat book' "
        "the same value"
    )


def test_successful_fetch_reports_ok():
    rows, ok = asyncio.run(pp._fetch_broker_positions("dhan", _OkBroker([_RELIANCE])))
    assert ok is True
    assert len(rows) == 1 and rows[0]["tradingsymbol"] == "RELIANCE"


def test_failure_carries_last_good_forward_flagged_stale():
    now = time.monotonic()
    pp._reconcile_broker("dhan", [dict(_RELIANCE, broker="dhan")], True, now)
    shown = pp._reconcile_broker("dhan", [], False, now + 45.0)
    assert len(shown) == 1, "a live RELIANCE position must not vanish"
    assert shown[0]["stale"] is True
    assert shown[0]["stale_age_s"] == pytest.approx(45.0, abs=1.0)


def test_stale_carry_is_bounded_and_then_dropped():
    """docs/ARCHITECTURE.md's rule stands: minutes-old positions on a live book are
    dangerous. Past the window we show nothing — but the broker stays in
    positions_degraded, so the UI says 'unavailable', not 'flat'."""
    now = time.monotonic()
    pp._reconcile_broker("dhan", [dict(_RELIANCE, broker="dhan")], True, now)
    shown = pp._reconcile_broker("dhan", [], False,
                                 now + pp._STALE_CARRY_MAX_S + 10)
    assert shown == []


def test_recovery_clears_degraded_state():
    now = time.monotonic()
    pp._reconcile_broker("dhan", [dict(_RELIANCE, broker="dhan")], True, now)
    pp._reconcile_broker("dhan", [], False, now + 45.0)
    assert "dhan" in pp._degraded_since
    pp._reconcile_broker("dhan", [dict(_RELIANCE, broker="dhan")], True, now + 60.0)
    assert "dhan" not in pp._degraded_since


def test_one_broker_failing_does_not_silently_drop_its_rows():
    """The nastiest variant: Zerodha has positions, so the merged snapshot is
    non-empty and gets broadcast normally — and Dhan's rows just disappear with
    no signal whatsoever. Before the fix, nothing anywhere recorded this."""
    now = time.monotonic()
    pp._reconcile_broker("dhan", [dict(_RELIANCE, broker="dhan")], True, now)
    z = pp._reconcile_broker("zerodha", [{"tradingsymbol": "INFY",
                                          "broker": "zerodha"}], True, now + 45)
    d = pp._reconcile_broker("dhan", [], False, now + 45)
    merged = z + d
    assert len(merged) == 2
    assert any(r.get("stale") for r in merged), (
        "the surviving Dhan row must be visibly flagged, not silently mixed in"
    )
