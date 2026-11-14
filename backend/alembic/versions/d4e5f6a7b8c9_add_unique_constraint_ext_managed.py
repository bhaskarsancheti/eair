"""Add unique constraint to externally_managed_symbols

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-05-23

Background
──────────
``ExternallyManagedSymbol`` previously had no uniqueness enforcement at the
database level.  Calling ``mark_externally_managed()`` twice for the same
(tradingsymbol, broker) pair could — under a race condition — insert a
duplicate row.

SQLite note: SQLite does not support ALTER TABLE ADD CONSTRAINT, so we use
Alembic's batch mode which performs a copy-and-move of the table.
"""

from alembic import op

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("externally_managed_symbols") as batch_op:
        batch_op.create_unique_constraint(
            "uq_ext_managed_sym_broker",
            ["tradingsymbol", "broker"],
        )


def downgrade() -> None:
    with op.batch_alter_table("externally_managed_symbols") as batch_op:
        batch_op.drop_constraint(
            "uq_ext_managed_sym_broker",
            type_="unique",
        )
