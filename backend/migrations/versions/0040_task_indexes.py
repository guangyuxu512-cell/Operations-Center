"""Build scoped indexes with the old uniqueness fence still active."""
import sqlalchemy as sa
from alembic import op

revision = '0040_task_indexes'
down_revision = '0039_task_scope'
branch_labels = depends_on = None
TABLE = 'ops_task_ledger'
KEY = ['kind','source_scope','object_type','object_id','shop_id']
INDEXES = (
    ('uq_ops_task_open_scope', KEY, 'closed_at IS NULL', True),
    ('ix_ops_task_kind_state', ['kind','state','created_at','id'], None, False),
    ('ix_ops_task_scope_history', KEY + ['created_at'], None, False),
    ('ix_ops_task_closed', ['closed_at'], 'closed_at IS NOT NULL', False),
    ('ix_ops_task_rollup', ['closed_at','id'], 'closed_at IS NOT NULL AND summary_event_id IS NULL', False),
)


def upgrade():
    # A sole unresolved exit still tracks later evidence. Ambiguous historical
    # cycles stay visible for review but cannot consume another cycle's facts.
    op.execute("""UPDATE ops_task_ledger AS t SET closed_at = left_at
        WHERE left_at IS NOT NULL AND closed_at IS NULL AND origin <> 'external'
        AND (state = 'completed' OR EXISTS (
          SELECT 1 FROM ops_task_ledger x WHERE x.kind=t.kind AND x.object_type=t.object_type
          AND x.object_id=t.object_id AND x.source_scope=t.source_scope AND x.shop_id=t.shop_id
          AND x.id<>t.id AND (x.left_at IS NULL OR x.created_at>=t.created_at)))""")
    op.execute("""UPDATE ops_task_ledger SET result_type='business'
        WHERE state='completed' AND result_type IS NULL AND origin <> 'external'""")
    pg = op.get_bind().dialect.name == 'postgresql'
    if not pg:
        for name, cols, where, unique in INDEXES:
            op.create_index(name, TABLE, cols, unique=unique, sqlite_where=sa.text(where) if where else None)
        return
    with op.get_context().autocommit_block():
        for name, cols, where, unique in INDEXES:
            op.create_index(name, TABLE, cols, unique=unique, if_not_exists=True, postgresql_concurrently=True,
                            postgresql_where=sa.text(where) if where else None)
            pred = where.lower().replace(' ', '') if where else ''
            op.execute(f"""DO $verify$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_index i
                 WHERE i.indexrelid='{name}'::regclass AND i.indrelid='{TABLE}'::regclass
                 AND i.indisvalid AND i.indisready AND i.indisunique={str(unique).lower()}
                 AND position(' USING btree ({', '.join(cols)})' IN pg_get_indexdef(i.indexrelid))>0
                 AND translate(lower(coalesce(pg_get_expr(i.indpred, i.indrelid),'')), ' ()', '')='{pred}')
            THEN RAISE EXCEPTION 'Invalid or conflicting index {name}'; END IF; END $verify$""")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM ops_task_ledger LIMIT 1")):
        raise RuntimeError("Preserve task history during rollback")
    for name, *_ in reversed(INDEXES):
        op.drop_index(name, table_name=TABLE)
