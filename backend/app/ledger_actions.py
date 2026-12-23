"""Observe actual candidate writes. Replaying a fact never executes the business operation."""
from uuid import uuid4

from sqlalchemy import select

from app.ledger_rules import CANDIDATE_TASKS, SOURCE, Policy
from app.reporting.events import digest, event_id
from app.reporting.models import ReportingOutbox
from app.sourcing.ledger_logs import link_execution
from app.task_ledger import Task, advance, current, registration, shadow_write

KINDS = ('attributes', 'pricing', 'transfer')


def enabled(session):
    return session.info.get('shared_ledger') and session.info.get('ledger_candidate_actions')


def latest(session, kind, cid):
    # Scope prefix of ix_ops_task_scope_history. Round breaks ties on second-precision timestamps.
    return session.scalar(select(Task).where(Task.kind == kind, Task.source_scope == SOURCE,
        Task.object_type == 'candidate', Task.object_id == cid, Task.shop_id == '').order_by(
        Task.created_at.desc(), Task.detail['round'].as_integer().desc().nulls_last()).limit(1))


def _observe(session, candidate, kind, fact):
    from app.ledger_recovery import action_key, defer
    cid = candidate.id
    ref = dict(kind=kind, candidate=cid, at=fact['at'], start=True,
               actions=[dict(fact, group=candidate.group_id)])
    with shadow_write(session, retry=ref):
        if session.get(ReportingOutbox, action_key(kind, cid), with_for_update=True):
            defer(session, ref)
        else:
            project(session, kind, cid, ref['actions'][0])


def project(session, kind, cid, fact):
    """Caller holds the business row or the locked, ordered recovery record."""
    if kind == 'sourcing' and 'jiancent' in fact:
        from app.sourcing.jiancent_route import project_ledger
        return project_ledger(session, cid, fact)
    path = session.info.get('ledger_policy_file')
    if path and kind in Policy.model_validate_json(path.read_bytes()).templates:
        return  # Explicit private definitions are not the built-in workflow.
    rule = CANDIDATE_TASKS[kind][1]
    task = current(session, kind, 'candidate', cid)
    job = fact.get('job')
    if not fact['start']:
        if not task or task.origin != 'execution' or (job and task.detail.get('activeJob') != job):
            return  # Old receipts, pre-activation work and unrelated saves cannot open tasks.
    if task is None:
        previous = latest(session, kind, cid)
        if previous and previous.detail.get('signature') == fact['signature']:
            return
        now = max(fact['at'], previous.closed_at if previous else 0)
        task = registration(kind=kind, window=None, object_type='candidate', object_id=cid,
                            group=fact['group'], origin='execution', now=now, step=rule.steps[0],
                            event=uuid4().hex)
        task.detail = dict(goal=rule.outcomes[0], **rule.snapshot())
        if previous:
            task.detail['previousTaskId'] = previous.id
            task.detail['round'] = previous.detail.get('round', 1) + 1
        session.add(task)
    if task.detail.get('steps') != list(rule.steps):
        raise ValueError('Incompatible ledger rule')
    task.origin, task.lease_until = 'execution', None
    job = job or task.detail.get('activeJob') or str(uuid4())
    jobs = {**task.detail.get('sourceJobs', {}), job:kind}
    at = max(fact['at'], task.progress_at or task.created_at)
    sequence = task.sequence
    state = fact['state']
    task.detail = {**task.detail, 'activeJob':job, 'sourceJobs':jobs, 'signature':fact['signature']}
    retrying = task.state == 'retry' and fact['start']
    advance(task, at, state, fact['step'], fact.get('reason'),
            evidence={'job':job, 'digest':fact['signature']}, retries=task.retries + int(retrying))
    if state == 'completed':
        task.closed_at, task.result_type = task.finished_at, fact.get('result', 'executed')
        task.detail['outcome'] = rule.outcomes[0]
        if kind == 'transfer':
            task.detail['productLibraryId'] = fact['productLibraryId']
        if task.batch_id:
            from app.ledger_batches import finish
            finish(session, task, at)
    if sequence == task.sequence:
        return
    session.flush()
    saved = session.get(Task, task.id, populate_existing=True)
    if (not saved or (saved.state, saved.detail.get('signature')) != (state, fact['signature'])
            or (state == 'completed' and (not saved.closed_at or saved.detail.get('outcome') != rule.outcomes[0]))
            or saved.detail.get('productLibraryId') != fact.get('productLibraryId')):
        raise ValueError('Candidate task readback mismatch')
    link_execution(session, task, job, 'collection' if kind == 'attributes' else 'products')


