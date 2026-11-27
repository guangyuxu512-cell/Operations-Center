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


def test_platform_data_migration_preserves_existing_products_and_blocks_data_loss(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0015_store_products')
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO ops_store_products "
            "(platform_shop_id,product_id,state,name,visible,fetched_at) VALUES ('shop','123','on_sale','商品',1,1)"))
        connection.execute(text("INSERT INTO ops_store_product_syncs "
            "(id,request_key,device_id,local_shop_id,platform_shop_id,state,created_at,updated_at) "
            "VALUES ('sync','request','device','local','shop','running',1,1)"))
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        row = connection.execute(text('SELECT name, platform_data FROM ops_store_products')).one()
        assert row.name == '商品' and row.platform_data is None
        sync = connection.execute(text('SELECT page_size,include_platform_data FROM ops_store_product_syncs')).one()
        assert sync.page_size == 20 and not sync.include_platform_data
        connection.execute(text("UPDATE ops_store_product_syncs SET state='succeeded'"))
        connection.execute(text("UPDATE ops_store_products SET platform_data = '{\"stock_num\": 12}'"))
    with pytest.raises(RuntimeError, match='已有商品业务数据'):
        command.downgrade(config, '0015_store_products')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT platform_data FROM ops_store_products')) is not None
    engine.dispose()
