"""Add day_close_sl columns to trades table

Revision ID: g7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-06-04

Adds two nullable columns for the EOD Check / Day Close SL feature:
  day_close_sl_enabled  INTEGER  NOT NULL DEFAULT 0  (0=off, 1=on)
  day_close_sl_time     TEXT     NULL                 (e.g. "15:20" IST)

SQLite supports ADD COLUMN directly — no batch table rewrite needed.
"""
from alembic import op
import sqlalchemy as sa

revision      = "g7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on    = None


def upgrade() -> None:
    with op.batch_alter_table("trades", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("day_close_sl_enabled", sa.Integer(), nullable=False,
                      server_default="0")
        )
        batch_op.add_column(
            sa.Column("day_close_sl_time", sa.String(), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("trades", schema=None) as batch_op:
        batch_op.drop_column("day_close_sl_time")
        batch_op.drop_column("day_close_sl_enabled")
