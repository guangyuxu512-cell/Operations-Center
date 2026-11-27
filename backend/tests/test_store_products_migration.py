from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text


def test_store_product_migration_preserves_existing_data_and_guards_downgrade(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0014_sourcing_ai_info')
    engine = create_engine(url)
    with engine.begin() as connection:
        before = connection.scalar(text('SELECT count(*) FROM ops_groups'))
    command.upgrade(config, 'head')
    assert 'ops_store_product_assignments' in inspect(engine).get_table_names()
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_groups')) == before
        connection.execute(text("INSERT INTO ops_store_product_groups (id,name,name_key,created_at) "
                                "VALUES ('group1','厨房','厨房',1)"))
    with pytest.raises(RuntimeError, match='不能直接删除'):
        command.downgrade(config, '0014_sourcing_ai_info')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_store_product_groups')) == 1
        connection.execute(text('DELETE FROM ops_store_product_groups'))
    command.downgrade(config, '0014_sourcing_ai_info')
    assert 'ops_store_product_groups' not in inspect(engine).get_table_names()
    engine.dispose()
