"""
test_engine.py — Unit tests for core calculation utilities and trade state.

Covers:
  1. calc_pnl()       — BUY / SELL profit and loss scenarios
  2. to_d()           — safe Decimal conversion, edge cases
  3. round_to_tick()  — tick rounding with Decimal arithmetic
  4. is_market_open() — market hours logic (mocked datetime)
  5. Trade state      — that MONITORING trades are visible to the tick engine

All tests are pure functions or DB-layer tests — no broker, no HTTP, no async.
"""

import datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from utils import calc_pnl, to_d, round_to_tick, is_market_open
from database import (
    create_trade,
    get_trade_by_id,
    get_all_active_trades,
    transition_trade_status,
)
from conftest import make_trade


# ─────────────────────────────────────────────────────────────────────────────
# 1. calc_pnl()
# ─────────────────────────────────────────────────────────────────────────────

def test_calc_pnl_buy_profit():
    """Long trade: exit above entry → positive P&L."""
    pnl = calc_pnl(entry_price=100, exit_price=105, quantity=50, direction="BUY")
    assert pnl == Decimal("250")


def test_calc_pnl_buy_loss():
    """Long trade: exit below entry → negative P&L."""
    pnl = calc_pnl(entry_price=100, exit_price=95, quantity=50, direction="BUY")
    assert pnl == Decimal("-250")


def test_calc_pnl_sell_profit():
    """Short trade: exit below entry → positive P&L."""
    pnl = calc_pnl(entry_price=100, exit_price=95, quantity=50, direction="SELL")
    assert pnl == Decimal("250")


def test_calc_pnl_sell_loss():
    """Short trade: exit above entry → negative P&L."""
    pnl = calc_pnl(entry_price=100, exit_price=105, quantity=50, direction="SELL")
    assert pnl == Decimal("-250")


def test_calc_pnl_zero_move():
    """Entry == exit → zero P&L for both directions."""
    assert calc_pnl(100, 100, 10, "BUY")  == Decimal("0")
    assert calc_pnl(100, 100, 10, "SELL") == Decimal("0")


def test_calc_pnl_decimal_precision():
    """
    Decimal arithmetic must not inherit float representation errors.
    Decimal("1450.05") is exact; float(1450.05) has artifacts.
    """
    pnl = calc_pnl(entry_price="1450.05", exit_price="1455.10", quantity=10, direction="BUY")
    # Expected: (1455.10 - 1450.05) * 10 = 5.05 * 10 = 50.50
    assert pnl == Decimal("50.50"), f"Got {pnl!r} — Decimal precision error."


def test_calc_pnl_case_insensitive_direction():
    """direction is case-insensitive."""
    assert calc_pnl(100, 110, 10, "buy")  > 0
    assert calc_pnl(100, 90,  10, "sell") > 0


# ─────────────────────────────────────────────────────────────────────────────
# 2. to_d()
# ─────────────────────────────────────────────────────────────────────────────

def test_to_d_none_returns_zero():
    assert to_d(None) == Decimal("0")


def test_to_d_int():
    assert to_d(42) == Decimal("42")


def test_to_d_float():
    """Float input must be converted via str() to avoid binary representation."""
    result = to_d(1450.05)
    assert result == Decimal("1450.05"), (
        f"to_d(1450.05) returned {result!r} — must use str() conversion path."
    )


def test_to_d_string():
    assert to_d("1234.56") == Decimal("1234.56")


def test_to_d_decimal_passthrough():
    d = Decimal("99.99")
    assert to_d(d) is d


def test_to_d_invalid_string_returns_zero():
    assert to_d("not_a_number") == Decimal("0")


def test_to_d_empty_string_returns_zero():
    assert to_d("") == Decimal("0")


# ─────────────────────────────────────────────────────────────────────────────
# 3. round_to_tick()
# ─────────────────────────────────────────────────────────────────────────────

def test_round_to_tick_default_nse_05():
    """Default NSE tick = 0.05."""
    assert round_to_tick(452.87) == 452.85
    assert round_to_tick(452.88) == 452.90


