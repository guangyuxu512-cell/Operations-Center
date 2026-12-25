"""Permit concurrent read-only Jiancent requests without relaxing write fencing."""
from alembic import op
import sqlalchemy as sa

revision = '0053_jiancent_direct_parallel'
down_revision = '0052_jiancent_shadow'
branch_labels = None
depends_on = None


def _swap(old, new, predicate):
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        # Build before dropping the old index. Both remain safe if this step fails.
        with op.get_context().autocommit_block():
            invalid = bind.scalar(sa.text("SELECT NOT (i.indisvalid AND i.indisready) FROM pg_index i "
                                         "JOIN pg_class c ON c.oid=i.indexrelid "
                                         "WHERE c.relname=:name AND i.indrelid=to_regclass('ops_rpa_tasks')"), {'name': new})
            if invalid:
                prior = bind.scalar(sa.text("SELECT i.indisvalid AND i.indisready FROM pg_index i "
                                           "JOIN pg_class c ON c.oid=i.indexrelid "
                                           "WHERE c.relname=:name AND i.indrelid=to_regclass('ops_rpa_tasks')"), {'name': old})
                if not prior:
                    raise RuntimeError('cannot retry without the previous valid RPA index')
                op.execute(sa.text(f'DROP INDEX CONCURRENTLY IF EXISTS {new}'))
            op.execute(sa.text(f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {new} '
                               f'ON ops_rpa_tasks (platform_shop_id) WHERE {predicate}'))
            valid = bind.scalar(sa.text("SELECT i.indisvalid AND i.indisready FROM pg_index i "
                                       "JOIN pg_class c ON c.oid=i.indexrelid "
                                       "WHERE c.relname=:name AND i.indrelid=to_regclass('ops_rpa_tasks')"), {'name': new})
            if not valid:
                raise RuntimeError('new RPA index is not valid')
            op.execute(sa.text(f'DROP INDEX CONCURRENTLY IF EXISTS {old}'))
    else:
        op.drop_index(old, table_name='ops_rpa_tasks')
        op.create_index(new, 'ops_rpa_tasks', ['platform_shop_id'], unique=True, sqlite_where=sa.text(predicate))


def upgrade():
    _swap('uq_ops_rpa_running_shop', 'uq_ops_rpa_running_write_shop',
          "state = 'running' AND (kind <> 'jiancent' OR "
          "coalesce(request ->> 'executorMode', '') <> 'direct-v1')")


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM ops_rpa_tasks WHERE state='running' "
                                    "GROUP BY platform_shop_id HAVING count(*) > 1 LIMIT 1")):
        raise RuntimeError('finish active reads before restoring the old shop index')
    _swap('uq_ops_rpa_running_write_shop', 'uq_ops_rpa_running_shop', "state = 'running'")
