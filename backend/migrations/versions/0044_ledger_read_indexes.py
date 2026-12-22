"""Chronological pages and per-shop history, no rewriting existing tasks."""
import sqlalchemy as sa
from alembic import op

revision = '0044_ledger_read_indexes'
down_revision = '0043_marketing_observer'
branch_labels = depends_on = None

TABLE = 'ops_task_ledger'
INDEXES = (
    ('ix_ops_task_created', ['created_at','id'], None),
    ('ix_ops_task_shop_time', ['shop_id','created_at','id'], sa.text("shop_id <> ''")),
)


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        for name, columns, predicate in INDEXES:
            op.create_index(name, TABLE, columns, sqlite_where=predicate)
        return
    with op.get_context().autocommit_block():
        for name, columns, predicate in INDEXES:
            op.create_index(name, TABLE, columns, if_not_exists=True, postgresql_concurrently=True,
                            postgresql_where=predicate)
            definition = op.get_bind().scalar(sa.text("""
                SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid=to_regclass(:name)
                AND indrelid='ops_task_ledger'::regclass AND indisvalid AND indisready AND NOT indisunique
            """).bindparams(name=name))
            expected = ' USING btree (' + ', '.join(columns) + ')'
            if not definition or expected not in definition or ((' WHERE ' in definition) != (predicate is not None)):
                raise RuntimeError(f'Invalid or conflicting ledger index {name}')
            if predicate is not None and "(shop_id)::text <> ''::text" not in definition:
                raise RuntimeError(f'Unexpected scope for {name}')


def downgrade():
    for name, *_ in reversed(INDEXES):
        op.drop_index(name, table_name=TABLE)
