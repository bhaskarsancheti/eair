"""
Regression tests for the 2026-07-30 Dhan incident.

These freeze three constants that have now flipped meaning across four separate
debugging sessions. If one of them changes again it should break a test rather
than a trading day.

  1. DH-906 + "Invalid Token" must NOT be silently non-auth (the 07-30
     27-minute deadlock, where the watchdog probed 18 times and was
     arithmetically unable to ever act), and must NOT be unconditionally auth
     (the 07-27 re-mint flap). It is AUTH_SUSPECTED, resolved by WHO is asking.
  2. A 429 must be detected from the RAW HTTP response — the dhanhq SDK deletes
     the 805 evidence before any classifier can see it.
  3. A FAILED login must not consume the destructive daily heal budget.

Deliberately imports the real modules (no sys.modules stubbing) so that running
inside the full suite cannot pollute other test modules.
"""
import time
import pytest

import dhan_client as dc
import dhan_auth
import dhan_quota
import dhan_market_data


# Which submodule each private scalar the split created now actually
# lives in. dhan_client is a thin re-export facade (see dhan_client.py's
# module docstring) whose PEP 562 __getattr__ only does LIVE reads of
# submodule state; a direct `dc.X = value` reassignment does not
# propagate, so tests must reassign these scalars on the owning
# submodule directly.
_SCALAR_OWNER = {
    "_last_http_diag_ts": dhan_quota,
    "_rate_limit_hits": dhan_quota,
    "_rest_fail_streak": dhan_quota,
    "_rest_degraded": dhan_quota,
    "_rest_suppressed": dhan_quota,
    "_marketfeed_last_ts": dhan_market_data,
    "_heal_attempt_date": dhan_auth,
    "_heal_attempt_count": dhan_auth,
    "_heal_next_attempt_ts": dhan_auth,
    "_sustained_heal_count": dhan_auth,
    "_sustained_heal_date": dhan_auth,
}


DEAD_TOKEN = {"error_code": "DH-906", "error_type": "Order_Error",
              "error_message": "Invalid Token"}
REAL_ORDER_ERR = {"error_code": "DH-906", "error_type": "Order_Error",
                  "error_message": "Insufficient margin for this order"}


@pytest.fixture(autouse=True)
def _isolate():
    """Snapshot and restore every module global these tests touch."""
    saved = {k: getattr(dc, k) for k in (
        "_last_http_diag_ts",
        "_rate_limit_hits", "_rest_fail_streak",
        "_rest_degraded", "_rest_suppressed", "_marketfeed_last_ts",
        "_heal_attempt_date", "_heal_attempt_count", "_heal_next_attempt_ts",
        "_sustained_heal_count", "_sustained_heal_date",
    )}
    saved_ltp   = dict(dc._ltp_miss)
    saved_906   = dict(dc._dh906_seen)
    saved_fail  = dict(dc._call_fail_streak)
    saved_since = dict(dc._call_fail_since)
    saved_deg   = set(dc._call_degraded)
    # 2026-08-03: these became per-quota-family dicts. Copy them, or the
    # "restore" at teardown hands back the same mutated object.
    saved_rl    = dict(dc._rate_limited_until)
    saved_blk   = dict(dc._rest_blocked_until)
    saved_consec = dict(dc._consecutive_rate_limit_hits)
    # [2026-09-07 FIX] _rate_limit_alerted (a bare bool) was replaced by two
    # per-family dicts -- same save/reset/restore pattern as the other
    # per-family state just above.
    saved_alert_ts  = dict(dc._last_rate_limit_alert_ts)
    saved_streak_ts = dict(dc._rate_limit_streak_started_ts)
    for _f in dc._FAMILIES:
        dc._rate_limited_until[_f] = 0.0
        dc._rest_blocked_until[_f] = 0.0
        dc._consecutive_rate_limit_hits[_f] = 0
    dc._last_rate_limit_alert_ts.clear()
    dc._rate_limit_streak_started_ts.clear()
    dhan_quota._last_http_diag_ts  = 0.0
    dhan_market_data._marketfeed_last_ts = 0.0
    dc._ltp_miss.clear(); dc._dh906_seen.clear()
    yield
    for k, v in saved.items():
        setattr(_SCALAR_OWNER[k], k, v)
    dc._ltp_miss.clear();         dc._ltp_miss.update(saved_ltp)
    dc._dh906_seen.clear();       dc._dh906_seen.update(saved_906)
    dc._call_fail_streak.clear(); dc._call_fail_streak.update(saved_fail)
    dc._call_fail_since.clear();  dc._call_fail_since.update(saved_since)
    dc._call_degraded.clear();    dc._call_degraded.update(saved_deg)
    dc._rate_limited_until.clear(); dc._rate_limited_until.update(saved_rl)
    dc._rest_blocked_until.clear(); dc._rest_blocked_until.update(saved_blk)
    dc._consecutive_rate_limit_hits.clear(); dc._consecutive_rate_limit_hits.update(saved_consec)
    dc._last_rate_limit_alert_ts.clear();     dc._last_rate_limit_alert_ts.update(saved_alert_ts)
    dc._rate_limit_streak_started_ts.clear(); dc._rate_limit_streak_started_ts.update(saved_streak_ts)


