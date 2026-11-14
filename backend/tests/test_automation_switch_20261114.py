"""
Automated order features are OFF by default (2026-11-14).

Price-triggered entries, iceberg, time-in-force, end-of-day SL and the webhook
place orders without a click at that moment. The public build ships with them
off; the user turns them on in Settings → Risk limits. Plain market and broker
limit orders, and SL/target protection on open trades, are never affected.
"""
import types

import pytest
from fastapi import HTTPException

import risk_checks
from config import settings

pytestmark = pytest.mark.automation_default


def _req(**kw):
    base = dict(order_type="MARKET_PROTECTION", price=None, iceberg_chunk_size=None,
                tif_seconds=None, day_close_sl_enabled=False, broker_limit_price=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_shipped_default_is_off():
    assert settings.AUTOMATION_ENABLED is False


@pytest.mark.parametrize("kw,name", [
    (dict(order_type="LIMIT", price=101.5), "price trigger"),
    (dict(order_type="MARKET_PROTECTION", price=99.0), "price trigger"),
    (dict(iceberg_chunk_size=10), "iceberg"),
    (dict(tif_seconds=30), "time-in-force"),
    (dict(day_close_sl_enabled=True), "end-of-day SL"),
])
def test_each_feature_is_blocked_when_off(kw, name):
    with pytest.raises(HTTPException) as e:
        risk_checks.check_automation_allowed(_req(**kw))
    assert e.value.status_code == 403 and name in e.value.detail


@pytest.mark.parametrize("kw", [
    dict(order_type="MARKET"),
    dict(order_type="MARKET_PROTECTION"),
    dict(order_type="LIMIT", price=None, broker_limit_price=250.0),
])
def test_plain_orders_are_never_blocked(kw):
    risk_checks.check_automation_allowed(_req(**kw))   # must not raise


def test_everything_allowed_once_turned_on(monkeypatch):
    monkeypatch.setattr(settings, "AUTOMATION_ENABLED", True, raising=False)
    risk_checks.check_automation_allowed(_req(order_type="LIMIT", price=1.0, iceberg_chunk_size=5,
                                              tif_seconds=10, day_close_sl_enabled=True))


@pytest.mark.asyncio
async def test_webhook_refused_when_off():
    import httpx
    from main import app
    object.__setattr__(settings, "TERMINAL_PASSWORD", "")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/webhook/signal", json={"symbol": "INFY"})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]
