"""
app_state.py — Shared mutable state across all backend modules.

Keeping this in one place prevents circular imports and makes the
concurrency model explicit: everything contends for the same rate limiter.

NOTE: asyncio primitives (Queue, Lock) must be created INSIDE the event
loop on Python 3.9.  Do not instantiate them at module level.
Call init_lock() from the FastAPI lifespan before starting any tasks.

─── Concurrency Model ────────────────────────────────────────────────────────
Order placement goes through a TokenBucketQueue that provides:
  1. Rate limiting    — max 3 operations/s, under Zerodha's ~200 req/min limit.
  2. Priority         — emergency exits before manual overrides before iceberg chunks.
  3. Mutual exclusion — burst=1: one critical section at a time (no TOCTOU
                        double-exit race).

Priority constants (lower int = higher urgency):
  Priority.EMERGENCY (0) — SL / Target exits in synthetic_engine
  Priority.OVERRIDE  (1) — Manual exits/entries from command_worker
  Priority.ICEBERG   (2) — Sequential iceberg chunks from iceberg_executor

Usage:
    async with app_state.rate_limiter.acquire(app_state.Priority.EMERGENCY):
        await kite_client.place_exit_order(...)
"""
import asyncio
from metrics import circuit_breaker_open_gauge, active_positions_gauge
import datetime
import heapq
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Dict, Set, Optional
from fastapi import WebSocket

from broker_interface import BrokerIsolationError, Token

if TYPE_CHECKING:
    from broker_interface import BaseBroker


# ── Priority constants ────────────────────────────────────────────────────────

class Priority:
    """Lower int = higher urgency (min-heap ordering)."""
    EMERGENCY = 0   # SL/Target exits fired by synthetic_engine — protect capital first
    OVERRIDE  = 1   # Manual exits/entries enqueued by command_worker
    ICEBERG   = 2   # Sequential iceberg entry chunks — lowest urgency, high frequency


# ── Token Bucket Priority Queue ───────────────────────────────────────────────

class TokenBucketQueue:
    """
    Async rate limiter with min-heap priority queue.

    Parameters
    ----------
    rate  : float — tokens released per second (default 3.0 → 180 req/min,
                    ~10 % under Zerodha's 200 req/min cap).
    burst : int   — maximum concurrent token holders (default 1 → full
                    mutual exclusion; no TOCTOU races possible).

    Design
    ------
    Starts full. acquire() takes a free token or waits in the priority heap.
    On exit, _release_after_delay() waits one interval, then wakes the
    top-priority waiter or refills the bucket — so release is tied to
    operation completion + rate interval (mutual exclusion AND rate limit).

    Heap element: (priority, counter, event). counter is a unique monotonic
    tie-breaker: equal priorities are FIFO and Events are never compared.
    """

    def __init__(self, rate: float = 3.0, burst: int = 1):
        self._interval = 1.0 / rate    # 0.333 s minimum between consecutive ops
        self._burst    = burst
        self._tokens   = burst         # start full
        self._heap: list = []          # min-heap of (priority, counter, event)
        self._counter  = 0             # monotonic FIFO tie-breaker
        self._lock: Optional[asyncio.Lock] = None

    def _start(self):
        """Initialise asyncio primitives — must be called inside the event loop."""
        self._lock = asyncio.Lock()

    async def _release_after_delay(self):
        """After an operation: wait one interval, then wake the top-priority
        waiter or refill the bucket."""
        await asyncio.sleep(self._interval)
        async with self._lock:
            if self._heap:
                _priority, _counter, event = heapq.heappop(self._heap)
                event.set()                              # wake the highest-priority waiter
            elif self._tokens < self._burst:
                self._tokens += 1                        # bucket not full, no waiters → refill

    @asynccontextmanager
    async def acquire(self, priority: int = Priority.ICEBERG):
        """
        Async context manager that gates execution behind the rate limiter.

        Lower priority int = served first:
          Priority.EMERGENCY (0) jumps ahead of Priority.ICEBERG (2).

        Guarantees:
          • At most `burst` (default 1) concurrent holders → mutual exclusion.
          • At most `rate` operations per second → API safety.
          • Emergency exits are never starved behind iceberg chunks.

        Example::

            async with app_state.rate_limiter.acquire(app_state.Priority.EMERGENCY):
                fresh = get_trade_by_id(trade.id)
                if fresh.status != "MONITORING":
                    return           # ← finally still runs, token released correctly
                await kite_client.place_exit_order(...)
        """
        event = asyncio.Event()
        needs_wait = False

        async with self._lock:
            if self._tokens > 0:
                self._tokens -= 1          # token available → consume immediately, no wait
            else:
                needs_wait = True
                self._counter += 1
                heapq.heappush(self._heap, (priority, self._counter, event))

        if needs_wait:
            await event.wait()             # suspend until _release_after_delay grants us a token

        try:
            yield
        finally:
            # Fire-and-forget release; does not block the caller.
            asyncio.create_task(
                self._release_after_delay(),
                name=f"rate_limiter_release_p{priority}",
            )