def attributes(session, candidate, job, *, start=False):
    if not enabled(session):
        return
    state, step, reason = 'pending', 'check', None
    if job.state == 'running':
        state, step = 'running', 'fill'
    elif job.state == 'failed':
        state, step = 'retry', 'fill'
        reason = 'missing_data' if job.error_code == 'ATTRIBUTES_UNAVAILABLE' else 'collection_failed'
    elif job.state == 'saved':
        # Same transaction as the checked native receipt. An empty list is not proof of filled values.
        state, step = ('completed' if job.attributes else 'review'), 'verify'
        reason = None if job.attributes else 'missing_data'
    _observe(session, candidate, 'attributes', dict(at=job.updated_at, job=job.task_id, start=start,
        state=state, step=step, reason=reason, signature=digest([job.task_id, job.state, job.error_code])))


def pricing(svc, candidate, now, *, start=True, request_id=None):
    session = svc.session
    if not enabled(session):
        return
    from app.sourcing.pricing import promotion_terms
    from app.sourcing.product_pricing import _context, _promotion
    # Read the persisted per-SKU decision, including verified post-transfer corrections.
    # Neither timestamps nor incremented save versions change the business result.
    with shadow_write(session):
        context = _context(session, candidate)
        promo = _promotion(svc, candidate, context)
        prices = []
        for sku in sorted(context.skus):
            amount = context.pricing_listing(sku)
            plan = context.current_plan(sku)
            correction = context.correction(sku)
            valid = (context.matched(sku) and amount is not None and amount > 0
                     and not context.correction_stale(sku)
                     and (not plan or correction or amount == plan.listing_price))
            normal = context.normal_price(sku, promo.discount)
            prices.append([sku, str(amount.normalize()) if amount else None,
                           str(normal.normalize()) if normal else None, bool(valid)])
        done = bool(prices) and all(row[-1] for row in prices) and promo.status != 'needs_review'
        # Stage IDs may be generated anew on every save. Use the same comparison as pricing.
        _, stages = promotion_terms(promo.discount, promo.stages)
        signature = digest([context.capture.payload_sha256, prices,
                            str(promo.discount.normalize()) if promo.discount else None,
                            [(name, str(gift.normalize())) for name, gift in stages]])
        _observe(session, candidate, 'pricing', dict(at=now, start=start, signature=signature,
            state='completed' if done else 'running', step='verify' if done else 'calculate',
            job=request_id))


def transfer(session, candidate, pending, *, start=False, rejected=False, reused=False):
    if not enabled(session):
        return
    job = event_id('transfer:' + digest([candidate.id, pending.capture_sha256, pending.draft_sha256, pending.group_id]))
    # The durable transfer reservation precedes HTTP. A timeout leaves it unconfirmed.
    state, reason = 'review', 'unconfirmed'
    if rejected:
        state, reason = 'retry', 'rejected'
    elif pending.product_id:
        state, reason = 'completed', None
    _observe(session, candidate, 'transfer', dict(at=pending.updated_at, job=job, start=start,
        signature=digest([job, state, pending.product_id]), state=state, step='verify', reason=reason,
        productLibraryId=pending.product_id, result='reused' if reused else 'executed'))
