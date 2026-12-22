"""Read committed marketing facts only. Never lease a task or repeat a platform action."""
import logging

from sqlalchemy import or_, select, text, tuple_, update

from app.ledger_rules import Policy, PROMOTION_SOURCE, TEMPLATES
from app.marketing.delivery import _BEFORE_WRITE
from app.marketing.models import LEDGER_PENDING, MarketingRun
from app.reporting.events import digest
from app.rpa_queue.models import RpaTask
from app.sourcing.ledger_logs import link_promotion
from app.task_ledger import Task, advance, registration

log = logging.getLogger(__name__)


def products(run):
    items = run.request.get('discountProducts') or run.request.get('giftProducts')
    return [row['productId'] for row in items] if items else run.request['productIds']


def verdict(run, pid, ids):
    if run.state == 'queued':
        return 'pending', 'prepare', None, None
    if run.state == 'running':
        return 'running', 'apply', None, None
    data = run.result or {}
    # Delivery already enforces exact SKU prices, amounts and preserved products.
    if (run.state == 'succeeded' and data.get('requested_product_ids') == ids
            and run.activity_id and data.get('activity_id') == run.activity_id):
        reused = pid in data.get('already_product_ids', ()) or pid in data.get('absent_product_ids', ())
        return 'completed', 'verify', None, 'reused' if reused else 'executed'
    if run.state == 'failed' and run.error_code in _BEFORE_WRITE:
        reason = 'expired' if run.error_code == 'SESSION_INVALID' else 'rejected'
        return 'failed', 'prepare', reason, 'business'
    if run.state == 'resolved' and data.get('acknowledged') is True:
        # A later check proves the result, not who caused it.
        if data.get('observedState') == 'applied':
            return 'completed', 'verify', None, 'business'
        if data.get('observedState') == 'not_applied':
            return 'failed', 'verify', 'rejected', 'business'
    return 'review', 'verify', 'unconfirmed', None


def pending(scope, after=None):
    query = select(MarketingRun).where(MarketingRun.platform_shop_id == scope.shopId,
        MarketingRun.created_at >= scope.since, text(LEDGER_PENDING))
    if after:
        query = query.where(tuple_(MarketingRun.created_at, MarketingRun.id) > after)
    return query.order_by(MarketingRun.created_at, MarketingRun.id).limit(20)


def project(session, scope, run):
    ids = products(run)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('invalid product set')
    execution = session.scalar(select(RpaTask.id).where(RpaTask.kind == 'marketing',
        RpaTask.dispatch_id == run.id, RpaTask.device_id == run.device_id,
        RpaTask.platform_shop_id == scope.shopId, RpaTask.local_shop_id == run.local_shop_id))
    if not execution:
        raise ValueError('missing original execution')
    matches = session.scalars(select(Task).where(Task.kind == 'promotion',
        Task.source_scope == PROMOTION_SOURCE, Task.object_type == 'product',
        Task.object_id.in_(ids), Task.shop_id == scope.shopId,
        or_(Task.closed_at.is_(None), Task.attempt_id == run.id)).with_for_update())
    by_id = {}
    for task in matches:
        if (task.origin != 'marketing' or task.attempt_id != run.id
                or task.object_id in by_id or task.closed_at is not None):
            raise ValueError('unresolved or conflicting previous attempt')
        by_id[task.object_id] = task
    template = TEMPLATES['promotion']
    evidence = {'digest': digest([run.id, run.state, run.operation, run.result, run.error_code])}
    expected = {}
    for pid in ids:
        task = by_id.get(pid)
        if not task:
            task = registration(kind='promotion', window=scope.window, object_type='product', object_id=pid,
                group=str(scope.groupId), origin='marketing', now=run.created_at, step=template.steps[0],
                event=f'{scope.shopId}:{run.id}')
            task.shop_id, task.attempt_id, task.source_scope = scope.shopId, run.id, PROMOTION_SOURCE
            task.detail = {'initialAttempt':run.id, 'goal':'verified', 'steps':list(template.steps),
                           'operation':run.operation, 'promotionType':run.request.get('promotionType','full_discount')}
            session.add(task)
        state, step, reason, result = verdict(run, pid, ids)
        if state != 'pending':
            advance(task, run.updated_at, state, step, reason, evidence=evidence)
        if result:
            task.closed_at, task.result_type = run.updated_at, result
            if state == 'completed':
                task.detail = {**task.detail, 'outcome':'verified'}
        expected[task.id] = (pid, state, result)
        link_promotion(session, task, execution)
        if verification := (run.result or {}).get('verificationTaskId'):
            link_promotion(session, task, verification)
    session.flush()
    saved = session.execute(select(Task.id, Task.object_id, Task.state, Task.result_type).where(
        Task.id.in_(expected), Task.attempt_id == run.id, Task.shop_id == scope.shopId))
    if {tid:(pid, state, result) for tid, pid, state, result in saved} != expected:
        raise RuntimeError('marketing observation readback mismatch')
    # The checkpoint and ledger entries commit together. The business path never waits for the observer.
    changed = session.execute(update(MarketingRun).where(MarketingRun.id == run.id,
        MarketingRun.state == run.state, text(LEDGER_PENDING)).values(ledger_state=run.state)
        .execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        raise RuntimeError('marketing result changed during observation')


def reconcile(database, settings, cursors):
    if not settings.shared_ledger or not settings.ledger_policy_file:
        return
    policy = Policy.model_validate_json(settings.ledger_policy_file.read_bytes())
    for scope in policy.marketing:
        with database.sessions.begin() as session:
            if database.backend == 'postgresql':
                session.execute(text("SET LOCAL lock_timeout = '350ms'"))
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                if not session.scalar(select(text('pg_try_advisory_xact_lock(130039)'))):
                    return
            rows = session.scalars(pending(scope, cursors.get(scope.shopId))).all()
            for run in rows:
                try:
                    with session.begin_nested():
                        project(session, scope, run)
                except Exception as exc:
                    log.warning('Marketing ledger pending recheck (%s)', type(exc).__name__)
            # A damaged record cannot starve unrelated orders. Only committed checkpoints skip work.
            cursors[scope.shopId] = (rows[-1].created_at, rows[-1].id) if len(rows) == 20 else None
