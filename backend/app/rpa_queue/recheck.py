"""A separate device-bound read verifies an uncertain write. Never requeue the write."""
import json
import re
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.warehouse.models import WarehouseRun


RECHECK = 'write-recheck-v1'
_DELAYS = (60, 120, 300, 900, 3600, 21600)
_HINT = re.compile(r'活动 ([0-9]{1,32}) 的提交结果待核实，不重复提交(?: \[v1:([a-f0-9]{64})\])?')


def locked_run(session: Session, task: RpaTask):
    model = WarehouseRun if task.kind == 'warehouse' else MarketingRun
    run_id = task.request['correlation_id'] if task.pace_scope == RECHECK else task.dispatch_id
    return session.scalar(select(model).where(model.id == run_id).with_for_update())


def recheck_id(task: RpaTask) -> str:
    return str(uuid5(UUID(task.id), RECHECK))


def schedule(session, task, run, claimed_at, now, *, terminal=None, previous=None):
    """Persist a single timer per original dispatch in the same transaction.

    A dormant check has no running lease or pending write. Only the new
    workstation claim path interprets its lease_until as the next due time.
    """
    if previous is None:
        request = {**task.request, 'operation': 'verify'}
        if task.kind == 'marketing':
            request['check_operation'] = run.operation
            if run.operation == 'create':
                request.update(claimed_at=claimed_at, stopped_at=now)
        previous = RpaTask(id=recheck_id(task), kind=task.kind, dispatch_id=task.id,
            device_id=task.device_id, local_shop_id=task.local_shop_id, platform_shop_id=task.platform_shop_id,
            skill_id=task.skill_id, request=request, pace_scope=RECHECK, state='done', attempt=0,
            created_at=now, updated_at=now, lease_until=now + _DELAYS[0])
        session.add(previous)
    if task.kind != 'marketing':
        return
    # Old failure envelopes allow no extra result fields. Retain only the
    # exact, non-sensitive hint from the signed skill, never the message.
    hint = (_HINT.fullmatch(terminal.error_message or '')
            if terminal and terminal.error_code == 'MARKETING_RESULT_UNKNOWN' else None)
    if hint and run.operation == 'create':
        run.activity_id = hint[1]
    extra = {}
    if run.activity_id:
        extra['activity_id'] = run.activity_id
    if hint and hint[1] == run.activity_id and hint[2]:
        extra['preserved_sha256'] = hint[2]
    if extra:
        previous.request = {**previous.request, **extra}


def due(session, device_id, now, *, marketing, warehouse):
    kinds = (['marketing'] if marketing else []) + (['warehouse'] if warehouse else [])
    if not kinds:
        return []
    return session.scalars(select(RpaTask).where(
        RpaTask.device_id == device_id, RpaTask.kind.in_(kinds), RpaTask.state == 'done',
        RpaTask.pace_scope == RECHECK, RpaTask.lease_until <= now)
        .order_by(RpaTask.lease_until, RpaTask.id).with_for_update(skip_locked=True)).all()


def outstanding(session, task):
    run = locked_run(session, task)
    if (run is None or run.state != 'unknown' or task.request.get('operation') != 'verify'
            or (run.device_id, run.local_shop_id, run.platform_shop_id) != (
                task.device_id, task.local_shop_id, task.platform_shop_id)):
        task.lease_until = None
        return None
    return run


def finish(task, now, *, retry):
    task.state = 'done'
    task.finished_at = task.updated_at = now
    task.lease_until = now + _DELAYS[min(task.attempt, len(_DELAYS) - 1)] if retry else None


def _matches(task, run, result):
    data = result.get('data')
    if (not isinstance(data, dict) or result.get('kind') != task.skill_id
            or result.get('operation') != 'verify' or result.get('platform_shop_id') != run.platform_shop_id
            or data.get('correlation_id') != run.id):
        return False
    if task.kind == 'warehouse':
        return (result.get('product_id') == run.product_id == task.request['product_id']
                and type(data.get('status')) is int and data['status'] == (0 if run.operation == 'online' else 1))
    activity = data.get('activity_id')
    if not isinstance(activity, str) or not re.fullmatch(r'[0-9]{1,32}', activity):
        return False
    expected = dict(task.request)
    expected.pop('operation')
    expected.setdefault('promotion_type', 'full_discount')
    if run.operation == 'create' and expected['promotion_type'] == 'product_coupon':
        # Coupon claim/use windows are explicit and independent of task execution time.
        if not run.activity_id:
            return False
        expected.pop('claimed_at')
        expected.pop('stopped_at')
    elif run.operation == 'create':
        begin = data.get('start_time')
        if (type(begin) is not int or not expected.pop('claimed_at') <= begin <= expected.pop('stopped_at')):
            return False
        expected.setdefault('activity_id', activity)
        expected.update(start_time=begin, end_time=begin + expected.pop('duration_days') * 86400)
    if run.operation == 'remove':
        expected['absent_product_ids'] = expected.pop('product_ids')
    # Compare the full requested products, SKU prices and terms. JSON
    # comparison also distinguishes a boolean from an integer amount.
    return (expected['check_operation'] == run.operation
            and (not run.activity_id or activity == run.activity_id)
            and json.dumps(expected, sort_keys=True) == json.dumps(data, sort_keys=True))


def accept(session, task, terminal, now):
    """A read only attests the current target, not the origin of the change."""
    if task.state != 'running':
        return  # Late read after expiration, keep the saved retry time.
    run = outstanding(session, task)
    if run and now < task.lease_until and terminal.status == 'success' and _matches(task, run, terminal.result):
        data = terminal.result['data']
        if task.kind == 'marketing':
            run.activity_id = data['activity_id']
        run.state, run.updated_at = 'resolved', now
        run.result = {'acknowledged': True, 'observedState': 'applied',
                      'actor': 'workstation-verification', 'acknowledgedAt': now,
                      'verificationTaskId': task.id, 'attempt': task.attempt}
    finish(task, now, retry=bool(run and run.state == 'unknown'))
