"""
test_batch2_fixes_20261006.py — regression tests for the 2026-10-06 batch-2
fixes (docs/audits/Fix_Plan_2026-10-06b.md): S1, H5, H6, H7, H8, H9.
"""
import asyncio
import os
import sys
import time
import types
from unittest.mock import AsyncMock, MagicMock

_kc_stub = types.ModuleType("kiteconnect")
_kc_stub.KiteConnect = MagicMock
_kc_stub.KiteTicker = MagicMock
sys.modules.setdefault("kiteconnect", _kc_stub)

import httpx
import pytest

import app_state
import synthetic_engine
from conftest import make_trade
from database import (
    get_trade_by_id, get_orders_for_trade, transition_trade_status,
    update_trade_exits, create_order_record, update_order_status,
    create_iceberg, get_iceberg_by_id, update_iceberg_status,
)


# ── helpers ───────────────────────────────────────────────────────────────────

def _quiet(monkeypatch):
    import telegram_alerts
    import loops.order_sync as osync
    import tif_runner
    import iceberg_executor
    for mod in (synthetic_engine, osync, tif_runner, iceberg_executor):
        monkeypatch.setattr(mod, "broadcast", AsyncMock(), raising=False)
        monkeypatch.setattr(mod, "broadcast_log", AsyncMock(), raising=False)
    monkeypatch.setattr(telegram_alerts, "send", AsyncMock(return_value=True))
    # monkeypatched so the started limiter (bound to THIS test's loop) is
    # restored afterwards — a leaked one hangs later tests on another loop.
    _rl = app_state.TokenBucketQueue(rate=100.0, burst=1)
    monkeypatch.setattr(app_state, "rate_limiter", _rl)
    _rl._start()


def _broker(monkeypatch):
    m = MagicMock()
    m.place_exit_order = AsyncMock(return_value="EXIT1")
    m.place_entry_order = AsyncMock(return_value="ADD1")
    m.cancel_order = AsyncMock(return_value=True)
    m.modify_to_market = AsyncMock(return_value="NEW1")
    m.get_orders = MagicMock(return_value=[])
    monkeypatch.setattr(app_state, "broker_registry", {"zerodha": m})
    monkeypatch.setattr(app_state, "active_broker_name", "zerodha")
    monkeypatch.setattr(app_state, "broker", m)
    return m


def _iceberg(trade, total=10, filled=4, status="ACTIVE", child=None):
    ig = create_iceberg(tradingsymbol=trade.tradingsymbol, exchange="NSE", product="CNC",
                        direction="BUY", total_quantity=total, chunk_size=2,
                        order_type="MARKET", instrument_token=738561, trade_id=trade.id)
    from database import get_db
    from db_models import IcebergOrder
    with get_db() as db:
        row = db.query(IcebergOrder).filter(IcebergOrder.id == ig.id).first()
        row.quantity_filled = filled
        row.status = status
        row.current_kite_order_id = child
    return get_iceberg_by_id(ig.id)


