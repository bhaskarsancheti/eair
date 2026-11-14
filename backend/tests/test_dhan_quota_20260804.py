"""
Regression tests for the 2026-08-04 root cause: sustained Dhan Order-API quota
breach, misread as a login/token problem across eighteen debugging sessions.

The evidence that finally settled it, from kite-logs-2026-08-03 (1).tsv:

    10:05:36.355  SERVER_START
    10:05:40.444  HTTP 429  /v2/trades/  DH-904 Rate_Limit
                  "Too many requests on server from single user breaching
                   rate limits. Try throttling API calls."

Four seconds after a cold start. A freshly booted process cannot breach a
per-second limit, so the bucket that rejected us was one our restart could not
clear — i.e. Dhan's server-side HOUR or DAY counter.

Dhan's published ceilings (https://docs.dhanhq.co/api/v2/guides/rate-limits):

    order        10/sec  250/min  1000/hour  7000/day
    quote         1/sec
    data          5/sec                      100000/day
    non_trading  20/sec

Measured consumption before this fix:
    /api/orders/all fired THREE order-bucket calls (get_orders, its internal
    trade-book merge, and a second explicit get_trade_book), and OrdersTab.jsx
    polls it every 8 s: 3 x 7.5/min = 1,350/hour from ONE open browser tab.
"""
import time

import pytest

import dhan_client as dc
import dhan_auth
import dhan_quota


# ── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("DHAN_QUOTA_STORE_PATH", str(tmp_path / "quota.json"))
    saved_rl  = dict(dc._rate_limited_until)
    saved_blk = dict(dc._rest_blocked_until)
    saved_consec = dict(dc._consecutive_rate_limit_hits)
    for f in dc._FAMILIES:
        dc._rate_limited_until[f] = 0.0
        dc._rest_blocked_until[f] = 0.0
        dc._consecutive_rate_limit_hits[f] = 0
    dhan_quota._rest_fail_streak = 0
    dc._quota_minutes.clear()
    dc._quota_recent.clear()
    dc._quota_alerted.clear()
    dhan_quota._quota_loaded = True          # don't read the real store
    dhan_quota._quota_last_persist = 0.0
    for c in (dc._orders_cache, dc._tradebook_cache,
              dc._profile_cache, dc._funds_cache):
        c["data"] = None
        c["ts"] = 0.0
        c["attempt_ts"] = 0.0
    dc._orders_cache["ttl"]    = dc._ORDERS_TTL_IDLE
    dc._tradebook_cache["ttl"] = dc._ORDERS_TTL_IDLE
    yield
    dc._rate_limited_until.clear(); dc._rate_limited_until.update(saved_rl)
    dc._rest_blocked_until.clear(); dc._rest_blocked_until.update(saved_blk)
    dc._consecutive_rate_limit_hits.clear(); dc._consecutive_rate_limit_hits.update(saved_consec)
    dc._quota_minutes.clear(); dc._quota_recent.clear(); dc._quota_alerted.clear()


