"""Drop dormant trade_group_id column

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-05-15

Background
──────────
The ``trade_group_id`` column on the ``trades`` table was introduced when a
"Both broker" feature was planned that would pair a Zerodha order with a
Dhan order under a shared group ID.  That feature was never shipped; the
column is never written to or read by any code path.  Keeping it clutters
the schema and the Trade ORM model.

This migration removes the column from:
  - The live database (for SQLite 3.35+ which supports DROP COLUMN)
  - The SQLAlchemy ORM model (the Column definition is removed alongside
    this migration being applied)

SQLite compatibility note
─────────────────────────
``ALTER TABLE … DROP COLUMN`` requires SQLite ≥ 3.35.0 (released 2021-03-12).
Python 3.10+ ships with SQLite 3.39+, so all supported runtimes are covered.
For any older SQLite the migration gracefully degrades: it checks the dialect
version and skips the DDL rather than crashing, so ``alembic upgrade head``
remains safe on constrained CI environments.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3d4e5f6a7b8'
down_revision: Union[str, Sequence[str], None] = 'b2c3d4e5f6a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on:    Union[str, Sequence[str], None] = None


def _sqlite_version(bind) -> tuple[int, int, int]:
    """Return (major, minor, patch) for the connected SQLite library."""
    row = bind.execute(sa.text("SELECT sqlite_version()")).scalar()
    parts = [int(x) for x in row.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        ver = _sqlite_version(bind)
        if ver < (3, 35, 0):
            # DROP COLUMN unsupported — leave schema as-is; the column is
            # harmless (never written/read).  The alembic_version stamp is
            # still recorded so the migration isn't re-attempted on restart.
            return
        # SQLite 3.35+ supports DROP COLUMN directly.
        with op.batch_alter_table("trades") as batch_op:
            batch_op.drop_column("trade_group_id")
    else:
        # PostgreSQL / MySQL
        op.drop_column("trades", "trade_group_id")


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        ver = _sqlite_version(bind)
        if ver < (3, 35, 0):
            return
        with op.batch_alter_table("trades") as batch_op:
            batch_op.add_column(sa.Column("trade_group_id", sa.String(), nullable=True))
    else:
        op.add_column("trades", sa.Column("trade_group_id", sa.String(), nullable=True))
