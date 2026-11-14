"""
A brand-new install must start with a healthy schema (2026-11-14).

New installs build the schema with ``Base.metadata.create_all`` and the startup
then ran ``alembic upgrade head`` from base on top of it. Replaying the history on
an already-current schema failed (first ``KeyError: 'trade_group_id'`` in
c3d4e5f6a7b8, then "index already exists" in the composite-index migration), so
every fresh install booted with ``schema_migration_failed: true``.

Fix: ``database.DB_CREATED_FRESH`` records that the file had no tables before
create_all, and ``main._alembic_bring_to_head`` stamps such a database at head
instead of upgrading it. Existing databases keep the old upgrade path.

Each case runs in a subprocess because ``database`` creates its engine from
DATABASE_PATH at import time.
"""
import os
import subprocess
import sys
import textwrap

import sqlalchemy as sa

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(code: str, db_path: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_PATH=db_path)
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)],
                          cwd=BACKEND, env=env, capture_output=True, text=True, timeout=180)


_BRING_TO_HEAD = """
    from alembic.config import Config
    import main
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", "sqlite:///{db}")
    print("RESULT=" + main._alembic_bring_to_head(cfg))
"""


def _head(db: str) -> str:
    eng = sa.create_engine(f"sqlite:///{db}")
    with eng.connect() as c:
        return c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()


def _script_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(Config(os.path.join(BACKEND, "alembic.ini"))).get_current_head()


def test_fresh_database_is_stamped_at_head(tmp_path):
    db = str(tmp_path / "fresh.db")
    r = _run(_BRING_TO_HEAD.format(db=db), db)
    assert "RESULT=stamped" in r.stdout, r.stderr[-2500:]
    assert _head(db) == _script_head()
    cols = {c["name"] for c in sa.inspect(sa.create_engine(f"sqlite:///{db}")).get_columns("trades")}
    assert "trade_group_id" not in cols


def test_second_start_on_that_database_upgrades_cleanly(tmp_path):
    """After the first start, the same database takes the normal (no-op) upgrade path."""
    db = str(tmp_path / "fresh.db")
    first = _run(_BRING_TO_HEAD.format(db=db), db)
    assert "RESULT=stamped" in first.stdout, first.stderr[-2500:]
    second = _run(_BRING_TO_HEAD.format(db=db), db)
    assert "RESULT=upgraded" in second.stdout, second.stderr[-2500:]
    assert _head(db) == _script_head()


def test_existing_database_still_takes_the_upgrade_path(tmp_path):
    """A database that already had tables is never just stamped."""
    db = str(tmp_path / "old.db")
    eng = sa.create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE placeholder (id INTEGER PRIMARY KEY)"))
    r = _run("""
        import database
        print("FRESH=" + str(database.DB_CREATED_FRESH))
    """, db)
    assert "FRESH=False" in r.stdout, r.stderr[-2500:]
