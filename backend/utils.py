"""
utils.py — Shared utilities used across main.py, routers, and auth.

Single source of truth for ENV_PATH / _save_to_env() (so modules can
persist .env values without importing each other), the Decimal math helpers
(to_d, round_to_tick, calc_pnl) and market-calendar helpers.
"""
import datetime
import logging
import threading
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from pathlib import Path

logger   = logging.getLogger("utils")

# Canonical path to the backend .env file.
ENV_PATH = Path(__file__).parent / ".env"

# Serialises .env read-modify-write so concurrent writers can't corrupt it.
# Never held across an await.
_ENV_LOCK = threading.Lock()

# Guards every in-memory mutation of the (frozen) Settings object; all
# writers go through patch_settings.
_SETTINGS_LOCK = threading.Lock()


def patch_settings(**kwargs) -> None:
    """Thread-safe mutation of one or more fields on the global Settings object."""
    from config import settings as _settings
    with _SETTINGS_LOCK:
        for _k, _v in kwargs.items():
            object.__setattr__(_settings, _k, _v)


def _save_to_env(updates: dict) -> None:
    """
    Update specific key=value pairs in backend/.env without touching other lines.
    Creates the file if it doesn't exist.

    Args:
        updates: dict of {ENV_KEY: new_value} to write.  Existing keys are
                 replaced in-place; new keys are appended.
    """
    # Encrypt designated secrets at rest: any plaintext secret key in `updates`
    # is rewritten as <KEY>_ENC=<ciphertext> with the plaintext KEY blanked.
    # An empty value clears both the plaintext and the encrypted companion.
    try:
        from crypto import SECRET_ENV_KEYS as _SECRET_KEYS, encrypt as _encrypt
    except Exception:
        _SECRET_KEYS = ()
        _encrypt = None
    if _SECRET_KEYS:
        transformed: dict = {}
        for _k, _v in updates.items():
            if _k in _SECRET_KEYS:
                if _v:
                    try:
                        transformed[f"{_k}_ENC"] = _encrypt(_v)
                        transformed[_k] = ""            # never persist plaintext
                        continue
                    except Exception as _enc_exc:
                        logger.error(
                            f"_save_to_env: encryption of {_k} failed ({_enc_exc}); "
                            "writing plaintext as a last resort."
                        )
                        transformed[_k] = _v
                else:
                    transformed[_k]          = ""        # clear plaintext
                    transformed[f"{_k}_ENC"] = ""        # and the encrypted copy
            else:
                transformed[_k] = _v
        updates = transformed

    with _ENV_LOCK:
        lines:    list[str] = []
        existing: set[str]  = set()

        if ENV_PATH.exists():
            for line in ENV_PATH.read_text().splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    key = stripped.split("=", 1)[0].strip()
                    if key in updates:
                        lines.append(f"{key}={updates[key]}")
                        existing.add(key)
                        continue
                lines.append(line)

        for key, value in updates.items():
            if key not in existing:
                lines.append(f"{key}={value}")

        ENV_PATH.write_text("\n".join(lines) + "\n")
        # Owner read/write only (.env also holds the JWT secret and terminal
        # password). Best-effort where chmod is unsupported.
        try:
            import os as _os
            _os.chmod(ENV_PATH, 0o600)
        except Exception as _chmod_exc:
            logger.debug(f"_save_to_env: chmod 600 on {ENV_PATH} skipped ({_chmod_exc})")


# ── Decimal math helpers ──────────────────────────────────────────────────────
# The single canonical implementations — don't duplicate them elsewhere.

def to_d(value) -> Decimal:
    """
    Convert a price / quantity / P&L value to Decimal safely.
    Accepts float, int, str, or Decimal.  Returns Decimal(0) on None / error.

    IMPORTANT: always converts via str() — never Decimal(float_val) directly,
    which would inherit binary float representation artifacts.
      Decimal(1450.05)    → '1450.04999999…'   ← wrong
      Decimal("1450.05")  → '1450.05'           ← correct
    """
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)


# Underscore alias used by synthetic_engine.py.
_to_d = to_d


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    """
    Round *price* to the nearest valid multiple of *tick_size* (ROUND_HALF_UP).

    Uses Decimal arithmetic internally to eliminate float representation errors.

    Parameters
    ----------
    price     : price to round
    tick_size : exchange minimum price increment (default 0.05 for NSE)

    Examples (tick_size=0.10):
        1330.05 → 1330.10  (nearest multiple)
        1330.03 → 1330.00
        1330.07 → 1330.10

    For directional rounding (always round up for BUY limits, always down for
    SELL limits), add or subtract one tick after calling this function.
    """
    if not tick_size or tick_size <= 0:
        return round(price, 2)
    d_price = to_d(price)
    d_tick  = to_d(tick_size)
    rounded = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * d_tick
    return float(rounded)


# Underscore alias used by synthetic_engine.py.
_round_to_tick = round_to_tick


