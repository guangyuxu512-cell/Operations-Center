"""Read committed marketing facts only. Never lease a task or repeat a platform action."""
from dataclasses import dataclass
import logging

from sqlalchemy import or_, select, text, tuple_, update

from app.ledger_rules import Policy, PROMOTION_SOURCE, TEMPLATES
from app.marketing.delivery import _BEFORE_WRITE
from app.marketing import ledger_links as links
from app.marketing.models import LEDGER_PENDING, MarketingRun
from app.reporting.events import digest
from app.rpa_queue.models import RpaTask
from app.sourcing.ledger_logs import link_product
from app.task_ledger import Task, advance, registration

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Scope:
    shopId: str
    since: int
    window: int | None
    groupId: str = ''
    automatic: bool = False


def scopes(policy):
    # The previous single-shop observer still drains operations started before cutover.
    legacy = {s.shopId: Scope(s.shopId, s.since, s.window, str(s.groupId)) for s in policy.marketing}
    dynamic = {shop: Scope(shop, policy.promotionSince, window, automatic=True)
               for shop, window in policy.promotion_windows().items()}
    return legacy, dynamic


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


def pending_shops(since):
    # Same partial index as pending(). A run is committed only after marketing.write,
    # the current device/shop mapping and a final permission check at enqueue.
    return select(MarketingRun.platform_shop_id).where(
        text(LEDGER_PENDING), MarketingRun.created_at >= since).distinct()


def project(session, scope, run):
    ids = links.products(run)
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('invalid product set')
    job = session.execute(select(RpaTask.id, RpaTask.request).where(RpaTask.kind == 'marketing',
        RpaTask.dispatch_id == run.id, RpaTask.device_id == run.device_id,
        RpaTask.platform_shop_id == scope.shopId, RpaTask.local_shop_id == run.local_shop_id)).one_or_none()
    if not job or job.request.get('correlation_id') != run.id or job.request.get('operation') != run.operation:
        raise ValueError('missing original execution')
    execution = job.id
    if scope.automatic:
        matches = links.matches(session, scope.shopId, ids, run.request_key, run.id)
    else:
        matches = session.scalars(select(Task).where(Task.kind == 'promotion',
            Task.source_scope == PROMOTION_SOURCE, Task.object_type == 'product',
            Task.object_id.in_(ids), Task.shop_id == scope.shopId,
            or_(Task.detail['promotionRequestKey'].as_string() == run.request_key,
                Task.detail['promotionRequestKey'].as_string().is_(None) &
                or_(Task.attempt_id == run.id, Task.closed_at.is_(None)))
            ).with_for_update())
    by_id = {}
    for task in matches:
        if scope.automatic != bool(task.detail.get('promotionRequestKey')):
            # Do not convert or duplicate an in-flight order if the cutover is reverted.
            raise ValueError('different promotion policy for an existing order')
        observed = task.detail.get('marketingRunId') if scope.automatic else task.attempt_id
        if (task.origin != 'marketing' or observed and observed != run.id
                or task.object_id in by_id or task.closed_at is not None):
            raise ValueError('unresolved or conflicting previous attempt')
        by_id[task.object_id] = task
    if scope.automatic:
        for pid in ids:
            if pid not in by_id:
                if run.ledger_state is not None:
                    raise ValueError('missing original promotion task')
                by_id[pid] = links.new_task(session, scope.shopId, pid, run.request_key, scope.window,
                                            run.created_at, run.id)
        links.attach(session, list(by_id.values()))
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
        if scope.automatic:
            task.attempt_id = run.id
            task.detail = {**task.detail, 'marketingRunId':run.id, 'operation':run.operation,
                           'promotionType':run.request.get('promotionType','full_discount'),
                           'activityId':run.activity_id}
        state, step, reason, result = verdict(run, pid, ids)
        if state != 'pending':
            advance(task, max(run.updated_at, task.created_at), state, step, reason, evidence=evidence)
        if result:
            task.closed_at, task.result_type = task.finished_at, result
            if state == 'completed':
                task.detail = {**task.detail, 'outcome':'verified'}
        expected[task.id] = (pid, state, result)
        link_product(session, task, execution)
        if verification := (run.result or {}).get('verificationTaskId'):
            link_product(session, task, verification)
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
    legacy, dynamic = scopes(policy)
    since = settings.ledger_shop_since
    if since and policy.promotionSince:
        since = max(since, policy.promotionSince)
        with database.sessions.begin() as session:
            for shop in session.scalars(pending_shops(since)):
                dynamic.setdefault(shop, Scope(shop, since, None, automatic=True))
    for shop, scope in (legacy | dynamic).items():
        with database.sessions.begin() as session:
            if database.backend == 'postgresql':
                session.execute(text("SET LOCAL lock_timeout = '350ms'"))
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                if not session.scalar(select(text('pg_try_advisory_xact_lock(130039)'))):
                    return
            start = min((s for s in (legacy.get(shop), scope) if s), key=lambda s: s.since)
            query = pending(start, cursors.get(shop))
            if scope.automatic and shop in legacy:
                query = query.where(or_(MarketingRun.created_at < policy.promotionSince,
                                        MarketingRun.created_at >= scope.since))
            rows = session.scalars(query).all()
            for run in rows:
                try:
                    with session.begin_nested():
                        project(session, scope if run.created_at >= scope.since else legacy[shop], run)
                except Exception as exc:
                    log.warning('Marketing ledger pending recheck (%s)', type(exc).__name__)
            # A damaged record cannot starve unrelated orders. Only committed checkpoints skip work.
            cursors[shop] = (rows[-1].created_at, rows[-1].id) if len(rows) == 20 else None
    if dynamic or since and policy.promotionSince:
        with database.sessions.begin() as session:
            cursors['links'] = links.follow_links(session, cursors.get('links'), list(dynamic),
                                                  policy.promotionSince, since)
