"""
db_models.py — ORM model classes and schema indexes.
"""
import uuid
from sqlalchemy import Column, Integer, String, Float, Numeric, Text, Index, UniqueConstraint, ForeignKey

from db_base import Base, _now


def new_trade_ref() -> str:
    return str(uuid.uuid4())[:8].upper()


# ── ORM Models ────────────────────────────────────────────────────────────────

class Trade(Base):
    """Core trade registry. One row per logical swing trade."""
    __tablename__ = "trades"

    id                      = Column(Integer, primary_key=True, autoincrement=True)
    trade_ref               = Column(String, unique=True, nullable=False)
    instrument_token        = Column(Integer, nullable=False)
    tradingsymbol           = Column(String, nullable=False)
    exchange                = Column(String, nullable=False)
    product                 = Column(String, nullable=False)
    direction               = Column(String, nullable=False)
    quantity                = Column(Integer, nullable=False)
    entry_price             = Column(Numeric(precision=12, scale=4, asdecimal=False), nullable=False)
    target_price            = Column(Numeric(precision=12, scale=4, asdecimal=False))
    sl_price                = Column(Numeric(precision=12, scale=4, asdecimal=False))
    trailing_sl_price       = Column(Numeric(precision=12, scale=4, asdecimal=False))
    trailing_sl_offset      = Column(Numeric(precision=12, scale=4, asdecimal=False))
    status                  = Column(String, nullable=False, default="MONITORING")
    entry_trigger_direction = Column(String)
    cleared                 = Column(Integer, nullable=False, default=0)
    exit_price              = Column(Numeric(precision=12, scale=4, asdecimal=False))
    r_multiple              = Column(Numeric(precision=10, scale=4, asdecimal=False))
    iceberg_chunk_size      = Column(Integer)
    iceberg_interval_secs   = Column(Integer)
    broker_limit_price      = Column(Numeric(precision=12, scale=4, asdecimal=False))
    tif_seconds             = Column(Integer)
    tif_fallback            = Column(String)
    broker                  = Column(String, nullable=False, default="zerodha")
    tick_size               = Column(Float, nullable=False, default=0.05)
    # ── Day Close SL (EOD Check) ─────────────────────────────────────────────
    # When enabled, intraday SL ticks are ignored; a loop checks LTP at
    # day_close_sl_time (IST "HH:MM") each trading day and exits at/beyond SL.
    day_close_sl_enabled    = Column(Integer, nullable=False, default=0)   # 0/1 bool
    day_close_sl_time       = Column(String)                               # "15:20"
    created_at              = Column(String, default=lambda: _now())
    updated_at              = Column(String, default=lambda: _now(), onupdate=lambda: _now())


class Order(Base):
    """Every broker order associated with a trade."""
    __tablename__ = "orders"

    id               = Column(Integer, primary_key=True, autoincrement=True)
    trade_id         = Column(Integer, ForeignKey('trades.id', ondelete='CASCADE'), nullable=False)
    kite_order_id    = Column(String, unique=True)
    order_type       = Column(String, nullable=False)
    direction        = Column(String, nullable=False)
    quantity         = Column(Integer, nullable=False)
    order_variety    = Column(String, nullable=False)
    price            = Column(Float)
    trigger_price    = Column(Float)
    status           = Column(String, nullable=False, default="PENDING")
    rejection_reason = Column(Text)
    placed_at        = Column(String, default=lambda: _now())
    filled_at        = Column(String)
    fill_price       = Column(Float)


class TIFJob(Base):
    """Time-In-Force jobs. Loaded by APScheduler on every boot."""
    __tablename__ = "tif_jobs"

    id              = Column(Integer, primary_key=True, autoincrement=True)
    order_id        = Column(Integer, ForeignKey('orders.id', ondelete='CASCADE'), nullable=False)
    expiry_at       = Column(String, nullable=False)
    fallback_action = Column(String, nullable=False)
    is_executed     = Column(Integer, nullable=False, default=0)


class EventLog(Base):
    """Append-only audit trail."""
    __tablename__ = "event_log"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    trade_id   = Column(Integer, ForeignKey('trades.id', ondelete='SET NULL'))
    event_type = Column(String, nullable=False)
    payload    = Column(Text)
    logged_at  = Column(String, default=lambda: _now())

    __table_args__ = (
        Index("ix_event_log_logged_at", "logged_at"),
    )


_EVENT_LOG_RETENTION_DAYS = 30


class IcebergOrder(Base):
    """
    Iceberg order: splits a large order into multiple smaller chunks (legs).
    """
    __tablename__ = "iceberg_orders"

    id                    = Column(Integer, primary_key=True, autoincrement=True)
    iceberg_ref           = Column(String, unique=True, nullable=False)
    trade_id              = Column(Integer, ForeignKey('trades.id', ondelete='SET NULL'))
    instrument_token      = Column(Integer)
    tradingsymbol         = Column(String, nullable=False)
    exchange              = Column(String, nullable=False)
    product               = Column(String, nullable=False)
    direction             = Column(String, nullable=False)
    total_quantity        = Column(Integer, nullable=False)
    chunk_size            = Column(Integer, nullable=False)
    legs_total            = Column(Integer, nullable=False)
    legs_placed           = Column(Integer, nullable=False, default=0)
    legs_filled           = Column(Integer, nullable=False, default=0)
    quantity_filled       = Column(Integer, nullable=False, default=0)
    order_type            = Column(String, nullable=False)
    price                 = Column(Float)
    interval_seconds      = Column(Integer, nullable=False, default=0)
    status                = Column(String, nullable=False, default="ACTIVE")
    current_kite_order_id = Column(String)
    # order_id whose fill was already credited to quantity_filled/legs_filled.
    # Persisted (not just in iceberg_runtime) so a restart can't re-credit a chunk.
    last_filled_order_id  = Column(String)
    next_chunk_at         = Column(String)
    avg_fill_price        = Column(Float)
    error_reason          = Column(Text)
    created_at            = Column(String, default=lambda: _now())
    updated_at            = Column(String, default=lambda: _now(), onupdate=lambda: _now())


