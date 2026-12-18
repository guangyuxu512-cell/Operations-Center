"""One shared task ledger, separate from existing queues and receipts."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0038_task_ledger'
down_revision = '0037_poll_indexes'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_task_ledger',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('event_id', sa.String(36), nullable=False, unique=True),
        sa.Column('kind', sa.String(40), nullable=False),
        sa.Column('owner_window', sa.Integer(), nullable=False),
        sa.Column('object_type', sa.String(32), nullable=False),
        sa.Column('object_id', sa.String(160), nullable=False),
        sa.Column('group_id', sa.String(36), nullable=False),
        sa.Column('origin', sa.String(16), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('step', sa.String(32), nullable=False),
        sa.Column('reason', sa.String(64)),
        sa.Column('retries', sa.Integer(), nullable=False),
        sa.Column('sequence', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('progress_at', sa.Integer()),
        sa.Column('finished_at', sa.Integer()),
        sa.Column('left_at', sa.Integer()),
        sa.Column('detail', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=False),
        sa.CheckConstraint("state in ('pending','running','retry','review','completed')", name='ck_ops_task_state'))
    active = sa.text('left_at IS NULL')
    finished = sa.text('finished_at IS NOT NULL')
    op.create_index('uq_ops_task_current', 'ops_task_ledger', ['kind', 'object_type', 'object_id'],
                    unique=True, sqlite_where=active, postgresql_where=active)
    op.create_index('ix_ops_task_owner_state', 'ops_task_ledger', ['owner_window', 'state', 'created_at', 'id'])
    op.create_index('ix_ops_task_group', 'ops_task_ledger', ['kind', 'group_id', 'state', 'finished_at'])
    op.create_index('ix_ops_task_history', 'ops_task_ledger', ['kind', 'object_type', 'object_id', 'created_at'])
    op.create_index('ix_ops_task_expiry', 'ops_task_ledger', ['finished_at'],
                    sqlite_where=finished, postgresql_where=finished)


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_task_ledger LIMIT 1')):
        raise RuntimeError('Roll back the application without dropping the ledger')
    op.drop_table('ops_task_ledger')
