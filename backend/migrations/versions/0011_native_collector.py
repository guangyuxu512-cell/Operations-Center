"""Persist native collector windows and their captured product data."""
from alembic import op
import sqlalchemy as sa

revision = '0011_native_collector'
down_revision = '0010_collection_dispatch'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_collection_workers',
        sa.Column('browser_id', sa.String(32), primary_key=True),
        sa.Column('token_id', sa.String(32), nullable=False, unique=True),
        sa.Column('instance_id', sa.String(32), nullable=False),
        sa.Column('name', sa.String(80), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('reason', sa.String(200), nullable=False),
        sa.Column('group_id', sa.String(36), sa.ForeignKey('ops_groups.id', ondelete='SET NULL')),
        sa.Column('last_seen', sa.Integer(), nullable=False))
    op.create_table('ops_native_collection_jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='RESTRICT'),
                  nullable=False, unique=True),
        sa.Column('task_id', sa.String(32), nullable=False, unique=True),
        sa.Column('state', sa.String(24), nullable=False),
        sa.Column('item_status', sa.String(32)),
        sa.Column('requested_browser_id', sa.String(32)),
        sa.Column('requested_group_id', sa.String(36)),
        sa.Column('browser_id', sa.String(32)),
        sa.Column('browser_name', sa.String(80)),
        sa.Column('message', sa.String(300)),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False))
    op.create_table('ops_captured_products',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('submission_id', sa.String(36), sa.ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'),
                  nullable=False, unique=True),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('payload_sha256', sa.String(64), nullable=False),
        sa.Column('captured_at', sa.Integer(), nullable=False))
    op.create_table('ops_native_collection_receipts',
        sa.Column('task_id', sa.String(32), primary_key=True),
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('ops_native_collection_jobs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('browser_id', sa.String(32), nullable=False),
        sa.Column('item_status', sa.String(32), nullable=False),
        sa.Column('payload_sha256', sa.String(64)),
        sa.Column('received_at', sa.Integer(), nullable=False))


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text('SELECT COUNT(*) FROM ops_captured_products')).scalar_one():
        raise RuntimeError('captured product data must be preserved')
    if connection.execute(sa.text('SELECT COUNT(*) FROM ops_native_collection_jobs')).scalar_one():
        raise RuntimeError('native collection jobs must be preserved')
    if connection.execute(sa.text('SELECT COUNT(*) FROM ops_collection_workers')).scalar_one():
        raise RuntimeError('native collection window bindings must be preserved')
    op.drop_table('ops_native_collection_receipts')
    op.drop_table('ops_captured_products')
    op.drop_table('ops_native_collection_jobs')
    op.drop_table('ops_collection_workers')
