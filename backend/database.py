"""
database.py — Thin facade for backward compatibility.

All implementation has been split into domain modules:
  db_base.py        — engine, Base, SessionLocal, get_db, _now, set_wal_mode
  db_models.py      — ORM classes, InvalidTransitionError, new_trade_ref, ALLOWED_TRANSITIONS
  db_events.py      — log_event, get_recent_logs, query_logs, auto_purge_event_log
  db_trades.py      — all trade helper functions + cache helpers
  db_orders.py      — order record helpers
  db_tif.py         — TIF job helpers
  db_iceberg.py     — iceberg order helpers
  db_health.py      — health snapshot helpers
  db_exit.py        — exit registry helpers
  db_managed.py     — externally-managed symbol helpers
  db_migrations.py  — _run_migrations

This file re-exports everything so that all existing
  `from database import X`
calls continue to work without any changes.
"""

# ── db_base ───────────────────────────────────────────────────────────────────
from db_base import (
    engine,
    Base,
    SessionLocal,
    get_db,
    _now,
    set_wal_mode,
    DATABASE_URL,
    get_write_lock,
    # stdlib re-exports that callers may depend on
    json,
    uuid,
    datetime,
    Decimal,
    ROUND_HALF_UP,
    List,
    Optional,
)

# ── db_models ─────────────────────────────────────────────────────────────────
from db_models import (
    Trade,
    Order,
    TIFJob,
    EventLog,
    IcebergOrder,
    HealthSnapshot,
    ExitRegistry,
    ExternallyManagedSymbol,
    InvalidTransitionError,
    ALLOWED_TRANSITIONS,
    new_trade_ref,
    _EVENT_LOG_RETENTION_DAYS,
)

# ── db_events ─────────────────────────────────────────────────────────────────
from db_events import (
    log_event,
    get_recent_logs,
    query_logs,
    auto_purge_event_log,
)

# ── db_trades ─────────────────────────────────────────────────────────────────
from db_trades import (
    invalidate_trade_cache,
    get_cached_active_trades,
    get_active_trades,
    set_holding_tokens,
    set_position_tokens,
    _holding_tokens,
    _position_tokens,
    get_active_instrument_tokens,
    get_all_trades,
    _ACTIVE_STATUSES,
    clear_closed_trades,
    auto_clear_previous_day_trades,
    get_trade_by_id,
    create_trade,
    update_trade_status,
    transition_trade_status,
    update_trade_exits,
    reopen_trade_after_failed_exit,
    update_trailing_sl,
    set_trailing_sl_offset,
    update_day_close_sl,
    get_all_active_trades,
    get_monitoring_trades_for_symbol,
    get_all_monitor_trades,
    get_active_monitor_trades_for_symbol,
    get_all_tracked_symbols,
    get_order_error_trades,
    has_moved_to_holdings_log,
    get_waiting_entry_trades_for_token,
    update_entry_price,
    compute_and_store_r_multiple,
    get_todays_closed_trades,
    async_create_trade,
)

# ── db_orders ─────────────────────────────────────────────────────────────────
from db_orders import (
    create_order_record,
    update_order_status,
    get_orders_for_trade,
    compute_day_realized_pnl,
    get_all_orders,
    get_pending_orders,
    get_orders_needing_sync,
    get_complete_orders_missing_fill,
    get_completed_orders_for_slippage,
)

# ── db_tif ────────────────────────────────────────────────────────────────────
from db_tif import (
    get_pending_tif_jobs,
    mark_tif_executed,
    create_tif_job,
)

# ── db_iceberg ────────────────────────────────────────────────────────────────
from db_iceberg import (
    create_iceberg,
    get_active_icebergs,
    get_all_icebergs,
    get_iceberg_by_id,
    update_iceberg_chunk_placed,
    update_iceberg_chunk_filled,
    get_active_iceberg_for_trade,
    get_open_iceberg_for_trade,
    update_iceberg_status,
)

# ── db_health ─────────────────────────────────────────────────────────────────
from db_health import (
    save_health_snapshot,
    get_health_trend,
)

