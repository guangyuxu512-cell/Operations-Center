"""Bound parent retirement and count the retained ledger without fetching task JSON."""
from contextlib import nullcontext

from alembic import op
import sqlalchemy as sa

revision = '0050_ledger_queries'
down_revision = '0049_promotion_rounds'
branch_labels = depends_on = None
TABLE = 'ops_task_ledger'
INDEXES = (
    ('ix_ops_task_retire_parent', 'closed_at, id',
     "origin='batch' AND batch_id IS NULL AND summary_event_id IS NULL AND closed_at IS NOT NULL"),
    ('ix_ops_task_live_summary', 'kind, state, step, result_type, reason, lease_until, shop_id',
     "object_type <> 'batch' AND (closed_at IS NULL OR state='running')"),
    ('ix_ops_task_summary', 'kind, source_scope, shop_id, state, step, result_type, reason, lease_until',
     "object_type <> 'batch'"),
)


def upgrade():
    conn = op.get_bind()
    pg = conn.dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        for name, keys, predicate in INDEXES:
            concurrently = 'CONCURRENTLY ' if pg else ''
            suffix = f'({keys}) WHERE {predicate}'
            op.execute(f'CREATE INDEX {concurrently}IF NOT EXISTS {name} ON {TABLE} {suffix}')
            if pg:
                definition = conn.scalar(sa.text("""
                    SELECT pg_get_indexdef(indexrelid) FROM pg_index
                    WHERE indexrelid=to_regclass(:name) AND indrelid=to_regclass(:table)
                      AND indisvalid AND indisready AND NOT indisunique
                """), dict(name=name, table=TABLE))
                expected = 'USING btree ' + suffix
            else:
                definition = conn.scalar(sa.text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:name"),
                                         dict(name=name))
                expected = f'CREATE INDEX {name} ON {TABLE} ' + suffix
            if not definition or not _canonical(definition).endswith(_canonical(expected)):
                raise RuntimeError('Invalid or conflicting index ' + name)


def _canonical(value):
    return ''.join(c for c in value.replace('::text', '') if c not in ' ()')


def downgrade():
    pg = op.get_bind().dialect.name == 'postgresql'
    with op.get_context().autocommit_block() if pg else nullcontext():
        for name, _, _ in reversed(INDEXES):
            op.drop_index(name, table_name=TABLE, if_exists=True, postgresql_concurrently=pg)