# ── 1. DH-906 classification ────────────────────────────────────────────────
def test_dh906_invalid_token_is_auth_suspected():
    """The 07-30 signature. Plain not_auth is what deadlocked the watchdog."""
    assert dc.classify_failure(DEAD_TOKEN) == dc.AUTH_SUSPECTED


def test_dh906_real_order_error_stays_not_auth():
    """The 07-27 guard. A genuine order rejection must never re-mint a token."""
    assert dc.classify_failure(REAL_ORDER_ERR) == dc.NOT_AUTH_FAILURE


def test_dh901_is_still_hard_auth():
    assert dc.classify_failure(
        {"error_code": "DH-901", "error_type": "Invalid_Authentication",
         "error_message": "bad"}) == dc.AUTH_FAILURE


def test_rate_limit_code_is_not_auth():
    assert dc.classify_failure(
        {"error_code": "DH-904", "error_type": "Rate_Limit",
         "error_message": "too many"}) == dc.NOT_AUTH_FAILURE


def test_network_error_string_is_unknown():
    assert dc.classify_failure("ConnectionResetError(104)") == dc.UNKNOWN_FAILURE


@pytest.mark.parametrize("call,expected", [
    ("fundlimit", True), ("positions fetch", True), ("holdings", True),
    ("place_order", False), ("orders", False), ("marketfeed_ltp", False),
])
def test_orderless_call_classification(call, expected):
    """An 'Order_Error' on an endpoint that takes no order is not credible."""
    assert dc._is_orderless_call(call) is expected


def test_verify_session_state_treats_dead_token_as_invalid(monkeypatch):
    """The whole point: /fundlimit returning DH-906 'Invalid Token' must yield
    VERIFY_INVALID so the watchdog can actually act on it."""
    class _Dhan:
        def get_fund_limits(self):
            return {"status": "failure", "remarks": DEAD_TOKEN, "data": ""}
    monkeypatch.setattr(dc.settings, "DHAN_CLIENT_ID", "X", raising=False)
    monkeypatch.setattr(dc.settings, "DHAN_ACCESS_TOKEN", "tok", raising=False)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _Dhan())
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    assert dc.verify_session_state(force=True) == dc.VERIFY_INVALID


def test_verify_session_state_unknown_on_network_error(monkeypatch):
    """A timeout must stay UNKNOWN — never re-mint on a guess (07-27's lesson)."""
    class _Dhan:
        def get_fund_limits(self):
            return {"status": "failure", "remarks": "ConnectionResetError", "data": ""}
    monkeypatch.setattr(dc.settings, "DHAN_CLIENT_ID", "X", raising=False)
    monkeypatch.setattr(dc.settings, "DHAN_ACCESS_TOKEN", "tok", raising=False)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _Dhan())
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    assert dc.verify_session_state(force=True) == dc.VERIFY_UNKNOWN


def test_dh906_corroboration_counts_distinct_endpoints():
    dc._note_dh906("fundlimit"); dc._note_dh906("positions")
    dc._note_dh906("fundlimit")          # a repeat must not inflate the count
    assert dc.dh906_corroboration() == 2


# ── 2. 429 detection ────────────────────────────────────────────────────────
class _Resp429:
    status_code = 429
    url = "https://api.dhan.co/v2/marketfeed/ltp"
    content = (b'{"data":{"805":"Too many requests. Further requests may result '
               b'in the user being blocked."},"status":"failed"}')


