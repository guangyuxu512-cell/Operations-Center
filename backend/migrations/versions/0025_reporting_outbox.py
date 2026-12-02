"""Durable operations reporting and explicit per-group AI status."""
from alembic import op
import sqlalchemy as sa

revision = '0025_reporting_outbox'
down_revision = '0024_selection_writeback'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('ops_reporting_outbox',
        sa.Column('event_id', sa.String(36), primary_key=True), sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('request_sha256', sa.String(64)), sa.Column('ordering_key', sa.String(300)),
        sa.Column('state_sequence', sa.BigInteger()), sa.Column('state', sa.String(16), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False), sa.Column('available_at', sa.Integer(), nullable=False),
        sa.Column('lease_id', sa.String(36)), sa.Column('lease_until', sa.Integer()),
        sa.Column('last_error', sa.String(32)), sa.Column('created_at', sa.Integer(), nullable=False),
        sa.Column('delivered_at', sa.Integer()))
    op.create_index('ix_ops_reporting_pending','ops_reporting_outbox',['state','available_at','created_at'])
    op.create_index('ix_ops_reporting_order','ops_reporting_outbox',['ordering_key','state_sequence','state'])
    op.create_table('ops_reporting_group_actors',
        sa.Column('group_id', sa.String(36), sa.ForeignKey('ops_groups.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('actor_id', sa.String(128), primary_key=True),
        sa.Column('state_sequence', sa.BigInteger(), nullable=False),
        sa.Column('event_id', sa.String(36)), sa.Column('receipt', sa.JSON()))
    op.create_table('ops_reporting_group_snapshots',
        sa.Column('collection', sa.String(100), primary_key=True),
        sa.Column('sequence', sa.BigInteger(), nullable=False),
        sa.Column('snapshot_id', sa.String(36), nullable=False),
        sa.Column('part_count', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.Integer(), nullable=False))


def downgrade():
    if (op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_reporting_outbox'))
            or op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_reporting_group_actors'))
            or op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM ops_reporting_group_snapshots'))):
        raise RuntimeError('reporting events and AI group status must be preserved')
    op.drop_table('ops_reporting_group_snapshots')
    op.drop_table('ops_reporting_group_actors')
    op.drop_index('ix_ops_reporting_order', table_name='ops_reporting_outbox')
    op.drop_index('ix_ops_reporting_pending', table_name='ops_reporting_outbox')
    op.drop_table('ops_reporting_outbox')
