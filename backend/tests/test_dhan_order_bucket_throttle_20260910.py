"""
Regression tests — 2026-09-10 order-bucket quota-aware throttle.

Background: the shared Dhan 'order' REST bucket (orders + trade book --
1000/hour, 7000/day, account-wide across Kite Terminal, a sibling app and AlgoTest)
breached its DAILY ceiling two days running -- 153.9% on 2026-09-08, 153.8%
on 2026-09-09 -- and was already at 86.2% of the day's cap by mid-morning on
09-10. Re-reading loops/order_sync.py and iceberg_executor.py line by line
found no bug: both are correctly gated on real pending/active state. The
actual driver is legitimate, uncapped polling volume: iceberg_executor.py
polls the ENTIRE Dhan order book every 3s for as long as any iceberg is
active, and order_sync.py's fill-price backfill sweep does a SECOND
get_orders() call every 4s cycle whenever any recently-completed order is
still missing its fill_price. Individually reasonable; shared three ways
against one 7000/day ceiling, not sustainable.

Deliberately NOT throttled: order_sync.py's PRIMARY pending-order sync (the
one that drives trade.status ORDER_PLACED -> MONITORING). That is
execution-critical and must never be delayed by a shared-quota squeeze.

The fix, all additive:
  1. dhan_quota.order_bucket_near_cap() -- true once the order bucket is
     past 80% of either its hourly or daily ceiling.
  2. iceberg_executor.py's full-order-book poll (Dhan branch only) skips
     for one cycle when near_cap is true. Safe because _process_iceberg
     already treats a missing order_map entry as "wait" (the same as an
     order too fresh to be in today's book yet) -- never a false
     cancel/reject.
  3. order_sync.py's fill-price backfill sweep (Dhan branch only) skips for
     one cycle when near_cap is true. Safe because a still-missing
     fill_price is already handled as "will retry next cycle" -- this is a
     cosmetic value, not trade state.
"""
import asyncio
import datetime

import pytest

import app_state
import dhan_client
import dhan_quota
import iceberg_executor
from loops import order_sync
from conftest import make_trade, make_order
from database import get_db, Order
from db_iceberg import create_iceberg


# ── dhan_quota.order_bucket_near_cap() ──────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_quota():
    saved_minutes = {k: dict(v) for k, v in dhan_quota._quota_minutes.items()}
    dhan_quota._quota_minutes.clear()
    yield
    dhan_quota._quota_minutes.clear()
    dhan_quota._quota_minutes.update(saved_minutes)


