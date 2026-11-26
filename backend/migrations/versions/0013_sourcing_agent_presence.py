"""Keep non-sensitive 1688 account and installation status."""
from alembic import op
import sqlalchemy as sa

revision = '0013_sourcing_presence'
down_revision = '0012_sourcing_draft'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_sourcing_agent_presence',
        sa.Column('worker_token_id', sa.String(32), primary_key=True),
        sa.Column('installation_id', sa.String(36), primary_key=True),
        sa.Column('device_name', sa.String(100), nullable=False),
        sa.Column('app_version', sa.String(32), nullable=False),
        sa.Column('accounts', sa.JSON(), nullable=False),
        sa.Column('last_seen_at', sa.Integer(), nullable=False))


def downgrade():
    if op.get_bind().execute(sa.text('SELECT COUNT(*) FROM ops_sourcing_agent_presence')).scalar_one():
        raise RuntimeError('1688 状态记录不为空，不能直接删除')
    op.drop_table('ops_sourcing_agent_presence')
