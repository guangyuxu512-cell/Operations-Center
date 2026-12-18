"""Keep queue polls proportional to live work, without rewriting job rows."""
from alembic import op
import sqlalchemy as sa


revision = '0037_poll_indexes'
down_revision = '0036_capture_image_links'
branch_labels = None
depends_on = None


INDEXES = (
    # The claimant takes the oldest eligible job across all three states.
    ('ix_ops_sourcing_poll', 'ops_sourcing_jobs', ('created_at', 'id'),
     "state IN ('queued','waiting','running')"),
    ('ix_ops_sourcing_detail_time', 'ops_sourcing_jobs', ('updated_at',),
     "operation = 'detail' AND worker_token_id IS NOT NULL"),
    ('ix_ops_native_poll', 'ops_native_collection_jobs', ('state', 'created_at', 'id'),
     "state IN ('queued','running','processing_images')"),
    ('ix_ops_dispatch_shop_latest', 'ops_selection_dispatches', ('platform_shop_id', 'updated_at DESC', 'id DESC'),
     'center_task_id IS NOT NULL'),
    ('ix_ops_selection_poll', 'ops_selection_runs', ('created_at', 'id'),
     "state IN ('queued','running')"),
    # Sort the short writeback queue in memory. Indexing updated_at would
    # prevent HOT updates on every progress touch, including non-queued runs.
    ('ix_ops_selection_writeback_poll', 'ops_selection_runs', ('writeback_state',),
     "state IN ('succeeded','partial') AND writeback_state IN ('pending','running')"),
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        for name, table, columns, predicate in INDEXES:
            op.create_index(name, table, [sa.text(c) for c in columns], sqlite_where=sa.text(predicate))
        return

    # Keep verification in the SQL stream too, so an offline release through
    # psql cannot advance the revision past an interrupted concurrent build.
    with op.get_context().autocommit_block():
        for name, table, columns, predicate in INDEXES:
            op.create_index(name, table, [sa.text(c) for c in columns], postgresql_where=sa.text(predicate),
                            postgresql_concurrently=True, if_not_exists=True)
            op.execute(f"""
                DO $check$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_index i
                        WHERE i.indexrelid = '{name}'::regclass AND i.indrelid = '{table}'::regclass
                          AND i.indisvalid AND i.indisready AND NOT i.indisunique
                          AND i.indpred IS NOT NULL
                          AND position(' USING btree ({', '.join(columns)}) WHERE ' IN pg_get_indexdef(i.indexrelid)) > 0
                    ) THEN
                        RAISE EXCEPTION 'Invalid or conflicting polling index: {name}';
                    END IF;
                END $check$
            """)


def downgrade():
    # Keep downgrade transactional if an earlier protected migration refuses.
    for name, table, _, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
