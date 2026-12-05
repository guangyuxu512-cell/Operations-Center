"""Keep attribute supplements separate from capture and sourcing versions."""

from alembic import op
import sqlalchemy as sa


revision = '0032_native_attribute_backfill'
down_revision = '0031_native_capture_images'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ops_native_attribute_backfills',
        sa.Column('candidate_id', sa.String(36),
                  sa.ForeignKey('ops_captured_products.candidate_id', ondelete='CASCADE'), primary_key=True),
        sa.Column('task_id', sa.String(32), nullable=False, unique=True),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('requested_browser_id', sa.String(32)),
        sa.Column('browser_id', sa.String(32)),
        sa.Column('claimed_group_id', sa.String(36)),
        sa.Column('error_code', sa.String(64)),
        sa.Column('attributes', sa.JSON(none_as_null=True)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False),
    )
    op.create_index('ix_ops_native_attribute_backfills_queue', 'ops_native_attribute_backfills', ['state', 'created_at'])


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_native_attribute_backfills LIMIT 1')):
        raise RuntimeError('attribute backfill results must be preserved')
    op.drop_index('ix_ops_native_attribute_backfills_queue', table_name='ops_native_attribute_backfills')
    op.drop_table('ops_native_attribute_backfills')
