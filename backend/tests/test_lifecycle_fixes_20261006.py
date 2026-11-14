"""
test_lifecycle_fixes_20261006.py — regression tests for the 2026-10-06 fix batch
(audit 2026-10-05 C1, C2, H1, H2, H3, H4). See docs/audits/Fix_Plan_2026-10-06.md.

  C1  PARTIAL_EXIT is a first-class open state: its remaining quantity has live
      SL/Target, it can close via SL/Target, and a rejected partial exit gives
      its quantity back.
  C2  An exit is not done until it fills: REJECTED/CANCELLED exits re-arm the
      trade (capped), unfilled exits are chased in place, exit prices are
      rounded away from the market onto the instrument tick.
  H1  Day P&L is derived from FILLED exit orders, keyed by IST date, and rolls
      over (clearing a tripped breaker) at the IST date change.
  H2  No process-wide TLS-verification override.
  H3  A LIMIT with no trigger places a real broker LIMIT at its limit price;
      a LIMIT with no price at all is rejected (422).
  H4  UI logout does not touch the Zerodha session.
"""
import asyncio
import datetime
import ssl
from unittest.mock import AsyncMock, MagicMock

import pytest

import app_state
import synthetic_engine
from conftest import make_trade, make_order
from database import (
    get_trade_by_id,
    get_orders_for_trade,
    get_cached_active_trades,
    invalidate_trade_cache,
    transition_trade_status,
    update_trade_exits,
    update_order_status,
    create_order_record,
    record_exit,
    find_recent_exit,
    compute_day_realized_pnl,
)


# ── shared helpers ────────────────────────────────────────────────────────────

class _Stop(BaseException):
    """Breaks the order-sync while-True loop after one cycle."""


def _quiet(monkeypatch):
    """Silence broadcasts / Telegram and give the engine a real rate limiter."""
    import broadcaster
    import telegram_alerts
    import loops.order_sync as osync
    for mod in (synthetic_engine, osync):
        monkeypatch.setattr(mod, "broadcast", AsyncMock(), raising=False)
        monkeypatch.setattr(mod, "broadcast_log", AsyncMock(), raising=False)
    monkeypatch.setattr(telegram_alerts, "send", AsyncMock(return_value=True))
    monkeypatch.setattr(telegram_alerts, "alert_order_rejected", AsyncMock(return_value=True))
    monkeypatch.setattr(telegram_alerts, "alert_sl_hit", AsyncMock(return_value=True))
    monkeypatch.setattr(telegram_alerts, "alert_target_hit", AsyncMock(return_value=True))
    monkeypatch.setattr(broadcaster, "broadcast", AsyncMock(), raising=False)
    # monkeypatched so the started limiter (bound to THIS test's loop) is
    # restored afterwards — a leaked one hangs later tests on another loop.
    _rl = app_state.TokenBucketQueue(rate=100.0, burst=1)
    monkeypatch.setattr(app_state, "rate_limiter", _rl)
    _rl._start()
    synthetic_engine._exit_rearm_counts.clear()
    synthetic_engine._exit_chase_state.clear()


def _mock_zerodha(monkeypatch):
    mock = MagicMock()
    mock.place_exit_order = AsyncMock(return_value="EXIT_OID_1")
    mock.modify_order = AsyncMock(return_value="EXIT_OID_1")
    mock.cancel_order = AsyncMock(return_value=True)
    mock.get_orders = MagicMock(return_value=[])
    monkeypatch.setattr(app_state, "broker_registry", {"zerodha": mock})
    monkeypatch.setattr(app_state, "active_broker_name", "zerodha")
    monkeypatch.setattr(app_state, "broker", mock)
    return mock


async def _one_sync_cycle(monkeypatch, kite_rows):
    """Run exactly one iteration of the real order-sync loop against `kite_rows`."""
    import kite_client
    import loops.order_sync as osync
    monkeypatch.setattr(kite_client, "get_orders", lambda: kite_rows)
    real_sleep = asyncio.sleep
    state = {"n": 0}

    async def fake_sleep(s, *a, **k):
        if s == 4:
            state["n"] += 1
            if state["n"] > 1:
                raise _Stop()
            return None
        return await real_sleep(0)

    monkeypatch.setattr(osync.asyncio, "sleep", fake_sleep)
    try:
        await osync._order_status_sync_loop()
    except _Stop:
        pass
    finally:
        monkeypatch.setattr(osync.asyncio, "sleep", real_sleep)