def test_sdk_envelope_hides_the_429():
    """Documents WHY detection had to move to the raw response: this is exactly
    what a caller sees after dhanhq._parse_response() handles a 429."""
    sdk_view = {"status": "failure",
                "remarks": {"error_code": None, "error_type": None,
                            "error_message": None},
                "data": ""}
    assert dc.classify_failure(sdk_view["remarks"]) != dc.AUTH_FAILURE
    assert dc._is_rate_limited(sdk_view) is False   # ← the original bug, frozen


def test_raw_429_arms_the_hard_pause():
    dc._log_http_error(_Resp429())
    assert dc.rate_limited() is True
    assert dc.rest_gate_open("data") is False
    remaining = dc._rate_limited_until["data"] - time.monotonic()
    assert remaining > 250, f"expected ~300s hard pause, got {remaining:.0f}s"


def test_ordinary_failure_cannot_shorten_a_rate_limit_pause():
    """The assignment-vs-max bug: a plain failure arriving after a 429 used to
    cut the 300 s pause down to the ~2 s generic backoff."""
    dc._log_http_error(_Resp429())
    before = dc._rest_blocked_until["data"]
    dc.note_rest_failure("marketfeed_ltp", "some other failure")
    assert dc._rest_blocked_until["data"] >= before
    assert dc.rest_gate_open("data") is False


def test_success_elsewhere_cannot_lift_a_rate_limit_pause():
    """A 429 is a FAMILY-wide verdict, not a per-endpoint one.

    2026-08-03: this used to assert "client-wide". That was too broad and is
    what blanked the Positions tab — /v2/positions is on a separate, lenient
    quota and was being gated by a marketfeed 429. The invariant that matters
    is preserved and re-scoped: no success on the DATA bus may lift a DATA
    pause. See test_marketfeed_429_does_not_gate_positions for the other half.
    """
    dc._log_http_error(_Resp429())              # 429 on /v2/marketfeed/ltp
    dc.note_rest_success("marketfeed_quote")    # a sibling on the same quota
    assert dc.rest_gate_open("data") is False, \
        "one lucky data call must not refill the data quota"


def test_non_429_http_error_does_not_pause():
    class _Resp400:
        status_code = 400
        url = "https://api.dhan.co/v2/fundlimit"
        content = b'{"errorType":"Order_Error","errorCode":"DH-906"}'
    dc._log_http_error(_Resp400())
    assert dc.rate_limited() is False


def test_url_to_call():
    assert dc._url_to_call("https://api.dhan.co/v2/marketfeed/ltp") == "marketfeed_ltp"
    assert dc._url_to_call("https://api.dhan.co/v2/fundlimit") == "fundlimit"


def test_ltp_miss_ignored_while_rate_limited():
    """NSE:SAMPLESTK was benched for 30 min over OUR quota breach."""
    dc._log_http_error(_Resp429())
    for _ in range(20):
        dc._note_ltp_miss("k|NSE:SAMPLESTK", "NSE:SAMPLESTK")
    assert dc._ltp_miss == {}, "a miss during our own 429 is not the symbol's fault"


# ── 3. heal budget accounting ───────────────────────────────────────────────
def test_failed_login_does_not_consume_destructive_budget():
    dhan_auth._sustained_heal_date  = time.strftime("%Y-%m-%d")
    dhan_auth._sustained_heal_count = 0
    assert dc._sustained_budget_left() is True
    dc.note_heal_result("sustained:positions", False, RuntimeError("Invalid TOTP"))
    assert dc._sustained_heal_count == 0, "a failed mint destroys nothing"
    assert dc._sustained_budget_left() is True


def test_attempt_budget_still_bounds_spinning():
    dhan_auth._heal_attempt_date  = time.strftime("%Y-%m-%d")
    dhan_auth._heal_attempt_count = dc._HEAL_ATTEMPT_MAX_PER_DAY
    dhan_auth._heal_next_attempt_ts = 0.0
    assert dc.heal_attempt_allowed("x") is False


def test_attempt_gap_blocks_immediate_retry():
    dhan_auth._heal_attempt_date  = time.strftime("%Y-%m-%d")
    dhan_auth._heal_attempt_count = 0
    dhan_auth._heal_next_attempt_ts = 0.0
    assert dc.heal_attempt_allowed("x") is True
    dc.note_heal_attempt("x")
    assert dc.heal_attempt_allowed("x") is False, "must honour the inter-attempt gap"


