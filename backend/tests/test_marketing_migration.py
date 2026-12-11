from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from test_sourcing_postgres import sourcing_database_url


def exercise(url, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0027_product_pricing_plan')
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_rpa_tasks "
            "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
            "VALUES ('old','store','dispatch','device','local','shop','skill','{}','pending',0,1,1)"))
    command.upgrade(config, 'head')
    assert 'ops_marketing_runs' in inspect(engine).get_table_names()
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE id='old' AND kind='store'")) == 1
        db.execute(text("INSERT INTO ops_marketing_runs "
            "(id,request_key,device_id,local_shop_id,platform_shop_id,operation,activity_id,request,state,created_at,updated_at) "
            "VALUES ('first','key1','device','local','123','add','456','{}','unknown',1,1)"))
    with pytest.raises(IntegrityError):
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_marketing_runs "
                "(id,request_key,device_id,local_shop_id,platform_shop_id,operation,activity_id,request,state,created_at,updated_at) "
                "VALUES ('second','key2','device','local','123','add','456','{}','queued',1,1)"))
    with pytest.raises(RuntimeError, match='marketing history must be preserved'):
        command.downgrade(config, '0027_product_pricing_plan')
    with engine.connect() as db:
        assert db.scalar(text("SELECT state FROM ops_marketing_runs WHERE id='first'")) == 'unknown'
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE id='old'")) == 1
    engine.dispose()


def test_sqlite_upgrade_preserves_queue_and_unknown_write(tmp_path, monkeypatch):
    exercise(f"sqlite+pysqlite:///{(tmp_path / 'marketing.sqlite').as_posix()}", tmp_path, monkeypatch)


def test_postgres_upgrade_preserves_queue_and_unknown_write(tmp_path, monkeypatch, sourcing_database_url):
    parsed = make_url(sourcing_database_url).set(query={})
    admin = create_engine(parsed)
    schema = 'marketing_test_' + uuid4().hex
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = parsed.update_query_dict({'options': '-csearch_path=' + schema}).render_as_string(hide_password=False)
    try:
        exercise(scoped, tmp_path, monkeypatch)
    finally:
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def exercise_v2_queue(url, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0028_marketing_runs')
    engine = create_engine(url)
    insert = text("INSERT INTO ops_rpa_tasks "
        "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
        "VALUES (:id,:kind,:id,'device','local',:shop,'skill','{}',:state,0,1,1)")
    with engine.begin() as db:
        db.execute(insert, {'id': 'old', 'kind': 'store', 'shop': '123', 'state': 'pending'})
    command.upgrade(config, 'head')
    with engine.begin() as db:
        db.execute(insert, {'id': 'gift', 'kind': 'marketing', 'shop': '456', 'state': 'pending_v2'})
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE state='pending' AND id='gift'")) == 0
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks WHERE state='pending' AND id='old'")) == 1
    with pytest.raises(RuntimeError, match='queued v2, running marketing or unconfirmed receipts'):
        command.downgrade(config, '0028_marketing_runs')
    with engine.begin() as db:
        assert db.scalar(text("SELECT state FROM ops_rpa_tasks WHERE id='gift'")) == 'pending_v2'
        db.execute(text("UPDATE ops_rpa_tasks SET state='running' WHERE id='gift'"))
    with pytest.raises(RuntimeError, match='queued v2, running marketing or unconfirmed receipts'):
        command.downgrade(config, '0028_marketing_runs')
    with engine.begin() as db:
        db.execute(text("UPDATE ops_rpa_tasks SET state='done' WHERE id='gift'"))
    with pytest.raises(RuntimeError, match='queued v2, running marketing or unconfirmed receipts'):
        command.downgrade(config, '0028_marketing_runs')
    with engine.begin() as db:
        db.execute(text("UPDATE ops_rpa_tasks SET payload_sha256='" + 'a' * 64 + "' WHERE id='gift'"))
    command.downgrade(config, '0028_marketing_runs')
    with engine.connect() as db:
        assert db.scalar(text("SELECT state FROM ops_rpa_tasks WHERE id='gift'")) == 'done'
        assert db.scalar(text("SELECT state FROM ops_rpa_tasks WHERE id='old'")) == 'pending'
    engine.dispose()


def test_sqlite_v2_queue_upgrade_and_downgrade_guard(tmp_path, monkeypatch):
    exercise_v2_queue(f"sqlite+pysqlite:///{(tmp_path / 'marketing-v2.sqlite').as_posix()}", tmp_path, monkeypatch)


def test_postgres_v2_queue_upgrade_and_downgrade_guard(tmp_path, monkeypatch, sourcing_database_url):
    parsed = make_url(sourcing_database_url).set(query={})
    admin = create_engine(parsed)
    schema = 'marketing_v2_test_' + uuid4().hex
    with admin.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = parsed.update_query_dict({'options': '-csearch_path=' + schema}).render_as_string(hide_password=False)
    try:
        exercise_v2_queue(scoped, tmp_path, monkeypatch)
    finally:
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_sqlite_single_discount_upgrade_and_downgrade_guard(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'single.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, 'head')
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_marketing_runs "
            "(id,request_key,device_id,local_shop_id,platform_shop_id,operation,activity_id,request,state,created_at,updated_at) "
            "VALUES ('create1','key1','device','local','123','create',NULL,'{}','queued',1,1)"))
        db.execute(text("INSERT INTO ops_rpa_tasks "
            "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
            "VALUES ('task1','marketing','create1','device','local','123','douyin.marketing','{}','pending_v3',0,1,1)"))
    with pytest.raises(IntegrityError):
        with engine.begin() as db:
            db.execute(text("INSERT INTO ops_marketing_runs "
                "(id,request_key,device_id,local_shop_id,platform_shop_id,operation,activity_id,request,state,created_at,updated_at) "
                "VALUES ('create2','key2','device','local','123','create',NULL,'{}','queued',1,1)"))
    with pytest.raises(RuntimeError, match='single-discount marketing history must be preserved'):
        command.downgrade(config, '0032_native_attribute_backfill')
    engine.dispose()
