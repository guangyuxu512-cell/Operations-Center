"""Persist the image preparation work received from native collection."""

from alembic import op
import sqlalchemy as sa

revision = '0031_native_capture_images'
down_revision = '0030_strategy_delete'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ops_native_capture_images',
        sa.Column('task_id', sa.String(32), primary_key=True),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'),
                  unique=True, nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('resolved', sa.JSON(), nullable=False),
        sa.Column('available_at', sa.Integer(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('lease_id', sa.String(32)),
        sa.Column('lease_until', sa.Integer(), nullable=False),
    )
    op.create_index('ix_ops_native_capture_images_ready', 'ops_native_capture_images', ['available_at', 'lease_until'])


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_native_capture_images LIMIT 1')):
        raise RuntimeError('pending capture images must be preserved')
    op.drop_index('ix_ops_native_capture_images_ready', table_name='ops_native_capture_images')
    op.drop_table('ops_native_capture_images')