# ── Broker registry ───────────────────────────────────────────────────────────
# `broker`             — active BaseBroker (default for orders with no broker).
# `broker_registry`    — instances by lowercase name ("zerodha", "dhan"); set in init_lock().
# `active_broker_name` — mirrors settings.ACTIVE_BROKER; updated on switch.
broker: Optional["BaseBroker"] = None
broker_registry: Dict[str, "BaseBroker"] = {}
active_broker_name: str = "zerodha"

# ── Queues (initialised in init_lock) ─────────────────────────────────────────
tick_queue: Optional[asyncio.Queue] = None
command_queue: Optional[asyncio.Queue] = None

# ── Rate limiter ──────────────────────────────────────────────────────────────
# 3 tokens/second, burst=1 (serial execution + priority ordering).
rate_limiter: Optional[TokenBucketQueue] = None

# ── WebSocket clients ─────────────────────────────────────────────────────────
connected_ws_clients: Set[WebSocket] = set()

# ── In-memory price cache ─────────────────────────────────────────────────────
# { kite instrument_token: last_price } — Zerodha feed ONLY.
latest_ticks: Dict[int, float] = {}

# { dhan_security_id: last_price } — Dhan's own LTP store, written by
# DhanTickerSupervisor._on_tick() and the REST fallback. Never mixed with
# latest_ticks (security_ids and Kite tokens are unrelated integer spaces).
dhan_ltp_by_sid: Dict[int, float] = {}

# { dhan_security_id: time.monotonic() stamp } of each dhan_ltp_by_sid write.
# Compare with time.monotonic(), NEVER time.time(). Entries older than
# _DHAN_LTP_STALE_SECS must not be served as live (fall back to REST).
dhan_ltp_ts: Dict[int, float] = {}

# { dhan_security_id: previous session close } — Dhan-only counterpart of
# prev_close_cache, from the Quote tick's "Close". Kept separate so a Dhan
# security_id can never collide with and overwrite a Kite token's value.
dhan_prev_close_by_sid: Dict[int, float] = {}

# Max age (s) of a dhan_ltp_by_sid entry: two 30 s Dhan WS heartbeat cycles.
_DHAN_LTP_STALE_SECS: float = 60.0


def ltp_for_trade(token: Token, exchange: str = None, tradingsymbol: str = None):
    """Resolve the live LTP for a trade/position from a broker-tagged Token.

    THE single price lookup for both display and order execution (exits,
    TIF, iceberg, EOD close). Requiring a Token makes the broker inseparable
    from the id, so a Dhan security_id that numerically equals a Kite token
    can never return the wrong instrument's price.

    Strict broker isolation: Zerodha Tokens read `latest_ticks`; Dhan Tokens
    read ONLY `dhan_ltp_by_sid` (Dhan WS ticks + Dhan REST fallback). Never
    falls back to the other broker's feed, even when one is degraded.
    Returns the LTP or None (that broker's feed has nothing cached).

    Raises BrokerIsolationError if `token` is not a Token or has an unknown
    broker — fail loudly rather than probe the wrong cache.

    `exchange` / `tradingsymbol` are accepted for call-site compatibility
    only; they are not used in the lookup.
    """
    if not isinstance(token, Token):
        raise BrokerIsolationError(
            f"ltp_for_trade requires a Token, got {type(token).__name__}: {token!r}"
        )
    if token.broker == "dhan":
        if token.value is not None:
            return dhan_ltp_by_sid.get(token.value)
        return None
    if token.broker == "zerodha":
        return latest_ticks.get(token.value)
    raise BrokerIsolationError(f"ltp_for_trade: unknown broker on Token: {token!r}")