def test_totp_failure_widens_the_gap():
    dhan_auth._heal_attempt_date  = time.strftime("%Y-%m-%d")
    dhan_auth._heal_attempt_count = 0
    dc.note_heal_result("feed_escalation", False, "Dhan says: Invalid TOTP")
    gap = dc._heal_next_attempt_ts - time.monotonic()
    assert gap > dc._HEAL_ATTEMPT_GAP_S, "a TOTP rejection must back off harder"


def test_success_clears_the_gap():
    dc.note_heal_result("watchdog", True)
    assert dc._heal_next_attempt_ts == 0.0


# ── 4. batch LTP: one request, not N ────────────────────────────────────────
class _CountingHttp:
    def __init__(self, reply): self.calls = []; self.reply = reply
    def post(self, endpoint, payload):
        self.calls.append((endpoint, payload)); return self.reply


class _DhanBatch:
    def __init__(self, http): self.dhan_http = http


def _seg_of(exchange):
    return {"NSE": "NSE_EQ", "NFO": "NSE_FNO"}.get(exchange, "NSE_EQ")


def test_get_ltps_sends_exactly_one_request(monkeypatch):
    """The core 07-30 fix: N symbols must cost 1 HTTP call, not N.
    /v2/marketfeed/ltp accepts 1000 instruments at 1 request/second."""
    reply = {"status": "success", "data": {
        "NSE_EQ":  {"1333": {"last_price": 1338.5}, "11536": {"last_price": 4520.0}},
        "NSE_FNO": {"49081": {"last_price": 368.15}}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)

    out = dc.get_ltps([("NSE", "RELIANCE", "1333"),
                       ("NSE", "TCS", "11536"),
                       ("NFO", "NIFTYCE", "49081")])

    assert len(http.calls) == 1, f"expected 1 batch call, made {len(http.calls)}"
    endpoint, payload = http.calls[0]
    assert endpoint == "/marketfeed/ltp"
    assert payload == {"NSE_EQ": [1333, 11536], "NSE_FNO": [49081]}
    assert out == {"NSE:RELIANCE": 1338.5, "NSE:TCS": 4520.0, "NFO:NIFTYCE": 368.15}


def test_get_ltps_empty_input_makes_no_call(monkeypatch):
    http = _CountingHttp({})
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    assert dc.get_ltps([]) == {}
    assert http.calls == []


def test_get_ltps_respects_the_rest_gate(monkeypatch):
    http = _CountingHttp({})
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: False)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    assert dc.get_ltps([("NSE", "RELIANCE", "1333")]) == {}
    assert http.calls == [], "must not touch the network while backed off"


