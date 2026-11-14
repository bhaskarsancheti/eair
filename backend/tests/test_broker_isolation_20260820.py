"""
Regression tests for the 2026-08-21 broker-isolation fix.

Background: app_state.latest_ticks was documented/intended as Zerodha-only,
but backend/dhan_ticker_supervisor.py's _on_tick() wrote raw Dhan security_ids
into it unconditionally. If a Dhan security_id numerically collided with a
live Zerodha instrument_token, the two silently overwrote each other's price
— and that cache was read directly, with no broker check, by six live
order-execution paths (SL/Target, manual exit, partial buy, TIF fallback,
iceberg chunks, EOD forced-close).

The fix introduces broker_interface.Token — a frozen dataclass pairing a raw
instrument id with the broker it belongs to — as the only way
BaseBroker.get_instrument_token() may report an id, and app_state.ltp_for_trade()
as the single, Token-typed, broker-checked price lookup every execution and
display path now goes through. A Token that doesn't match a known broker (or
a bare non-Token value) raises BrokerIsolationError rather than silently
resolving to the wrong cache.

These tests exercise the REAL production code (Token, BrokerIsolationError,
app_state.ltp_for_trade, db_trades.create_trade, db_iceberg.create_iceberg,
routers.holdings.monitor_holding, dhan_ticker_supervisor's real _on_tick, and
loops.positions_poller._fetch_broker_positions) — not reimplementations of it.
"""
import asyncio
import contextlib
import time
import types

import pytest

import app_state
from broker_interface import BrokerIsolationError, Token, token_for
from db_models import Trade, IcebergOrder
from db_trades import create_trade
from db_iceberg import create_iceberg


# ── Shared fixtures-as-helpers (kept plain, not pytest.fixture, so this file
# runs identically whether pytest-collected for real or driven manually) ────

def _make_dhan_trade(instrument_token, **overrides):
    kwargs = dict(
        tradingsymbol="GVTD", exchange="NSE", product="MIS", direction="BUY",
        quantity=10, entry_price=40.0, status="MONITORING", broker="dhan",
    )
    kwargs.update(overrides)
    return create_trade(instrument_token=instrument_token, **kwargs)


def _clear_price_caches():
    app_state.latest_ticks.clear()
    app_state.dhan_ltp_by_sid.clear()
    app_state.dhan_ltp_ts.clear()
    if hasattr(app_state, "dhan_prev_close_by_sid"):
        app_state.dhan_prev_close_by_sid.clear()
    app_state.prev_close_cache.clear()


# ── 1. Token / BrokerIsolationError basics ──────────────────────────────────

def test_token_str_and_equality_are_broker_scoped():
    z = Token(value=738561, broker="zerodha")
    d = Token(value=738561, broker="dhan")
    assert str(z) == "zerodha:738561"
    assert str(d) == "dhan:738561"
    # Same numeric value, different broker -> NOT equal. This is the whole
    # point of Token: broker is part of identity, not a side channel a caller
    # can forget to check.
    assert z != d
    assert z == Token(value=738561, broker="zerodha")


def test_token_for_normalises_and_validates_broker():
    t = token_for(999, "DHAN")
    assert t == Token(value=999, broker="dhan")
    with pytest.raises(BrokerIsolationError):
        token_for(1, "kraken")


# ── 2. ltp_for_trade: the core collision-prevention property ───────────────

def test_ltp_for_trade_same_numeric_value_different_broker_no_collision():
    """The crux of the whole fix: a Zerodha instrument_token and a Dhan
    security_id that happen to share the same integer must resolve to two
    independent, correct prices — never one clobbering the other."""
    _clear_price_caches()
    COLLIDING_VALUE = 738561
    app_state.latest_ticks[COLLIDING_VALUE] = 1500.0     # Zerodha's real price
    app_state.dhan_ltp_by_sid[COLLIDING_VALUE] = 42.75    # Dhan's real, unrelated price

    z_token = Token(value=COLLIDING_VALUE, broker="zerodha")
    d_token = Token(value=COLLIDING_VALUE, broker="dhan")

    assert app_state.ltp_for_trade(z_token) == 1500.0
    assert app_state.ltp_for_trade(d_token) == 42.75

    # Negative control: this is exactly what the SIX pre-fix execution
    # consumers did — app_state.latest_ticks.get(trade.instrument_token, 0),
    # with no broker check at all. Prove that really was wrong for the Dhan
    # trade, so this test is not vacuous.
    old_buggy_read = app_state.latest_ticks.get(COLLIDING_VALUE, 0)
    assert old_buggy_read == 1500.0          # the OLD code would have used Zerodha's price...
    assert old_buggy_read != 42.75           # ...for what should have been a Dhan trade.


