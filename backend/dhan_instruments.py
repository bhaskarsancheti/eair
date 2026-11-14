"""
dhan_instruments.py — Dhan scrip master CSV loader and security_id lookup.

Dhan's order API requires a numeric `security_id` per instrument rather
than a tradingsymbol string.  This module downloads the daily CSV master
file, parses it into in-memory lookup dictionaries, and exposes a single
function used by dhan_client.py at order placement time:

    get_security_id(dhan_exchange: str, tradingsymbol: str) -> str

CSV source (public, no auth required):
    https://images.dhan.co/api-data/api-scrip-master.csv

Key CSV columns used:
    SEM_SMST_SECURITY_ID  — numeric Dhan security ID (string, e.g. "1333")
    SEM_TRADING_SYMBOL    — tradingsymbol (e.g. "ICICIBANK", "NIFTY24DECPE19000")
    SEM_EXP_DATE          — expiry date for derivatives (e.g. "2024-12-26")
    SEM_SEGMENT           — Dhan exchange segment (NSE_EQ, NSE_FNO, BSE_EQ, …)
    SEM_INSTRUMENT_NAME   — instrument type (EQUITY, FUTSTK, OPTSTK, FUTIDX, …)
    SEM_STRIKE_PRICE      — strike price for options
    SEM_OPTION_TYPE       — CE / PE

Exchange segment mapping from Zerodha format (used throughout the terminal)
to Dhan segment (used in the instrument master and order API):

    Zerodha  →  Dhan
    NSE      →  NSE_EQ
    BSE      →  BSE_EQ
    NFO      →  NSE_FNO
    BFO      →  BSE_FNO
    CDS      →  NSE_CURRENCY
    MCX      →  MCX_COMM
    IDX      →  IDX_I

Refresh policy:
    • Downloaded once at startup (triggered from main.py lifespan).
    • Can be re-triggered via POST /api/instruments/dhan/refresh.
    • Auto-refresh after REFRESH_AFTER_HOURS hours if a lookup is requested
      and the cache is stale (handles the case where server runs overnight).
    • Download is async-safe: uses asyncio.to_thread() so it never blocks
      the event loop.
"""
import asyncio
import csv
import io
import logging
import datetime
from typing import Dict, Optional, Tuple

import requests

logger = logging.getLogger("dhan_instruments")

CSV_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
REFRESH_AFTER_HOURS = 20   # stale threshold — instruments don't change intraday

# ── Internal state ────────────────────────────────────────────────────────────

# Primary lookup: (dhan_segment, tradingsymbol) → security_id
# e.g. ("NSE_EQ", "ICICIBANK") → "1333"
_lookup: Dict[Tuple[str, str], str] = {}

# Reverse: security_id → (dhan_segment, tradingsymbol) — useful for logging
_reverse: Dict[str, Tuple[str, str]] = {}

# (dhan_segment, tradingsymbol) → SEM_INSTRUMENT_NAME (EQUITY, FUTIDX, OPTIDX,
# FUTSTK, OPTSTK, INDEX, …). Needed by dhan_market_data.get_historical(): the
# chart APIs reject a wrong `instrument` value (e.g. "EQUITY" for an index or
# option) with DH-905 "Missing required fields, bad values for parameters".
_instrument_type: Dict[Tuple[str, str], str] = {}

_last_loaded: Optional[datetime.datetime] = None
_load_error: Optional[str] = None
_load_failed_at: Optional[datetime.datetime] = None  # set when _sync_load() returns False

# Captured once at startup (main.py lifespan). get_security_id() mostly runs in
# asyncio.to_thread() workers, where asyncio.get_event_loop() is not the main
# loop, so auto-refresh needs this reference to schedule onto it from any thread.
_main_loop: Optional[asyncio.AbstractEventLoop] = None

# Suppress per-symbol "not found" warnings after the first firing.
# Key: (segment, tradingsymbol), Value: True once warned.
# Reset whenever the lookup table is rebuilt by _sync_load().
_warned_missing: set = set()

RETRY_AFTER_FAILURE_MINS = 5   # retry failed startup load after this many minutes


# ── CSV segment reconstruction ────────────────────────────────────────────────
# Dhan's scrip master exists in two formats:
#   Old: SEM_SEGMENT = "NSE_EQ", "NSE_FNO", … (full API segment string)
#   New: SEM_SEGMENT = "E"/"D"/"C"/"M"/"I" (type code) + SEM_EXM_EXCH_ID = "NSE"/"BSE"/"MCX"
# The new format is detected by the SEM_EXM_EXCH_ID column; this table then
# rebuilds the API segment from (exchange, type code).

