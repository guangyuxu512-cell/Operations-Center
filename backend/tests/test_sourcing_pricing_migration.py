from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text


def test_upgrade_preserves_old_data_and_prevents_destructive_downgrade(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'pricing.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0021_sourcing_job_sku_image')
    engine = create_engine(url)
    with engine.begin() as db:
        group_id = db.scalar(text('SELECT id FROM ops_groups LIMIT 1'))
        db.execute(text("INSERT INTO ops_candidates (id,platform,product_id,category_path,group_id,source_status,"
                        "selected_at,updated_at) VALUES ('candidate','douyin','123456789','[]',:group_id,'pending',1,1)"),
                   {'group_id':group_id})
    command.upgrade(config, 'head')
    assert {'ops_sku_code_sequence','ops_sku_code_assignments','ops_sku_pricing_plans'} <= set(inspect(engine).get_table_names())
    with engine.begin() as db:
        assert db.scalar(text('SELECT last_value FROM ops_sku_code_sequence WHERE id=1')) == 0
        assert db.scalar(text("SELECT product_id FROM ops_candidates WHERE id='candidate'")) == '123456789'
        db.execute(text("INSERT INTO ops_sku_code_assignments(platform,product_id,sku_id,merchant_code,created_at) "
                        "VALUES ('douyin','123456789','sku','SYCF000001',1)"))
    with pytest.raises(RuntimeError, match='SKU codes and pricing plans must be preserved'):
        command.downgrade(config, '0021_sourcing_job_sku_image')
    with engine.connect() as db:
        assert db.scalar(text('SELECT merchant_code FROM ops_sku_code_assignments')) == 'SYCF000001'
    engine.dispose()


def test_shared_pricing_migration_preserves_existing_sku_plans(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'promotion.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0026_group_run_history')
    engine = create_engine(url)
    with engine.begin() as db:
        group_id = db.scalar(text('SELECT id FROM ops_groups LIMIT 1'))
        db.execute(text("INSERT INTO ops_candidates (id,platform,product_id,category_path,group_id,source_status,"
                        "selected_at,updated_at) VALUES ('candidate','douyin','123456789','[]',:group_id,'pending',1,1)"),
                   {'group_id':group_id})
        db.execute(text("INSERT INTO ops_sku_pricing_plans (candidate_id,sku_id,capture_sha256,merchant_code,"
                        "normal_price,listing_price,discount_zhe,stages,version,updated_at) "
                        "VALUES ('candidate','sku',:capture,'SYCF000001',20,40,5,:stages,2,1)"),
                   {'capture':'a' * 64, 'stages':'[{"id":"early","name":"前期","gift":"10.00"}]'})
    command.upgrade(config, 'head')
    with engine.begin() as db:
        assert db.execute(text('SELECT normal_price,listing_price,discount_zhe,version FROM ops_sku_pricing_plans')).one() == (20,40,5,2)
        assert db.scalar(text('SELECT count(*) FROM ops_product_pricing_plans')) == 0
        db.execute(text("INSERT INTO ops_product_pricing_plans(candidate_id,discount_zhe,stages,version,updated_at) "
                        "VALUES ('candidate', 5, '[]', 1, 1)"))
    with pytest.raises(RuntimeError, match='shared pricing plans must be preserved'):
        command.downgrade(config, '0026_group_run_history')
    with engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM ops_product_pricing_plans')) == 1
    engine.dispose()
