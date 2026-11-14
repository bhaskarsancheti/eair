"""
db_migrations.py — Idempotent schema migrations (safe to run on every startup).
"""
from db_base import engine, Base


def _run_migrations():
    """Add columns introduced after the initial schema creation."""
    from sqlalchemy import text
    with engine.connect() as conn:
        for stmt in [
            "ALTER TABLE trades ADD COLUMN entry_trigger_direction VARCHAR",
            "ALTER TABLE trades ADD COLUMN cleared INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE iceberg_orders ADD COLUMN trigger_price REAL",
            "ALTER TABLE iceberg_orders ADD COLUMN trigger_direction VARCHAR",
            "ALTER TABLE iceberg_orders ADD COLUMN triggered INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE iceberg_orders ADD COLUMN instrument_token INTEGER",
            "ALTER TABLE iceberg_orders ADD COLUMN trade_id INTEGER",
            "ALTER TABLE trades ADD COLUMN iceberg_chunk_size INTEGER",
            "ALTER TABLE trades ADD COLUMN iceberg_interval_secs INTEGER",
            "ALTER TABLE trades ADD COLUMN exit_price REAL",
            "ALTER TABLE trades ADD COLUMN r_multiple REAL",
            "ALTER TABLE trades ADD COLUMN broker_limit_price REAL",
            "ALTER TABLE trades ADD COLUMN tif_seconds INTEGER",
            "ALTER TABLE trades ADD COLUMN tif_fallback VARCHAR",
            "ALTER TABLE trades ADD COLUMN broker VARCHAR NOT NULL DEFAULT 'zerodha'",
            "ALTER TABLE trades ADD COLUMN tick_size REAL NOT NULL DEFAULT 0.05",
            # [2026-08-27 FIX / audit 2.5] DB-persisted idempotency marker for
            # iceberg chunk-fill crediting — see update_iceberg_chunk_filled().
            "ALTER TABLE iceberg_orders ADD COLUMN last_filled_order_id VARCHAR",
        ]:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception:
                pass

        for create_stmt in [
            """CREATE TABLE IF NOT EXISTS exit_registry (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                tradingsymbol   VARCHAR NOT NULL,
                broker          VARCHAR NOT NULL,
                product         VARCHAR NOT NULL,
                quantity        INTEGER NOT NULL,
                exit_ts         VARCHAR NOT NULL,
                suppress_until  VARCHAR NOT NULL,
                source          VARCHAR NOT NULL,
                trade_id        INTEGER,
                trade_ref       VARCHAR,
                cleared         INTEGER NOT NULL DEFAULT 0
            )""",
            """CREATE INDEX IF NOT EXISTS ix_exit_registry_tradingsymbol
                ON exit_registry (tradingsymbol)""",
            """CREATE TABLE IF NOT EXISTS externally_managed_symbols (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                tradingsymbol   VARCHAR NOT NULL,
                broker          VARCHAR NOT NULL,
                marked_at       VARCHAR NOT NULL,
                source          VARCHAR NOT NULL,
                note            VARCHAR
            )""",
            """CREATE INDEX IF NOT EXISTS ix_externally_managed_tradingsymbol
                ON externally_managed_symbols (tradingsymbol)""",
        ]:
            try:
                conn.execute(text(create_stmt))
                conn.commit()
            except Exception:
                pass

        try:
            conn.execute(text(
                "UPDATE trades "
                "SET broker_limit_price = entry_price "
                "WHERE status = 'WAITING_ENTRY' AND broker_limit_price IS NULL"
            ))
            conn.commit()
        except Exception:
            pass