# ── Positions snapshot cache ─────────────────────────────────────────────────
# Written by loops/positions_poller.py every 2.5 s; served by /api/positions
# so frontend polls never hit the broker directly.
cached_positions:     list  = []
cached_positions_ts:  float = 0.0
# Brokers whose positions fetch FAILED on the latest poll:
# [{broker, degraded_for_s, stale_age_s, rows_shown, rows_dropped, error}, ...]
# Lets the UI tell "no positions" apart from "could not reach the broker".
positions_degraded:   list  = []
_POSITIONS_CACHE_TTL: float = 5.0   # seconds — serve cache if fresher than this

# ── Funds / margin cache ──────────────────────────────────────────────────────
# Shared across routers; the 15 s TTL prevents margin-figure flicker.
funds_cache:     dict  = {}
funds_cache_ts:  float = 0.0
_FUNDS_CACHE_TTL: float = 15.0  # seconds

# { kite instrument_token: previous close } from KiteTicker ohlc.close
# (MODE_QUOTE+). The reference for day change %, matching Zerodha's "Chg.".
prev_close_cache: Dict[int, float] = {}

# { instrument_token: day_change_pct }
# = (last_price - prev_close) / prev_close * 100  (vs yesterday's close, NOT today's open)
day_change_cache: Dict[int, float] = {}

# ── Ticker health ─────────────────────────────────────────────────────────────
ticker_connected: bool = False
ticker_reconnect_count: int = 0

# ── Dhan runtime auth flag ────────────────────────────────────────────────────
# True only after a Dhan login/restore in this process; False on start and
# logout. Read by DhanBroker.is_connected() so the badge reflects the real
# session, not just a token in .env.
dhan_authenticated: bool = False

# ── Main event loop handle ────────────────────────────────────────────────────
# Captured in the FastAPI lifespan. Worker threads (where get_running_loop()
# raises) use it with asyncio.run_coroutine_threadsafe(), e.g. so a Dhan
# token death detected on a worker thread still triggers a heal instead of
# being dropped.
main_loop = None

# Set True when a Dhan token has been CONFIRMED dead but the confirming code
# could not schedule the heal itself. The auth watchdog acts on this directly,
# without re-proving what was already proven.
dhan_heal_requested: bool = False

# ── Pre-computed market protection prices ────────────────────────────────────
# { instrument_token: { "BUY": float, "SELL": float } }
# Updated on every tick in ticker_supervisor._on_ticks() so trigger-fire time
# needn't compute ltp * (1 ± pct).
protection_price_cache: Dict[int, dict] = {}

# ── Tick-size cache ───────────────────────────────────────────────────────────
# { "NSE:RELIANCE": (0.05, <cached_at timestamp>), "NFO:NIFTY25MAYFUT": (0.05, <ts>) }
# Filled lazily by execute_trade(); cached_at is time.time(). Entries older
# than 24 h are re-fetched so exchange tick-size changes are picked up.
tick_size_cache: Dict[str, tuple] = {}

# ── OHLC chart cache ──────────────────────────────────────────────────────────
# { "EXCHANGE:SYMBOL:timeframe": (cached_at_epoch: float, payload: dict) }
# Written by chart_data.get_candles(); per-timeframe TTL so chart cards on
# the same symbol don't each hit the broker history API.
ohlc_cache: Dict[str, tuple] = {}

# ── Instrument subscription token sets ───────────────────────────────────────
# Set by database.set_holding_tokens() / set_position_tokens(); read by
# get_active_instrument_tokens() and ltp_poll.py.
holding_tokens:  set = set()
position_tokens: set = set()

# ── LTP poll loop lock ────────────────────────────────────────────────────────
# Prevents overlapping poll iterations when a REST call outlasts the 3 s
# interval. Created in init_lock().
ltp_poll_lock: Optional[asyncio.Lock] = None

# ── Active trade counter ──────────────────────────────────────────────────────
# Maintained by database create/transition; seeded in init_lock(). Lets
# /api/health avoid a DB query.
active_trade_count: int = 0

# ── Graceful shutdown ─────────────────────────────────────────────────────────
# shutdown_requested: set before tasks are cancelled; loops check it before
# sleeping. _background_tasks: every startup task, cancelled together on shutdown.
shutdown_requested: bool = False
# True if the startup Alembic migration failed (reported by /api/health).
schema_migration_failed: bool = False
_background_tasks: list = []   # asyncio.Task objects — cancelled on SHUTDOWN


