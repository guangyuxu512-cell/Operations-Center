from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect, text


def test_upgrade_preserves_existing_jobs_and_guards_sku_identity(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0020_rpa_retry_receipts')
    engine = create_engine(url)
    with engine.begin() as db:
        group_id = db.scalar(text('SELECT id FROM ops_groups LIMIT 1'))
        db.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('candidate','douyin','123456789','[]',:group_id,'pending',1,1)"), {'group_id':group_id})
        db.execute(text("INSERT INTO ops_sourcing_jobs "
            "(id,candidate_id,capture_sha256,operation,state,attempts,created_at,updated_at) "
            "VALUES ('job','candidate',:capture,'search','queued',0,1,1)"), {'capture':'a'*64})
    command.upgrade(config, 'head')
    assert {'source_sku_id','source_image_url'} <= {column['name'] for column in inspect(engine).get_columns('ops_sourcing_jobs')}
    with engine.begin() as db:
        row = db.execute(text("SELECT state, source_sku_id, source_image_url FROM ops_sourcing_jobs WHERE id='job'")).one()
        assert row.state == 'queued' and row.source_sku_id is None and row.source_image_url is None
        db.execute(text("UPDATE ops_sourcing_jobs SET source_image_url='https://images.example.test/main-2.jpg' WHERE id='job'"))
    with pytest.raises(RuntimeError, match='cannot remove SKU image search task identities'):
        command.downgrade(config, '0020_rpa_retry_receipts')
    with engine.begin() as db:
        assert db.scalar(text("SELECT source_image_url FROM ops_sourcing_jobs WHERE id='job'")) == 'https://images.example.test/main-2.jpg'
    engine.dispose()