def test_round_to_tick_custom_10():
    """Custom 0.10 tick size."""
    assert round_to_tick(1330.05, tick_size=0.10) == 1330.10  # round half-up
    assert round_to_tick(1330.03, tick_size=0.10) == 1330.00
    assert round_to_tick(1330.07, tick_size=0.10) == 1330.10


def test_round_to_tick_exact_multiple():
    """Price that is already an exact tick multiple must be unchanged."""
    assert round_to_tick(450.00, tick_size=0.05) == 450.00


def test_round_to_tick_zero_tick_falls_back():
    """tick_size <= 0 must fall back to round(price, 2) — no division-by-zero."""
    result = round_to_tick(1234.567, tick_size=0)
    assert result == 1234.57


def test_round_to_tick_returns_float():
    """Return type must be float (not Decimal) for SQLAlchemy Float columns."""
    result = round_to_tick(100.0, tick_size=0.05)
    assert isinstance(result, float)


# ─────────────────────────────────────────────────────────────────────────────
# 4. is_market_open()
# ─────────────────────────────────────────────────────────────────────────────

# All times are IST.  We mock datetime.datetime.utcnow() to control the clock.

def _mock_utc(ist_hour: int, ist_minute: int, weekday: int = 2) -> datetime.datetime:
    """Return a UTC datetime corresponding to the given IST time on a given weekday."""
    ist = datetime.datetime(2024, 1, (1 + weekday), ist_hour, ist_minute)  # Mon=0
    return ist - datetime.timedelta(hours=5, minutes=30)


def test_is_market_open_saturday():
    """Saturday must always return False."""
    with patch("utils.datetime") as mock_dt:
        # Saturday at 12:00 IST
        mock_dt.datetime.utcnow.return_value = _mock_utc(12, 0, weekday=5)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is False


def test_is_market_open_sunday():
    """Sunday must always return False."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(12, 0, weekday=6)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is False


def test_is_market_open_weekday_during_hours():
    """Wednesday at 10:30 IST — market open."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(10, 30, weekday=2)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is True


def test_is_market_open_at_open_time():
    """09:15 IST exactly — open (inclusive)."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(9, 15, weekday=1)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is True


def test_is_market_open_at_close_time():
    """15:30 IST exactly — open (inclusive end)."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(15, 30, weekday=1)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is True


def test_is_market_open_before_hours():
    """09:14 IST — market not yet open."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(9, 14, weekday=1)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is False


def test_is_market_open_after_hours():
    """15:31 IST — market closed."""
    with patch("utils.datetime") as mock_dt:
        mock_dt.datetime.utcnow.return_value = _mock_utc(15, 31, weekday=1)
        mock_dt.timedelta = datetime.timedelta
        mock_dt.time      = datetime.time
        assert is_market_open() is False


# ─────────────────────────────────────────────────────────────────────────────
# 5. MONITORING trade visibility for the tick engine
# ─────────────────────────────────────────────────────────────────────────────

def test_monitoring_trade_is_visible_to_engine():
    """
    A MONITORING trade must appear in get_all_active_trades() so the
    synthetic engine's tick consumer can evaluate SL/target triggers.
    """
    trade = make_trade(status="MONITORING")
    active_ids = {t.id for t in get_all_active_trades()}
    assert trade.id in active_ids


def test_monitoring_trade_retains_sl_and_target():
    """SL and target prices must survive the DB round-trip unchanged."""
    trade = make_trade(status="MONITORING", sl_price=443.0, target_price=475.0)
    fetched = get_trade_by_id(trade.id)
    assert abs(fetched.sl_price    - 443.0) < 0.001
    assert abs(fetched.target_price - 475.0) < 0.001


def test_transition_to_sl_triggered():
    """MONITORING → SL_TRIGGERED is a valid allowed transition."""
    trade = make_trade(status="MONITORING")
    transition_trade_status(trade.id, "SL_TRIGGERED")
    assert get_trade_by_id(trade.id).status == "SL_TRIGGERED"


def test_transition_to_target_triggered():
    """MONITORING → TARGET_TRIGGERED is a valid allowed transition."""
    trade = make_trade(status="MONITORING")
    transition_trade_status(trade.id, "TARGET_TRIGGERED")
    assert get_trade_by_id(trade.id).status == "TARGET_TRIGGERED"
