"""add health_snapshots table

Revision ID: a1b2c3d4e5f6
Revises: 398a17c5df35
Create Date: 2026-05-02

Creates the health_snapshots table used by the 15-minute health monitor loop
to persist point-in-time system health scores.  The table is consumed by:
  - /api/debug/health-trend  (System tab 24-hour sparkline)
  - Header sparkline (real-time health badge)

Base.metadata.create_all() would normally create this table on a fresh DB,
but on a VPS that was stamped with the initial Alembic revision before this
model was added, the table may be absent.  This migration ensures it exists
on every environment.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, Sequence[str], None] = '398a17c5df35'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Inspect existing tables first so this migration is idempotent — safe to
    # run on a DB that already has the table (e.g. created via create_all).
    bind = op.get_bind()
    existing = bind.dialect.get_table_names(bind)
    if 'health_snapshots' not in existing:
        op.create_table(
            'health_snapshots',
            sa.Column('id',             sa.Integer,  primary_key=True, autoincrement=True),
            sa.Column('snapshot_at',    sa.String,   nullable=True),
            sa.Column('score',          sa.Integer,  nullable=False),
            sa.Column('critical_count', sa.Integer,  nullable=False, server_default='0'),
            sa.Column('warning_count',  sa.Integer,  nullable=False, server_default='0'),
            sa.Column('issues_json',    sa.Text,     nullable=True),
        )


def downgrade() -> None:
    op.drop_table('health_snapshots')
