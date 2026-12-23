"""Nullable batch links and expiring item reservations. Never backfill a legacy task."""
import sqlalchemy as sa
from alembic import op

revision = '0045_ledger_batches'
down_revision = '0044_ledger_read_indexes'
branch_labels = depends_on = None

TABLE = 'ops_task_ledger'
INDEXES = (
    ('uq_ops_task_batch_object', ['batch_id', 'object_id'], True, 'batch_id IS NOT NULL', '(batch_id IS NOT NULL)'),
    ('ix_ops_task_retire', ['closed_at', 'id'], False, 'batch_id IS NULL AND closed_at IS NOT NULL',
     '((batch_id IS NULL) AND (closed_at IS NOT NULL))'),
)


def upgrade():
    conn = op.get_bind()
    pg = conn.dialect.name == 'postgresql'
    if pg:
        conn.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
    # A concurrent index build can fail after the columns committed.
    existing = {c['name']: c for c in sa.inspect(conn).get_columns(TABLE)}
    for name, datatype in [('batch_id', sa.String(36)), ('lease_until', sa.Integer())]:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, datatype, nullable=True))
        elif not existing[name]['nullable'] or str(existing[name]['type']) != str(datatype):
            raise RuntimeError(f'Conflicting column {name}')
    if not pg:
        for name, columns, unique, scope, _ in INDEXES:
            op.create_index(name, TABLE, columns, unique=unique, sqlite_where=sa.text(scope))
        return
    with op.get_context().autocommit_block():
        for name, columns, unique, scope, expected in INDEXES:
            op.create_index(name, TABLE, columns, unique=unique, if_not_exists=True,
                            postgresql_where=sa.text(scope), postgresql_concurrently=True)
            definition = conn.scalar(sa.text("""
                SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid=to_regclass(:name)
                AND indrelid=to_regclass(:table) AND indisvalid AND indisready AND indisunique=:unique
            """), dict(name=name, table=TABLE, unique=unique))
            suffix = ' USING btree (' + ', '.join(columns) + ') WHERE ' + expected
            if not definition or not definition.endswith(suffix):
                raise RuntimeError(f'Invalid or conflicting index {name}')


def downgrade():
    conn = op.get_bind()
    if conn.dialect.name == 'postgresql':
        conn.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
        conn.execute(sa.text("LOCK TABLE ops_task_ledger IN ACCESS EXCLUSIVE MODE"))
    if conn.scalar(sa.text("""SELECT 1 FROM ops_task_ledger WHERE batch_id IS NOT NULL
            OR lease_until IS NOT NULL OR object_type='batch' LIMIT 1""")):
        raise RuntimeError('Batch history exists. Disable new reservations instead of dropping task links.')
    for name, *_ in reversed(INDEXES):
        op.drop_index(name, table_name=TABLE)
    op.drop_column(TABLE, 'lease_until')
    op.drop_column(TABLE, 'batch_id')
