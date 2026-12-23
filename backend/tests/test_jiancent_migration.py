from pathlib import Path
from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text


def test_shadow_queue_preserves_old_tasks_and_blocks_lossy_downgrade(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv("OPS_DATABASE_URL", url)
    monkeypatch.setenv("OPS_STATE_DIR", str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    old, new = '0051_ledger_counts', '0052_jiancent_shadow'
    command.upgrade(config, old)
    insert = text("INSERT INTO ops_rpa_tasks "
        "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
        "VALUES (:id,:kind,:id,'device','local','shop','skill','{}',:state,0,1,1)")
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(insert, dict(id='old', kind='marketing', state='pending_v3'))
    indexes = {i['name'] for i in inspect(engine).get_indexes('ops_rpa_tasks')}
    command.upgrade(config, new)
    command.downgrade(config, old)
    assert indexes == {i['name'] for i in inspect(engine).get_indexes('ops_rpa_tasks')}
    command.upgrade(config, new)
    upgraded = {i['name']: i['column_names'] for i in inspect(engine).get_indexes('ops_rpa_tasks')}
    assert indexes | {'ix_ops_rpa_jc_recent', 'ix_ops_rpa_jc_cursor'} == set(upgraded)
    assert upgraded['ix_ops_rpa_jc_recent'] == ['device_id','kind','finished_at']
    assert upgraded['ix_ops_rpa_jc_cursor'] == ['device_id','kind','platform_shop_id','page_key']
    with engine.begin() as db:
        assert db.scalar(text("SELECT state FROM ops_rpa_tasks WHERE id='old'")) == 'pending_v3'
        db.execute(insert, dict(id='new', kind='jiancent', state='pending_jc'))
    with pytest.raises(RuntimeError, match="Keep existing Jiancent"):
        command.downgrade(config, old)
    with engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM ops_rpa_tasks")) == 2
    engine.dispose()
