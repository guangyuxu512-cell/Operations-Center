"""One current, non-sensitive login snapshot per workstation device."""
import sqlalchemy as sa
from alembic import op

revision = '0054_jiancent_pool'
down_revision = '0053_jiancent_direct_parallel'
branch_labels = depends_on = None


def upgrade():
    op.create_table('ops_jiancent_pool',
        sa.Column('device_id', sa.String(36), primary_key=True),
        sa.Column('batch_id', sa.String(36), nullable=False),
        sa.Column('instance_id', sa.String(36), nullable=False),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('sequence', sa.BigInteger(), nullable=False),
        sa.Column('shops', sa.JSON(), nullable=False),
        sa.Column('updated_at', sa.Integer(), nullable=False))


def downgrade():
    # Roll back code without deleting active reports. A downgrade is only safe on an empty installation.
    if op.get_bind().scalar(sa.text('SELECT 1 FROM ops_jiancent_pool LIMIT 1')):
        raise RuntimeError('keep the live workstation snapshot and roll back the application only')
    op.drop_table('ops_jiancent_pool')
