"""Store AI sourcing decisions without changing the original capture."""
from alembic import op
import sqlalchemy as sa

revision = '0012_sourcing_draft'
down_revision = '0011_native_collector'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_sourcing_drafts',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('capture_sha256', sa.String(64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False))
    op.create_table('ops_sourcing_jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), nullable=False),
        sa.Column('capture_sha256', sa.String(64), nullable=False),
        sa.Column('operation', sa.String(16), nullable=False),
        sa.Column('offer_id', sa.String(30)), sa.Column('state', sa.String(16), nullable=False),
        sa.Column('worker_token_id', sa.String(32)), sa.Column('worker_slot', sa.String(36)),
        sa.Column('lease_id', sa.String(36)), sa.Column('lease_until', sa.Integer()),
        sa.Column('attempts', sa.Integer(), nullable=False), sa.Column('result', sa.JSON()),
        sa.Column('result_sha256', sa.String(64)), sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.Integer(), nullable=False), sa.Column('updated_at', sa.Integer(), nullable=False))
    op.create_index('ix_ops_sourcing_jobs_candidate_id', 'ops_sourcing_jobs', ['candidate_id'])
    op.create_index('uq_ops_sourcing_worker_slot', 'ops_sourcing_jobs', ['worker_token_id', 'worker_slot'],
                    unique=True, sqlite_where=sa.text("state = 'running'"), postgresql_where=sa.text("state = 'running'"))
    op.create_table('ops_sourcing_transfers',
        sa.Column('candidate_id', sa.String(36), sa.ForeignKey('ops_candidates.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('capture_sha256', sa.String(64), nullable=False), sa.Column('draft_sha256', sa.String(64), nullable=False),
        sa.Column('group_id', sa.String(36)), sa.Column('product_id', sa.String(160)),
        sa.Column('updated_at', sa.Integer(), nullable=False))


def downgrade():
    connection = op.get_bind()
    if (connection.execute(sa.text('SELECT COUNT(*) FROM ops_sourcing_drafts')).scalar_one()
            or connection.execute(sa.text('SELECT COUNT(*) FROM ops_sourcing_jobs')).scalar_one()
            or connection.execute(sa.text('SELECT COUNT(*) FROM ops_sourcing_transfers')).scalar_one()):
        raise RuntimeError('AI 货源记录不为空，不能直接删除')
    op.drop_table('ops_sourcing_transfers')
    op.drop_index('uq_ops_sourcing_worker_slot', table_name='ops_sourcing_jobs')
    op.drop_index('ix_ops_sourcing_jobs_candidate_id', table_name='ops_sourcing_jobs')
    op.drop_table('ops_sourcing_jobs')
    op.drop_table('ops_sourcing_drafts')
