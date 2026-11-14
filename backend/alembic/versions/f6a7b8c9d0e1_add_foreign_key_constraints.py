"""Add foreign key constraints to child tables

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-05-23

SQLite does not enforce FK constraints until PRAGMA foreign_keys=ON is issued
per-connection (added in db_base.py).  This migration rewrites the child tables
via batch mode so the FK metadata is embedded in the schema — enabling tools
like SQLite Browser to show the relationships and catching accidental orphan
inserts from outside the ORM.

Tables changed:
  orders       — trade_id  → trades.id  ON DELETE CASCADE
  tif_jobs     — order_id  → orders.id  ON DELETE CASCADE
  event_log    — trade_id  → trades.id  ON DELETE SET NULL
  iceberg_orders — trade_id → trades.id ON DELETE SET NULL
  exit_registry  — trade_id → trades.id ON DELETE SET NULL
"""
from alembic import op
import sqlalchemy as sa

revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # orders.trade_id → trades.id CASCADE
    with op.batch_alter_table("orders", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_id",
            existing_type=sa.Integer(),
            nullable=False,
            new_column_name="trade_id",  # keep name; just adds FK metadata
        )
        batch_op.create_foreign_key(
            "fk_orders_trade_id", "trades", ["trade_id"], ["id"],
            ondelete="CASCADE",
        )

    # tif_jobs.order_id → orders.id CASCADE
    with op.batch_alter_table("tif_jobs", schema=None) as batch_op:
        batch_op.alter_column(
            "order_id",
            existing_type=sa.Integer(),
            nullable=False,
        )
        batch_op.create_foreign_key(
            "fk_tif_jobs_order_id", "orders", ["order_id"], ["id"],
            ondelete="CASCADE",
        )

    # event_log.trade_id → trades.id SET NULL (nullable — system events have no trade)
    with op.batch_alter_table("event_log", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_id",
            existing_type=sa.Integer(),
            nullable=True,
        )
        batch_op.create_foreign_key(
            "fk_event_log_trade_id", "trades", ["trade_id"], ["id"],
            ondelete="SET NULL",
        )

    # iceberg_orders.trade_id → trades.id SET NULL
    with op.batch_alter_table("iceberg_orders", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_id",
            existing_type=sa.Integer(),
            nullable=True,
        )
        batch_op.create_foreign_key(
            "fk_iceberg_orders_trade_id", "trades", ["trade_id"], ["id"],
            ondelete="SET NULL",
        )

    # exit_registry.trade_id → trades.id SET NULL
    with op.batch_alter_table("exit_registry", schema=None) as batch_op:
        batch_op.alter_column(
            "trade_id",
            existing_type=sa.Integer(),
            nullable=True,
        )
        batch_op.create_foreign_key(
            "fk_exit_registry_trade_id", "trades", ["trade_id"], ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("exit_registry", schema=None) as batch_op:
        batch_op.drop_constraint("fk_exit_registry_trade_id", type_="foreignkey")

    with op.batch_alter_table("iceberg_orders", schema=None) as batch_op:
        batch_op.drop_constraint("fk_iceberg_orders_trade_id", type_="foreignkey")

    with op.batch_alter_table("event_log", schema=None) as batch_op:
        batch_op.drop_constraint("fk_event_log_trade_id", type_="foreignkey")

    with op.batch_alter_table("tif_jobs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_tif_jobs_order_id", type_="foreignkey")

    with op.batch_alter_table("orders", schema=None) as batch_op:
        batch_op.drop_constraint("fk_orders_trade_id", type_="foreignkey")
