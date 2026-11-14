"""
Regression tests for the 2026-09-04 Dhan LTP double-wrap parsing bug.

Root cause: get_ltp() and get_ltps() (dhan_market_data.py) unwrapped
resp["data"] exactly once before looking up the segment key. Production logs
from 2026-09-04 (13:06 IST, mid-session) captured Dhan/the SDK returning the
payload wrapped ONE LEVEL DEEPER than that:

    {"status": "success", "remarks": "", "data":
        {"data": {"NSE_FNO": {"74357": {"last_price": 30.75}}},
         "status": "success"}}

i.e. resp["data"] is itself a full envelope, not the segment map. The old
code did `data.get(seg)` against that envelope, found nothing (its only keys
are "data" and "status"), and logged "parsed price=0" for a real, non-zero,
live price (NIFTY-Sep2026-24800-CE @ 30.75; NSE:TESTSTK @ 281 the same
session) — silently discarding valid quotes during market hours and forcing
the caller onto stale WS-cache/last-known-price fallbacks.

The fix unwraps one level further ONLY when the expected segment key is
missing from the first unwrap and a nested "data" dict is present, so the
single-level shape the rest of the test suite mocks (and that Dhan/the SDK
evidently also sometimes returns — see test_get_ltps_sends_exactly_one_request
in test_dhan_regressions_20260730.py) is left untouched.
"""
import dhan_client as dc
import dhan_auth
import dhan_quota
import dhan_market_data


class _CountingHttp:
    def __init__(self, reply):
        self.calls = []
        self.reply = reply

    def post(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        return self.reply


class _DhanSingle:
    def __init__(self, http):
        self.dhan_http = http


def _seg_of(exchange):
    return {"NSE": "NSE_EQ", "NFO": "NSE_FNO"}.get(exchange, "NSE_EQ")


def _open_gates(monkeypatch):
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    monkeypatch.setattr(dhan_market_data, "ltp_suppressed", lambda key: False)


# ── get_ltp() (single-symbol path) ──────────────────────────────────────────

def test_get_ltp_unwraps_double_wrapped_response(monkeypatch):
    """Exact production shape captured 2026-09-04 13:06 IST for
    NFO:NIFTY-Sep2026-24800-CE (sid 74357) — must now return 30.75, not raise."""
    reply = {"status": "success", "remarks": "", "data": {
        "data": {"NSE_FNO": {"74357": {"last_price": 30.75}}},
        "status": "success",
    }}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanSingle(http))
    _open_gates(monkeypatch)

    price = dc.get_ltp("NFO", "NIFTY-Sep2026-24800-CE", security_id="74357")

    assert price == 30.75
    assert len(http.calls) == 1


def test_get_ltp_unwraps_double_wrapped_response_equity(monkeypatch):
    """Same shape for NSE:TESTSTK (sid 19597) @ 281 — the second symbol hit
    by this bug in the same production session."""
    reply = {"status": "success", "remarks": "", "data": {
        "data": {"NSE_EQ": {"19597": {"last_price": 281}}},
        "status": "success",
    }}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanSingle(http))
    _open_gates(monkeypatch)

    price = dc.get_ltp("NSE", "TESTSTK", security_id="19597")

    assert price == 281.0


def test_get_ltp_single_level_shape_still_works(monkeypatch):
    """Backward compatibility: the shape the rest of the suite has always
    mocked (resp["data"][seg][sid]) must still parse correctly — the fix must
    not assume double-wrapping is universal."""
    reply = {"status": "success", "data": {"NSE_EQ": {"1333": {"last_price": 1338.5}}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanSingle(http))
    _open_gates(monkeypatch)

    price = dc.get_ltp("NSE", "RELIANCE", security_id="1333")

    assert price == 1338.5


# ── get_ltps() (batch path) ─────────────────────────────────────────────────

def test_get_ltps_unwraps_double_wrapped_response(monkeypatch):
    """Batch path must survive the same double-wrap the single path does."""
    reply = {"status": "success", "remarks": "", "data": {
        "data": {"NSE_FNO": {"74357": {"last_price": 30.75}},
                 "NSE_EQ":  {"19597": {"last_price": 281}}},
        "status": "success",
    }}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanSingle(http))
    _open_gates(monkeypatch)

    out = dc.get_ltps([
        ("NFO", "NIFTY-Sep2026-24800-CE", "74357"),
        ("NSE", "TESTSTK", "19597"),
    ])

    assert out == {"NFO:NIFTY-Sep2026-24800-CE": 30.75, "NSE:TESTSTK": 281.0}
    assert len(http.calls) == 1


def test_get_ltps_single_level_shape_still_works(monkeypatch):
    """Backward compatibility for the batch path, mirroring
    test_get_ltps_sends_exactly_one_request in the 2026-07-30 suite."""
    reply = {"status": "success", "data": {
        "NSE_EQ": {"1333": {"last_price": 1338.5}, "11536": {"last_price": 4520.0}},
        "NSE_FNO": {"49081": {"last_price": 368.15}}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanSingle(http))
    _open_gates(monkeypatch)

    out = dc.get_ltps([("NSE", "RELIANCE", "1333"),
                        ("NSE", "TCS", "11536"),
                        ("NFO", "NIFTYCE", "49081")])

    assert out == {"NSE:RELIANCE": 1338.5, "NSE:TCS": 4520.0, "NFO:NIFTYCE": 368.15}
