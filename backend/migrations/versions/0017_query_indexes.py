"""Add ordered query indexes without changing or rewriting business data."""
from alembic import op
import sqlalchemy as sa

revision = '0017_query_indexes'
down_revision = '0016_store_product_data'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_ops_candidate_group_order', 'ops_candidates', ['group_id', sa.text('selected_at DESC'), 'id']),
    ('ix_ops_selection_run_rank_product', 'ops_selection_items', ['run_id', 'rank', 'product_id']),
    ('ix_ops_store_products_order', 'ops_store_products', ['platform_shop_id', 'visible', 'product_id', 'state']),
    ('ix_ops_store_assign_group_shop_product', 'ops_store_product_assignments', ['group_id', 'platform_shop_id', 'product_id']),
)

PG_DATE_INDEXES = (
    ('ix_ops_candidate_rank_begin', 'ops_candidates', [sa.text("replace(substr((selection_context -> 'actualDateRange' ->> 'beginDate'), 1, 10), '/', '-')")]),
    ('ix_ops_candidate_rank_end', 'ops_candidates', [sa.text("replace(substr((selection_context -> 'actualDateRange' ->> 'endDate'), 1, 10), '/', '-')")]),
)
PG_LEGACY_INDEXES = (
    ('ix_ops_candidate_unlinked_product', 'ops_candidates', ['platform', 'product_id', 'selected_at']),
)


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        # Building alongside live reads/writes avoids a long table write lock.
        with op.get_context().autocommit_block():
            for name, table, columns in INDEXES + PG_DATE_INDEXES + PG_LEGACY_INDEXES:
                # Completed indexes can be reused if an earlier online build
                # was interrupted. Never accept an invalid partial index.
                options = {'postgresql_where': sa.text('selection_context IS NULL')} if name == 'ix_ops_candidate_unlinked_product' else {}
                op.create_index(name, table, columns, postgresql_concurrently=True, if_not_exists=True, **options)
                valid = op.get_bind().scalar(sa.text('''SELECT i.indisvalid FROM pg_index i
                    JOIN pg_class x ON x.oid=i.indexrelid JOIN pg_namespace n ON n.oid=x.relnamespace
                    JOIN pg_class t ON t.oid=i.indrelid
                    WHERE n.nspname=current_schema() AND x.relname=:name AND t.relname=:table'''),
                    {'name': name, 'table': table})
                if valid is not True:
                    raise RuntimeError(f'Query index is missing or invalid: {name}')
    else:
        for name, table, columns in INDEXES:
            op.create_index(name, table, columns)


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        # Downgrade must be transactional: a later protected-data migration
        # may refuse the downgrade, and the indexes must then remain intact.
        for name, table, _ in reversed(INDEXES + PG_DATE_INDEXES + PG_LEGACY_INDEXES):
            op.drop_index(name, table_name=table)
    else:
        for name, table, _ in reversed(INDEXES):
            op.drop_index(name, table_name=table)
