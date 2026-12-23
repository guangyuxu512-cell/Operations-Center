"""Maintain a rebuildable summary of retained, closed ledger items on PostgreSQL."""
from alembic import op

revision = '0051_ledger_counts'
down_revision = '0050_ledger_queries'
branch_labels = depends_on = None

DIMS = 'kind, state, step, result_type, reason, shop_id'


def upgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    # Trigger installation and the initial snapshot must have the same writer
    # boundary. Abort quickly if the ledger is busy, never publish partial counts.
    op.execute("SET LOCAL lock_timeout = '350ms'")
    op.execute("""
        CREATE TABLE ops_ledger_counts (
            kind varchar(40) NOT NULL, state varchar(16) NOT NULL, step varchar(32) NOT NULL,
            result_type varchar(16), reason varchar(64), shop_id varchar(40) NOT NULL,
            total bigint NOT NULL
        )
    """)
    op.create_index('ix_ops_ledger_count_scope', 'ops_ledger_counts', ['kind', 'shop_id', 'state', 'step'])
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='operations_center_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON ops_ledger_counts TO operations_center_app;
        END IF;
    END $$""")
    # Counts are additive. Never make two independent task writers wait for
    # the same subtotal. A concurrent writer can append its own signed delta.
    op.execute("""
        CREATE FUNCTION ops_ledger_delta(item ops_task_ledger, amount integer)
        RETURNS void LANGUAGE plpgsql AS $$
        BEGIN
            IF item.closed_at IS NULL OR item.object_type='batch' OR item.state='running' THEN
                RETURN;
            END IF;
            UPDATE ops_ledger_counts SET total = total + amount
            WHERE ctid = (
                SELECT ctid FROM ops_ledger_counts
                WHERE kind=item.kind AND shop_id=item.shop_id AND state=item.state AND step=item.step
                  AND result_type IS NOT DISTINCT FROM item.result_type AND reason IS NOT DISTINCT FROM item.reason
                LIMIT 1 FOR UPDATE SKIP LOCKED
            );
            IF NOT FOUND THEN
                INSERT INTO ops_ledger_counts VALUES
                    (item.kind, item.state, item.step, item.result_type, item.reason, item.shop_id, amount);
            END IF;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION ops_ledger_count_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                DELETE FROM ops_ledger_counts;
                RETURN NULL;
            END IF;
            IF TG_OP <> 'INSERT' THEN
                PERFORM ops_ledger_delta(OLD, -1);
            END IF;
            IF TG_OP <> 'DELETE' THEN
                PERFORM ops_ledger_delta(NEW, 1);
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute(f"""
        CREATE TRIGGER ops_count_ledger_change
        AFTER INSERT OR UPDATE OF closed_at, object_type, {DIMS} OR DELETE ON ops_task_ledger
        FOR EACH ROW EXECUTE FUNCTION ops_ledger_count_change()
    """)
    op.execute("""
        CREATE TRIGGER ops_count_ledger_reset AFTER TRUNCATE ON ops_task_ledger
        FOR EACH STATEMENT EXECUTE FUNCTION ops_ledger_count_change()
    """)
    op.execute(f"""
        INSERT INTO ops_ledger_counts
        SELECT {DIMS}, count(*) FROM ops_task_ledger
        WHERE closed_at IS NOT NULL AND object_type <> 'batch' AND state <> 'running'
        GROUP BY {DIMS}
    """)


def downgrade():
    if op.get_bind().dialect.name != 'postgresql':
        return
    op.execute("DROP TRIGGER ops_count_ledger_reset ON ops_task_ledger")
    op.execute("DROP TRIGGER ops_count_ledger_change ON ops_task_ledger")
    op.execute("DROP FUNCTION ops_ledger_count_change()")
    op.execute("DROP FUNCTION ops_ledger_delta(ops_task_ledger, integer)")
    op.drop_table('ops_ledger_counts')
