"""
Regression tests — 2026-09-10 chart-request failure logging.

Background: a DH-905 storm on /charts/historical (roughly 65 failures,
06:05-08:00 IST) looked at first like the 2026-09-08 instrument-type
hardcode bug recurring -- but that fix was confirmed live and correctly
wired, and the only caller of this path (the Charts tab) is scoped to
NSE/BSE EQUITY positions only, for which both "instrument" and
"exchangeSegment" were already correct before AND after that fix. The real
cause could not be pinned down because DHAN_HTTP_ERROR (logged generically
by the wrapped HTTP transport in dhan_quota.py) records the RESPONSE --
status code, URL, body -- but never the REQUEST: no security_id, no
exchange, no instrument type, no date range. Two failures with identical
DH-905 bodies are indistinguishable in the log.

Fix: get_historical() now recognises a Dhan error response (a dict carrying
"errorCode" -- Dhan's own error-response shape, confirmed via its live
/v2/charts/historical docs) and logs a new DHAN_CHART_REQUEST_FAILED event
carrying the full request context alongside it. Purely additive: the
function's return value and control flow (still [] on any failure, so the
orchestrator falls back to Zerodha) are completely unchanged -- confirmed
below.
"""
import datetime

import pytest

import dhan_auth
import dhan_instruments as di
import dhan_market_data as dmd
import dhan_quota


class _CapturingHttp:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def post(self, path, payload):
        self.calls.append((path, payload))
        return self.reply


class _FakeDhan:
    def __init__(self, http):
        self.dhan_http = http


DH905_REPLY = {
    "errorType": "Input_Exception",
    "errorCode": "DH-905",
    "errorMessage": "Missing required fields, bad values for parameters etc.",
}

SUCCESS_REPLY = {"status": "success", "data": {
    "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5],
    "volume": [1000], "timestamp": [1757000000],
}}


@pytest.fixture
def _wiring(monkeypatch):
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dmd, "_resolve_security_id", lambda exchange, ts: "999")
    monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "EQUITY")


def _fetch(http_reply):
    http = _CapturingHttp(http_reply)
    return http


class TestChartFailureLogging:
    def test_dh905_response_logs_full_request_context(self, monkeypatch, _wiring):
        http = _fetch(DH905_REPLY)
        monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _FakeDhan(http))
        seen = {}
        monkeypatch.setattr(dhan_auth, "_log_auth_event",
                            lambda ev, payload: seen.update({ev: payload}))

        result = dmd.get_historical(
            "NSE", "MARKSANS", "1D",
            datetime.datetime(2026, 8, 1), datetime.datetime(2026, 9, 10),
        )

        assert result == [], "return value must stay [] -- no behavior change"
        payload = seen.get("DHAN_CHART_REQUEST_FAILED")
        assert payload is not None, "a DH-905 response must be logged with request context"
        assert payload["exchange"] == "NSE"
        assert payload["tradingsymbol"] == "MARKSANS"
        assert payload["security_id"] == "999"
        assert payload["exchange_segment"] == "NSE_EQ"
        assert payload["instrument"] == "EQUITY"
        assert payload["interval"] == "1D"
        assert payload["from_date"] == "2026-08-01"
        assert payload["to_date"] == "2026-09-10"
        assert payload["error_code"] == "DH-905"
        assert "Missing required fields" in payload["error_message"]

    def test_intraday_failure_also_logs_request_context(self, monkeypatch, _wiring):
        http = _fetch(DH905_REPLY)
        monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _FakeDhan(http))
        seen = {}
        monkeypatch.setattr(dhan_auth, "_log_auth_event",
                            lambda ev, payload: seen.update({ev: payload}))

        dmd.get_historical(
            "NSE", "TESTSTK", "15m",
            datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 10),
        )

        payload = seen.get("DHAN_CHART_REQUEST_FAILED")
        assert payload is not None
        assert payload["tradingsymbol"] == "TESTSTK"
        assert payload["interval"] == "15m"

    def test_successful_response_does_not_log_a_failure(self, monkeypatch, _wiring):
        http = _fetch(SUCCESS_REPLY)
        monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _FakeDhan(http))
        seen = {}
        monkeypatch.setattr(dhan_auth, "_log_auth_event",
                            lambda ev, payload: seen.update({ev: payload}))

        result = dmd.get_historical(
            "NSE", "MARKSANS", "1D",
            datetime.datetime(2026, 8, 1), datetime.datetime(2026, 9, 10),
        )

        assert result != []
        assert "DHAN_CHART_REQUEST_FAILED" not in seen, (
            "a genuinely successful response must never be logged as a failure"
        )

    def test_return_value_unchanged_by_this_fix_on_failure(self, monkeypatch, _wiring):
        """Sanity check the fix is strictly additive: an error response must
        still degrade to [] exactly as it did before this fix existed,
        whether or not _log_auth_event itself is monkeypatched."""
        http = _fetch(DH905_REPLY)
        monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _FakeDhan(http))

        result = dmd.get_historical(
            "NSE", "MARKSANS", "1D",
            datetime.datetime(2026, 8, 1), datetime.datetime(2026, 9, 10),
        )

        assert result == []
