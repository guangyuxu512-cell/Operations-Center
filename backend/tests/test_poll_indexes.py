from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from test_sourcing_postgres import sourcing_database_url


OLD = '0036_capture_image_links'
NEW = '0037_poll_indexes'
INDEXES = {
    'ops_sourcing_jobs': {'ix_ops_sourcing_poll', 'ix_ops_sourcing_detail_time'},
    'ops_native_collection_jobs': {'ix_ops_native_poll'},
    'ops_selection_dispatches': {'ix_ops_dispatch_shop_latest'},
    'ops_selection_runs': {'ix_ops_selection_poll', 'ix_ops_selection_writeback_poll'},
}


def _config(url, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    return config


def _indexes(engine):
    inspector = inspect(engine)
    return {table: {i['name'] for i in inspector.get_indexes(table)} for table in INDEXES}


def _exercise(engine, config):
    command.upgrade(config, OLD)
    before = _indexes(engine)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_selection_runs "
                        "(id, submission_key, conditions, state, writeback_state, created_at, updated_at) "
                        "VALUES ('old', 'once', '{}', 'partial', 'pending', 1, 2)"))
    if engine.dialect.name == 'postgresql':
        # Simulate a nontransactional upgrade stopped after the first index.
        with engine.begin() as db:
            db.execute(text("CREATE INDEX ix_ops_sourcing_poll ON ops_sourcing_jobs (created_at, id) "
                            "WHERE state IN ('queued','waiting','running')"))
            db.execute(text("CREATE INDEX ix_ops_sourcing_detail_time ON ops_sourcing_jobs (id)"))
        with pytest.raises(DBAPIError, match='Invalid or conflicting polling index: ix_ops_sourcing_detail_time'):
            command.upgrade(config, NEW)
        with engine.begin() as db:
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == OLD
            db.execute(text("DROP INDEX ix_ops_sourcing_detail_time"))
    command.upgrade(config, NEW)
    assert _indexes(engine) == {table: before[table] | indexes for table, indexes in INDEXES.items()}
    command.downgrade(config, OLD)
    assert _indexes(engine) == before
    command.upgrade(config, NEW)
    with engine.connect() as db:
        assert db.execute(text("SELECT id,state,writeback_state,updated_at FROM ops_selection_runs")).all() == [
            ('old', 'partial', 'pending', 2)]


def test_sqlite_poll_indexes(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{(tmp_path / 'poll.sqlite').as_posix()}"
    engine = create_engine(url)
    try:
        _exercise(engine, _config(url, tmp_path, monkeypatch))
    finally:
        engine.dispose()


def test_postgres_poll_indexes(tmp_path, monkeypatch, sourcing_database_url):
    admin = create_engine(make_url(sourcing_database_url).set(query={}))
    schema = 'poll_' + uuid4().hex
    url = admin.url.update_query_dict({'options': '-csearch_path=' + schema})
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url)
    try:
        _exercise(engine, _config(url.render_as_string(hide_password=False), tmp_path, monkeypatch))
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