def round_to_tick_away(price: float, tick_size: float, transaction_type: str) -> float:
    """
    Round a marketable LIMIT price to the instrument's tick, AWAY from the
    market: BUY rounds UP (ceil), SELL rounds DOWN (floor).

    For market-protection / exit-chase prices: rounding can only widen the
    band, and the result is always a valid tick multiple (plain round(x, 1)
    is invalid for ticks > ₹0.10).
    """
    from decimal import ROUND_CEILING, ROUND_FLOOR
    if not tick_size or tick_size <= 0:
        return round(price, 2)
    d_price = to_d(price)
    d_tick  = to_d(tick_size)
    mode = ROUND_CEILING if transaction_type.upper() in ("BUY", "B") else ROUND_FLOOR
    steps = (d_price / d_tick).quantize(Decimal("1"), rounding=mode)
    out = steps * d_tick
    if out <= 0:
        out = d_tick
    return float(out)


def calc_pnl(entry_price, exit_price, quantity, direction: str) -> Decimal:
    """
    Compute realized gross P&L using Decimal arithmetic.

    Parameters
    ----------
    entry_price : numeric — average fill price at entry
    exit_price  : numeric — actual or estimated exit price
    quantity    : numeric — shares / units (must be > 0)
    direction   : "BUY" (long) or "SELL" (short)

    Returns
    -------
    Decimal — positive for profit, negative for loss.

    Example
    -------
    >>> float(calc_pnl(100, 105, 50, "BUY"))
    250.0
    >>> float(calc_pnl(100, 95, 50, "SELL"))
    250.0
    """
    e = to_d(entry_price)
    x = to_d(exit_price)
    q = to_d(quantity)
    if direction.upper() == "BUY":
        return (x - e) * q
    else:   # SELL / short position
        return (e - x) * q


def to_float(value, ndigits: int = 2) -> float:
    """
    Safely convert a Decimal (or any numeric) back to a rounded float for
    storage in SQLAlchemy Float columns or JSON serialisation.
    Returns 0.0 on None / conversion error.
    """
    if value is None:
        return 0.0
    try:
        return round(float(value), ndigits)
    except (TypeError, ValueError):
        return 0.0


# ── Trading calendar ──────────────────────────────────────────────────────────

def is_market_open() -> bool:
    """
    Return True only if the NSE/BSE cash market is currently open.

    Rules:
      • Monday–Friday only (weekends → False)
      • 09:15–15:30 IST (inclusive end to capture last-minute orders)
      • IST = UTC + 5:30 (India has no daylight saving time)

    """
    ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
    if ist.weekday() >= 5:      # Saturday = 5, Sunday = 6
        return False
    t = ist.time()
    return datetime.time(9, 15) <= t <= datetime.time(15, 30)


# ── IST clock helper ──────────────────────────────────────────────────────────
# Use for any loop firing at a fixed IST wall-clock time instead of naive
# datetime.now(), so it is correct whatever the server timezone (often UTC).
_IST_TZ = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def ist_now() -> datetime.datetime:
    """Return the current time as a timezone-aware datetime in IST (UTC+5:30)."""
    return datetime.datetime.now(_IST_TZ)


# ── Chart candle resampling ───────────────────────────────────────────────────

def resample_candles(candles: list, factor: int) -> list:
    """Merge every `factor` consecutive candles into one (e.g. 15m -> 30m, factor=2).

    Each candle is {time, open, high, low, close, volume}. Groups are taken in
    order: open=first, high=max, low=min, close=last, volume=sum, time=first.
    A trailing partial group is kept as-is.  factor<=1 returns the input unchanged.
    """
    if factor <= 1 or not candles:
        return candles
    out = []
    for i in range(0, len(candles), factor):
        grp = candles[i:i + factor]
        if not grp:
            continue
        out.append({
            "time":   grp[0]["time"],
            "open":   grp[0]["open"],
            "high":   max(c["high"] for c in grp),
            "low":    min(c["low"]  for c in grp),
            "close":  grp[-1]["close"],
            "volume": sum(c.get("volume", 0) for c in grp),
        })
    return out

# ── SUSPICIOUS_LTP threshold ──────────────────────────────────────────────────
# Shared by both ticker supervisors. Lives here because neither broker module
# may import the other (broker isolation, docs/ARCHITECTURE.md); it is a pure
# function, so sharing couples nothing.
_SUSPICIOUS_LTP_FLOOR = 1.0    # ₹1.00 — below this, ignore entirely


def is_suspicious_move(ltp: float, prev: float) -> bool:
    """True when a tick-to-tick price change looks like a DATA error.

    It targets a WRONG INSTRUMENT subscription or corrupted packet, which is
    order-of-magnitude wrong. A flat % rule floods false positives on cheap
    options (₹1.50 → ₹2.25 is a normal 50% tick), so the threshold scales
    with price:

        < ₹5    : 300%   (a 4x jump — effectively a different instrument)
        < ₹20   : 100%   (a doubling)
        < ₹100  :  50%
        >= ₹100 :  20%
    Both prices must be >= _SUSPICIOUS_LTP_FLOOR.
    """
    try:
        if not prev or prev <= 0 or ltp is None:
            return False
        lo = min(ltp, prev)
        if lo < _SUSPICIOUS_LTP_FLOOR:
            return False
        dev_pct = abs(ltp - prev) / prev * 100
        if   lo < 5:   threshold = 300.0
        elif lo < 20:  threshold = 100.0
        elif lo < 100: threshold = 50.0
        else:          threshold = 20.0
        return dev_pct > threshold
    except Exception:
        return False
