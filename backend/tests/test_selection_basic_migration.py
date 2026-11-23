from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError


def test_upgrade_preserves_history_and_permits_parallel_stores(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0003_collection_submission')
    engine = create_engine(url)
    statement = text("INSERT INTO ops_selection_dispatches "
        "(id,device_id,local_shop_id,platform_shop_id,operation,request,state,created_at,updated_at) "
        "VALUES (:id,:device,:local,:shop,:operation,'{}',:state,1,1)")
    with engine.begin() as connection:
        connection.execute(statement, {'id': str(uuid4()), 'device': 'history', 'local': 'history',
            'shop': 'history', 'operation': 'categories', 'state': 'success'})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        for index in range(5):
            connection.execute(statement, {'id': str(uuid4()), 'device': 'device', 'local': f'local-{index}',
                'shop': f'shop-{index}', 'operation': 'basic', 'state': 'pending'})
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 6
    with engine.begin() as connection:
        with pytest.raises(IntegrityError):
            connection.execute(statement, {'id': str(uuid4()), 'device': 'other', 'local': 'other',
                'shop': 'shop-0', 'operation': 'basic', 'state': 'pending'})
    with engine.begin() as connection:
        connection.execute(text("UPDATE ops_selection_dispatches SET state='success'"))
    command.downgrade(config, '0003_collection_submission')
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 6
    engine.dispose()