def test_get_ltps_partial_response_records_only_real_misses(monkeypatch):
    reply = {"status": "success",
             "data": {"NSE_EQ": {"1333": {"last_price": 1338.5}}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    out = dc.get_ltps([("NSE", "RELIANCE", "1333"), ("NSE", "TCS", "11536")])
    assert out == {"NSE:RELIANCE": 1338.5}
    assert any("TCS" in k for k in dc._ltp_miss), "the absent symbol is a real miss"
    assert not any("RELIANCE" in k for k in dc._ltp_miss)


def test_marketfeed_gate_enforces_one_per_second():
    assert dc._marketfeed_gate() is True
    assert dc._marketfeed_gate() is False, "second call inside 1 s must be refused"


def test_marketfeed_gate_never_sleeps_by_default():
    """Two callers reach the gate from the asyncio event loop, so the default
    path must not block — it must shed the call instead."""
    dhan_market_data._marketfeed_last_ts = time.monotonic()
    t0 = time.monotonic()
    assert dc._marketfeed_gate() is False
    assert time.monotonic() - t0 < 0.05, "default gate must never sleep"


def test_marketfeed_gate_can_wait_when_explicitly_allowed():
    dhan_market_data._marketfeed_last_ts = time.monotonic()
    t0 = time.monotonic()
    assert dc._marketfeed_gate(max_wait_s=2.0) is True
    assert time.monotonic() - t0 >= dc._MARKETFEED_MIN_INTERVAL_S * 0.8


def test_marketfeed_gate_reopens_after_the_interval():
    assert dc._marketfeed_gate() is True
    time.sleep(dc._MARKETFEED_MIN_INTERVAL_S + 0.05)
    assert dc._marketfeed_gate() is True


def test_get_ltps_populates_the_shared_tick_cache(monkeypatch):
    """The batch must fill dhan_ltp_by_sid, or positions_poller falls straight
    back to per-symbol REST and the 1/sec gate just sheds those instead."""
    import app_state
    reply = {"status": "success",
             "data": {"NSE_EQ": {"1333": {"last_price": 1338.5}}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    app_state.dhan_ltp_by_sid.pop(1333, None)
    try:
        dc.get_ltps([("NSE", "RELIANCE", "1333")])
        assert app_state.dhan_ltp_by_sid.get(1333) == 1338.5
        assert 1333 in app_state.dhan_ltp_ts
    finally:
        app_state.dhan_ltp_by_sid.pop(1333, None)
        app_state.dhan_ltp_ts.pop(1333, None)


# ── 5. post-deploy fixes: transport health vs instrument health ─────────────
def test_empty_batch_on_http_200_is_not_a_rest_failure(monkeypatch):
    """The 10:26:44 regression. Dhan answers 200 with a valid envelope for an
    instrument it has no quote for. Counting that as a REST failure let ONE dud
    symbol raise DHAN_REST_DEGRADED against a perfectly healthy API — and feed
    the shared backoff the auth watchdog competes for."""
    reply = {"status": "success", "remarks": "", "data": {"NSE_EQ": {}}}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    dc._call_fail_streak.pop("marketfeed_ltp", None)

    for _ in range(10):
        dc._ltp_miss.clear()          # defeat the 30 s suppression for the test
        assert dc.get_ltps([("NSE", "SAMPLESTK", "1333")]) == {}

    assert dc.call_fail_streak("marketfeed_ltp") == 0, \
        "a 2xx with no quote must not count as a REST-layer failure"
    assert dc.rest_gate_open("data") is True


def test_genuine_transport_failure_still_counts(monkeypatch):
    """The guard above must not blind us to a real API failure."""
    reply = {"status": "failure",
             "remarks": {"error_code": "DH-905", "error_type": "Input_Exception",
                         "error_message": "bad request"},
             "data": ""}
    http = _CountingHttp(reply)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(http))
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)
    dc._call_fail_streak.pop("marketfeed_ltp", None)
    dc.get_ltps([("NSE", "RELIANCE", "1333")])
    assert dc.call_fail_streak("marketfeed_ltp") == 1


def test_successful_price_clears_its_own_miss_record(monkeypatch):
    """The key-mismatch bug: the miss was written under _ltp_key(exch,sym,sid)
    but cleared under _ltp_key(exch,sym,None), so `since` aged across successes
    and an intermittently-missing symbol would eventually be benched 30 min
    despite pricing fine."""
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: True)
    monkeypatch.setattr(dhan_market_data, "_marketfeed_gate", lambda max_wait_s=0.0: True)
    monkeypatch.setattr(dc.dhan_instruments, "exchange_to_segment", _seg_of)

    miss = {"status": "success", "remarks": "", "data": {"NSE_EQ": {}}}
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(_CountingHttp(miss)))
    dc.get_ltps([("NSE", "RELIANCE", "1333")])
    assert dc._ltp_miss, "a miss should have been recorded"

    good = {"status": "success", "data": {"NSE_EQ": {"1333": {"last_price": 1338.5}}}}
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _DhanBatch(_CountingHttp(good)))
    dc._ltp_miss[dc._ltp_key("NSE", "RELIANCE", "1333")]["until"] = 0.0  # unsuppress
    out = dc.get_ltps([("NSE", "RELIANCE", "1333")])

    assert out == {"NSE:RELIANCE": 1338.5}
    assert dc._ltp_miss == {}, "a successful price must clear its own miss record"


def test_unpriceable_event_carries_security_id_and_segment(monkeypatch):
    """Three sessions could not explain NSE:SAMPLESTK because the event named
    the symbol but never the sid/segment needed to diagnose it."""
    seen = {}
    monkeypatch.setattr(dhan_auth, "_log_auth_event",
                        lambda ev, payload: seen.update({ev: payload}))
    key = dc._ltp_key("NSE", "SAMPLESTK", "1333")
    dc._ltp_miss[key] = {"since": time.monotonic() - 400, "until": 0.0,
                         "count": 9, "flagged": False}
    dc._note_ltp_miss(key, "NSE:SAMPLESTK", sid="1333", seg="NSE_EQ")
    payload = seen.get("DHAN_INSTRUMENT_UNPRICEABLE")
    assert payload is not None
    assert payload["security_id"] == "1333"
    assert payload["segment"] == "NSE_EQ"