class HealthSnapshot(Base):
    """Point-in-time health score saved every 15 minutes."""
    __tablename__ = "health_snapshots"

    id             = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_at    = Column(String, default=lambda: _now())
    score          = Column(Integer, nullable=False)
    critical_count = Column(Integer, nullable=False, default=0)
    warning_count  = Column(Integer, nullable=False, default=0)
    issues_json    = Column(Text)


class ExitRegistry(Base):
    """Audit + suppression registry for terminal-originated exits."""
    __tablename__ = "exit_registry"

    id             = Column(Integer, primary_key=True, autoincrement=True)
    tradingsymbol  = Column(String, nullable=False, index=True)
    broker         = Column(String, nullable=False)
    product        = Column(String, nullable=False)
    quantity       = Column(Integer, nullable=False)
    exit_ts        = Column(String, nullable=False)
    suppress_until = Column(String, nullable=False)
    source         = Column(String, nullable=False)
    trade_id       = Column(Integer, ForeignKey('trades.id', ondelete='SET NULL'))
    trade_ref      = Column(String)
    cleared        = Column(Integer, nullable=False, default=0)


class ExternallyManagedSymbol(Base):
    """Symbols traded by external systems that the terminal should not alert on."""
    __tablename__ = "externally_managed_symbols"

    __table_args__ = (
        UniqueConstraint("tradingsymbol", "broker", name="uq_ext_managed_sym_broker"),
    )

    id            = Column(Integer, primary_key=True, autoincrement=True)
    tradingsymbol = Column(String, nullable=False, index=True)
    broker        = Column(String, nullable=False)
    marked_at     = Column(String, nullable=False)
    source        = Column(String, nullable=False)
    note          = Column(String)


# ── State machine ─────────────────────────────────────────────────────────────

class InvalidTransitionError(Exception):
    """Raised by transition_trade_status() for illegal (current → new) edges."""


ALLOWED_TRANSITIONS: dict = {
    "WAITING_ENTRY": {
        "ORDER_PLACED",
        "MONITORING",
        "CANCELLED",
        "ORDER_ERROR",
    },
    "ORDER_PLACED": {
        "MONITORING",
        "CANCELLED",
        "ORDER_ERROR",
    },
    "MONITORING": {
        "SL_TRIGGERED",
        "TARGET_TRIGGERED",
        "MANUALLY_EXITED",
        "PARTIAL_EXIT",
        "ORDER_ERROR",
    },
    "PARTIAL_EXIT": {
        # The remainder of a partial exit is still an open, SL/Target-protected
        # position and must close exactly like MONITORING. Without these edges
        # an exit order is placed but the status write fails (risking a
        # duplicate exit).
        "SL_TRIGGERED",
        "TARGET_TRIGGERED",
        "MANUALLY_EXITED",
        "PARTIAL_EXIT",
        "ORDER_ERROR",
    },
    "ORDER_ERROR": {
        "MANUALLY_EXITED",
        "CANCELLED",
    },
    "SL_TRIGGERED":     set(),
    "TARGET_TRIGGERED": set(),
    "MANUALLY_EXITED":  set(),
    "CANCELLED":        set(),
}


# Statuses in which a trade holds an OPEN position the engine must protect
# with SL/Target. Use this instead of `status == "MONITORING"`, which misses
# PARTIAL_EXIT and silently unprotects the remaining quantity.
OPEN_TRADE_STATUSES: tuple = ("MONITORING", "PARTIAL_EXIT")


# Back-edges out of an exit status, used ONLY by
# synthetic_engine.rearm_after_failed_exit() when the broker REJECTED or
# CANCELLED the exit and the position is still open. Deliberately NOT in
# ALLOWED_TRANSITIONS: nothing else may reopen a closed trade.
REARM_TRANSITIONS: dict = {
    "SL_TRIGGERED":     {"MONITORING", "PARTIAL_EXIT"},
    "TARGET_TRIGGERED": {"MONITORING", "PARTIAL_EXIT"},
    "MANUALLY_EXITED":  {"MONITORING", "PARTIAL_EXIT"},
}


# ── Indexes ───────────────────────────────────────────────────────────────────
# Single-column
Index("idx_trades_status",     Trade.status)
Index("idx_trades_instrument", Trade.instrument_token)
Index("idx_orders_trade",      Order.trade_id)
Index("idx_iceberg_status",    IcebergOrder.status)

# Composite indexes
# 1. trades (status, cleared) — hot path: get_active_trades, get_order_error_trades
#    both filter on status AND cleared in the same query.
Index("idx_trades_status_cleared",  Trade.status, Trade.cleared)

# 2. event_log (trade_id, event_type) — query_logs() frequently combines both;
#    single trade_id index exists on logged_at but not on the (id, type) pair.
Index("idx_event_log_trade_type",   EventLog.trade_id, EventLog.event_type)

# 3. exit_registry (tradingsymbol, broker, cleared) — find_recent_exit() filters
#    all three columns on every drift-detect and reconciliation cycle.
Index("idx_exit_registry_sym_broker_cleared",
      ExitRegistry.tradingsymbol, ExitRegistry.broker, ExitRegistry.cleared)
