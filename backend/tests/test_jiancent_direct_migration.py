"""Verify the online index change and its rollback against isolated PostgreSQL."""
import importlib
import json
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from test_sourcing_postgres import sourcing_database_url


def test_online_index_upgrade_and_rollback(sourcing_database_url):
    engine = create_engine(sourcing_database_url)
    migration = importlib.import_module('migrations.versions.0053_jiancent_direct_parallel')

    def migrate(operation):
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            with context.begin_transaction(), Operations.context(context):
                operation()

    def indexes():
        with engine.connect() as connection:
            return set(connection.execute(text("SELECT indexname FROM pg_indexes "
                        "WHERE schemaname=current_schema() AND tablename='ops_rpa_tasks'")).scalars())

    def insert(kind, mode=None):
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO ops_rpa_tasks "
                "(id,kind,dispatch_id,device_id,local_shop_id,platform_shop_id,skill_id,request,state,attempt,created_at,updated_at) "
                "VALUES (:id,:kind,:dispatch,:device,'local','shop','skill',CAST(:request AS json),'running',1,1,1)"),
                dict(id=str(uuid4()), kind=kind, dispatch=str(uuid4()), device=str(uuid4()),
                     request=json.dumps({'executorMode':mode} if mode else {})))

    try:
        with engine.begin() as connection:
            connection.execute(text('DROP INDEX uq_ops_rpa_running_write_shop'))
            connection.execute(text("CREATE UNIQUE INDEX uq_ops_rpa_running_shop "
                                    "ON ops_rpa_tasks (platform_shop_id) WHERE state='running'"))
        migrate(migration.upgrade)
        assert 'uq_ops_rpa_running_shop' not in indexes()
        assert 'uq_ops_rpa_running_write_shop' in indexes()
        insert('jiancent', 'direct-v1')
        insert('jiancent', 'direct-v1')
        insert('store')
        with pytest.raises(IntegrityError):
            insert('store')
        with pytest.raises(IntegrityError):
            insert('jiancent')  # An old client is still covered by the serial index.
        with pytest.raises(RuntimeError, match='finish active reads'):
            migrate(migration.downgrade)
        assert 'uq_ops_rpa_running_write_shop' in indexes()
        # A cancelled/failed concurrent build leaves an invalid index; retry must
        # recover it while the valid write fence remains in place.
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            with pytest.raises(IntegrityError):
                connection.execute(text("CREATE UNIQUE INDEX CONCURRENTLY uq_ops_rpa_running_shop "
                                        "ON ops_rpa_tasks (platform_shop_id) WHERE state='running'"))
        with engine.begin() as connection:
            connection.execute(text("UPDATE ops_rpa_tasks SET state='done'"))
        insert('jiancent')
        with pytest.raises(IntegrityError):
            insert('jiancent')
        insert('jiancent', 'direct-v1')
        with engine.begin() as connection:
            connection.execute(text("UPDATE ops_rpa_tasks SET state='done'"))
        migrate(migration.downgrade)
        assert 'uq_ops_rpa_running_shop' in indexes()
        assert 'uq_ops_rpa_running_write_shop' not in indexes()
        migrate(migration.upgrade)
        assert 'uq_ops_rpa_running_write_shop' in indexes()
    finally:
        engine.dispose()
