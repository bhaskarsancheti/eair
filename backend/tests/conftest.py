"""
conftest.py — Shared fixtures for all test modules.

Design decisions:
  - Set DATABASE_PATH env var at MODULE LEVEL (before any app import) so that
    config.Settings picks it up when it is first instantiated.
  - Each test gets a FRESH in-memory SQLite database via monkeypatch on
    database.SessionLocal — no test can pollute another.
  - app_state is stubbed out so tests never need the full FastAPI app to start.
  - Broker responses are injected via the MockBrokerResponses helper which lets
    each test configure exactly what the broker should return.
"""

import os
import sys
import tempfile
import datetime
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch
from typing import Optional

# ── Must happen BEFORE any app module is imported ────────────────────────────
# config.py reads DATABASE_PATH at class-instantiation time.  Setting the env
# var here (module-level in conftest, before pytest collects tests) ensures the
# settings object sees the temp path and never touches ~/.kite-terminal/.
_tmp_dir = tempfile.mkdtemp()
_test_db_path = os.path.join(_tmp_dir, "test_trading.db")
os.environ["DATABASE_PATH"]      = _test_db_path
os.environ.setdefault("KITE_API_KEY",          "test_key")
os.environ.setdefault("KITE_API_SECRET",       "test_secret")
os.environ.setdefault("KITE_ACCESS_TOKEN",     "test_kite_token")
os.environ.setdefault("DHAN_CLIENT_ID",        "test_dhan_client")
os.environ.setdefault("DHAN_ACCESS_TOKEN",     "test_dhan_token")
os.environ.setdefault("TERMINAL_JWT_SECRET",   "test_jwt_secret_32_chars_min!")
os.environ.setdefault("TELEGRAM_BOT_TOKEN",    "")
os.environ.setdefault("TELEGRAM_CHAT_ID",      "")
# [2026-09-02 FIX] config.py's Settings loads backend/.env (env_file=".env",
# a path resolved relative to cwd, i.e. wherever `pytest` is invoked from --
# normally the repo's real backend/.env, since that's what a developer runs
# tests from). Every field ABOVE this comment is overridden by an explicit
# env var before Settings() is ever instantiated, so pytest never touches
# the real values for those regardless of whether a real .env is present.
# TERMINAL_USERNAME/TERMINAL_PASSWORD were missing from that list: with a
# real .env present (e.g. a developer's own checkout, not a bare CI clone),
# Settings() picked up the real TERMINAL_USERNAME straight off disk, so a
# test that logs in with a correct password but no username failed the
# username_ok check in routers/auth.py::do_login against a real, unrelated
# value it had no way to know about. Login/session tests should never be
# able to observe -- let alone depend on -- a developer's real credentials.
os.environ.setdefault("TERMINAL_USERNAME",     "")
os.environ.setdefault("TERMINAL_PASSWORD",     "")
os.environ["ALLOW_NO_PASSWORD"] = "True"   # never write a generated password to a real .env

# Add backend directory to path so test files can import app modules directly
BACKEND_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(BACKEND_DIR))

# ── Standard imports (after env vars are set) ─────────────────────────────────
import pytest
from unittest.mock import AsyncMock
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


