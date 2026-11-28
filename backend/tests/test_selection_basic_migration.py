from pathlib import Path
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError


def test_migration_revision_ids_fit_postgresql_alembic_column():
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    assert all(len(revision.revision) <= 32 for revision in ScriptDirectory.from_config(config).walk_revisions())


def test_collection_dispatch_migration_preserves_legacy_and_protects_new_routes(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0009_sourcing_matches')
    engine = create_engine(url)
    with engine.begin() as connection:
        group_id = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('candidate','douyin','12345','[]',:group_id,'pending',1,1)"), {'group_id':group_id})
        connection.execute(text("INSERT INTO ops_collection_submissions "
            "(id,candidate_id,collector_task_id,state,created_at,updated_at) "
            "VALUES ('job','candidate','12345678901234567890123456789012','queued',1,1)"))
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        assert connection.execute(text('SELECT state,relay_mode FROM ops_collection_submissions')).one() == ('queued','legacy')
        connection.execute(text("UPDATE ops_collection_submissions SET relay_mode='dispatch'"))
    with pytest.raises(RuntimeError, match='must be preserved'):
        command.downgrade(config, '0009_sourcing_matches')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT relay_mode FROM ops_collection_submissions')) == 'dispatch'
        connection.execute(text("UPDATE ops_collection_submissions SET relay_mode='legacy'"))
    command.downgrade(config, '0009_sourcing_matches')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT state FROM ops_collection_submissions')) == 'queued'
    engine.dispose()


def test_candidate_context_migration_preserves_existing_rows_and_protects_new_context(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0007_selection_multishop')
    engine = create_engine(url)
    with engine.begin() as connection:
        group_id = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('candidate','douyin','12345','[]',:group_id,'pending',1,1)"), {'group_id':group_id})
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.execute(text('SELECT product_id,selection_context FROM ops_candidates')).one() == ('12345', None)
    with engine.begin() as connection:
        connection.execute(text("UPDATE ops_candidates SET selection_context=:value"), {'value':'{"period":"7d"}'})
    with pytest.raises(RuntimeError, match='must be preserved'):
        command.downgrade(config, '0007_selection_multishop')
    with engine.begin() as connection:
        connection.execute(text('UPDATE ops_candidates SET selection_context=NULL'))
    command.downgrade(config, '0007_selection_multishop')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT product_id FROM ops_candidates')) == '12345'
    engine.dispose()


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


def test_rank_tasks_on_one_device_parallel_after_upgrade_but_shop_still_exclusive(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0006_selection_direct_runs')
    engine = create_engine(url)
    statement = text("INSERT INTO ops_selection_dispatches "
        "(id,device_id,local_shop_id,platform_shop_id,operation,request,state,created_at,updated_at) "
        "VALUES (:id,:device,:local,:shop,'rank','{}','pending',1,1)")
    with engine.begin() as connection:
        connection.execute(statement, {'id':str(uuid4()), 'device':'device', 'local':'first', 'shop':'first'})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        connection.execute(statement, {'id':str(uuid4()), 'device':'device', 'local':'second', 'shop':'second'})
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 2
    with engine.begin() as connection:
        with pytest.raises(IntegrityError):
            connection.execute(statement, {'id':str(uuid4()), 'device':'other', 'local':'first', 'shop':'first'})
    with pytest.raises(IntegrityError):
        command.downgrade(config, '0006_selection_direct_runs')
    with engine.begin() as connection:
        connection.execute(text("UPDATE ops_selection_dispatches SET state='success' WHERE platform_shop_id='second'"))
    command.downgrade(config, '0006_selection_direct_runs')
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 2
    engine.dispose()


def test_postgresql_on_demand_migration_preserves_existing_history(tmp_path, monkeypatch):
    url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('isolated PostgreSQL not configured')
    target = make_url(url)
    assert target.get_backend_name() == 'postgresql' and target.host in ('127.0.0.1', 'localhost')
    assert target.database == 'ops_ci_selection'
    engine = create_engine(url)
    with engine.connect() as connection:
        assert connection.scalar(text("select to_regclass('public.alembic_version')")) is None
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0003_collection_submission')
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO ops_selection_dispatches "
            "(id,device_id,local_shop_id,platform_shop_id,operation,request,state,created_at,updated_at) "
            "VALUES (:id,'device','local','shop','categories','{}','success',1,1)"), {'id':str(uuid4())})
        group_id = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,selected_at,updated_at) "
            "VALUES ('legacy-candidate','douyin','12345','[]',:group_id,'pending',1,1)"), {'group_id':group_id})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 1
        assert connection.execute(text('SELECT product_id,selection_context FROM ops_candidates')).one() == ('12345', None)
        connection.execute(text('UPDATE ops_candidates SET selection_context=CAST(:value AS JSON)'),
                           {'value':'{"period":"7d"}'})
        direct_id = str(uuid4())
        connection.execute(text("INSERT INTO ops_selection_runs "
            "(id,submission_key,strategy_id,strategy_version,conditions,state,created_at,updated_at) "
            "VALUES (:id,:key,NULL,NULL,'{}','queued',1,1)"), {'id':direct_id,'key':str(uuid4())})
        request_id, other_request = str(uuid4()), str(uuid4())
        statement = text("INSERT INTO ops_selection_basic_requests "
            "(id,request_key,state,created_at,updated_at) VALUES (:id,:key,'queued',1,1)")
        connection.execute(statement, [{'id':request_id,'key':str(uuid4())},
                                       {'id':other_request,'key':str(uuid4())}])
        connection.execute(text("INSERT INTO ops_selection_basic_items "
            "(id,request_id,product_id,state,from_cache,created_at,updated_at) "
            "VALUES (:id,:request,'123','pending',false,1,1)"), {'id':str(uuid4()),'request':request_id})
    with pytest.raises(RuntimeError, match='must be preserved'):
        command.downgrade(config, '0007_selection_multishop')
    with engine.begin() as connection:
        connection.execute(text('UPDATE ops_candidates SET selection_context=NULL'))
    with engine.connect() as connection:
        transaction = connection.begin()
        with pytest.raises(IntegrityError):
            connection.execute(text("INSERT INTO ops_selection_basic_items "
                "(id,request_id,product_id,state,from_cache,created_at,updated_at) "
                "VALUES (:id,:request,'123','pending',false,1,1)"), {'id':str(uuid4()),'request':other_request})
        transaction.rollback()
    with pytest.raises(RuntimeError, match='preserved'):
        command.downgrade(config, '0005_selection_basic_on_demand')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_runs WHERE id=:id'), {'id':direct_id}) == 1
        connection.execute(text('DELETE FROM ops_selection_runs WHERE id=:id'), {'id':direct_id})
    command.downgrade(config, '0003_collection_submission')
    # Simulate an interrupted online upgrade that already built one index.
    with engine.begin() as connection:
        connection.execute(text('CREATE INDEX ix_ops_candidate_group_order '
                                'ON ops_candidates (group_id, selected_at DESC, id)'))
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_dispatches')) == 1
    engine.dispose()