# ── Active trade cache ────────────────────────────────────────────────────────
# Avoids SQLite reads on every tick. _trade_cache holds open + pending
# trades; _trade_cache_dirty forces a reload (set by trade create/status/
# entry-price changes). Mutated only from asyncio coroutines; the KiteTicker
# thread only writes latest_ticks.

_trade_cache: list = []           # List[Trade ORM objects]
_trade_cache_dirty: bool = True   # start dirty so first access always loads from DB

# ── Authoritative EOD-protected trade set ────────────────────────────────────
# Trade IDs with day_close_sl_enabled. Updated synchronously in
# update_day_close_sl() before cache invalidation, so the tick engine never
# sees a stale EOD flag. Rebuilt from DB on every dirty reload.
_eod_active_trades: set = set()

# ── Iceberg registry ──────────────────────────────────────────────────────────
# { iceberg DB id: runtime dict } — iceberg_executor state between loop
# iterations without hitting SQLite.
iceberg_runtime: Dict[int, dict] = {}

# ── Shared order-book snapshot ────────────────────────────────────────────────
# Written by order_sync every 4 s ({str(order_id): raw broker order}); read by
# iceberg_executor to avoid a duplicate order-book fetch.
# latest_orders_ts: time.time() of last write (0.0 = never).
latest_orders:    Dict[str, dict] = {}
latest_orders_ts: float           = 0.0
# iceberg_executor uses the snapshot only if newer than this (2 × order_sync cadence).
_ORDERS_CACHE_TTL: float = 8.0


# ── Daily loss circuit breaker ────────────────────────────────────────────────
# day_realized_pnl : today's realized P&L from filled exits (unrealized is
#                    excluded to avoid tripping on temporary drawdowns).
# circuit_breaker_tripped : True once day_realized_pnl <= limit; blocks new
#                           entries, exits always proceed.
# circuit_breaker_limit   : settings.DAILY_LOSS_LIMIT; runtime-editable.
# circuit_breaker_tripped_at / _reset_at : ISO timestamps.

day_realized_pnl: float = 0.0
# IST date (YYYY-MM-DD) that day_realized_pnl belongs to.
day_pnl_date: str = ""
circuit_breaker_tripped: bool = False
circuit_breaker_limit: float = 0.0
circuit_breaker_tripped_at: str = ""
circuit_breaker_reset_at: str = ""

# Reset whenever the breaker resets so the Telegram alert fires once per trip.
_cb_telegram_sent: bool = False


def update_day_pnl(delta: float) -> None:
    """
    Add delta to today's realized P&L and evaluate the circuit breaker.
    Call this after every confirmed exit (SL, target, manual).
    delta is positive for a profit, negative for a loss.
    Returns True if the circuit breaker just tripped on this call.
    """
    global day_realized_pnl, circuit_breaker_tripped, circuit_breaker_tripped_at
    day_realized_pnl += delta
    _evaluate_circuit_breaker()


def _ist_today():
    from utils import ist_now
    return ist_now().date()


def refresh_day_pnl(reason: str = "") -> bool:
    """
    Recompute today's realized P&L from FILLED exit orders
    (db_orders.compute_day_realized_pnl, keyed by IST date) and re-evaluate
    the breaker. Derived from fills, not a running sum, so a long-running
    process never carries yesterday's P&L into today.

    On a new IST day the tripped breaker is cleared automatically
    (CIRCUIT_BREAKER_DAY_RESET) — a daily loss limit is a per-day rule.

    Returns True iff this call newly tripped the breaker (caller alerts).
    Never raises.
    """
    global day_realized_pnl, day_pnl_date, circuit_breaker_tripped, \
        circuit_breaker_tripped_at, _cb_telegram_sent
    _log = logging.getLogger("app_state")
    try:
        today = _ist_today()
        today_s = today.isoformat()
        if day_pnl_date and day_pnl_date != today_s:
            _was = circuit_breaker_tripped
            _prev_pnl = day_realized_pnl
            circuit_breaker_tripped    = False
            circuit_breaker_tripped_at = ""
            _cb_telegram_sent          = False
            try:
                circuit_breaker_open_gauge.set(0)
            except Exception:
                pass
            _log.info(
                f"Day P&L rollover {day_pnl_date} -> {today_s}: previous day "
                f"₹{_prev_pnl:+.2f}, breaker was_tripped={_was} -> cleared."
            )
            try:
                from database import log_event
                log_event(None, "CIRCUIT_BREAKER_DAY_RESET", {
                    "from_date": day_pnl_date, "to_date": today_s,
                    "previous_day_pnl": round(_prev_pnl, 2), "was_tripped": _was,
                })
            except Exception:
                pass
        from db_orders import compute_day_realized_pnl
        pnl, _n = compute_day_realized_pnl(today)
        day_realized_pnl = pnl
        day_pnl_date = today_s
        _was_tripped = circuit_breaker_tripped
        _evaluate_circuit_breaker()
        return (not _was_tripped) and circuit_breaker_tripped
    except Exception as exc:
        _log.warning(f"refresh_day_pnl({reason}) failed (non-fatal): {exc}")
        return False


