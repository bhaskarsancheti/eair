"""
EAIR is an NSE/BSE cash-equity terminal (2026-11-15).

New orders on derivative or commodity exchanges, or with the F&O carry product
NRML, are refused with HTTP 400 before anything reaches a broker.
"""
import types

import pytest
from fastapi import HTTPException

import risk_checks
from config import settings

pytestmark = pytest.mark.shipped_defaults


def _req(exchange="NSE", product="CNC"):
    return types.SimpleNamespace(exchange=exchange, product=product)


def test_shipped_default_is_equity_only():
    assert settings.EQUITY_ONLY is True


@pytest.mark.parametrize("exchange,product", [
    ("NSE", "CNC"), ("NSE", "MIS"), ("BSE", "CNC"), ("BSE", "MTF"), ("nse", "mis"),
])
def test_equity_orders_pass(exchange, product):
    risk_checks.check_equity_only(_req(exchange, product))


@pytest.mark.parametrize("exchange,product", [
    ("NFO", "NRML"), ("NFO", "MIS"), ("BFO", "MIS"), ("MCX", "NRML"), ("CDS", "MIS"),
    ("NSE", "NRML"),
])
def test_derivatives_and_commodities_refused(exchange, product):
    with pytest.raises(HTTPException) as e:
        risk_checks.check_equity_only(_req(exchange, product))
    assert e.value.status_code == 400 and "cash equities only" in e.value.detail