_CSV_SEGMENT_MAP: Dict[tuple, str] = {
    ("NSE", "E"): "NSE_EQ",
    ("BSE", "E"): "BSE_EQ",
    ("NSE", "D"): "NSE_FNO",        # Derivatives (futures & options)
    ("BSE", "D"): "BSE_FNO",
    ("NSE", "C"): "NSE_CURRENCY",   # Currency derivatives
    ("BSE", "C"): "BSE_CURRENCY",
    ("MCX", "M"): "MCX_COMM",       # MCX commodity
    ("NSE", "M"): "MCX_COMM",       # NSE commodity (agri derivatives)
    ("NSE", "I"): "IDX_I",          # Index instruments
    ("BSE", "I"): "IDX_I",
}


# ── Zerodha → Dhan exchange segment mapping ───────────────────────────────────

_EXCHANGE_TO_SEGMENT: Dict[str, str] = {
    "NSE":  "NSE_EQ",
    "BSE":  "BSE_EQ",
    "NFO":  "NSE_FNO",
    "BFO":  "BSE_FNO",
    "CDS":  "NSE_CURRENCY",
    "MCX":  "MCX_COMM",
    "IDX":  "IDX_I",
    # Pass-through if already a Dhan segment string
    "NSE_EQ":       "NSE_EQ",
    "BSE_EQ":       "BSE_EQ",
    "NSE_FNO":      "NSE_FNO",
    "BSE_FNO":      "BSE_FNO",
    "NSE_CURRENCY": "NSE_CURRENCY",
    "MCX_COMM":     "MCX_COMM",
    "IDX_I":        "IDX_I",
}


def exchange_to_segment(exchange: str) -> str:
    """Convert Zerodha exchange string to Dhan segment string."""
    return _EXCHANGE_TO_SEGMENT.get(exchange.upper(), exchange.upper())


# ── Public API ────────────────────────────────────────────────────────────────

def get_security_id(exchange: str, tradingsymbol: str) -> Optional[str]:
    """
    Returns the Dhan security_id for the given instrument.

    Parameters
    ----------
    exchange      : Zerodha exchange string (NSE, NFO, BSE, MCX …) OR
                    a Dhan segment string (NSE_EQ, NSE_FNO …).
    tradingsymbol : Instrument tradingsymbol as used in Zerodha/the terminal.

    Returns
    -------
    security_id string, e.g. "1333", or None if not found.

    Auto-refreshes the cache if it is stale (>REFRESH_AFTER_HOURS old) but
    never blocks — returns None on the first call if no data is loaded yet.
    """
    _maybe_auto_refresh()

    segment = exchange_to_segment(exchange)
    key = (segment, tradingsymbol.upper())
    sid = _lookup.get(key)
    if sid:
        return sid

    # Fallback: try without segment (some symbols are unique across segments)
    for (seg, sym), s_id in _lookup.items():
        if sym == tradingsymbol.upper():
            logger.debug(
                f"dhan_instruments: {tradingsymbol} not found in {segment}, "
                f"fell back to {seg} → security_id={s_id}"
            )
            return s_id

    # Warn only once per (segment, symbol) per session to avoid log floods
    # when a monitoring loop polls repeatedly for a symbol missing from the master.
    warn_key = (segment, tradingsymbol.upper())
    if warn_key not in _warned_missing:
        _warned_missing.add(warn_key)
        logger.warning(
            f"dhan_instruments: security_id not found for "
            f"{exchange}:{tradingsymbol} (segment={segment}). "
            f"Ensure the instrument master is loaded (POST /api/instruments/dhan/refresh). "
            f"[Further warnings for this symbol suppressed until next reload.]"
        )
    return None


def get_instrument_type(exchange: str, tradingsymbol: str) -> Optional[str]:
    """
    Returns the Dhan instrument type (EQUITY, FUTIDX, OPTIDX, FUTSTK, OPTSTK,
    INDEX, …): the scrip master's SEM_INSTRUMENT_NAME, as documented in
    https://dhanhq.co/docs/v2/annexure/#instrument, so it can be passed straight
    to any Dhan API "instrument" field.

    Mirrors get_security_id()'s segment-then-fallback lookup so the two never
    resolve different CSV rows. Returns None if not found, logging only at
    debug (get_security_id() already warns once per missing symbol).
    """
    _maybe_auto_refresh()

    segment = exchange_to_segment(exchange)
    key = (segment, tradingsymbol.upper())
    itype = _instrument_type.get(key)
    if itype:
        return itype

    for (seg, sym), t in _instrument_type.items():
        if sym == tradingsymbol.upper():
            return t

    logger.debug(
        f"dhan_instruments: instrument type not found for "
        f"{exchange}:{tradingsymbol} (segment={segment})."
    )
    return None


