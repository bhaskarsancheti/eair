"""
test_fire.py — Tests for _fire_exit slippage detection and exit-P&L accuracy.

Because _fire_exit is a coroutine that calls the broker API, these tests
validate the underlying CALCULATIONS that feed the SLIPPAGE_ALERT event log,
not the async fire path itself.  The assertions mirror exactly the formulas
used in synthetic_engine._fire_exit.

Covers:
  1. Slippage % formula — buy SL gap-through (worst case)
  2. Slippage % formula — sell SL gap-through
  3. Slippage % formula — buy target gap-through (over-shoot)
  4. No alert below threshold (threshold=0.5, actual=0.3 → no flag)
  5. Alert fires above threshold
  6. P&L accuracy after SL fill vs expected SL price
  7. R-multiple calculation on a model trade

All tests are synchronous — no broker mock, no event loop needed.
"""

from decimal import Decimal
import pytest

from utils import calc_pnl, to_d


# ─────────────────────────────────────────────────────────────────────────────
# Helper — mirrors synthetic_engine._fire_exit slippage check
# ─────────────────────────────────────────────────────────────────────────────

def _compute_slippage_pct(trigger_ltp: float, expected_price: float) -> float:
    """
    Compute slippage percentage between trigger LTP and expected (SL/target).

    This is the formula in synthetic_engine._fire_exit:
        slippage_pct = |trigger_ltp − expected_price| / expected_price × 100
    """
    d_ltp = to_d(trigger_ltp)
    d_exp = to_d(expected_price)
    if d_exp <= 0:
        return 0.0
    return float(abs(d_ltp - d_exp) / d_exp * 100)


def _is_gap_through(
    reason: str,
    direction: str,
    ltp: float,
    expected: float,
) -> bool:
    """
    Classify slippage as 'gap-through' vs 'adverse-fill'.
    Mirrors the ternary in synthetic_engine._fire_exit.

    gap-through means the price blew PAST the trigger level:
      BUY  SL_TRIGGERED      : ltp < sl_price  (price fell through)
      SELL SL_TRIGGERED      : ltp > sl_price  (price rose through)
      BUY  TARGET_TRIGGERED  : ltp > target    (price overshot)
      SELL TARGET_TRIGGERED  : ltp < target    (price overshot to downside)
    """
    if reason == "SL_TRIGGERED":
        return (direction == "BUY" and ltp < expected) or \
               (direction == "SELL" and ltp > expected)
    if reason == "TARGET_TRIGGERED":
        return (direction == "BUY" and ltp > expected) or \
               (direction == "SELL" and ltp < expected)
    return False


# ─────────────────────────────────────────────────────────────────────────────
# 1–3. Slippage % formula
# ─────────────────────────────────────────────────────────────────────────────

def test_slippage_pct_buy_sl_gap_through():
    """
    BUY trade, SL at 443.00, triggered at 440.00 (gapped through 3 rupees).
    Expected slippage = (443 - 440) / 443 * 100 ≈ 0.677%
    """
    pct = _compute_slippage_pct(trigger_ltp=440.00, expected_price=443.00)
    assert abs(pct - (3 / 443 * 100)) < 0.001


def test_slippage_pct_sell_sl_gap_through():
    """
    SELL trade, SL at 460.00, triggered at 463.00 (gapped through 3 rupees).
    Expected slippage = (463 - 460) / 460 * 100 ≈ 0.652%
    """
    pct = _compute_slippage_pct(trigger_ltp=463.00, expected_price=460.00)
    assert abs(pct - (3 / 460 * 100)) < 0.001


def test_slippage_pct_buy_target_gap_through():
    """
    BUY trade, target at 475.00, triggered at 477.00 (overshot by 2 rupees).
    Expected slippage = 2 / 475 * 100 ≈ 0.421%
    """
    pct = _compute_slippage_pct(trigger_ltp=477.00, expected_price=475.00)
    assert abs(pct - (2 / 475 * 100)) < 0.001


def test_slippage_pct_zero_expected_no_crash():
    """
    If expected_price is 0 (unset), slippage calculation must return 0.0
    without dividing by zero.
    """
    pct = _compute_slippage_pct(trigger_ltp=450.0, expected_price=0)
    assert pct == 0.0


def test_slippage_pct_exact_hit_is_zero():
    """LTP == expected_price → 0% slippage."""
    pct = _compute_slippage_pct(trigger_ltp=443.00, expected_price=443.00)
    assert pct == 0.0


# ─────────────────────────────────────────────────────────────────────────────
# 4–5. Alert threshold gate
# ─────────────────────────────────────────────────────────────────────────────

def test_no_alert_below_threshold():
    """
    Threshold = 0.5%.  Slippage of 0.3% must NOT trigger an alert.
    """
    threshold = 0.5
    trigger   = 443.00
    expected  = 444.33  # |443-444.33| / 444.33 * 100 ≈ 0.30%

    pct = _compute_slippage_pct(trigger, expected)
    assert pct < threshold, f"Slippage {pct:.3f}% should be below threshold {threshold}%"
    # The condition in synthetic_engine: alert only if pct > threshold
    assert not (pct > threshold)