class _Clock:
    """Drives both monotonic and wall clock so rolling windows can be tested."""

    def __init__(self, start=1_000_000.0):
        self.t = start

    def advance(self, secs):
        self.t += secs

    def install(self, monkeypatch):
        monkeypatch.setattr(dc.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(dc.time, "time", lambda: self.t)
        return self


class _FakeDhan:
    """Counts SDK calls so a test can measure real network cost."""

    def __init__(self, orders=None, trades=None):
        self.orders = orders if orders is not None else []
        self.trades = trades if trades is not None else []
        self.order_list_calls = 0
        self.trade_book_calls = 0

    def get_order_list(self):
        self.order_list_calls += 1
        return {"status": "success", "data": list(self.orders)}

    def get_trade_book(self, order_id=None):
        self.trade_book_calls += 1
        return {"status": "success", "data": list(self.trades)}


def _order(oid, status="TRADED", avg=0.0):
    return {"orderId": oid, "tradingSymbol": "RELIANCE", "exchangeSegment": "NSE_EQ",
            "transactionType": "BUY", "quantity": 1, "price": 1314.2,
            "averagePrice": avg, "productType": "INTRADAY", "orderType": "LIMIT",
            "orderStatus": status, "filledQty": 1, "createTime": "2026-08-03 09:25:06"}


# ── 1. bucket classification ────────────────────────────────────────────────

def test_trade_book_is_an_order_api():
    """The classification 08-03 10:05:40 proved the hard way: /v2/trades/ is
    metered in the capped Order bucket, not as a free 'non-trading' read."""
    assert dc._quota_bucket("trades") == "order"
    assert dc._quota_bucket("orders") == "order"
    assert dc._quota_bucket("order_list") == "order"


def test_bucket_classification_full():
    for call, bucket in [
        ("marketfeed_ltp", "quote"), ("marketfeed_quote", "quote"),
        ("charts_historical", "data"), ("optionchain", "data"),
        ("orders", "order"), ("trades", "order"),
        ("positions", "non_trading"), ("holdings", "non_trading"),
        ("fundlimit", "non_trading"), ("profile", "non_trading"),
    ]:
        assert dc._quota_bucket(call) == bucket, call


def test_unknown_endpoint_is_not_given_an_invented_ceiling():
    """'non_trading' is uncapped. Guessing 'order' would impose a 1,000/hour
    ceiling on an endpoint that may not have one and throttle correct code."""
    assert dc._quota_bucket("some_new_endpoint_2027") == "non_trading"
    assert "hour" not in dc._QUOTA_LIMITS["non_trading"]


def test_brake_families_are_unchanged_by_the_bucket_refactor():
    """_call_family is now derived from _quota_bucket. Same answers as 08-03."""
    assert dc._call_family("marketfeed_ltp") == "data"
    assert dc._call_family("charts_historical") == "data"
    assert dc._call_family("positions") == "trading"
    assert dc._call_family("orders") == "trading"
    assert dc._call_family(None) == "trading"


# ── 2. the ledger ───────────────────────────────────────────────────────────

def test_ledger_counts_rolling_windows(monkeypatch):
    clk = _Clock().install(monkeypatch)
    for _ in range(10):
        dc.note_quota_call("orders")
    assert dc.quota_used("order", "min") == 10
    assert dc.quota_used("order", "hour") == 10
    clk.advance(120)                      # two minutes on
    assert dc.quota_used("order", "min") == 0
    assert dc.quota_used("order", "hour") == 10
    clk.advance(3600)                     # past the hour
    assert dc.quota_used("order", "hour") == 0
    assert dc.quota_used("order", "day") == 10


def test_ledger_survives_a_restart(monkeypatch, tmp_path):
    """Dhan's hour/day counters are server-side and do NOT reset when we
    restart. If ours did, every uvicorn restart would hand us a confident and
    wrong picture of a budget that is in fact still spent — which is exactly
    what made 08-03 10:05:40 look inexplicable."""
    clk = _Clock().install(monkeypatch)
    for _ in range(500):
        dc.note_quota_call("orders")
    dc._quota_persist(force=True)
    assert dc.quota_used("order", "hour") == 500

    dc._quota_minutes.clear()             # simulate the process restarting
    dhan_quota._quota_loaded = False
    dc.note_quota_call("orders")          # first call triggers the lazy load
    assert dc.quota_used("order", "hour") == 501, (
        "a restart must not appear to refund quota Dhan still considers spent"
    )


def test_quota_warning_fires_before_the_429(monkeypatch):
    clk = _Clock().install(monkeypatch)
    events = []
    monkeypatch.setattr(dhan_auth, "_log_auth_event", lambda k, p: events.append((k, p)))
    for _ in range(699):
        dc.note_quota_call("orders")
    assert not events, "must not cry wolf below 70%"
    dc.note_quota_call("orders")          # 700 == 70% of 1000
    assert events and events[0][0] == "DHAN_QUOTA_WARNING"
    assert events[0][1]["used_hour"] == 700
    assert events[0][1]["limit_hour"] == 1000


def test_quota_report_flags_a_breach(monkeypatch):
    _Clock().install(monkeypatch)
    monkeypatch.setattr(dhan_auth, "_log_auth_event", lambda k, p: None)
    for _ in range(1001):
        dc.note_quota_call("orders")
    rep = dc.quota_report()
    assert "hour" in rep["order"]["breached"]
    assert rep["order"]["pct_of_limit"]["hour"] > 100


# ── 3. the endpoints that had no brake ──────────────────────────────────────

def test_get_orders_is_cached(monkeypatch):
    clk = _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("1", "TRADED", 1314.0)])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    dc.get_orders(); dc.get_orders(); dc.get_orders()
    assert fake.order_list_calls == 1, "three callers, one network call"


def test_get_orders_adaptive_ttl(monkeypatch):
    """5 s while an order is live, 30 s when the book is flat."""
    clk = _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("1", "PENDING")])      # -> OPEN
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    dc.get_orders()
    assert dc._orders_cache["ttl"] == dc._ORDERS_TTL_ACTIVE

    fake.orders = [_order("1", "TRADED", 1314.0)]          # book goes flat
    clk.advance(6)
    dc.get_orders()
    assert dc._orders_cache["ttl"] == dc._ORDERS_TTL_IDLE
    n = fake.order_list_calls
    clk.advance(10)
    dc.get_orders()
    assert fake.order_list_calls == n, "flat book must not re-poll at 10s"
    clk.advance(25)
    dc.get_orders()
    assert fake.order_list_calls == n + 1


def test_rejected_order_does_not_trigger_a_trade_book_fetch(monkeypatch):
    """THE PERMANENT-TRUE GUARD. `any(not average_price)` was described as
    "avoids extra calls" but a REJECTED order has averagePrice=0 forever and
    can never gain a fill, so one rejection (08-03 09:23:57, DH-906 "Invalid
    price for limit order") doubled this endpoint's cost for the whole day."""
    _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("1", "REJECTED"), _order("2", "CANCELLED"),
                             _order("3", "PENDING")])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    dc.get_orders()
    assert fake.trade_book_calls == 0, (
        "rejected/cancelled/open orders can never acquire a fill price"
    )


