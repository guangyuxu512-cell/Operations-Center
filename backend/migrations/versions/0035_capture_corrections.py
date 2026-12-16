"""Add a correction audit independent of the collector's original receipts."""

from alembic import op
import sqlalchemy as sa


revision = '0035_capture_corrections'
down_revision = '0034_warehouse_runs'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ops_capture_corrections',
        sa.Column('candidate_id', sa.String(36), primary_key=True),
        sa.Column('request_sha256', sa.String(64), primary_key=True),
        sa.Column('product_id', sa.String(32), nullable=False),
        sa.Column('actor_id', sa.String(32), nullable=False),
        sa.Column('source', sa.String(64), nullable=False),
        sa.Column('captured_at', sa.Integer(), nullable=False),
        sa.Column('recorded_at', sa.Integer(), nullable=False),
        sa.Column('previous_fields', sa.JSON(), nullable=False),
        sa.Column('before_sha256', sa.String(64), nullable=False),
        sa.Column('after_sha256', sa.String(64), nullable=False),
    )


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_capture_corrections LIMIT 1')):
        raise RuntimeError('capture correction audit must be preserved')
    op.drop_table('ops_capture_corrections')
