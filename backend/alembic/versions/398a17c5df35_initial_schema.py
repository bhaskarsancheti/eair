"""initial_schema

Revision ID: 398a17c5df35
Revises:
Create Date: 2026-04-26

This is the baseline migration that snapshots the current live schema.

IMPORTANT — VPS first-time setup:
  If your DB already has all tables (i.e. the server has run before),
  do NOT run `alembic upgrade head` — that would try to drop the three
  stale iceberg_orders columns and fail if they're already gone.
  Instead, stamp the current state as applied:
      alembic stamp head

  Only run `alembic upgrade head` on a FRESH database that has no tables yet.

Changes captured vs. the original hand-created schema:
  - iceberg_orders: drops 3 stale columns (trigger_direction, trigger_price,
    triggered) that were removed from the ORM model but may linger in old DBs.
  - REAL() → Float() type annotations on trades columns (no-op in SQLite,
    alembic is just aligning its internal type representation).

Future schema changes:
  1. Modify the ORM model in database.py
  2. alembic revision --autogenerate -m "short description"
  3. Review the generated file in alembic/versions/
  4. Deploy the .py file to VPS
  5. alembic upgrade head
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '398a17c5df35'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Drop three stale columns from iceberg_orders that are no longer in the
    # ORM model. These were removed when trigger logic was moved to WAITING_ENTRY.
    # batch_alter_table is required for SQLite column operations (no native ALTER).
    with op.batch_alter_table('iceberg_orders', schema=None) as batch_op:
        # Use try/except per-column in case a column was already dropped manually.
        try:
            batch_op.drop_column('trigger_direction')
        except Exception:
            pass
        try:
            batch_op.drop_column('trigger_price')
        except Exception:
            pass
        try:
            batch_op.drop_column('triggered')
        except Exception:
            pass


def downgrade() -> None:
    # Restore the three dropped columns (for rollback only — not needed in production).
    with op.batch_alter_table('iceberg_orders', schema=None) as batch_op:
        batch_op.add_column(sa.Column('triggered', sa.INTEGER(),
                                      server_default=sa.text('1'), nullable=False))
        batch_op.add_column(sa.Column('trigger_price', sa.REAL(), nullable=True))
        batch_op.add_column(sa.Column('trigger_direction', sa.VARCHAR(), nullable=True))