def _seed_order_bucket(hour_count: int = 0, day_count: int = 0):
    """Seed _quota_minutes['order'] so quota_used('order','hour') == hour_count
    and quota_used('order','day') == hour_count + day_count (day_count is
    additional volume outside the trailing hour but inside the trailing day)."""
    import time
    now_minute = int(time.time() // 60)
    mins = dhan_quota._quota_minutes.setdefault("order", {})
    if hour_count:
        mins[now_minute] = hour_count
    if day_count:
        # 200 minutes ago: outside the 60-minute hour window, inside the
        # 1440-minute day window.
        mins[now_minute - 200] = day_count


class TestOrderBucketNearCap:
    def test_false_when_well_under_both_ceilings(self):
        _seed_order_bucket(hour_count=100, day_count=500)
        assert dhan_quota.order_bucket_near_cap() is False

    def test_true_at_exactly_80_percent_of_hourly_ceiling(self):
        limit = dhan_quota._QUOTA_LIMITS["order"]["hour"]
        _seed_order_bucket(hour_count=int(limit * 0.80))
        assert dhan_quota.order_bucket_near_cap() is True

    def test_false_just_under_80_percent_of_hourly_ceiling(self):
        limit = dhan_quota._QUOTA_LIMITS["order"]["hour"]
        _seed_order_bucket(hour_count=int(limit * 0.80) - 1, day_count=0)
        assert dhan_quota.order_bucket_near_cap() is False

    def test_true_at_80_percent_of_daily_ceiling_even_with_low_hourly_usage(self):
        """Reproduces the actual 09-08/09-09 shape: no single hour looked
        alarming, but the cumulative day total was already past the
        threshold."""
        day_limit = dhan_quota._QUOTA_LIMITS["order"]["day"]
        _seed_order_bucket(hour_count=50, day_count=int(day_limit * 0.80) - 50)
        assert dhan_quota.order_bucket_near_cap() is True

    def test_false_just_under_80_percent_of_daily_ceiling(self):
        day_limit = dhan_quota._QUOTA_LIMITS["order"]["day"]
        _seed_order_bucket(hour_count=50, day_count=int(day_limit * 0.80) - 51)
        assert dhan_quota.order_bucket_near_cap() is False

    def test_other_buckets_do_not_affect_the_order_bucket_check(self):
        """A busy 'data' bucket (marketfeed/charts) must never trip the
        order-bucket throttle -- the buckets are independent."""
        import time
        now_minute = int(time.time() // 60)
        dhan_quota._quota_minutes.setdefault("data", {})[now_minute] = 999999
        _seed_order_bucket(hour_count=10, day_count=10)
        assert dhan_quota.order_bucket_near_cap() is False


# ── iceberg_executor.py: full-order-book poll throttle ──────────────────────────

class _FakeDhanBroker:
    def __init__(self):
        self.get_orders_calls = 0

    def is_connected(self):
        return True

    def get_orders(self):
        self.get_orders_calls += 1
        return []


@pytest.fixture
def _iceberg_fixture(monkeypatch):
    """One ACTIVE iceberg tied to a 'dhan' trade, and a fake dhan broker
    registered so run_iceberg_loop() has a reason to fetch the Dhan order
    book at all."""
    trade = make_trade(broker="dhan", status="MONITORING")
    iceberg = create_iceberg(
        tradingsymbol=trade.tradingsymbol, exchange="NSE", product="MIS",
        direction="BUY", total_quantity=100, chunk_size=20,
        order_type="LIMIT", price=100.0, trade_id=trade.id,
    )
    fake_broker = _FakeDhanBroker()
    saved_registry = dict(app_state.broker_registry)
    app_state.broker_registry["dhan"] = fake_broker

    async def _fast_sleep_then_cancel(_secs):
        _fast_sleep_then_cancel.calls += 1
        if _fast_sleep_then_cancel.calls >= 2:
            raise asyncio.CancelledError()
    _fast_sleep_then_cancel.calls = 0
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep_then_cancel)

    yield fake_broker, iceberg

    app_state.broker_registry.clear()
    app_state.broker_registry.update(saved_registry)


async def _run_one_iceberg_cycle():
    try:
        await iceberg_executor.run_iceberg_loop()
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_iceberg_poll_skipped_when_order_bucket_near_cap(monkeypatch, _iceberg_fixture):
    fake_broker, _ = _iceberg_fixture
    monkeypatch.setattr(dhan_quota, "order_bucket_near_cap", lambda: True)

    await _run_one_iceberg_cycle()

    assert fake_broker.get_orders_calls == 0, (
        "must skip the full-order-book poll entirely when the order bucket "
        "is already near its cap"
    )


@pytest.mark.asyncio
async def test_iceberg_poll_runs_normally_when_order_bucket_has_headroom(monkeypatch, _iceberg_fixture):
    fake_broker, _ = _iceberg_fixture
    monkeypatch.setattr(dhan_quota, "order_bucket_near_cap", lambda: False)

    await _run_one_iceberg_cycle()

    assert fake_broker.get_orders_calls >= 1, (
        "must poll normally when the order bucket has headroom -- this "
        "fix must never slow down iceberg execution on an ordinary day"
    )


# ── order_sync.py: fill-price backfill sweep throttle ───────────────────────────

@pytest.fixture
def _backfill_fixture(monkeypatch):
    """A dhan trade with one COMPLETE order still missing its fill_price --
    exactly what get_complete_orders_missing_fill() picks up -- and no
    PENDING/OPEN orders, so the PRIMARY sync's has_dhan branch never fires
    and only the backfill sweep's own gated call is exercised.

    NOTE: get_complete_orders_missing_fill() itself has a separate,
    pre-existing bug in db_orders.py -- `cutoff = _now() - datetime.timedelta(...)`
    where _now() returns a str (db_base.py:47), not a datetime -- which
    raises TypeError on every real call and is silently swallowed by this
    sweep's own broad except. That bug is unrelated to this throttle fix
    (reported to the maintainer separately, not fixed here), so it's bypassed
    below to keep this test isolated to the new order_bucket_near_cap()
    gate -- exactly the thing this fix actually changed."""
    trade = make_trade(broker="dhan", status="MONITORING")
    order = make_order(trade.id, order_type="ENTRY", status="COMPLETE", fill_price=None,
                        kite_order_id="DHAN_BF_001")
    monkeypatch.setattr(order_sync, "get_complete_orders_missing_fill", lambda hours=24: [order])

    calls = {"n": 0}

    def _fake_get_orders():
        calls["n"] += 1
        return []
    monkeypatch.setattr(dhan_client, "get_orders", _fake_get_orders)

    saved_registry = dict(app_state.broker_registry)
    app_state.broker_registry["dhan"] = _FakeDhanBroker()

    async def _fast_sleep_then_cancel(_secs):
        _fast_sleep_then_cancel.calls += 1
        if _fast_sleep_then_cancel.calls >= 2:
            raise asyncio.CancelledError()
    _fast_sleep_then_cancel.calls = 0
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep_then_cancel)

    yield calls

    app_state.broker_registry.clear()
    app_state.broker_registry.update(saved_registry)


async def _run_one_order_sync_cycle():
    try:
        await order_sync._order_status_sync_loop()
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_backfill_sweep_skipped_when_order_bucket_near_cap(monkeypatch, _backfill_fixture):
    monkeypatch.setattr(dhan_quota, "order_bucket_near_cap", lambda: True)

    await _run_one_order_sync_cycle()

    assert _backfill_fixture["n"] == 0, (
        "must skip the fill-backfill sweep's Dhan call when the order "
        "bucket is already near its cap -- the missing fill_price is "
        "cosmetic and will retry next cycle"
    )


@pytest.mark.asyncio
async def test_backfill_sweep_runs_normally_when_order_bucket_has_headroom(monkeypatch, _backfill_fixture):
    monkeypatch.setattr(dhan_quota, "order_bucket_near_cap", lambda: False)

    await _run_one_order_sync_cycle()

    assert _backfill_fixture["n"] >= 1, (
        "must run normally when the order bucket has headroom"
    )
