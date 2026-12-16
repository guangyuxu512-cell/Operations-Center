from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from test_sourcing_postgres import sourcing_database_url


def _config(root, url, tmp_path, monkeypatch):
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    return config


def exercise(url, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    config = _config(root, url, tmp_path, monkeypatch)
    command.upgrade(config, '0033_single_discount')
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_rpa_tasks "
            "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
            "VALUES ('old','store','dispatch','device','local','shop','skill','{}','pending',0,1,1)"))
    command.upgrade(config, 'head')
    assert 'ops_warehouse_runs' in inspect(engine).get_table_names()
    insert_run = text("INSERT INTO ops_warehouse_runs "
        "(id,request_key,device_id,local_shop_id,platform_shop_id,operation,product_id,request,state,created_at,updated_at) "
        "VALUES (:id,:key,'device','local','123','online','1001','{}',:state,1,1)")
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE id='old' AND kind='store'")) == 1
        db.execute(insert_run, {'id': 'first', 'key': 'key1', 'state': 'unknown'})
        db.execute(text("INSERT INTO ops_rpa_tasks "
            "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
            "VALUES ('wh','warehouse','first','device','local','123','douyin.merchant_products','{}','pending_wh',0,1,1)"))
    # An unknown write locks the product against a second outstanding run.
    with pytest.raises(IntegrityError):
        with engine.begin() as db:
            db.execute(insert_run, {'id': 'second', 'key': 'key2', 'state': 'queued'})
    with pytest.raises(RuntimeError, match='warehouse history must be preserved'):
        command.downgrade(config, '0033_single_discount')
    with engine.connect() as db:
        assert db.scalar(text("SELECT state FROM ops_warehouse_runs WHERE id='first'")) == 'unknown'
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE id='old'")) == 1
    engine.dispose()


def test_sqlite_upgrade_preserves_queue_and_unknown_write(tmp_path, monkeypatch):
    exercise(f"sqlite+pysqlite:///{(tmp_path / 'warehouse.sqlite').as_posix()}", tmp_path, monkeypatch)


def test_sqlite_clean_downgrade_restores_previous_constraints(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'warehouse-clean.sqlite').as_posix()}"
    config = _config(root, url, tmp_path, monkeypatch)
    command.upgrade(config, 'head')
    command.downgrade(config, '0033_single_discount')
    engine = create_engine(url)
    assert 'ops_warehouse_runs' not in inspect(engine).get_table_names()
    with pytest.raises(IntegrityError):
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_rpa_tasks "
                "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
                "VALUES ('wh','warehouse','dispatch','device','local','123','skill','{}','pending_wh',0,1,1)"))
    engine.dispose()


def test_postgres_upgrade_preserves_queue_and_unknown_write(tmp_path, monkeypatch, sourcing_database_url):
    parsed = make_url(sourcing_database_url).set(query={})
    admin = create_engine(parsed)
    schema = 'warehouse_test_' + uuid4().hex
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    # Pass a usable URL to the isolated migration, never a log-redacted URL.
    scoped = parsed.update_query_dict({'options': '-csearch_path=' + schema}).render_as_string(hide_password=False)
    try:
        exercise(scoped, tmp_path, monkeypatch)
    finally:
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