def _kite_row(oid, status, avg=0.0, filled=0, msg=""):
    return {"order_id": oid, "status": status, "average_price": avg,
            "filled_quantity": filled, "status_message": msg}


def _exit_order(trade_id, order_type, qty, kite_id, direction="SELL", placed_at=None):
    oid = create_order_record(trade_id=trade_id, order_type=order_type, direction=direction,
                              quantity=qty, order_variety="regular", kite_order_id=kite_id)
    if placed_at:
        from database import get_db, Order
        with get_db() as db:
            db.query(Order).filter(Order.id == oid).first().placed_at = placed_at
    return oid


# ═════════════════════════════════════════════════════════════════════════════
# C1 — PARTIAL_EXIT
# ═════════════════════════════════════════════════════════════════════════════

def test_partial_exit_trade_is_in_tick_cache():
    t = make_trade(status="MONITORING", quantity=10)
    transition_trade_status(t.id, "PARTIAL_EXIT")
    invalidate_trade_cache()
    assert t.id in {x.id for x in get_cached_active_trades()}


def test_partial_exit_can_close_via_sl_and_target():
    for reason in ("SL_TRIGGERED", "TARGET_TRIGGERED"):
        t = make_trade(status="MONITORING", quantity=10)
        transition_trade_status(t.id, "PARTIAL_EXIT")
        transition_trade_status(t.id, reason)           # used to raise
        assert get_trade_by_id(t.id).status == reason


@pytest.mark.asyncio
async def test_tick_through_sl_fires_exit_for_remaining_qty_on_partial_exit(monkeypatch):
    _quiet(monkeypatch)
    broker = _mock_zerodha(monkeypatch)
    monkeypatch.setattr(synthetic_engine, "_is_market_open", lambda: True)
    t = make_trade(status="MONITORING", quantity=10, entry_price=452.80, sl_price=443.0)
    transition_trade_status(t.id, "PARTIAL_EXIT")
    update_trade_exits(t.id, quantity=6)
    invalidate_trade_cache()

    await synthetic_engine._process_tick({"instrument_token": 738561, "last_price": 440.0})

    broker.place_exit_order.assert_called_once()
    kw = broker.place_exit_order.call_args.kwargs
    assert kw["quantity"] == 6
    assert kw["transaction_type"] == "SELL"
    assert kw["tick_size"] == 0.05
    assert get_trade_by_id(t.id).status == "SL_TRIGGERED"
    assert not synthetic_engine._bookkeeping_guard_active(t.id)


