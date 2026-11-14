"""
instrument_registry.py — Cross-broker canonical instrument resolver.

Eliminates the 610.15 class of bugs where a Dhan option symbol like
'SENSEX-May2026-74500-PE' was matched to the wrong Zerodha weekly/monthly
contract because of ad-hoc string similarity rather than a canonical parse.

Canonical key
─────────────
  CanonicalKey = (exchange: str, underlying: str, expiry: date, strike: int, opt_type: str)
  e.g. ("BFO", "SENSEX", date(2026, 5, 14), 74500, "PE")

Supported notation formats
──────────────────────────
  Zerodha compact:
    SENSEX2651474500PE  → underlying=SENSEX, expiry=YY/MM/DD=26-05-14, strike=74500, type=PE
    NIFTY2560225000CE   → underlying=NIFTY,  expiry=26-06-02, strike=25000, type=CE
    BANKNIFTY2517APR56000PE → monthly: BANKNIFTY, 17-Apr-2025, 56000, PE

  Dhan formatted:
    SENSEX-May2026-74500-PE       → SENSEX,     2026-05 last-thu, 74500, PE
    NIFTY-14May2026-25000-CE      → NIFTY,      2026-05-14,       25000, CE
    BANKNIFTY-2025-04APR-56000-PE → various patterns handled

Public API
──────────
  parse_zerodha(tradingsymbol, exchange) → CanonicalKey | None
  parse_dhan(tradingsymbol, exchange)    → CanonicalKey | None
  resolve(broker, tradingsymbol, exchange) → CanonicalKey | None
  is_derivative(exchange) → bool
"""
import re
import logging
from datetime import date, timedelta
from typing import Optional, Tuple

logger = logging.getLogger("instrument_registry")

# ── Type alias ────────────────────────────────────────────────────────────────
# (exchange, underlying, expiry_date, strike_int, option_type)
CanonicalKey = Tuple[str, str, date, int, str]

# ── Derivative exchange set ───────────────────────────────────────────────────
DERIVATIVE_EXCHANGES = {"NFO", "BFO", "CDS", "MCX", "NSE_FNO", "BSE_FNO"}

_MONTH_ABBR = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    # Zerodha uses single-char month code for weekly options (O=Oct, N=Nov, D=Dec, etc.)
    "o": 10, "n": 11, "d": 12,
}
_MONTH_FULL = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}

# Zerodha monthly code map: YYMMMDD format uses 3-char month abbreviation
_ZRD_MONTHLY_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# Zerodha weekly month codes (single uppercase char used when month > 9)
_ZRD_WEEK_MONTH = {
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6,
    "7": 7, "8": 8, "9": 9, "O": 10, "N": 11, "D": 12,
}


def is_derivative(exchange: str) -> bool:
    return (exchange or "").upper() in DERIVATIVE_EXCHANGES


# ── Last-Thursday expiry helper ───────────────────────────────────────────────

def _last_thursday(year: int, month: int) -> date:
    """Return the last Thursday of the given year/month (NSE/BSE monthly expiry)."""
    # Start from last day of month and walk back
    if month == 12:
        last_day = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last_day = date(year, month + 1, 1) - timedelta(days=1)
    # weekday(): Monday=0 … Thursday=3
    offset = (last_day.weekday() - 3) % 7
    return last_day - timedelta(days=offset)


# ── Zerodha parser ────────────────────────────────────────────────────────────
# Weekly format:  {UNDERLYING}{YY}{M}{DD}{STRIKE}{TYPE}
#   M is 1-9 or O/N/D for Oct/Nov/Dec
#   e.g. SENSEX2651474500PE → YY=26 M=5 DD=14 strike=74500 type=PE
# Monthly format: {UNDERLYING}{YY}{MMM}{STRIKE}{TYPE}
#   e.g. BANKNIFTY25APR56000PE → YY=25 MMM=APR strike=56000 type=PE

# Weekly: underlying + 2-digit year + single month char + 2-digit day + strike + type
_ZRD_WEEKLY = re.compile(
    r'^([A-Z&]+?)(\d{2})([1-9OND])(\d{2})(\d+)(CE|PE)$',
    re.IGNORECASE,
)
# Monthly: underlying + 2-digit year + 3-char month + strike + type
_ZRD_MONTHLY = re.compile(
    r'^([A-Z&]+?)(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+)(CE|PE)$',
    re.IGNORECASE,
)


