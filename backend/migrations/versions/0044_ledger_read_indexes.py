"""Chronological pages and per-shop history, no rewriting existing tasks."""
import sqlalchemy as sa
from alembic import op

revision = '0044_ledger_read_indexes'
down_revision = '0043_marketing_observer'
branch_labels = depends_on = None

# PostgreSQL non-C collations cannot use the regular ordering_key btree for LIKE.
TASK = 'ops_task_ledger'
ACTIVITY = 'ops_reporting_outbox'
INDEXES = (
    (TASK, 'ix_ops_task_created', ['created_at', 'id'], None, None),
    (TASK, 'ix_ops_task_shop_time', ['shop_id', 'created_at', 'id'],
     "shop_id <> ''", "(shop_id)::text <> ''::text"),
    (ACTIVITY, 'ix_ops_reporting_activity', ['ordering_key', 'state_sequence'],
     "ordering_key LIKE 'system-activity:%'", "(ordering_key)::text ~~ 'system-activity:%'::text"),
)


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        for table, name, columns, predicate, _ in INDEXES:
            if table == TASK:
                op.create_index(name, table, columns, sqlite_where=sa.text(predicate) if predicate else None)
        return
    with op.get_context().autocommit_block():
        for table, name, columns, predicate, scope in INDEXES:
            op.create_index(name, table, columns, if_not_exists=True, postgresql_concurrently=True,
                            postgresql_where=sa.text(predicate) if predicate else None)
            definition = op.get_bind().scalar(sa.text("""
                SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid=to_regclass(:name)
                AND indrelid=to_regclass(:table) AND indisvalid AND indisready AND NOT indisunique
            """).bindparams(name=name, table=table))
            expected = ' USING btree (' + ', '.join(columns) + ')'
            if scope:
                expected += ' WHERE (' + scope + ')'
            if not definition or not definition.endswith(expected):
                raise RuntimeError(f'Invalid or conflicting index {name}')


def downgrade():
    for table, name, *_ in reversed(INDEXES):
        if table == TASK or op.get_bind().dialect.name == 'postgresql':
            op.drop_index(name, table_name=table)