@pytest.mark.asyncio
async def test_rejected_partial_exit_restores_quantity(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    # what execute_manual_exit leaves behind after placing a 4-share partial exit
    _exit_order(t.id, "PARTIAL_EXIT", 4, "PX1")
    transition_trade_status(t.id, "PARTIAL_EXIT")
    update_trade_exits(t.id, quantity=6)

    await _one_sync_cycle(monkeypatch, [_kite_row("PX1", "REJECTED", msg="RMS: margin")])

    assert get_trade_by_id(t.id).quantity == 10


# ═════════════════════════════════════════════════════════════════════════════
# C2 — exit supervisor
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_rejected_sl_exit_rearms_trade_and_voids_exit_registry(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    _exit_order(t.id, "EXIT_SL", 10, "SL1")
    transition_trade_status(t.id, "SL_TRIGGERED")
    record_exit(tradingsymbol=t.tradingsymbol, broker="zerodha", product="CNC",
                quantity=10, source="SL_TRIGGERED", trade_id=t.id)
    assert find_recent_exit(t.tradingsymbol, "zerodha") is not None

    await _one_sync_cycle(monkeypatch, [_kite_row("SL1", "REJECTED", msg="price out of band")])

    tr = get_trade_by_id(t.id)
    assert tr.status == "MONITORING"
    assert tr.quantity == 10
    assert find_recent_exit(t.tradingsymbol, "zerodha") is None
    invalidate_trade_cache()
    assert t.id in {x.id for x in get_cached_active_trades()}


@pytest.mark.asyncio
async def test_cancelled_exit_after_partial_fill_rearms_remainder(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    t = make_trade(status="MONITORING", quantity=10)
    _exit_order(t.id, "EXIT_SL", 10, "SL2")
    transition_trade_status(t.id, "SL_TRIGGERED")

    await _one_sync_cycle(monkeypatch, [_kite_row("SL2", "CANCELLED", filled=7)])

    tr = get_trade_by_id(t.id)
    assert tr.status == "PARTIAL_EXIT"
    assert tr.quantity == 3


@pytest.mark.asyncio
async def test_rearm_cap_parks_trade_in_order_error(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    import config
    monkeypatch.setattr(config.settings, "EXIT_REARM_MAX", 1, raising=False)
    t = make_trade(status="MONITORING", quantity=10)

    first = _exit_order(t.id, "EXIT_SL", 10, "C1")
    transition_trade_status(t.id, "SL_TRIGGERED")
    r1 = await synthetic_engine.rearm_after_failed_exit(t.id, first, 10, 0, "REJECTED", "x")
    assert r1 == "MONITORING"
    update_order_status(first, "REJECTED")

    second = _exit_order(t.id, "EXIT_SL", 10, "C2")
    transition_trade_status(t.id, "SL_TRIGGERED")
    r2 = await synthetic_engine.rearm_after_failed_exit(t.id, second, 10, 0, "REJECTED", "x")
    assert r2 == "ORDER_ERROR"
    tr = get_trade_by_id(t.id)
    assert tr.status == "ORDER_ERROR"
    assert tr.quantity == 10                       # real open quantity, for the human


@pytest.mark.asyncio
async def test_no_rearm_when_another_exit_is_live_or_complete(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    for other_status in ("OPEN", "COMPLETE"):
        t = make_trade(status="MONITORING", quantity=10)
        failed = _exit_order(t.id, "EXIT_SL", 10, f"F_{other_status}")
        other = _exit_order(t.id, "EXIT_MANUAL", 10, f"O_{other_status}")
        update_order_status(other, other_status)
        transition_trade_status(t.id, "SL_TRIGGERED")
        res = await synthetic_engine.rearm_after_failed_exit(t.id, failed, 10, 0, "REJECTED", "")
        assert res is None
        assert get_trade_by_id(t.id).status == "SL_TRIGGERED"


@pytest.mark.asyncio
async def test_unfilled_exit_is_chased_in_place_with_escalating_band(monkeypatch):
    _quiet(monkeypatch)
    broker = _mock_zerodha(monkeypatch)
    import config
    monkeypatch.setattr(synthetic_engine, "_is_market_open", lambda: True)
    monkeypatch.setattr(config.settings, "MARKET_PROTECTION_PCT", 1.0, raising=False)
    monkeypatch.setattr(config.settings, "EXIT_CHASE_BAND_STEP_PCT", 1.0, raising=False)
    monkeypatch.setattr(config.settings, "EXIT_CHASE_AFTER_S", 10.0, raising=False)
    monkeypatch.setattr(config.settings, "EXIT_CHASE_MAX", 2, raising=False)
    import kite_client
    monkeypatch.setattr(kite_client, "get_quote", lambda *a: {"lower_circuit_limit": 0})
    old = (datetime.datetime.now() - datetime.timedelta(seconds=30)).isoformat(timespec="milliseconds")
    t = make_trade(status="MONITORING", quantity=10)
    oid = _exit_order(t.id, "EXIT_SL", 10, "CH1", placed_at=old)
    transition_trade_status(t.id, "SL_TRIGGERED")
    app_state.latest_ticks[738561] = 400.0
    order = [o for o in get_orders_for_trade(t.id) if o.id == oid][0]
    tr = get_trade_by_id(t.id)

    assert await synthetic_engine.chase_working_exit(order, tr, now=1000.0) is True
    assert broker.modify_order.call_args.kwargs["price"] == 396.0      # 400 × 0.99
    # too soon for another chase
    assert await synthetic_engine.chase_working_exit(order, tr, now=1005.0) is False
    assert await synthetic_engine.chase_working_exit(order, tr, now=1011.0) is True
    assert broker.modify_order.call_args.kwargs["price"] == 392.0      # 400 × 0.98
    # cap reached → alert once, no third modify
    assert await synthetic_engine.chase_working_exit(order, tr, now=1030.0) is False
    assert broker.modify_order.call_count == 2


@pytest.mark.asyncio
async def test_chase_is_not_gated_by_dhan_order_quota(monkeypatch):
    """Exit-critical: the 09-10 near-cap throttle must never block an exit chase."""
    import dhan_quota
    monkeypatch.setattr(dhan_quota, "order_bucket_near_cap", lambda *a, **k: True, raising=False)
    await test_unfilled_exit_is_chased_in_place_with_escalating_band(monkeypatch)


def test_market_protection_rounds_away_from_market_onto_tick():
    import kite_client
    import dhan_orders
    for mod in (kite_client, dhan_orders):
        # SELL rounds DOWN, BUY rounds UP, always a valid tick multiple
        assert mod._market_protection_price(6123.37, "SELL", pct=1.0, tick_size=0.5) == 6062.0
        assert mod._market_protection_price(6123.37, "BUY", pct=1.0, tick_size=0.5) == 6185.0
        assert mod._market_protection_price(101.03, "SELL", pct=1.0, tick_size=0.05) == 100.0
        assert mod._market_protection_price(101.03, "BUY", pct=1.0, tick_size=0.05) == 102.05
        # unknown tick → legacy behaviour unchanged
        assert mod._market_protection_price(100.0, "SELL", pct=1.0) == 99.0


# ═════════════════════════════════════════════════════════════════════════════
# H1 — day P&L from fills, IST rollover
# ═════════════════════════════════════════════════════════════════════════════

def _ist_today():
    from utils import ist_now
    return ist_now().date()


def test_day_pnl_counts_partial_and_final_exit_fills_and_is_idempotent():
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    p = _exit_order(t.id, "PARTIAL_EXIT", 4, "D1")
    update_order_status(p, "COMPLETE", fill_price=110.0)           # +40
    f = _exit_order(t.id, "EXIT_SL", 6, "D2")
    update_order_status(f, "COMPLETE", fill_price=95.0)            # -30
    pnl, n = compute_day_realized_pnl(_ist_today())
    assert (pnl, n) == (10.0, 2)
    assert compute_day_realized_pnl(_ist_today()) == (10.0, 2)     # no double count


def test_rejected_exit_contributes_nothing():
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    r = _exit_order(t.id, "EXIT_SL", 10, "D3")
    update_order_status(r, "REJECTED")
    assert compute_day_realized_pnl(_ist_today()) == (0.0, 0)


def test_yesterdays_fills_are_not_today(monkeypatch):
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    o = _exit_order(t.id, "EXIT_SL", 10, "D4")
    update_order_status(o, "COMPLETE", fill_price=50.0)           # -500 today
    assert compute_day_realized_pnl(_ist_today())[0] == -500.0
    assert compute_day_realized_pnl(_ist_today() - datetime.timedelta(days=1)) == (0.0, 0)


def test_ist_rollover_resets_pnl_and_clears_tripped_breaker(monkeypatch):
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    o = _exit_order(t.id, "EXIT_SL", 10, "D5")
    update_order_status(o, "COMPLETE", fill_price=0.5)            # big loss today
    monkeypatch.setattr(app_state, "circuit_breaker_limit", -100.0)
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    monkeypatch.setattr(app_state, "day_pnl_date", "")
    assert app_state.refresh_day_pnl("test") is True
    assert app_state.circuit_breaker_tripped is True

    # Next IST day: same DB, new date → P&L 0, breaker cleared automatically
    tomorrow = _ist_today() + datetime.timedelta(days=1)
    monkeypatch.setattr(app_state, "_ist_today", lambda: tomorrow)
    assert app_state.maybe_roll_day_pnl() is False
    assert app_state.day_realized_pnl == 0.0
    assert app_state.day_pnl_date == tomorrow.isoformat()
    assert app_state.circuit_breaker_tripped is False


@pytest.mark.asyncio
async def test_exit_fill_in_order_sync_books_pnl(monkeypatch):
    _quiet(monkeypatch)
    _mock_zerodha(monkeypatch)
    monkeypatch.setattr(app_state, "circuit_breaker_limit", 0.0)
    monkeypatch.setattr(app_state, "day_pnl_date", "")
    t = make_trade(status="MONITORING", quantity=10, entry_price=100.0)
    _exit_order(t.id, "EXIT_SL", 10, "D6")
    transition_trade_status(t.id, "SL_TRIGGERED")
    await _one_sync_cycle(monkeypatch, [_kite_row("D6", "COMPLETE", avg=97.0, filled=10)])
    assert app_state.day_realized_pnl == -30.0


def test_fill_backfill_query_no_longer_crashes():
    from database import get_complete_orders_missing_fill
    t = make_trade(status="MONITORING")
    make_order(t.id, order_type="ENTRY", status="COMPLETE", fill_price=None)
    rows = get_complete_orders_missing_fill(hours=24)        # used to raise TypeError
    assert any(r.trade_id == t.id for r in rows)


# ═════════════════════════════════════════════════════════════════════════════
# H2 — TLS verification
# ═════════════════════════════════════════════════════════════════════════════

def test_importing_dhan_feed_does_not_disable_tls_verification():
    import dhan_ticker_supervisor  # noqa: F401
    ctx = ssl.create_default_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert not hasattr(dhan_ticker_supervisor, "_unverified_ssl_ctx")


# ═════════════════════════════════════════════════════════════════════════════
# H3 — LIMIT price
# ═════════════════════════════════════════════════════════════════════════════

def test_limit_with_no_price_is_rejected_by_model():
    from pydantic import ValidationError
    from models import ExecuteTradeRequest
    with pytest.raises(ValidationError):
        ExecuteTradeRequest(tradingsymbol="X", quantity=1, order_type="LIMIT")
    ExecuteTradeRequest(tradingsymbol="X", quantity=1, order_type="LIMIT", broker_limit_price=10)
    ExecuteTradeRequest(tradingsymbol="X", quantity=1, order_type="LIMIT", price=10)


@pytest.mark.asyncio
async def test_limit_without_trigger_places_broker_limit_at_limit_price(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from routers import trades as trades_router
    _quiet(monkeypatch)
    monkeypatch.setattr(trades_router, "broadcast", AsyncMock(), raising=False)
    monkeypatch.setattr(trades_router, "broadcast_log", AsyncMock(), raising=False)
    mock = MagicMock()
    mock.is_connected.return_value = True
    mock.get_instrument_token.return_value = 738561
    mock.get_ltp.return_value = 1460.0
    mock.place_entry_order = AsyncMock(return_value="LIM_OID_1")
    monkeypatch.setattr(app_state, "broker_registry", {"zerodha": mock})
    monkeypatch.setattr(app_state, "active_broker_name", "zerodha")
    monkeypatch.setattr(app_state, "circuit_breaker_tripped", False)
    import kite_client
    monkeypatch.setattr(kite_client, "get_instrument_tick_size", lambda *a: 0.05)
    monkeypatch.setattr(trades_router, "is_market_open", lambda: True, raising=False)

    app = FastAPI()
    app.include_router(trades_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/trades/create", json={
            "symbol": "COALINDIA", "exchange": "NSE", "product": "CNC", "direction": "BUY",
            "order_type": "LIMIT", "trigger_price": None, "broker_limit_price": 1450.03,
            "quantity": 3, "broker": "zerodha",
        })
        assert r.status_code == 200, r.text
        kw = mock.place_entry_order.call_args.kwargs
        assert kw["order_type"] == "LIMIT"
        assert kw["price"] == 1450.05            # rounded onto the 0.05 tick

        r2 = await c.post("/api/trades/create", json={
            "symbol": "COALINDIA", "exchange": "NSE", "product": "CNC", "direction": "BUY",
            "order_type": "LIMIT", "quantity": 3, "broker": "zerodha",
        })
        assert r2.status_code == 422, r2.text


# ═════════════════════════════════════════════════════════════════════════════
# H4 — logout
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_ui_logout_leaves_zerodha_session_alone(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from routers import auth as auth_router
    cleared = MagicMock()
    monkeypatch.setattr(auth_router, "_clear_kite_session", cleared)
    bc = AsyncMock()
    monkeypatch.setattr(auth_router, "broadcast", bc)
    app = FastAPI()
    app.include_router(auth_router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/auth/logout")
        assert r.status_code == 200
        r = await c.get("/logout", follow_redirects=False)
        assert r.status_code in (302, 307)
    cleared.assert_not_called()
    bc.assert_not_called()                       # no AUTH_LOGOUT to other devices


@pytest.mark.asyncio
async def test_user_limit_exit_is_never_chased(monkeypatch):
    _quiet(monkeypatch)
    broker = _mock_zerodha(monkeypatch)
    monkeypatch.setattr(synthetic_engine, "_is_market_open", lambda: True)
    old = (datetime.datetime.now() - datetime.timedelta(seconds=60)).isoformat(timespec="milliseconds")
    t = make_trade(status="MONITORING", quantity=10)
    oid = create_order_record(trade_id=t.id, order_type="EXIT_MANUAL", direction="SELL",
                              quantity=10, order_variety="regular", price=470.0,
                              kite_order_id="ULIM1")
    from database import get_db, Order
    with get_db() as db:
        db.query(Order).filter(Order.id == oid).first().placed_at = old
    transition_trade_status(t.id, "MANUALLY_EXITED")
    app_state.latest_ticks[738561] = 400.0
    order = [o for o in get_orders_for_trade(t.id) if o.id == oid][0]
    assert await synthetic_engine.chase_working_exit(order, get_trade_by_id(t.id), now=1.0) is False
    broker.modify_order.assert_not_called()