def test_ltp_for_trade_rejects_non_token():
    with pytest.raises(BrokerIsolationError):
        app_state.ltp_for_trade(738561)   # bare int — the pre-fix calling convention
    with pytest.raises(BrokerIsolationError):
        app_state.ltp_for_trade(Token(value=1, broker="kraken"))


# ── 3. DB-write choke points: Token in, plain int stored ────────────────────

def test_create_trade_unwraps_token_to_plain_int():
    tok = Token(value=424242, broker="dhan")
    trade = _make_dhan_trade(tok)
    assert trade.instrument_token == 424242
    assert not isinstance(trade.instrument_token, Token)


def test_create_trade_still_accepts_bare_int():
    # Defensive isinstance() unwrap: legacy / not-yet-migrated callers (e.g. a
    # MagicMock-based test double) must keep working unchanged for a bare int.
    t1 = create_trade(
        tradingsymbol="X1", exchange="NSE", product="MIS", direction="BUY",
        quantity=1, entry_price=1.0, instrument_token=555444, broker="zerodha",
    )
    assert t1.instrument_token == 555444


def test_create_trade_rejects_none_instrument_token():
    """
    [2026-09-02 FIX] instrument_token=None was NEVER actually safe to store —
    Trade.instrument_token has been a NOT NULL DB column since the repo's
    first commit, so this always crashed with an opaque sqlite3.IntegrityError
    deep inside a SQLAlchemy flush. This test used to assert the opposite
    (that None was silently accepted and stored as NULL) — that assertion was
    never true against the real schema; it just happened to not be exercised
    until routers/holdings.py's Dhan branch could actually reach this call
    with token=None (a failed security_id lookup on a brand-new holding).
    The real fix is a clean, actionable ValueError raised BEFORE the DB flush
    — not making the column nullable, since a trade with no instrument_token
    can never be matched to a live price tick for SL/Target purposes anyway
    (every None-token trade would collide on the same lookup key).
    """
    with pytest.raises(ValueError, match="instrument_token"):
        create_trade(
            tradingsymbol="X2", exchange="NSE", product="MIS", direction="BUY",
            quantity=1, entry_price=1.0, instrument_token=None, broker="zerodha",
        )


def test_create_iceberg_unwraps_token_to_plain_int():
    trade = _make_dhan_trade(Token(value=111222, broker="dhan"))
    iceberg = create_iceberg(
        tradingsymbol="GVTD", exchange="NSE", product="MIS", direction="BUY",
        total_quantity=100, chunk_size=25, order_type="MARKET",
        instrument_token=Token(value=777333, broker="dhan"),
        trade_id=trade.id,
    )
    assert iceberg.instrument_token == 777333
    assert not isinstance(iceberg.instrument_token, Token)


# ── 4. routers/holdings.py comparison-bug fix ────────────────────────────────

@pytest.mark.asyncio
async def test_holdings_monitor_unchanged_token_does_not_spuriously_rewrite():
    """Pre-fix: app_state.broker.get_instrument_token() started returning a
    Token instead of a bare int; monitor_holding() compared it directly to
    primary.instrument_token (a bare int DB column). A dataclass's __eq__
    returns False for a type mismatch, so `token != primary.instrument_token`
    was ALWAYS True — every single call "corrected" an unchanged token, and
    since instrument_token is an Integer column, persisting a raw Token there
    would fail outright. This test proves the fix: an unwrapped, unchanged
    value must not trigger a rewrite, and a genuinely different value still
    must."""
    import routers.holdings as H

    _clear_price_caches()
    existing = create_trade(
        tradingsymbol="RELIANCE", exchange="NSE", product="CNC", direction="BUY",
        quantity=10, entry_price=100.0, instrument_token=738561,
        status="MONITORING", broker="zerodha",
    )

    # Silence everything this endpoint does besides the comparison/write we
    # are testing.
    H.get_monitoring_trades_for_symbol = lambda sym, broker=None: [existing]
    H.update_trade_exits = lambda *a, **k: None
    H.transition_trade_status = lambda *a, **k: None
    H.log_event = lambda *a, **k: None
    H.supervisor.resubscribe = lambda: None
    H.dhan_supervisor.resubscribe = lambda: None

    class _UnchangedTokenBroker:
        def get_instrument_token(self, exchange, tradingsymbol):
            return Token(value=738561, broker="zerodha")   # same value already stored

    app_state.broker = _UnchangedTokenBroker()
    app_state.active_broker_name = "zerodha"

    req = types.SimpleNamespace(
        tradingsymbol="RELIANCE", exchange="NSE", product="CNC", direction="BUY",
        quantity=10, avg_price=100.0, target_price=None, sl_price=None,
        broker=None, instrument_token=None,
    )
    result = await H.monitor_holding(req)
    assert result["updated"] is True

    from database import get_trade_by_id
    refreshed = get_trade_by_id(existing.id)
    assert refreshed.instrument_token == 738561
    assert not isinstance(refreshed.instrument_token, Token)

    # Now prove a GENUINE change still corrects it (the fix didn't neuter the
    # legitimate correction path).
    class _ChangedTokenBroker:
        def get_instrument_token(self, exchange, tradingsymbol):
            return Token(value=999111, broker="zerodha")

    app_state.broker = _ChangedTokenBroker()
    result2 = await H.monitor_holding(req)
    assert result2["updated"] is True
    refreshed2 = get_trade_by_id(existing.id)
    assert refreshed2.instrument_token == 999111