# ── Per-test fresh database ───────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fresh_test_db(monkeypatch):
    """
    Replaces SessionLocal with a fresh in-memory SQLite for each test.
    Also stubs out invalidate_trade_cache() so tests don't need app_state running.

    autouse=True means every test gets this automatically — no need to declare it
    in individual test functions.

    [2026-09-02 FIX] This fixture used to monkeypatch database.SessionLocal /
    database.invalidate_trade_cache -- but database.py just does
    `from db_base import SessionLocal` / `from db_trades import
    invalidate_trade_cache`, a plain import that binds a SEPARATE name in
    database.py's own namespace to the same object db_base.py/db_trades.py
    point to. Patching database.SessionLocal never touched the name that
    db_base.get_db() actually resolves at call time (db_base.py's own
    module global), so every real DB helper (db_trades.py, db_orders.py,
    etc. -- all of which import get_db directly from db_base, not through
    database.py) kept using the ONE real engine created at db_base import
    time, bound to conftest's temp DATABASE_PATH file -- a real SQLite file
    on disk, not production data, but shared and accumulating state across
    the ENTIRE test session rather than reset per test as this fixture's own
    docstring always claimed. Same bug, same fix, for invalidate_trade_cache
    (db_trades.py calls its own module-level function directly, never through
    database.invalidate_trade_cache). Patch the modules that are actually
    used (db_base, db_trades) -- keep the database.* patches too since
    database.py re-exports both names and other code may reasonably expect
    `database.SessionLocal`/`database.invalidate_trade_cache` to reflect the
    same override during tests.
    """
    import database
    import db_base
    import db_trades

    # Fresh in-memory DB per test — completely isolated
    # [2026-09-02 FIX] Several execution paths (e.g. routers/trades.py's
    # execute_trade -> async_create_trade) offload the actual DB write via
    # asyncio.to_thread(), which runs on a DIFFERENT thread than the test.
    # SQLAlchemy's default pool for a bare "sqlite:///:memory:" engine is
    # SingletonThreadPool -- one connection PER THREAD -- and a `:memory:`
    # SQLite database does not persist across separate connections, so any
    # DB call made from a to_thread()-offloaded call site was silently
    # hitting a second, completely empty, table-less in-memory database
    # ("no such table: trades") the moment real per-test isolation exposed
    # it (see the fresh_test_db fix above -- this bug was previously masked
    # entirely by every test sharing one real on-disk temp SQLite file).
    # StaticPool makes every connection from this engine, on any thread,
    # share the exact same single in-memory database -- the standard fix
    # for a shared in-memory SQLite engine used from multiple threads.
    test_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    database.Base.metadata.create_all(test_engine)

    test_session = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
        expire_on_commit=False,
    )
    monkeypatch.setattr(db_base, "SessionLocal", test_session)
    monkeypatch.setattr(database, "SessionLocal", test_session)

    # invalidate_trade_cache() imports app_state which needs the full event loop.
    # In tests we don't need the cache — stub it to a no-op.
    monkeypatch.setattr(db_trades, "invalidate_trade_cache", lambda: None)
    monkeypatch.setattr(database, "invalidate_trade_cache", lambda: None)

    # [2026-09-02 FIX] Trade IDs are autoincrement PKs that now restart at 1
    # for every test's fresh in-memory DB (see the SessionLocal fix above --
    # previously every test shared one real, ever-growing on-disk DB, so IDs
    # were globally unique across the whole test session and this was never
    # reachable). synthetic_engine._bookkeeping_uncertain_until is a
    # module-level dict keyed by trade_id with a 900s real-time cooldown --
    # without a reset here, a bookkeeping-guard test earlier in a run can set
    # e.g. trade_id=1's guard, and a LATER, unrelated test whose fresh DB
    # also happens to hand out trade_id=1 inherits that still-active guard
    # and fails for a reason that has nothing to do with its own logic.
    import synthetic_engine
    synthetic_engine._bookkeeping_uncertain_until.clear()

    yield  # test runs here

    synthetic_engine._bookkeeping_uncertain_until.clear()
    database.Base.metadata.drop_all(test_engine)
    test_engine.dispose()


# ── DB helper shortcuts ───────────────────────────────────────────────────────

def make_trade(
    tradingsymbol: str = "COALINDIA",
    broker: str = "zerodha",
    status: str = "ORDER_PLACED",
    entry_price: float = 452.80,
    target_price: Optional[float] = 475.0,
    sl_price: Optional[float] = 443.0,
    direction: str = "BUY",
    quantity: int = 2,
    entry_trigger_direction: Optional[str] = "BELOW",
    broker_limit_price: Optional[float] = None,
) -> object:
    """Create a Trade row and return the ORM object."""
    from database import create_trade
    return create_trade(
        tradingsymbol=tradingsymbol,
        exchange="NSE",
        product="CNC",
        direction=direction,
        quantity=quantity,
        entry_price=entry_price,
        instrument_token=738561,   # COALINDIA token (Kite)
        target_price=target_price,
        sl_price=sl_price,
        status=status,
        entry_trigger_direction=entry_trigger_direction,
        broker_limit_price=broker_limit_price,
        broker=broker,
        tick_size=0.05,
    )


def make_order(
    trade_id: int,
    order_type: str = "ENTRY",
    status: str = "PENDING",
    kite_order_id: str = None,
    fill_price: Optional[float] = None,
    placed_at: Optional[str] = None,
) -> object:
    """Create an Order row and return the ORM object."""
    from database import get_db
    from database import Order

    if kite_order_id is None:
        kite_order_id = f"TEST_{uuid.uuid4().hex[:8].upper()}"

    with get_db() as db:
        order = Order(
            trade_id=trade_id,
            kite_order_id=kite_order_id,
            order_type=order_type,
            direction="BUY",
            quantity=2,
            order_variety="regular",
            status=status,
            fill_price=fill_price,
            placed_at=placed_at or datetime.datetime.now().isoformat(timespec="milliseconds"),
        )
        db.add(order)
        db.flush()
        order_id = order.id

    with get_db() as db:
        return db.query(Order).filter(Order.id == order_id).first()


# ── Mock broker response builder ──────────────────────────────────────────────

