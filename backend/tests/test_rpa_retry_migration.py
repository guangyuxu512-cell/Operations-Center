from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text


def test_retry_receipt_upgrade_preserves_tasks_and_guards_downgrade(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0019_selection_schedules')
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("INSERT INTO ops_rpa_tasks "
            "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
            "VALUES ('task','selection','dispatch','device','local','shop','skill','{}','pending',0,1,1)"))
    command.upgrade(config, 'head')
    assert 'ops_rpa_retry_receipts' in inspect(engine).get_table_names()
    with engine.begin() as db:
        assert db.scalar(text("SELECT COUNT(*) FROM ops_rpa_tasks WHERE id='task'")) == 1
        db.execute(text("INSERT INTO ops_rpa_retry_receipts "
            "(task_id,attempt,device_id,credential_hash,payload_sha256,created_at) "
            "VALUES ('task',1,'device','credential','digest',1)"))
    with pytest.raises(RuntimeError, match='cannot remove retry acknowledgements'):
        command.downgrade(config, '0019_selection_schedules')
    with engine.begin() as db:
        assert db.scalar(text('SELECT COUNT(*) FROM ops_rpa_retry_receipts')) == 1
        assert db.scalar(text('SELECT COUNT(*) FROM ops_rpa_tasks')) == 1
    engine.dispose()