def is_loaded() -> bool:
    """True if the instrument master has been loaded at least once."""
    return bool(_lookup)


def instrument_count() -> int:
    return len(_lookup)


def last_loaded_at() -> Optional[str]:
    return _last_loaded.isoformat(timespec="seconds") if _last_loaded else None


def last_error() -> Optional[str]:
    return _load_error


# ── Loader ────────────────────────────────────────────────────────────────────

def _schedule_refresh(name: str) -> None:
    """
    Fire-and-forget schedule of _async_load() — never blocks the caller.

    Callers usually run in asyncio.to_thread() workers with no running loop, where
    asyncio.create_task() raises RuntimeError. So: create_task if already on a
    loop, else run_coroutine_threadsafe onto the captured main loop.
    """
    try:
        asyncio.get_running_loop()
        asyncio.create_task(_async_load(), name=name)
        return
    except RuntimeError:
        pass
    if _main_loop is not None:
        asyncio.run_coroutine_threadsafe(_async_load(), _main_loop)
    else:
        logger.warning(
            f"Dhan instruments: cannot schedule '{name}' — no running loop "
            "and no main loop captured yet."
        )


def _maybe_auto_refresh():
    """
    Trigger a background refresh if the cache is stale OR if the previous
    startup load failed and enough time has passed to retry.
    """
    global _last_loaded, _load_failed_at

    now = datetime.datetime.now()

    # Case 1: startup load failed — retry after RETRY_AFTER_FAILURE_MINS
    if _last_loaded is None:
        if _load_failed_at is None:
            return   # load is still in progress; don't pile on
        age_mins = (now - _load_failed_at).total_seconds() / 60
        if age_mins < RETRY_AFTER_FAILURE_MINS:
            return   # too soon to retry
        # Enough time has passed — attempt a fresh download
        _load_failed_at = now   # reset so we don't spawn multiple concurrent retries
        logger.info(
            "Dhan instruments: retrying failed startup load "
            f"({age_mins:.1f} min since last attempt)."
        )
        _schedule_refresh("dhan_instruments_retry")
        return

    # Case 2: cache is stale (server running overnight)
    age_hours = (now - _last_loaded).total_seconds() / 3600
    if age_hours > REFRESH_AFTER_HOURS:
        _schedule_refresh("dhan_instruments_refresh")


async def async_load() -> bool:
    """
    Async wrapper: downloads and parses the scrip master CSV in a thread
    so the event loop is never blocked.  Returns True on success.
    Call this from main.py lifespan or the refresh endpoint.
    """
    global _main_loop
    if _main_loop is None:
        _main_loop = asyncio.get_running_loop()
    return await asyncio.to_thread(_sync_load)


# internal alias used by _maybe_auto_refresh
_async_load = async_load