class BrokerResponse:
    """
    Builds the dict that kite_client.get_orders() / dhan_client.get_orders()
    returns for a single order.  Pass to MockBroker to configure per-test.
    """
    @staticmethod
    def pending(order_id: str) -> dict:
        return {
            "order_id":        order_id,
            "status":          "PENDING",
            "average_price":   0.0,
            "status_message":  "",
        }

    @staticmethod
    def open(order_id: str) -> dict:
        return {
            "order_id":        order_id,
            "status":          "OPEN",
            "average_price":   0.0,
            "status_message":  "",
        }

    @staticmethod
    def complete(order_id: str, average_price: float = 452.80) -> dict:
        return {
            "order_id":        order_id,
            "status":          "COMPLETE",
            "average_price":   average_price,
            "status_message":  "",
        }

    @staticmethod
    def complete_zero_price(order_id: str) -> dict:
        """Edge case: broker marks COMPLETE but returns averagePrice = 0.0."""
        return {
            "order_id":        order_id,
            "status":          "COMPLETE",
            "average_price":   0.0,
            "status_message":  "",
        }

    @staticmethod
    def rejected(order_id: str, reason: str = "Insufficient funds") -> dict:
        return {
            "order_id":        order_id,
            "status":          "REJECTED",
            "average_price":   0.0,
            "status_message":  reason,
        }


@pytest.fixture
def broker_response():
    """Exposes BrokerResponse builder to test functions."""
    return BrokerResponse


# ── Mock broker fixture ───────────────────────────────────────────────────────

@pytest.fixture
def mock_broker(monkeypatch):
    """
    Inject a synchronous + async mock broker into app_state.broker.

    The mock has sensible defaults:
      • is_connected()  → True
      • place_order()   → AsyncMock returning "MOCK_ORDER_ID"
      • cancel_order()  → AsyncMock returning True
      • get_orders()    → returns []

    Override individual attributes in your test:
        mock_broker.is_connected.return_value = False
        mock_broker.place_order.side_effect = RuntimeError("API down")
    """
    import app_state as _app_state
    mock = MagicMock()
    mock.is_connected.return_value  = True
    mock.name                       = "mock"
    mock.place_order                = AsyncMock(return_value="MOCK_ORDER_ID")
    mock.cancel_order               = AsyncMock(return_value=True)
    mock.get_orders                 = MagicMock(return_value=[])

    monkeypatch.setattr(_app_state, "broker", mock)
    return mock


# ── Tick injection helper ─────────────────────────────────────────────────────

def inject_tick(instrument_token: int, price: float) -> None:
    """
    Write a price directly into app_state.latest_ticks.

    Used by engine tests to simulate a live tick arriving from the WebSocket
    feed without needing a running KiteTicker or DhanMarketFeed.

    Example::

        inject_tick(738561, 450.00)   # COALINDIA LTP = ₹450
    """
    import app_state as _app_state
    _app_state.latest_ticks[instrument_token] = price


# ── [2026-10-07] Deterministic Dhan order-cache TTL ───────────────────────────
# dhan_orders now uses a longer idle TTL when the market is closed. Pin every
# test to market-hours behaviour (the 30 s idle TTL the older tests assume) so
# the suite gives the same answer at 3 am as at noon. Tests that exercise the
# off-hours branch (test_dhan_orders_fills_memo_20261007.py) override this.
import pytest as _pytest_ttl


@_pytest_ttl.fixture(autouse=True)
def _pin_dhan_orders_market_hours(monkeypatch):
    try:
        import dhan_orders as _do
        monkeypatch.setattr(_do, "_market_open_safe", lambda: True)
    except Exception:
        pass
    yield


# Automated order features (price triggers, iceberg, TIF, EOD SL, webhook) are
# OFF by default and new orders are limited to NSE/BSE cash equities. Much of the
# existing suite exercises the engine itself (including F&O-shaped instruments),
# so it runs with automation on and the equity-only gate off. Tests marked
# `shipped_defaults` (test_automation_switch_*, test_equity_only_*) keep the
# shipped values.
@_pytest_ttl.fixture(autouse=True)
def _automation_on_for_existing_tests(request):
    from config import settings as _s
    if request.node.get_closest_marker("shipped_defaults"):
        yield
        return
    prev = (getattr(_s, "AUTOMATION_ENABLED", False), getattr(_s, "EQUITY_ONLY", True))
    object.__setattr__(_s, "AUTOMATION_ENABLED", True)
    object.__setattr__(_s, "EQUITY_ONLY", False)
    try:
        yield
    finally:
        object.__setattr__(_s, "AUTOMATION_ENABLED", prev[0])
        object.__setattr__(_s, "EQUITY_ONLY", prev[1])
