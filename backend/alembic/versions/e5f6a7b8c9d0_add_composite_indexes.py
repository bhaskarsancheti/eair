"""Add composite indexes for hot query paths

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-05-23

Background
──────────
Three composite indexes targeting the three highest-frequency multi-column
filter patterns identified during the Phase 2 audit:

1. trades (status, cleared)
   get_active_trades() and get_order_error_trades() both filter on status AND
   cleared in the same query.  The existing idx_trades_status single-column
   index forces SQLite to scan all rows with a matching status, then filter
   cleared in Python.  The composite index eliminates the second pass.

2. event_log (trade_id, event_type)
   query_logs() is called by the AI-Debug panel on every refresh.  It
   commonly filters both trade_id AND event_type together.  The existing
   ix_event_log_logged_at index is useless for this pattern.

3. exit_registry (tradingsymbol, broker, cleared)
   find_recent_exit() is called on every drift-detection cycle (every 5 min)
   AND on every reconciliation pass.  It filters all three columns; adding
   a composite index avoids a full table scan as the registry grows.
"""

from alembic import op


revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "idx_trades_status_cleared",
        "trades",
        ["status", "cleared"],
    )
    op.create_index(
        "idx_event_log_trade_type",
        "event_log",
        ["trade_id", "event_type"],
    )
    op.create_index(
        "idx_exit_registry_sym_broker_cleared",
        "exit_registry",
        ["tradingsymbol", "broker", "cleared"],
    )


def downgrade() -> None:
    op.drop_index("idx_trades_status_cleared",             table_name="trades")
    op.drop_index("idx_event_log_trade_type",              table_name="event_log")
    op.drop_index("idx_exit_registry_sym_broker_cleared",  table_name="exit_registry")