def test_fillable_order_still_gets_its_fill_price(monkeypatch):
    """The guard must stay narrow without breaking what it was there for."""
    _Clock().install(monkeypatch)
    fake = _FakeDhan(
        orders=[_order("7", "TRADED", 0.0)],
        trades=[{"orderId": "7", "tradingSymbol": "RELIANCE",
                 "exchangeSegment": "NSE_EQ", "transactionType": "BUY",
                 "tradedQuantity": 1, "tradedPrice": 1314.0,
                 "exchangeTradeId": "T1", "createTime": "2026-08-03 09:25:06"}])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    out = dc.get_orders()
    assert fake.trade_book_calls == 1
    assert out[0]["average_price"] == 1314.0


def test_trade_book_failure_reports_to_the_brake(monkeypatch):
    """It used to swallow every exception and return [] silently — the same
    omission session 10 found in get_ltp, repeated and unnoticed."""
    _Clock().install(monkeypatch)

    class _Boom:
        def get_trade_book(self, order_id=None):
            raise RuntimeError("connection reset")

    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _Boom())
    before = dc._rest_fail_streak
    dc.get_trade_book()
    assert dc._rest_fail_streak > before


def test_trade_book_respects_the_trading_gate(monkeypatch):
    _Clock().install(monkeypatch)
    fake = _FakeDhan()
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    monkeypatch.setattr(dhan_quota, "rest_gate_open", lambda *a, **k: False)
    dc.get_trade_book()
    assert fake.trade_book_calls == 0


def test_profile_and_funds_are_cached(monkeypatch):
    clk = _Clock().install(monkeypatch)
    calls = {"profile": 0, "funds": 0}

    class _F:
        def get_profile(self):
            calls["profile"] += 1
            return {"data": {"dataPlan": "Active"}}

        def get_fund_limits(self):
            calls["funds"] += 1
            return {"data": {"availabelBalance": 1000}}

    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: _F())
    for _ in range(5):
        dc.get_profile()
        dc.get_fund_limits()
    assert calls["profile"] == 1
    assert calls["funds"] == 1


# ── 4. the headline: a simulated trading hour must fit inside the ceiling ───

def test_one_hour_of_realistic_polling_stays_under_the_order_ceiling(monkeypatch):
    """THE REGRESSION THAT MATTERS.

    Before the fix, one open Orders tab cost 1,350 order-bucket calls/hour
    against a 1,000/hour ceiling — on its own, forever, with order_sync on top.
    This replays an hour of both and counts real SDK calls.
    """
    clk = _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("1", "PENDING"),            # one live order
                             _order("2", "TRADED", 1314.0)])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    monkeypatch.setattr(dhan_auth, "_log_auth_event", lambda k, p: None)

    # OrdersTab polls /api/orders/all every 8 s; that handler calls get_orders()
    # then get_trade_book(). order_sync polls get_orders() every 4 s.
    for tick in range(0, 3600, 4):
        if tick % 8 == 0:
            dc.get_orders()
            dc.get_trade_book()
        dc.get_orders()                                        # order_sync
        clk.advance(4)

    total = fake.order_list_calls + fake.trade_book_calls
    ceiling = dc._QUOTA_LIMITS["order"]["hour"]
    assert total < ceiling, (
        f"{total} order-bucket calls in one hour against a {ceiling}/hour "
        f"ceiling — this is the bug, not a style preference"
    )
    # Orders refetch every 8 s (5 s ttl sampled on a 4 s tick) = 450/hour; the
    # trade book stays on the 30 s idle ttl because no fill is pending = 120.
    assert total <= 600, f"expected ~570, got {total}"


def test_flat_book_hour_is_nearly_free(monkeypatch):
    """When nothing is pending, the 30 s idle TTL should make an idle terminal
    almost invisible to Dhan — leaving the whole budget for when it matters."""
    clk = _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("2", "TRADED", 1314.0)])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)

    for tick in range(0, 3600, 4):
        if tick % 8 == 0:
            dc.get_orders()
            dc.get_trade_book()
        dc.get_orders()
        clk.advance(4)

    total = fake.order_list_calls + fake.trade_book_calls
    assert total <= 260, f"expected ~240 at the 30s idle TTL, got {total}"


def test_invalidate_forces_a_refetch(monkeypatch):
    """The one case the idle TTL would get wrong: an order placed onto a flat
    book. The http wrapper calls this on any POST/PUT/DELETE to an order URL."""
    clk = _Clock().install(monkeypatch)
    fake = _FakeDhan(orders=[_order("2", "TRADED", 1314.0)])
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    dc.get_orders()
    assert dc._orders_cache["ttl"] == dc._ORDERS_TTL_IDLE
    n = fake.order_list_calls
    dc.invalidate_orders_cache("order placed")
    dc.get_orders()
    assert fake.order_list_calls == n + 1