def maybe_roll_day_pnl() -> bool:
    """Cheap per-cycle check: recompute only when the IST date changed."""
    if day_pnl_date != _ist_today().isoformat():
        return refresh_day_pnl("ist_rollover")
    return False


def _evaluate_circuit_breaker() -> None:
    """Re-check whether the breaker should trip based on current day P&L."""
    global circuit_breaker_tripped, circuit_breaker_tripped_at, _cb_telegram_sent
    limit = circuit_breaker_limit
    if limit >= 0:          # 0 = disabled, positive limit makes no sense as a loss gate
        return
    if not circuit_breaker_tripped and day_realized_pnl <= limit:
        circuit_breaker_tripped    = True
        circuit_breaker_tripped_at = datetime.datetime.now().isoformat(timespec='seconds')
        circuit_breaker_open_gauge.set(1)
        logging.getLogger("app_state").warning(
            f"CIRCUIT BREAKER TRIPPED: day P&L ₹{day_realized_pnl:+.2f} reached limit ₹{limit:+.2f}. "
            "All new entries blocked until manual reset."
        )
    elif circuit_breaker_tripped and day_realized_pnl > limit:
        # P&L back above the limit: re-arm the alert for a second trip.
        _cb_telegram_sent = False


def init_lock():
    """
    Must be called from inside the asyncio event loop (FastAPI lifespan startup).

    Initialises:
      • TokenBucketQueue rate limiter
      • tick and command queues
      • Broker registry (KiteBroker + DhanBroker) and the active broker

    Broker imports are deferred here to avoid circular imports. The active
    broker always starts as "zerodha" (see below).
    """
    global rate_limiter, tick_queue, command_queue, broker, broker_registry, active_broker_name
    from config import settings

    rate_limiter  = TokenBucketQueue(rate=3.0, burst=1)
    rate_limiter._start()
    tick_queue    = asyncio.Queue(maxsize=10_000)
    command_queue = asyncio.Queue()

    # asyncio primitives must be created inside the event loop.
    global ltp_poll_lock
    ltp_poll_lock = asyncio.Lock()

    from db_base import init_write_lock
    init_write_lock()

    # ── Register all known brokers ────────────────────────────────────────────
    from kite_broker import KiteBroker
    from dhan_broker import DhanBroker
    broker_registry["zerodha"] = KiteBroker()
    broker_registry["dhan"]    = DhanBroker()

    # ── Restore active broker from settings ───────────────────────────────────
    # Always boot with Zerodha active; Dhan is chosen per order via the order
    # form's broker selector. Each trade still monitors its own broker's feed.
    preferred = "zerodha"

    active_broker_name = preferred
    broker             = broker_registry[preferred]

    # ── Circuit breaker: load limit from settings ─────────────────────────────
    global circuit_breaker_limit
    circuit_breaker_limit = settings.DAILY_LOSS_LIMIT

    # ── Circuit breaker: derive today's day P&L from filled exit orders ──────
    # From fills, so partial exits are counted.
    refresh_day_pnl("startup")
    logging.getLogger("app_state").info(
        f"Circuit breaker: day realized P&L ({day_pnl_date} IST) = ₹{day_realized_pnl:+.2f}"
    )

    # Seed active_trade_count so /api/health never needs a query.
    global active_trade_count
    try:
        from database import get_active_trades as _gat
        active_trade_count = len(_gat())
        import logging as _log2
        _log2.getLogger("app_state").info(
            f"Active trade counter seeded: {active_trade_count} MONITORING trade(s)."
        )
    except Exception as _tc_exc:
        import logging as _log2
        _log2.getLogger("app_state").warning(f"Could not seed active_trade_count: {_tc_exc}")
