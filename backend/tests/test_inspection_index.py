"""Migration and planner regression on a disposable PostgreSQL schema only."""
import importlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from app.reporting.inspection import _ledger
from test_sourcing_postgres import sourcing_database_url


def test_high_open_fraction_online_index_and_rollback(sourcing_database_url):
    db = create_engine(sourcing_database_url)
    migration = importlib.import_module('migrations.versions.0055_inspection_progress')

    def migrate(operation):
        with db.connect() as conn:
            context = MigrationContext.configure(conn)
            with context.begin_transaction(), Operations.context(context):
                operation()

    def snapshot():
        with Session(db) as session:
            return _ledger(session, 2000, True)

    plans = []

    def explain(conn, cursor, statement, params, *args):
        if 'row_number()' in statement:
            with conn.connection.cursor() as check:
                check.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + statement, params)
                plans.append(check.fetchone()[0][0]['Plan'])

    def indexes(node):
        if 'Index Name' in node:
            yield node['Index Name']
        for child in node.get('Plans', []):
            yield from indexes(child)

    try:
        migrate(migration.downgrade)
        with db.begin() as conn:
            # A third of the ledger is still open. Sparse-only fixtures can hide a full scan.
            conn.execute(text("""
                INSERT INTO ops_task_ledger
                  (id, event_id, kind, object_type, object_id, group_id, origin, state, step,
                   retries, sequence, created_at, closed_at, detail)
                SELECT gen_random_uuid()::text, gen_random_uuid()::text, 'collection', 'candidate',
                    i::text, 'g', 'entry', CASE WHEN i<=1772 THEN 'pending' ELSE 'completed' END,
                    'capture', 0, 1, i, CASE WHEN i>1772 THEN i END,
                    jsonb_build_object('synthetic', repeat('x', 720))
                FROM generate_series(1,5611) AS i
            """))
        original = snapshot()
        assert original['openCount'] == 1772
        migrate(migration.upgrade)
        migrate(migration.upgrade)
        with db.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            conn.execute(text('VACUUM ANALYZE ops_task_ledger'))
        event.listen(db, 'before_cursor_execute', explain)
        assert snapshot() == original
        event.remove(db, 'before_cursor_execute', explain)
        assert migration.INDEX in set(indexes(plans[0]))
        migrate(migration.downgrade)
        assert snapshot() == original
        with db.begin() as conn:
            assert conn.scalar(text('SELECT count(*) FROM ops_task_ledger')) == 5611
            conn.execute(text('CREATE INDEX ix_ops_task_open_progress ON ops_task_ledger (id)'))
        with pytest.raises(RuntimeError, match='Invalid or conflicting index'):
            migrate(migration.upgrade)
    finally:
        db.dispose()
