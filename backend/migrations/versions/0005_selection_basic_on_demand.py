"""Persist on-demand basic batches without changing existing selection history."""
from alembic import op
import sqlalchemy as sa

revision = '0005_selection_basic_on_demand'
down_revision = '0004_selection_basic_parallel'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_selection_basic_requests',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_key', sa.String(36), nullable=False, unique=True),
        sa.Column('run_id', sa.String(36), sa.ForeignKey('ops_selection_runs.id', ondelete='RESTRICT')),
        sa.Column('platform_shop_id', sa.String(160)),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False))
    op.create_index('ix_ops_selection_basic_requests_state', 'ops_selection_basic_requests', ['state'])
    op.create_table('ops_selection_basic_items',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('request_id', sa.String(36), sa.ForeignKey('ops_selection_basic_requests.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('product_id', sa.String(32), nullable=False),
        sa.Column('category_id', sa.String(160)),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('data', sa.JSON()),
        sa.Column('error_code', sa.String(64)),
        sa.Column('source_shop_id', sa.String(160)),
        sa.Column('from_cache', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
        sa.UniqueConstraint('request_id', 'product_id', name='uq_ops_basic_request_product'))
    op.create_index('ix_ops_selection_basic_items_request_id', 'ops_selection_basic_items', ['request_id'])
    op.create_index('ix_ops_basic_product_cache', 'ops_selection_basic_items', ['product_id', 'state', 'updated_at'])
    predicate = sa.text("state = 'pending'")
    op.create_index('uq_ops_basic_active_product', 'ops_selection_basic_items', ['product_id'],
                    unique=True, postgresql_where=predicate, sqlite_where=predicate)
    if op.get_bind().dialect.name == 'sqlite':
        with op.batch_alter_table('ops_selection_dispatches') as batch:
            batch.add_column(sa.Column('basic_request_id', sa.String(36)))
            batch.create_foreign_key('fk_dispatch_basic_request', 'ops_selection_basic_requests', ['basic_request_id'], ['id'], ondelete='RESTRICT')
    else:
        op.add_column('ops_selection_dispatches', sa.Column('basic_request_id', sa.String(36)))
        op.create_foreign_key('fk_dispatch_basic_request', 'ops_selection_dispatches', 'ops_selection_basic_requests',
                              ['basic_request_id'], ['id'], ondelete='RESTRICT')
    op.create_index('ix_ops_selection_dispatches_basic_request_id', 'ops_selection_dispatches', ['basic_request_id'])
    op.create_index('ix_ops_selection_items_product_created', 'ops_selection_items', ['product_id', 'created_at'])


def downgrade():
    op.drop_index('ix_ops_selection_items_product_created', table_name='ops_selection_items')
    op.drop_index('ix_ops_selection_dispatches_basic_request_id', table_name='ops_selection_dispatches')
    if op.get_bind().dialect.name == 'sqlite':
        with op.batch_alter_table('ops_selection_dispatches') as batch:
            batch.drop_constraint('fk_dispatch_basic_request', type_='foreignkey')
            batch.drop_column('basic_request_id')
    else:
        op.drop_constraint('fk_dispatch_basic_request', 'ops_selection_dispatches', type_='foreignkey')
        op.drop_column('ops_selection_dispatches', 'basic_request_id')
    op.drop_table('ops_selection_basic_items')
    op.drop_table('ops_selection_basic_requests')