# ── 5. dhan_ticker_supervisor._on_tick: the unconditional cross-write fix ───

@pytest.mark.asyncio
async def test_dhan_tick_does_not_corrupt_colliding_zerodha_price():
    """Feeds a synthetic Dhan MarketFeed tick whose security_id equals a value
    already cached as a live Zerodha instrument_token in latest_ticks, through
    the REAL dhan_ticker_supervisor._on_tick(), and asserts the Zerodha price
    is untouched — the crux of the step-7 fix."""
    from dhan_ticker_supervisor import dhan_supervisor

    _clear_price_caches()
    COLLIDING_VALUE = 654321
    app_state.latest_ticks[COLLIDING_VALUE] = 1500.0   # genuine Zerodha price
    app_state.tick_queue = None  # sidestep needing a real asyncio.Queue here

    dhan_supervisor._running = True
    dhan_supervisor._generation = 0

    tick = {"Security Id": str(COLLIDING_VALUE), "LTP": "42.75", "Close": "40.10"}
    await dhan_supervisor._on_tick(tick, gen=0)

    assert app_state.latest_ticks[COLLIDING_VALUE] == 1500.0, (
        "Dhan tick must never write into the Zerodha-only latest_ticks cache"
    )
    assert app_state.dhan_ltp_by_sid[COLLIDING_VALUE] == 42.75
    assert COLLIDING_VALUE not in app_state.prev_close_cache, (
        "Dhan prev-close must land in dhan_prev_close_by_sid, never the shared "
        "(Zerodha) prev_close_cache"
    )


# ── 6. loops/positions_poller.py — pin the already-fixed (2026-08-19) state ──

@pytest.mark.asyncio
async def test_dhan_positions_never_populate_day_change_cache_or_get_zerodha_token():
    """Regression pin: a Dhan position row must never resolve a Zerodha
    instrument_token and must never source its day-change % from
    app_state.day_change_cache (the Zerodha-only cache written exclusively by
    ticker_supervisor.py). This behaviour predates this task's fix
    (2026-08-19), but belongs in this suite so a future change can't silently
    reintroduce the cross-broker read this whole audit is about."""
    import loops.positions_poller as PP

    app_state.day_change_cache.clear()
    # Poison the cache the way a real collision would: if a Dhan position's
    # security_id were ever used to probe day_change_cache, this is the wrong
    # value it would wrongly pick up.
    app_state.day_change_cache[16783] = 99.9

    class _FakeDhanBroker:
        def get_positions(self):
            return [{
                "tradingsymbol": "GVTD", "exchange": "NSE", "product": "MIS",
                "quantity": 10, "buy_quantity": 10, "sell_quantity": 0,
                "average_price": 40.0, "last_price": 42.0,
                "instrument_token": None,      # Dhan normalisation: never a Kite token
                "day_change_percentage": 0,
                "security_id": "16783",
            }]

    rows, ok = await PP._fetch_broker_positions("dhan", _FakeDhanBroker())
    assert ok is True
    assert len(rows) == 1
    row = rows[0]
    assert row["instrument_token"] is None
    # Must NOT have picked up the (wrong, colliding) day_change_cache[16783]
    # value — falls through to the broker's own (here: 0) day_change_percentage.
    assert row["day_change_pct"] == 0
