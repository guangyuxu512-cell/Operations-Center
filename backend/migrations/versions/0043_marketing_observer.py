"""Dirty marker for the read-only marketing projection. Never backfill old runs."""
from alembic import op
import sqlalchemy as sa

revision = '0043_marketing_observer'
down_revision = '0042_collector_version'
branch_labels = depends_on = None


def upgrade():
    op.add_column('ops_selection_items', sa.Column('rank_dispatch_id', sa.String(36)))
    op.add_column('ops_marketing_runs', sa.Column('ledger_state', sa.String(16)))
    predicate = sa.text("operation <> 'list' AND (ledger_state IS NULL OR ledger_state <> state)")
    op.create_index('ix_ops_marketing_ledger_pending', 'ops_marketing_runs',
                    ['platform_shop_id', 'created_at', 'id'],
                    postgresql_where=predicate, sqlite_where=predicate)


def downgrade():
    if op.get_bind().scalar(sa.text(
            'SELECT 1 FROM ops_marketing_runs WHERE ledger_state IS NOT NULL LIMIT 1')):
        raise RuntimeError('Retain marketing observation checkpoints; disable the observer instead')
    if op.get_bind().scalar(sa.text(
            'SELECT 1 FROM ops_selection_items WHERE rank_dispatch_id IS NOT NULL LIMIT 1')):
        raise RuntimeError('Retain selection provenance')
    op.drop_column('ops_selection_items', 'rank_dispatch_id')
    op.drop_index('ix_ops_marketing_ledger_pending', table_name='ops_marketing_runs')
    op.drop_column('ops_marketing_runs', 'ledger_state')
