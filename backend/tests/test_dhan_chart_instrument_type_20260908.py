"""
Regression tests — 2026-09-08 Dhan chart "instrument" hardcode fix.

Background (see docs/ARCHITECTURE.md Fix history 2026-09-08): dhan_market_data.py's
get_historical() hardcoded "instrument": "EQUITY" in both the
/charts/historical and /charts/intraday payloads, regardless of what was
actually being charted. Any index (NIFTY, SENSEX) or F&O contract was
rejected by Dhan every time with DH-905 "Missing required fields, bad
values for parameters", silently falling back to Zerodha while quietly
burning calls against the same "data" family quota bucket that
marketfeed_ltp was already under sustained 429 pressure from.

dhan_instruments.py's CSV master parsing already read the
SEM_INSTRUMENT_NAME column (Dhan's own documented instrument-type
enumeration, https://dhanhq.co/docs/v2/annexure/#instrument) into `col_instr`
but discarded it -- never stored anywhere. The fix captures it into a new
parallel lookup dict (_instrument_type), exposes it via get_instrument_type()
(mirroring get_security_id()'s segment-then-fallback lookup so the two can
never disagree about which CSV row they resolved to), and get_historical()
now resolves the real type via _resolve_dhan_instrument_type(), falling back
to the old "EQUITY" default only when the real type can't be resolved or
isn't one Dhan's Annexure recognises -- a strict superset of the old
behaviour, never a new failure mode.
"""
import pytest

import dhan_instruments as di
import dhan_market_data as dmd
import dhan_auth
import dhan_quota


# ── dhan_instruments.get_instrument_type() ─────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_instrument_type():
    saved = dict(di._instrument_type)
    yield
    di._instrument_type.clear()
    di._instrument_type.update(saved)


class TestGetInstrumentType:
    def test_direct_segment_hit(self, monkeypatch):
        monkeypatch.setattr(di, "_maybe_auto_refresh", lambda: None)
        di._instrument_type.clear()
        di._instrument_type[("NSE_FNO", "NIFTY24SEPFUT")] = "FUTIDX"

        assert di.get_instrument_type("NFO", "NIFTY24SEPFUT") == "FUTIDX"

    def test_falls_back_across_segments_like_get_security_id(self, monkeypatch):
        """Mirrors get_security_id()'s own fallback: a symbol keyed under a
        different segment than the caller asked for is still found."""
        monkeypatch.setattr(di, "_maybe_auto_refresh", lambda: None)
        di._instrument_type.clear()
        di._instrument_type[("BSE_EQ", "RELIANCE")] = "EQUITY"

        assert di.get_instrument_type("NSE", "RELIANCE") == "EQUITY"

    def test_returns_none_when_not_found(self, monkeypatch):
        monkeypatch.setattr(di, "_maybe_auto_refresh", lambda: None)
        di._instrument_type.clear()

        assert di.get_instrument_type("NSE", "NOSUCHSYMBOL") is None


# ── dhan_market_data._resolve_dhan_instrument_type() ────────────────────────────

class TestResolveDhanInstrumentType:
    def test_returns_the_real_type_when_recognised(self, monkeypatch):
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "OPTIDX")

        assert dmd._resolve_dhan_instrument_type("NFO", "NIFTY24SEP25000CE") == "OPTIDX"

    def test_falls_back_to_equity_when_type_unresolved(self, monkeypatch):
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: None)

        assert dmd._resolve_dhan_instrument_type("NSE", "RELIANCE") == "EQUITY"

    def test_falls_back_to_equity_for_a_type_not_in_dhans_enum(self, monkeypatch):
        """A stale/garbled CSV value must never be passed straight through to
        Dhan -- fall back exactly like 'not found' rather than risk a new,
        different DH-905 shape."""
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "BOGUS_TYPE")

        assert dmd._resolve_dhan_instrument_type("NSE", "WEIRD") == "EQUITY"

    @pytest.mark.parametrize("itype", sorted(dmd._DHAN_VALID_INSTRUMENT_TYPES))
    def test_every_documented_dhan_type_passes_through_unchanged(self, monkeypatch, itype):
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: itype)

        assert dmd._resolve_dhan_instrument_type("NSE", "X") == itype


# ── dhan_market_data.get_historical() end to end ────────────────────────────────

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


_EMPTY_CANDLE_REPLY = {"status": "success", "data": {
    "open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": [],
}}


@pytest.fixture
def _historical_wiring(monkeypatch):
    """Satisfies every gate get_historical() checks before it ever gets to
    building the payload, so tests can focus purely on the 'instrument'
    field -- the actual point of this fix."""
    http = _CapturingHttp(_EMPTY_CANDLE_REPLY)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _FakeDhan(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dmd, "_resolve_security_id", lambda exchange, ts: "999")
    return http


class TestGetHistoricalInstrumentField:
    def test_intraday_payload_carries_the_resolved_instrument_type(
        self, monkeypatch, _historical_wiring
    ):
        import datetime
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "OPTIDX")

        dmd.get_historical(
            "NFO", "NIFTY24SEP25000CE", "15m",
            datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 8),
        )

        assert len(_historical_wiring.calls) == 1
        path, payload = _historical_wiring.calls[0]
        assert path == "/charts/intraday"
        assert payload["instrument"] == "OPTIDX", (
            "the whole point of this fix -- must not be hardcoded 'EQUITY' "
            "for a non-equity instrument"
        )

    def test_daily_payload_carries_the_resolved_instrument_type(
        self, monkeypatch, _historical_wiring
    ):
        import datetime
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "FUTIDX")

        dmd.get_historical(
            "NFO", "NIFTY24SEPFUT", "1D",
            datetime.datetime(2026, 8, 1), datetime.datetime(2026, 9, 8),
        )

        path, payload = _historical_wiring.calls[0]
        assert path == "/charts/historical"
        assert payload["instrument"] == "FUTIDX"

    def test_plain_equity_chart_is_unaffected_by_this_fix(
        self, monkeypatch, _historical_wiring
    ):
        """The pre-existing, working case (a plain NSE equity chart) must
        still resolve to EQUITY exactly as before."""
        import datetime
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: "EQUITY")

        dmd.get_historical(
            "NSE", "RELIANCE", "15m",
            datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 8),
        )

        _, payload = _historical_wiring.calls[0]
        assert payload["instrument"] == "EQUITY"

    def test_unresolvable_type_still_falls_back_to_equity_not_a_crash(
        self, monkeypatch, _historical_wiring
    ):
        """A symbol missing from the instrument master's type column (e.g.
        master not yet refreshed) must degrade to the old default, not
        raise -- get_historical() already promises [] on any failure so the
        orchestrator can fall back to Zerodha, and this must not break that."""
        import datetime
        monkeypatch.setattr(di, "get_instrument_type", lambda ex, sym: None)

        result = dmd.get_historical(
            "NSE", "SOMEODDSYMBOL", "15m",
            datetime.datetime(2026, 9, 1), datetime.datetime(2026, 9, 8),
        )

        assert result == []  # empty candle reply, but no exception
        _, payload = _historical_wiring.calls[0]
        assert payload["instrument"] == "EQUITY"
