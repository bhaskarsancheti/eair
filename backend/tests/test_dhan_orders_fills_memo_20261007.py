"""
Regression tests for 2026-10-07: the Dhan ORDER-bucket was spending ~5,700
calls/day at idle (224/hour overnight, flat) because a filled order whose raw
averagePrice is 0 kept `_needs_fills` permanently true, so the trade book was
fetched alongside EVERY order-book refresh and pinned to the 5 s TTL.

Fix under test (dhan_orders.py): resolved fills of COMPLETE orders are
memoised; unresolved ones back off; off-hours idle TTL is 300 s but capped back
to 30 s when the market is open.
"""
import pytest

import dhan_client as dc
import dhan_auth
import dhan_orders
import dhan_quota


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("DHAN_QUOTA_STORE_PATH", str(tmp_path / "quota.json"))
    dhan_quota._quota_loaded = True
    dhan_quota._quota_last_persist = 0.0
    dhan_quota._rest_fail_streak = 0
    for f in dc._FAMILIES:
        dc._rate_limited_until[f] = 0.0
        dc._rest_blocked_until[f] = 0.0
    for c in (dc._orders_cache, dc._tradebook_cache):
        c["data"] = None; c["ts"] = 0.0; c["attempt_ts"] = 0.0
        c["ttl"] = dc._ORDERS_TTL_IDLE
    dhan_orders._fills_memo.clear()
    dhan_orders._fills_attempts.clear()
    monkeypatch.setattr(dhan_auth, "_log_auth_event", lambda k, p: None)
    yield
    dhan_orders._fills_memo.clear()
    dhan_orders._fills_attempts.clear()


class _Clock:
    def __init__(self, start=1_000_000.0):
        self.t = start
    def advance(self, s):
        self.t += s
    def install(self, mp):
        mp.setattr(dhan_orders.time, "monotonic", lambda: self.t)
        mp.setattr(dhan_orders.time, "time", lambda: self.t)
        return self


class _Fake:
    def __init__(self, orders, trades):
        self.orders, self.trades = orders, trades
        self.ol = 0
        self.tb = 0
    def get_order_list(self):
        self.ol += 1
        return {"status": "success", "data": list(self.orders)}
    def get_trade_book(self, order_id=None):
        self.tb += 1
        return {"status": "success", "data": list(self.trades)}


def _order(oid, status="TRADED", avg=0.0):
    return {"orderId": oid, "tradingSymbol": "DEMOSTK", "exchangeSegment": "NSE_EQ",
            "transactionType": "BUY", "quantity": 591, "price": 168.9,
            "averagePrice": avg, "productType": "CNC", "orderType": "LIMIT",
            "orderStatus": status, "filledQty": 591, "createTime": "2026-10-07 12:05:17"}


def _trade(oid, px=168.9, qty=591):
    return {"orderId": oid, "tradingSymbol": "DEMOSTK", "exchangeSegment": "NSE_EQ",
            "transactionType": "BUY", "tradedQuantity": qty, "tradedPrice": px,
            "exchangeTradeId": "T1", "createTime": "2026-10-07 12:05:18"}


def _setup(monkeypatch, orders, trades, market_open=True):
    clk = _Clock().install(monkeypatch)
    fake = _Fake(orders, trades)
    monkeypatch.setattr(dhan_auth, "get_dhan", lambda: fake)
    monkeypatch.setattr(dhan_orders, "_market_open_safe", lambda: market_open)
    return clk, fake


def test_resolved_fill_is_never_refetched_from_the_trade_book(monkeypatch):
    """THE BUG: raw avg=0 on a COMPLETE order re-triggered a trade-book call on
    every order-book refresh, forever."""
    clk, fake = _setup(monkeypatch, [_order("A")], [_trade("A")])
    first = dc.get_orders()
    assert first[0]["average_price"] == 168.9          # merged from the trade book
    assert fake.tb == 1
    for _ in range(20):                                # 20 further refreshes (30 s each)
        clk.advance(31)
        res = dc.get_orders()
        assert res[0]["average_price"] == 168.9        # served from the memo
        assert res[0]["fills"] and res[0]["fills"][0]["fill_price"] == 168.9
    assert fake.ol == 21
    assert fake.tb == 1, f"trade book refetched {fake.tb} times for a resolved fill"


def test_idle_hour_costs_only_the_order_book(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("A")], [_trade("A")])
    for _ in range(0, 3600, 4):                        # order_sync cadence
        dc.get_orders()
        clk.advance(4)
    assert fake.tb == 1
    assert fake.ol <= 125                               # 30 s idle TTL -> ~120/hour


def test_new_fill_is_still_picked_up_quickly(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("A")], [_trade("A")])
    dc.get_orders()
    fake.orders.append(_order("B"))
    fake.trades.append(_trade("B", px=170.0, qty=591))
    dc.invalidate_orders_cache("test")                  # what an order write does
    res = {o["order_id"]: o for o in dc.get_orders()}
    assert res["B"]["average_price"] == 170.0
    assert res["A"]["average_price"] == 168.9
    assert fake.tb == 2


def test_unresolvable_fill_backs_off_instead_of_polling_forever(monkeypatch):
    """A COMPLETE order the trade book never reports must not pin the 5 s TTL."""
    clk, fake = _setup(monkeypatch, [_order("GHOST")], [])    # empty trade book
    for _ in range(60):
        dc.get_orders()
        clk.advance(6)                                  # past the 5 s active ttl
    assert fake.tb <= dhan_orders._FILLS_QUICK_TRIES + 2, fake.tb
    # after the quick tries the retry interval is 300 s -> one more attempt
    clk.advance(dhan_orders._FILLS_RETRY_S + 1)
    before = fake.tb
    dc.get_orders(); clk.advance(6); dc.get_orders()
    assert fake.tb == before + 1


def test_part_traded_order_is_not_memoised(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("P", status="PART_TRADED")],
                       [_trade("P", qty=100)])
    for _ in range(3):
        dc.get_orders(); clk.advance(6)
    assert "P" not in dhan_orders._fills_memo
    assert fake.tb >= 3                                 # still polled: fills can grow


def test_offhours_idle_ttl_is_long_and_capped_when_market_opens(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("A", avg=168.9)], [], market_open=False)
    dc.get_orders()
    assert dc._orders_cache["ttl"] == dhan_orders._ORDERS_TTL_OFFHOURS
    clk.advance(120); dc.get_orders()
    assert fake.ol == 1                                 # still cached off-hours
    monkeypatch.setattr(dhan_orders, "_market_open_safe", lambda: True)
    clk.advance(5);   dc.get_orders()                   # cache is 125 s old; market now open
    assert fake.ol == 2, "a long off-hours TTL must not outlive the market open"


def test_live_order_keeps_the_fast_ttl_even_off_hours(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("L", status="PENDING")], [], market_open=False)
    dc.get_orders()
    assert dc._orders_cache["ttl"] == dhan_orders._ORDERS_TTL_ACTIVE


def test_memo_is_pruned_when_the_book_rolls_over(monkeypatch):
    clk, fake = _setup(monkeypatch, [_order("A")], [_trade("A")])
    dc.get_orders()
    assert "A" in dhan_orders._fills_memo
    fake.orders.clear(); fake.trades.clear()            # new trading day, empty book
    clk.advance(31)
    dc.get_orders()
    assert not dhan_orders._fills_memo