def parse_zerodha(tradingsymbol: str, exchange: str) -> Optional[CanonicalKey]:
    """Parse a Zerodha option tradingsymbol into a CanonicalKey. Returns None if not an option."""
    sym = (tradingsymbol or "").strip().upper()
    exch = (exchange or "").strip().upper()

    m = _ZRD_WEEKLY.match(sym)
    if m:
        underlying, yy, month_code, dd, strike_s, opt_type = m.groups()
        month_num = _ZRD_WEEK_MONTH.get(month_code.upper())
        if not month_num:
            return None
        year = 2000 + int(yy)
        try:
            expiry = date(year, month_num, int(dd))
        except ValueError:
            return None
        return (exch, underlying, expiry, int(strike_s), opt_type.upper())

    m = _ZRD_MONTHLY.match(sym)
    if m:
        underlying, yy, month_str, strike_s, opt_type = m.groups()
        month_num = _ZRD_MONTHLY_MONTHS.get(month_str.lower())
        if not month_num:
            return None
        year = 2000 + int(yy)
        expiry = _last_thursday(year, month_num)
        return (exch, underlying, expiry, int(strike_s), opt_type.upper())

    return None


# ── Dhan parser ───────────────────────────────────────────────────────────────
# Patterns observed:
#   SENSEX-May2026-74500-PE           (monthly: underlying-MonYYYY-strike-type)
#   NIFTY-14May2026-25000-CE          (weekly:  underlying-DDMonYYYY-strike-type)
#   BANKNIFTY-2025-APR-56000-PE       (monthly: underlying-YYYY-MON-strike-type)

_DHAN_WEEKLY = re.compile(
    r'^([A-Z&]+)-(\d{1,2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{4})-(\d+)-(CE|PE)$',
    re.IGNORECASE,
)
_DHAN_MONTHLY_V1 = re.compile(
    r'^([A-Z&]+)-(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{4})-(\d+)-(CE|PE)$',
    re.IGNORECASE,
)
_DHAN_MONTHLY_V2 = re.compile(
    r'^([A-Z&]+)-(\d{4})-(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)-(\d+)-(CE|PE)$',
    re.IGNORECASE,
)


def parse_dhan(tradingsymbol: str, exchange: str) -> Optional[CanonicalKey]:
    """Parse a Dhan option tradingsymbol into a CanonicalKey. Returns None if not an option."""
    sym  = (tradingsymbol or "").strip().upper()
    exch = (exchange or "").strip().upper()

    # Normalise Dhan exchange codes to canonical exchange
    _exch_map = {
        "NSE_FNO": "NFO", "BSE_FNO": "BFO", "NSE_EQ": "NSE", "BSE_EQ": "BSE",
        "MCX_COMM": "MCX", "NSE_CURRENCY": "CDS",
    }
    exch = _exch_map.get(exch, exch)

    m = _DHAN_WEEKLY.match(sym)
    if m:
        underlying, dd, month_str, yyyy, strike_s, opt_type = m.groups()
        month_num = _ZRD_MONTHLY_MONTHS.get(month_str.lower())
        if not month_num:
            return None
        try:
            expiry = date(int(yyyy), month_num, int(dd))
        except ValueError:
            return None
        return (exch, underlying, expiry, int(strike_s), opt_type.upper())

    m = _DHAN_MONTHLY_V1.match(sym)
    if m:
        underlying, month_str, yyyy, strike_s, opt_type = m.groups()
        month_num = _ZRD_MONTHLY_MONTHS.get(month_str.lower())
        if not month_num:
            return None
        expiry = _last_thursday(int(yyyy), month_num)
        return (exch, underlying, expiry, int(strike_s), opt_type.upper())

    m = _DHAN_MONTHLY_V2.match(sym)
    if m:
        underlying, yyyy, month_str, strike_s, opt_type = m.groups()
        month_num = _ZRD_MONTHLY_MONTHS.get(month_str.lower())
        if not month_num:
            return None
        expiry = _last_thursday(int(yyyy), month_num)
        return (exch, underlying, expiry, int(strike_s), opt_type.upper())

    return None


# ── Public resolver ───────────────────────────────────────────────────────────

def resolve(broker: str, tradingsymbol: str, exchange: str) -> Optional[CanonicalKey]:
    """
    Parse a tradingsymbol from any broker into a CanonicalKey.

    Returns None for non-derivative instruments (equity, currency spot, etc.)
    or if the symbol doesn't match any known derivative pattern.
    """
    b = (broker or "").lower()
    if b == "zerodha":
        return parse_zerodha(tradingsymbol, exchange)
    if b == "dhan":
        return parse_dhan(tradingsymbol, exchange)
    logger.debug(f"instrument_registry.resolve: unknown broker '{broker}'")
    return None


def canonical_match(
    broker_a: str, sym_a: str, exch_a: str,
    broker_b: str, sym_b: str, exch_b: str,
) -> bool:
    """
    Return True if two broker-specific symbols refer to the same instrument.

    Uses canonical keys (exchange, underlying, expiry, strike, type).
    Falls back to case-insensitive string comparison if either parse fails
    (e.g. equity symbols that don't match the option patterns).
    """
    ka = resolve(broker_a, sym_a, exch_a)
    kb = resolve(broker_b, sym_b, exch_b)
    if ka is not None and kb is not None:
        return ka == kb
    # Fallback: direct symbol comparison (equity / unknown derivatives)
    return sym_a.upper() == sym_b.upper()
