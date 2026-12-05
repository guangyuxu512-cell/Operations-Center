from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from test_sourcing_postgres import sourcing_database_url


def exercise(url, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0029_marketing_v2_queue')
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_strategies (id,name,name_key,conditions,enabled,version,created_at,updated_at) "
                            "VALUES ('old','Old','old','{}',true,1,1,1)"))
        command.upgrade(config, 'head')
        with engine.begin() as db:
            assert db.execute(text("SELECT name, enabled, deleted_at FROM ops_strategies WHERE id='old'")).one() == ('Old', True, None)
            db.execute(text("UPDATE ops_strategies SET name_key=NULL, enabled=false, deleted_at=2 WHERE id='old'"))
            db.execute(text("INSERT INTO ops_strategies (id,name,name_key,conditions,enabled,version,created_at,updated_at) "
                            "VALUES ('new','Old','old','{}',true,1,2,2)"))
        with pytest.raises(IntegrityError):
            with engine.begin() as db:
                db.execute(text("UPDATE ops_strategies SET enabled=true WHERE id='old'"))
        with pytest.raises(RuntimeError, match='deleted selection strategies must be preserved'):
            command.downgrade(config, '0029_marketing_v2_queue')
        with engine.connect() as db:
            assert db.scalar(text("SELECT deleted_at FROM ops_strategies WHERE id='old'")) == 2
    finally:
        engine.dispose()


def test_strategy_delete_migration_on_sqlite(tmp_path, monkeypatch):
    exercise(f"sqlite+pysqlite:///{(tmp_path / 'strategy-delete.sqlite').as_posix()}", tmp_path, monkeypatch)


def test_strategy_delete_migration_on_postgres(tmp_path, monkeypatch, sourcing_database_url):
    from sqlalchemy.engine import make_url
    from uuid import uuid4

    schema = 'strategy_delete_migration_' + uuid4().hex
    parsed = make_url(sourcing_database_url).set(query={})
    engine = create_engine(parsed)
    with engine.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        scoped = parsed.update_query_dict({'options': '-csearch_path=' + schema})
        exercise(scoped.render_as_string(hide_password=False), tmp_path, monkeypatch)
    finally:
        with engine.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()
