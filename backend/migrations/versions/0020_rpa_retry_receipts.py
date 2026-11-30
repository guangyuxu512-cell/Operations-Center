"""Preserve task-attempt acknowledgements for safe signer-outage retry."""
from alembic import op
import sqlalchemy as sa

revision = '0020_rpa_retry_receipts'
down_revision = '0019_selection_schedules'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_rpa_retry_receipts',
        sa.Column('task_id', sa.String(36), sa.ForeignKey('ops_rpa_tasks.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('attempt', sa.Integer(), primary_key=True),
        sa.Column('device_id', sa.String(36), nullable=False),
        sa.Column('credential_hash', sa.String(64), nullable=False),
        sa.Column('payload_sha256', sa.String(64), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_rpa_retry_receipts')):
        raise RuntimeError('cannot remove retry acknowledgements')
    op.drop_table('ops_rpa_retry_receipts')
