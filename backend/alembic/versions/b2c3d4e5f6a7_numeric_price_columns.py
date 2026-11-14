"""price columns: Float → Numeric(12, 4)

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-05-03

Changes (P2-4)
──────────────
Promotes all price-bearing columns in the ``trades`` table from SQLAlchemy
``Float`` to ``Numeric(precision=12, scale=4)`` for exact decimal storage.

Columns affected:
  trades.entry_price        Float → Numeric(12, 4)
  trades.target_price       Float → Numeric(12, 4)
  trades.sl_price           Float → Numeric(12, 4)
  trades.trailing_sl_price  Float → Numeric(12, 4)
  trades.trailing_sl_offset Float → Numeric(12, 4)
  trades.exit_price         Float → Numeric(12, 4)
  trades.broker_limit_price Float → Numeric(12, 4)

SQLite note
───────────
SQLite stores all numeric types (including NUMERIC) as IEEE 754 REAL
internally, so the on-disk representation is unchanged on existing VPS
installs.  The Numeric type annotation is enforced by SQLAlchemy at the
Python layer (returns Decimal objects) and will take effect automatically
on fresh installs or when migrating to PostgreSQL/MySQL.

Because SQLite does not support ALTER COLUMN TYPE, this migration is a
no-op for the SQLite engine (it would be destructive to rebuild the table)
but is recorded in alembic_version so that both the code and DB version
stay in sync.  Fresh databases created via Base.metadata.create_all() will
have the correct Numeric columns from the outset.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b2c3d4e5f6a7'
down_revision: Union[str, Sequence[str], None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on:    Union[str, Sequence[str], None] = None


# Columns to migrate and their new type
_PRICE_COLUMNS = [
    "entry_price",
    "target_price",
    "sl_price",
    "trailing_sl_price",
    "trailing_sl_offset",
    "exit_price",
    "broker_limit_price",
]


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        # SQLite cannot ALTER COLUMN TYPE — the data is already stored as REAL
        # which is equivalent.  Record the migration as applied and move on.
        # On a future PostgreSQL migration the correct type will be used via
        # create_all() on a fresh database.
        return

    # For PostgreSQL / MySQL — alter each column to NUMERIC(12, 4).
    for col in _PRICE_COLUMNS:
        op.alter_column(
            "trades",
            col,
            type_=sa.Numeric(precision=12, scale=4),
            existing_type=sa.Float(),
            existing_nullable=(col != "entry_price"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        return

    for col in _PRICE_COLUMNS:
        op.alter_column(
            "trades",
            col,
            type_=sa.Float(),
            existing_type=sa.Numeric(precision=12, scale=4),
            existing_nullable=(col != "entry_price"),
        )