# ═════════════════════════════════════════════════════════════════════════════
# S1 — routers/system.py HTTPException
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_system_error_paths_return_4xx_not_500():
    from fastapi import FastAPI
    from routers import system as system_router
    app = FastAPI()
    app.include_router(system_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/debug/fix-dhan-token/999999?security_id=1")
        assert r.status_code == 404, r.text


# ═════════════════════════════════════════════════════════════════════════════
# H5 — iceberg-aware exits
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_force_exit_mid_iceberg_sells_only_filled_and_cancels_iceberg(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    ig = _iceberg(t, total=10, filled=4, child="CHILD1")
    res = await synthetic_engine.execute_manual_exit(t.id)
    assert "kite_order_id" in res, res
    assert b.place_exit_order.call_args.kwargs["quantity"] == 4
    b.cancel_order.assert_any_call("CHILD1")
    assert get_iceberg_by_id(ig.id).status == "CANCELLED"


@pytest.mark.asyncio
async def test_force_exit_mid_iceberg_with_zero_fills_places_no_order(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    _iceberg(t, total=10, filled=0)
    res = await synthetic_engine.execute_manual_exit(t.id)
    assert res.get("status") == "closed_no_fill"
    b.place_exit_order.assert_not_called()
    assert get_trade_by_id(t.id).status == "MANUALLY_EXITED"


@pytest.mark.asyncio
async def test_sl_exit_with_paused_iceberg_exits_only_filled(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    ig = _iceberg(t, total=10, filled=6, status="PAUSED")
    await synthetic_engine._fire_exit(get_trade_by_id(t.id), 440.0, "SL_TRIGGERED", "SELL")
    assert b.place_exit_order.call_args.kwargs["quantity"] == 6
    assert get_iceberg_by_id(ig.id).status == "CANCELLED"
    assert get_trade_by_id(t.id).quantity == 6


@pytest.mark.asyncio
async def test_chunk_placer_refuses_closed_trade(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    import iceberg_executor
    t = make_trade(status="MONITORING", quantity=10)
    ig = _iceberg(t, total=10, filled=2)
    transition_trade_status(t.id, "MANUALLY_EXITED")
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    await iceberg_executor._fire_next_chunk(get_iceberg_by_id(ig.id))
    b.place_entry_order.assert_not_called()
    assert get_iceberg_by_id(ig.id).status == "CANCELLED"


@pytest.mark.asyncio
async def test_resume_refused_on_closed_trade(monkeypatch):
    from fastapi import FastAPI
    from routers import holdings as holdings_router
    monkeypatch.setattr(holdings_router, "broadcast", AsyncMock(), raising=False)
    t = make_trade(status="MONITORING", quantity=10)
    ig = _iceberg(t, total=10, filled=2, status="PAUSED")
    transition_trade_status(t.id, "MANUALLY_EXITED")
    app = FastAPI()
    app.include_router(holdings_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/api/iceberg/{ig.id}/resume")
    assert r.status_code == 409, r.text
    assert get_iceberg_by_id(ig.id).status == "PAUSED"


# ═════════════════════════════════════════════════════════════════════════════
# H6 — add-to-position risk gates + reversal
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_partial_buy_blocked_by_breaker_and_caps(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    import config
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    app_state.latest_ticks[738561] = 100.0

    monkeypatch.setattr(app_state, "circuit_breaker_tripped", True)
    r = await synthetic_engine.execute_partial_buy(t.id, 5)
    assert "error" in r and "Circuit breaker" in r["error"]

    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    monkeypatch.setattr(config.settings, "MAX_ORDER_QUANTITY", 3, raising=False)
    r = await synthetic_engine.execute_partial_buy(t.id, 5)
    assert "MAX_ORDER_QUANTITY" in r["error"]

    monkeypatch.setattr(config.settings, "MAX_ORDER_QUANTITY", 0, raising=False)
    monkeypatch.setattr(config.settings, "MAX_ORDER_VALUE", 400.0, raising=False)
    r = await synthetic_engine.execute_partial_buy(t.id, 5)     # 5 × 100 = 500
    assert "MAX_ORDER_VALUE" in r["error"]
    b.place_entry_order.assert_not_called()
    assert get_trade_by_id(t.id).quantity == 10


@pytest.mark.asyncio
async def test_partial_buy_endpoint_returns_403_when_breaker_tripped(monkeypatch):
    from fastapi import FastAPI
    from routers import trades as trades_router
    t = make_trade(status="MONITORING", quantity=10)
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", True)
    app = FastAPI()
    app.include_router(trades_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/api/trade/{t.id}/partial-buy", json={"quantity": 5})
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_rejected_add_restores_quantity_and_average(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    from test_lifecycle_fixes_20261006 import _one_sync_cycle, _kite_row
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    app_state.latest_ticks[738561] = 130.0
    r = await synthetic_engine.execute_partial_buy(t.id, 5)
    assert r.get("kite_order_id") == "ADD1"
    tr = get_trade_by_id(t.id)
    assert tr.quantity == 15 and tr.entry_price == 110.0          # (10×100 + 5×130)/15

    await _one_sync_cycle(monkeypatch, [_kite_row("ADD1", "REJECTED", msg="margin")])
    tr = get_trade_by_id(t.id)
    assert tr.quantity == 10
    assert tr.entry_price == 100.0


# ═════════════════════════════════════════════════════════════════════════════
# H7 — TIF
# ═════════════════════════════════════════════════════════════════════════════

def _entry_order(trade, kid="LIM1"):
    oid = create_order_record(trade_id=trade.id, order_type="ENTRY", direction="BUY",
                              quantity=trade.quantity, order_variety="regular",
                              kite_order_id=kid)
    return oid


@pytest.mark.asyncio
async def test_tif_cancel_that_fails_because_filled_does_not_stamp_cancelled(monkeypatch):
    _quiet(monkeypatch)
    b = _broker(monkeypatch)
    import tif_runner
    t = make_trade(status="ORDER_PLACED", quantity=10)
    oid = _entry_order(t)
    b.cancel_order = AsyncMock(return_value=False)
    monkeypatch.setattr(tif_runner, "resolve_pending_for_tif",
                        AsyncMock(return_value=(0, {"status": "COMPLETE"})))
    monkeypatch.setattr(tif_runner, "mark_tif_executed", lambda *_: None)
    await tif_runner.run_tif_job(1, oid, "CANCEL")
    o = [x for x in get_orders_for_trade(t.id) if x.id == oid][0]
    assert o.status == "PENDING"            # order sync will see COMPLETE → MONITORING
    assert get_trade_by_id(t.id).status == "ORDER_PLACED"


@pytest.mark.asyncio
async def test_tif_cancel_success_lets_order_sync_close_the_trade(monkeypatch):
    _quiet(monkeypatch)
    _broker(monkeypatch)
    import tif_runner
    from test_lifecycle_fixes_20261006 import _one_sync_cycle, _kite_row
    t = make_trade(status="ORDER_PLACED", quantity=10)
    oid = _entry_order(t, "LIM2")
    monkeypatch.setattr(tif_runner, "mark_tif_executed", lambda *_: None)
    await tif_runner.run_tif_job(2, oid, "CANCEL")
    await _one_sync_cycle(monkeypatch, [_kite_row("LIM2", "CANCELLED")])
    assert get_trade_by_id(t.id).status == "CANCELLED"


@pytest.mark.asyncio
async def test_tif_convert_persists_new_id_even_if_later_step_fails(monkeypatch):
    _quiet(monkeypatch)
    _broker(monkeypatch)
    import tif_runner
    t = make_trade(status="ORDER_PLACED", quantity=10)
    oid = _entry_order(t, "LIM3")
    monkeypatch.setattr(tif_runner, "mark_tif_executed", lambda *_: None)
    monkeypatch.setattr(tif_runner, "resolve_pending_for_tif",
                        AsyncMock(return_value=(10, {"status": "OPEN"})))
    monkeypatch.setattr(tif_runner, "broadcast_log", AsyncMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        await tif_runner.run_tif_job(3, oid, "CONVERT_TO_MARKET")
    o = [x for x in get_orders_for_trade(t.id) if x.id == oid][0]
    assert o.kite_order_id == "NEW1"


# ═════════════════════════════════════════════════════════════════════════════
# H8 — webhook
# ═════════════════════════════════════════════════════════════════════════════

TOKEN = "batch2-secret"


@pytest.fixture
def _wh(monkeypatch):
    from config import settings
    from routers import webhook as wh
    monkeypatch.setattr(settings, "WEBHOOK_SECRET", TOKEN, raising=False)
    monkeypatch.setattr(settings, "WEBHOOK_RATE_LIMIT", 30, raising=False)
    monkeypatch.setattr(settings, "WEBHOOK_IDEMPOTENCY_TTL_SECS", 30, raising=False)
    monkeypatch.setattr(settings, "WEBHOOK_ALLOW_BODY_SECRET", False, raising=False)
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    monkeypatch.setattr(wh, "broadcast_log", AsyncMock(), raising=False)
    wh._webhook_attempts.clear()
    wh._webhook_seen.clear()
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(wh.router)
    yield wh, app
    wh._webhook_attempts.clear()
    wh._webhook_seen.clear()


_SIG = {"symbol": "COALINDIA", "direction": "BUY", "quantity": 2, "broker": "zerodha"}


@pytest.mark.asyncio
async def test_concurrent_duplicate_places_exactly_one_order(_wh, monkeypatch):
    wh, app = _wh
    import routers.trades as tr
    calls = {"n": 0}

    async def slow_execute(req):
        calls["n"] += 1
        await asyncio.sleep(0.2)
        return {"id": 1, "trade_ref": "T1"}
    monkeypatch.setattr(tr, "execute_trade", slow_execute)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        h = {"X-Webhook-Token": TOKEN}
        r1, r2 = await asyncio.gather(c.post("/api/webhook/signal", json=_SIG, headers=h),
                                      c.post("/api/webhook/signal", json=_SIG, headers=h))
    assert calls["n"] == 1
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]


@pytest.mark.asyncio
async def test_failed_signal_is_not_retried_within_ttl(_wh, monkeypatch):
    wh, app = _wh
    import routers.trades as tr
    ex = AsyncMock(side_effect=RuntimeError("broker timeout"))
    monkeypatch.setattr(tr, "execute_trade", ex)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        h = {"X-Webhook-Token": TOKEN}
        r1 = await c.post("/api/webhook/signal", json=_SIG, headers=h)
        r2 = await c.post("/api/webhook/signal", json=_SIG, headers=h)
    assert r1.status_code == 500 and r2.status_code == 409
    assert ex.await_count == 1


@pytest.mark.asyncio
async def test_validation_failure_releases_the_claim(_wh):
    wh, app = _wh
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/webhook/signal", json={"symbol": ""},
                         headers={"X-Webhook-Token": TOKEN})
    assert r.status_code == 400
    assert wh._webhook_seen == {}


@pytest.mark.asyncio
async def test_bad_tokens_count_against_rate_limit(_wh, monkeypatch):
    wh, app = _wh
    from config import settings
    monkeypatch.setattr(settings, "WEBHOOK_RATE_LIMIT", 3, raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        codes = [(await c.post("/api/webhook/signal", json=_SIG,
                               headers={"X-Webhook-Token": "wrong"})).status_code for _ in range(5)]
    assert codes[:3] == [403, 403, 403]
    assert codes[3:] == [429, 429]


@pytest.mark.asyncio
async def test_body_secret_only_when_enabled(_wh, monkeypatch):
    wh, app = _wh
    from config import settings
    import routers.trades as tr
    monkeypatch.setattr(tr, "execute_trade", AsyncMock(return_value={"id": 1, "trade_ref": "T"}))
    body = {**_SIG, "secret": TOKEN}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/webhook/signal", json=body)
        assert r.status_code == 403
        monkeypatch.setattr(settings, "WEBHOOK_ALLOW_BODY_SECRET", True, raising=False)
        r = await c.post("/api/webhook/signal", json={**body, "note": "x"})
        assert r.status_code == 200, r.text


# ═════════════════════════════════════════════════════════════════════════════
# H9 — shared Dhan lock
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def _store(tmp_path, monkeypatch):
    import dhan_token_store as s
    monkeypatch.setattr(s, "STORE_PATH", str(tmp_path / "token.json"))
    monkeypatch.setattr(s, "LOCK_PATH", str(tmp_path / "token.json.lock"))
    yield s
    s.release()


def test_release_never_deletes_a_foreign_lock(_store):
    s = _store
    assert s.acquire(1.0) is True
    with open(s.LOCK_PATH, "w") as fh:            # peer took it over
        fh.write("999 othernonce 1")
    s.release()
    assert os.path.exists(s.LOCK_PATH)


def test_old_format_peer_lock_is_never_ours(_store):
    s = _store
    with open(s.LOCK_PATH, "w") as fh:
        fh.write("999 1700000000")
    s.release()                                    # nothing held
    assert os.path.exists(s.LOCK_PATH)


def test_heartbeat_keeps_lock_fresh(_store, monkeypatch):
    s = _store
    monkeypatch.setattr(s, "LOCK_HEARTBEAT_S", 0.05)
    assert s.acquire(1.0) is True
    os.utime(s.LOCK_PATH, (time.time() - 100, time.time() - 100))   # pretend it aged
    time.sleep(0.3)
    assert time.time() - os.path.getmtime(s.LOCK_PATH) < 5
    s.release()
    assert not os.path.exists(s.LOCK_PATH)


def test_unheartbeated_stale_lock_is_still_broken(_store):
    s = _store
    with open(s.LOCK_PATH, "w") as fh:
        fh.write("999 deadnonce 1")
    os.utime(s.LOCK_PATH, (time.time() - 100, time.time() - 100))
    assert s.acquire(1.0) is True


def test_contended_acquire_waits_then_fails_open(_store):
    s = _store
    with open(s.LOCK_PATH, "w") as fh:
        fh.write("999 livenonce 1")             # fresh mtime → live holder
    t0 = time.monotonic()
    assert s.acquire(0.3) is False
    assert time.monotonic() - t0 >= 0.29
    assert s.LOCK_TIMEOUT_S >= 60


def test_kite_auth_calls_acquire_off_the_event_loop():
    import inspect
    from routers import auth as auth_router
    src = inspect.getsource(auth_router)
    assert "asyncio.to_thread(_store.acquire)" in src
    assert "_store.lock(" not in src.replace("# [2026-08-19] Was `with _store.lock() as _held:`", "")
