from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from uuid import uuid4

from test_sourcing_postgres import sourcing_database_url


def test_upgrade_preserves_existing_candidates_and_backfills_existing_terminal_states(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'migration.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root/'alembic.ini'))
    config.set_main_option('script_location',str(root/'migrations'))
    command.upgrade(config,'0022_sku_pricing_and_codes')
    engine = create_engine(url)
    with engine.begin() as db:
        normal_group = db.scalar(text('SELECT id FROM ops_groups LIMIT 1'))
        db.execute(text("INSERT INTO ops_groups(id,name,name_key,purpose,created_at) "
                        "VALUES ('terminal-group','无货源','无货源','custom',1)"))
        for ident, state, group in [('rejected','rejected',normal_group),('no-source','pending','terminal-group'),
                                    ('transferred','pending',normal_group),('normal','pending',normal_group)]:
            db.execute(text("INSERT INTO ops_candidates(id,platform,product_id,category_path,group_id,source_status,"
                "selected_at,updated_at) VALUES (:id,'douyin',:id,'[]',:group,:state,1,2)"),
                {'id':ident,'group':group,'state':state})
        db.execute(text("INSERT INTO ops_sourcing_transfers(candidate_id,capture_sha256,draft_sha256,product_id,updated_at) "
                        "VALUES ('transferred',:hash,:hash,'manual:12345678',2)"),{'hash':'a'*64})
    command.upgrade(config,'head')
    with engine.connect() as db:
        result = dict(db.execute(text('SELECT product_id,reason FROM ops_candidate_terminals')).all())
        assert result == {'rejected':'rejected','no-source':'no_source','transferred':'transferred'}
        assert db.scalar(text('SELECT COUNT(*) FROM ops_candidates')) == 4
        assert db.scalar(text('SELECT COUNT(*) FROM ops_sourcing_transfers')) == 1
    with pytest.raises(RuntimeError,match='selection writeback history must be preserved'):
        command.downgrade(config,'0023_capture_edit_receipt')
    engine.dispose()


def test_postgres_upgrade_preserves_terminal_and_existing_data(tmp_path, monkeypatch, sourcing_database_url):
    parsed = make_url(sourcing_database_url).set(query={})
    admin = create_engine(parsed)
    schema = 'ops_migration_' + uuid4().hex
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = parsed.update_query_dict({'options':'-csearch_path='+schema}).render_as_string(hide_password=False)
    monkeypatch.setenv('OPS_DATABASE_URL',scoped)
    monkeypatch.setenv('OPS_STATE_DIR',str(tmp_path))
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root/'alembic.ini'))
    config.set_main_option('script_location',str(root/'migrations'))
    engine = create_engine(scoped)
    try:
        command.upgrade(config,'0022_sku_pricing_and_codes')
        with engine.begin() as db:
            group = db.scalar(text('SELECT id FROM ops_groups LIMIT 1'))
            db.execute(text("INSERT INTO ops_candidates(id,platform,product_id,category_path,group_id,source_status,"
                "selected_at,updated_at) VALUES ('existing','douyin','123456789','[]',:g,'rejected',1,2)"),{'g':group})
        command.upgrade(config,'0025_reporting_outbox')
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_groups(id,name,name_key,purpose,created_at) "
                            "VALUES ('old-target','历史分组','历史分组','custom',1)"))
            db.execute(text("INSERT INTO ops_selection_runs(id,submission_key,conditions,target_group_id,writeback_state,"
                "state,created_at,updated_at) VALUES ('run','submission','{}','old-target','completed','succeeded',1,1)"))
        command.upgrade(config,'head')
        with engine.connect() as db:
            assert db.scalar(text("SELECT reason FROM ops_candidate_terminals WHERE product_id='123456789'")) == 'rejected'
            assert db.scalar(text("SELECT COUNT(*) FROM ops_candidates WHERE id='existing'")) == 1
            assert db.scalar(text("SELECT COUNT(*) FROM ops_reporting_group_snapshots")) == 0
        with engine.begin() as db:
            db.execute(text("DELETE FROM ops_groups WHERE id='old-target'"))
            assert db.scalar(text("SELECT target_group_id FROM ops_selection_runs WHERE id='run'")) == 'old-target'
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