# ── db_exit ───────────────────────────────────────────────────────────────────
from db_exit import (
    _SUPPRESS_SECONDS_INTRADAY,
    _EXIT_REGISTRY_MAX_AGE_SECONDS,
    _next_session_preopen_iso,
    _compute_suppress_until,
    record_exit,
    clear_exit_registry_for_trade,
    find_recent_exit,
    clear_exit_registry_row,
    prune_old_exit_registry,
)

# ── db_managed ────────────────────────────────────────────────────────────────
from db_managed import (
    mark_externally_managed,
    unmark_externally_managed,
    is_externally_managed,
    list_externally_managed,
)

# ── db_migrations ─────────────────────────────────────────────────────────────
from db_migrations import _run_migrations

# ── Schema init + migrations (run once on import, same as original) ───────────
# [2026-11-14] A brand-new database (no tables yet) is built straight at the
# current schema by create_all below. main.py uses this flag to record it in
# Alembic as already at head, instead of replaying every historical migration on
# top of a schema that already has their result (which failed on fresh installs).
from sqlalchemy import inspect as _sa_inspect
DB_CREATED_FRESH: bool = not _sa_inspect(engine).get_table_names()
Base.metadata.create_all(bind=engine)
_run_migrations()

__all__ = [
    # db_base
    "engine", "Base", "SessionLocal", "get_db", "_now", "set_wal_mode", "DATABASE_URL", "get_write_lock",
    # db_models
    "Trade", "Order", "TIFJob", "EventLog", "IcebergOrder", "HealthSnapshot",
    "ExitRegistry", "ExternallyManagedSymbol",
    "InvalidTransitionError", "ALLOWED_TRANSITIONS", "new_trade_ref",
    "_EVENT_LOG_RETENTION_DAYS",
    # db_events
    "log_event", "get_recent_logs", "query_logs", "auto_purge_event_log",
    # db_trades
    "invalidate_trade_cache", "get_cached_active_trades", "get_active_trades",
    "set_holding_tokens", "set_position_tokens", "_holding_tokens", "_position_tokens",
    "get_active_instrument_tokens", "get_all_trades", "_ACTIVE_STATUSES",
    "clear_closed_trades", "auto_clear_previous_day_trades",
    "get_trade_by_id", "create_trade", "update_trade_status", "transition_trade_status",
    "update_trade_exits", "reopen_trade_after_failed_exit",
    "compute_day_realized_pnl", "clear_exit_registry_for_trade", "update_trailing_sl", "set_trailing_sl_offset", "update_day_close_sl",
    "get_all_active_trades", "get_monitoring_trades_for_symbol",
    "get_all_monitor_trades", "get_active_monitor_trades_for_symbol",
    "get_all_tracked_symbols", "get_order_error_trades", "has_moved_to_holdings_log",
    "get_waiting_entry_trades_for_token", "update_entry_price",
    "compute_and_store_r_multiple", "get_todays_closed_trades", "async_create_trade",
    # db_orders
    "create_order_record", "update_order_status", "get_orders_for_trade",
    "get_all_orders", "get_pending_orders", "get_orders_needing_sync",
    "get_complete_orders_missing_fill", "get_completed_orders_for_slippage",
    # db_tif
    "get_pending_tif_jobs", "mark_tif_executed", "create_tif_job",
    # db_iceberg
    "create_iceberg", "get_active_icebergs", "get_all_icebergs", "get_iceberg_by_id",
    "update_iceberg_chunk_placed", "update_iceberg_chunk_filled",
    "get_active_iceberg_for_trade", "get_open_iceberg_for_trade", "update_iceberg_status",
    # db_health
    "save_health_snapshot", "get_health_trend",
    # db_exit
    "_SUPPRESS_SECONDS_INTRADAY", "_EXIT_REGISTRY_MAX_AGE_SECONDS",
    "_next_session_preopen_iso", "_compute_suppress_until",
    "record_exit", "find_recent_exit", "clear_exit_registry_row", "prune_old_exit_registry",
    # db_managed
    "mark_externally_managed", "unmark_externally_managed",
    "is_externally_managed", "list_externally_managed",
    # db_migrations
    "_run_migrations",
]