def test_sqlite_direct_run_migration_preserves_existing_references(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0005_selection_basic_on_demand')
    engine = create_engine(url)
    saved, original, direct = str(uuid4()), str(uuid4()), str(uuid4())
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO ops_strategies "
            "(id,name,name_key,conditions,enabled,version,created_at,updated_at) "
            "VALUES (:id,'saved','saved','{}',true,1,1,1)"), {'id':saved})
        connection.execute(text("INSERT INTO ops_selection_runs "
            "(id,submission_key,strategy_id,strategy_version,conditions,state,created_at,updated_at) "
            "VALUES (:id,:key,:strategy,1,'{}','succeeded',1,1)"),
            {'id':original,'key':str(uuid4()),'strategy':saved})
        connection.execute(text("INSERT INTO ops_selection_items "
            "(id,run_id,product_id,rank_data,basic_state,created_at) "
            "VALUES (:id,:run,'123','{}','not_requested',1)"), {'id':str(uuid4()),'run':original})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        assert connection.execute(text('PRAGMA foreign_key_check')).all() == []
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_items WHERE run_id=:id'), {'id':original}) == 1
        connection.execute(text("INSERT INTO ops_selection_runs "
            "(id,submission_key,strategy_id,strategy_version,conditions,state,created_at,updated_at) "
            "VALUES (:id,:key,NULL,NULL,'{}','queued',1,1)"), {'id':direct,'key':str(uuid4())})
    with pytest.raises(RuntimeError, match='preserved'):
        command.downgrade(config, '0005_selection_basic_on_demand')
    with engine.begin() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_runs WHERE id=:id'), {'id':direct}) == 1
        connection.execute(text('DELETE FROM ops_selection_runs WHERE id=:id'), {'id':direct})
    command.downgrade(config, '0005_selection_basic_on_demand')
    command.upgrade(config, 'head')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_selection_items WHERE run_id=:id'), {'id':original}) == 1
        assert connection.execute(text('PRAGMA foreign_key_check')).all() == []
    engine.dispose()


def test_sourcing_migration_preserves_existing_candidates_and_refuses_data_loss(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite+pysqlite:///{(tmp_path / 'operations.sqlite').as_posix()}"
    monkeypatch.setenv('OPS_DATABASE_URL', url)
    monkeypatch.setenv('OPS_STATE_DIR', str(tmp_path))
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    command.upgrade(config, '0008_candidate_selection_context')
    engine = create_engine(url)
    with engine.begin() as connection:
        group_id = connection.scalar(text("SELECT id FROM ops_groups WHERE purpose='sourcing'"))
        connection.execute(text("INSERT INTO ops_candidates "
            "(id,platform,product_id,category_path,group_id,source_status,source_reference,selected_at,updated_at) "
            "VALUES ('old','douyin','123456789','[]',:group_id,'approved','original',1,1)"), {'group_id':group_id})
    command.upgrade(config, 'head')
    with engine.begin() as connection:
        assert connection.execute(text("SELECT source_status,source_reference FROM ops_candidates WHERE id='old'")).one() == ('approved', 'original')
        connection.execute(text("INSERT INTO ops_source_offers "
            "(id,candidate_id,platform,url,url_hash,title,created_at,updated_at) "
            "VALUES ('offer','old','pinduoduo','https://example.test/item','hash','',1,1)"))
    with pytest.raises(RuntimeError, match='must be preserved'):
        command.downgrade(config, '0008_candidate_selection_context')
    with engine.connect() as connection:
        assert connection.scalar(text('SELECT count(*) FROM ops_source_offers')) == 1
    engine.dispose()