def _sync_load() -> bool:
    """
    Synchronous CSV download + parse.  Runs inside asyncio.to_thread().

    Populates _lookup and _reverse in place.  Thread-safe for reads:
    Python's GIL ensures dict assignment is atomic.
    """
    global _lookup, _reverse, _instrument_type, _last_loaded, _load_error, _load_failed_at, _warned_missing

    logger.info("Dhan instruments: downloading scrip master CSV…")
    try:
        resp = requests.get(
            CSV_URL,
            timeout=30,
            headers={"User-Agent": "KiteTerminal/1.0"},
        )
        resp.raise_for_status()
        raw_bytes = resp.content
    except Exception as exc:
        _load_error = f"Download failed: {exc}"
        _load_failed_at = datetime.datetime.now()
        logger.error(f"Dhan instruments: {_load_error}")
        return False

    # ── Parse CSV ─────────────────────────────────────────────────────────
    try:
        text = raw_bytes.decode("utf-8", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        fieldnames = reader.fieldnames or []

        # Detect column names — the CSV has occasionally changed casing/names
        def _col(candidates):
            for c in candidates:
                if c in fieldnames:
                    return c
            return None

        col_sid    = _col(["SEM_SMST_SECURITY_ID", "SECURITY_ID",   "security_id"])
        col_sym    = _col(["SEM_TRADING_SYMBOL",    "TRADING_SYMBOL", "tradingsymbol"])
        col_seg    = _col(["SEM_SEGMENT",           "SEGMENT",        "exchange_segment"])
        col_instr  = _col(["SEM_INSTRUMENT_NAME",   "INSTRUMENT_NAME"])
        # Present only in the new CSV format (see _CSV_SEGMENT_MAP).
        col_exch     = _col(["SEM_EXM_EXCH_ID"])
        col_exp_date = _col(["SEM_EXP_DATE", "EXPIRY_DATE", "expiry_date"])

        if not all([col_sid, col_sym, col_seg]):
            _load_error = (
                f"CSV column detection failed. "
                f"Found: {fieldnames[:10]}. "
                f"Expected SEM_SMST_SECURITY_ID, SEM_TRADING_SYMBOL, SEM_SEGMENT."
            )
            logger.error(f"Dhan instruments: {_load_error}")
            return False

        # Detect CSV format version
        new_format = col_exch is not None
        if new_format:
            logger.info(
                "Dhan instruments: detected new CSV format "
                "(SEM_EXM_EXCH_ID present — reconstructing segment from exchange+type)."
            )

        new_lookup:    Dict[Tuple[str, str], str]           = {}
        new_reverse:   Dict[str, Tuple[str, str]]           = {}
        new_instr_type: Dict[Tuple[str, str], str]          = {}
        _new_expiry: Dict[Tuple[str, str], datetime.date]  = {}
        _today = datetime.date.today()
        skipped = 0

        for row in reader:
            sid      = (row.get(col_sid)  or "").strip()
            sym      = (row.get(col_sym)  or "").strip().upper()
            raw_seg  = (row.get(col_seg)  or "").strip().upper()
            instr    = (row.get(col_instr) or "").strip().upper() if col_instr else ""

            if not sid or not sym or not raw_seg:
                skipped += 1
                continue

            if new_format:
                # Reconstruct the proper Dhan API segment string from exchange + type code.
                exch_id = (row.get(col_exch) or "").strip().upper()
                seg = _CSV_SEGMENT_MAP.get(
                    (exch_id, raw_seg),
                    f"{exch_id}_{raw_seg}"   # safe fallback: "NSE_X" for unmapped combos
                )
            else:
                # Old format: SEM_SEGMENT already contains the full segment string
                seg = raw_seg

            key = (seg, sym)

            # Parse expiry date for collision resolution (derivatives only).
            exp_date: Optional[datetime.date] = None
            if col_exp_date:
                exp_str = (row.get(col_exp_date) or "").strip()
                if exp_str:
                    try:
                        exp_date = datetime.date.fromisoformat(exp_str[:10])
                    except ValueError:
                        pass

            if key in new_lookup:
                # Collision: weekly and monthly index options can share a
                # tradingsymbol within a month. Keep the nearest future expiry so
                # we subscribe to the current-expiry instrument.
                existing_exp = _new_expiry.get(key)
                if exp_date and existing_exp:
                    new_is_future = exp_date >= _today
                    existing_is_future = existing_exp >= _today
                    if new_is_future and existing_is_future:
                        # Both future → keep the nearer (smaller date = weekly/daily)
                        if exp_date < existing_exp:
                            new_lookup[key] = sid
                            new_reverse[sid] = key
                            _new_expiry[key] = exp_date
                    elif new_is_future and not existing_is_future:
                        # New is still live, existing is expired → replace
                        new_lookup[key] = sid
                        new_reverse[sid] = key
                        if instr:
                            new_instr_type[key] = instr
                        _new_expiry[key] = exp_date
                    # else: existing future, new expired → keep existing (no change)
                # If we can't compare dates, keep the existing entry (conservative)
            else:
                new_lookup[key] = sid
                new_reverse[sid] = key
                if instr:
                    new_instr_type[key] = instr
                if exp_date:
                    _new_expiry[key] = exp_date

        # Atomic swap (GIL ensures dict assignment is thread-safe for reads)
        _lookup          = new_lookup
        _reverse         = new_reverse
        _instrument_type = new_instr_type
        _last_loaded     = datetime.datetime.now()
        _load_error    = None
        _load_failed_at = None          # clear failure timestamp on success
        _warned_missing = set()         # reset per-symbol suppression so fresh warnings fire

        logger.info(
            f"Dhan instruments: loaded {len(_lookup):,} instruments "
            f"(skipped {skipped} empty rows)."
        )
        return True

    except Exception as exc:
        _load_error = f"CSV parse error: {exc}"
        logger.error(f"Dhan instruments: {_load_error}", exc_info=True)
        return False