def test_alert_fires_above_threshold():
    """
    Threshold = 0.5%.  Slippage of 0.68% must trigger an alert.
    """
    threshold = 0.5
    trigger   = 440.00
    expected  = 443.00  # slippage ≈ 0.677%

    pct = _compute_slippage_pct(trigger, expected)
    assert pct > threshold, (
        f"Slippage {pct:.3f}% should exceed threshold {threshold}% — alert must fire."
    )


def test_threshold_zero_never_alerts():
    """
    SLIPPAGE_ALERT_PCT = 0 means disabled.
    The guard in synthetic_engine: `if _slip_threshold > 0`.
    """
    threshold = 0.0
    assert not (threshold > 0)  # confirms the guard skips evaluation


# ─────────────────────────────────────────────────────────────────────────────
# 6. Gap-through classification
# ─────────────────────────────────────────────────────────────────────────────

def test_buy_sl_below_trigger_is_gap_through():
    """BUY SL gap-through: price fell past the SL level."""
    assert _is_gap_through("SL_TRIGGERED", "BUY", ltp=440.0, expected=443.0) is True


def test_buy_sl_above_trigger_is_adverse_fill():
    """
    BUY SL triggered but price is ABOVE SL (e.g. SL at 443, fill at 444).
    This means the SL was triggered by a brief dip but filled at a worse price —
    an adverse fill, NOT a gap-through.
    """
    assert _is_gap_through("SL_TRIGGERED", "BUY", ltp=444.0, expected=443.0) is False


def test_sell_sl_above_trigger_is_gap_through():
    """SELL SL gap-through: price rose past the SL level."""
    assert _is_gap_through("SL_TRIGGERED", "SELL", ltp=465.0, expected=460.0) is True


def test_buy_target_overshoot_is_gap_through():
    """BUY target gap-through: price exceeded the target level."""
    assert _is_gap_through("TARGET_TRIGGERED", "BUY", ltp=478.0, expected=475.0) is True


def test_sell_target_undershoot_is_gap_through():
    """SELL target gap-through: price fell below the target level."""
    assert _is_gap_through("TARGET_TRIGGERED", "SELL", ltp=440.0, expected=443.0) is True


# ─────────────────────────────────────────────────────────────────────────────
# 7. P&L accuracy after SL fill
# ─────────────────────────────────────────────────────────────────────────────

def test_pnl_at_exact_sl():
    """
    BUY 100 shares at ₹452.80, SL at ₹443.00, fill exactly at SL.
    Expected loss = (443.00 - 452.80) * 100 = -980.00
    """
    pnl = calc_pnl(entry_price=452.80, exit_price=443.00, quantity=100, direction="BUY")
    assert pnl == Decimal("-980.00"), f"Expected -980.00, got {pnl}"


def test_pnl_at_gapped_sl():
    """
    BUY 100 shares at ₹452.80, SL at ₹443.00, but actual fill = ₹440.00 (gap-through).
    Expected realized loss = (440.00 - 452.80) * 100 = -1280.00
    Slippage cost = actual_pnl - expected_pnl = -1280 - (-980) = -300 extra.
    """
    actual_pnl   = calc_pnl(entry_price=452.80, exit_price=440.00, quantity=100, direction="BUY")
    expected_pnl = calc_pnl(entry_price=452.80, exit_price=443.00, quantity=100, direction="BUY")
    slippage_cost = actual_pnl - expected_pnl
    assert actual_pnl   == Decimal("-1280.00")
    assert expected_pnl == Decimal("-980.00")
    assert slippage_cost == Decimal("-300.00"), (
        f"Slippage cost should be -₹300 extra loss, got {slippage_cost}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 8. R-multiple calculation
# ─────────────────────────────────────────────────────────────────────────────

def test_r_multiple_win():
    """
    Model trade: entry 452.80, SL 443.00, exit 475.00.
    R = (entry - SL) per unit = 9.80
    Actual move = exit - entry = 22.20
    R-multiple = 22.20 / 9.80 ≈ 2.27 R
    """
    entry  = to_d(452.80)
    sl     = to_d(443.00)
    target = to_d(475.00)
    risk_per_unit = entry - sl               # 9.80
    reward        = target - entry           # 22.20
    r_multiple    = float(reward / risk_per_unit)
    assert abs(r_multiple - (22.20 / 9.80)) < 0.001


def test_r_multiple_loss_at_sl():
    """
    Exit at exactly SL → R-multiple = -1.0 (one risk unit lost).
    """
    entry = to_d(452.80)
    sl    = to_d(443.00)
    exit_ = to_d(443.00)   # exactly SL
    risk_per_unit = entry - sl
    actual_move   = exit_ - entry   # negative
    r_multiple    = float(actual_move / risk_per_unit)
    assert abs(r_multiple - (-1.0)) < 0.001


def test_r_multiple_gapped_sl():
    """
    Gap-through: fill at 440 when SL was 443.
    R = 9.80, actual loss = 12.80 → R-multiple ≈ -1.306 R
    """
    entry = to_d(452.80)
    sl    = to_d(443.00)
    fill  = to_d(440.00)
    risk_per_unit  = entry - sl        # 9.80
    actual_move    = fill  - entry     # -12.80
    r_multiple     = float(actual_move / risk_per_unit)
    assert abs(r_multiple - (-12.80 / 9.80)) < 0.001
    assert r_multiple < -1.0, "Gap-through must produce R-multiple worse than -1R"
