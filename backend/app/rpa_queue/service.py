"""Device-bound queue for selection, store products and marketing."""
from datetime import UTC, datetime
import hashlib
import hmac
import time
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.rpa_queue.models import RpaTask
from app.store_products.models import StoreProductAction


LEASE_SECONDS = 180
PRODUCT_QUEUE_TTL = 30 * 60
SKILLS = {'selection': 'douyin.compass_selection', 'store': 'douyin.merchant_products',
          'marketing': 'douyin.marketing', 'store_action': 'douyin.merchant_products'}


class QueueConflict(ValueError):
    pass


def pending_state(kind: str, request: dict) -> str:
    if kind == 'store_action':
        return 'pending_action'
    # Old servers only claim "pending", so they cannot take a v2 gift task;
    # single-discount tasks additionally require a v3 workstation.
    if kind == 'marketing' and request.get('promotion_type') == 'single_discount':
        return 'pending_v3'
    return 'pending_v2' if kind == 'marketing' and request.get('promotion_type') == 'newcomer_gift' else 'pending'


def enqueue(session: Session, *, kind: str, dispatch_id: str, device_id: str,
            local_shop_id: str, platform_shop_id: str, request: dict,
            pace_scope: str | None = None, page_key: int | None = None) -> RpaTask:
    if kind not in SKILLS:
        raise ValueError('unsupported queue kind')
    from app.selection.worker_delivery import _reject_sensitive_keys
    _reject_sensitive_keys(request)
    dispatch_id, device_id = str(UUID(dispatch_id)), str(UUID(device_id))
    existing = session.scalar(select(RpaTask).where(RpaTask.kind == kind, RpaTask.dispatch_id == dispatch_id))
    if existing is not None:
        if (existing.device_id, existing.local_shop_id, existing.platform_shop_id, existing.request) != (
                device_id, local_shop_id, platform_shop_id, request):
            raise QueueConflict('dispatch identity changed')
        return existing
    now = int(time.time())
    task = RpaTask(id=str(uuid4()), kind=kind, dispatch_id=dispatch_id, device_id=device_id,
                   local_shop_id=local_shop_id, platform_shop_id=platform_shop_id,
                   skill_id=SKILLS[kind], request=request, pace_scope=pace_scope, page_key=page_key,
                   state=pending_state(kind, request), attempt=0, created_at=now, updated_at=now)
    session.add(task)
    session.flush()
    return task


def _gap(previous: RpaTask, current: RpaTask) -> int:
    next_page = (previous.pace_scope is not None and previous.pace_scope == current.pace_scope
                 and previous.page_key is not None and current.page_key is not None
                 and previous.page_key != current.page_key)
    lower, upper = (3, 6) if next_page else (30, 60)
    sample = int.from_bytes(hashlib.sha256(previous.id.encode('ascii')).digest()[:4], 'big')
    return lower + sample % (upper - lower + 1)


def _expire_marketing(session: Session, task: RpaTask, now: int) -> None:
    from app.marketing.models import MarketingRun
    run = session.scalar(select(MarketingRun).where(MarketingRun.id == task.dispatch_id).with_for_update())
    if task.request.get('operation') in ('add', 'create', 'remove'):
        # The platform may have committed a write even when the device went offline.
        if run is not None and run.state in ('queued', 'running'):
            run.state, run.error_code, run.updated_at = 'unknown', 'MARKETING_RESULT_UNKNOWN', now
        task.state, task.finished_at, task.updated_at = 'done', now, now
    else:
        if run is not None and run.state == 'running':
            run.state, run.updated_at = 'queued', now
        task.state, task.credential_hash, task.lease_until, task.updated_at = pending_state(task.kind, task.request), None, None, now


def _expire(session: Session, task: RpaTask, now: int) -> None:
    if task.kind == 'store_action':
        # 已领取的商品写操作不能按商品列表读取的规则重新派发。
        action = session.get(StoreProductAction, task.dispatch_id, with_for_update=True)
        if action and action.state == 'queued' and task.attempt == 0:
            action.state, action.error_code, action.updated_at = 'failed', 'PRODUCT_QUEUE_EXPIRED', now
        elif action and action.state == 'running':
            action.state, action.error_code, action.updated_at = 'unknown', 'PRODUCT_ACTION_UNKNOWN', now
        task.state, task.finished_at, task.updated_at = 'done', now, now
    elif task.kind == 'marketing':
        _expire_marketing(session, task, now)
    else:
        task.state, task.credential_hash, task.lease_until, task.updated_at = 'pending', None, None, now


def _overdue(now):
    return or_(and_(RpaTask.state == 'running', RpaTask.lease_until <= now),
               and_(RpaTask.state == 'pending_action', RpaTask.created_at <= now - PRODUCT_QUEUE_TTL))


def expire_write_leases(session: Session, *, now: int) -> int:
    """Settle write leases even if the workstation never reconnects."""
    expired = session.scalars(select(RpaTask).where(RpaTask.kind.in_(('marketing', 'store_action')),
        _overdue(now)).order_by(RpaTask.lease_until)
        .with_for_update(skip_locked=True).limit(100)).all()
    for task in expired:
        _expire(session, task, now)
    session.flush()
    return len(expired)


def claim(session: Session, device_id: str, credential_hash: str, *, now: int | None = None,
          allow_marketing: bool = False, allow_gift: bool = False, allow_single: bool = False,
          allow_product_actions: bool = False) -> dict | None:
    if allow_gift and not allow_marketing:
        raise ValueError('gift capability requires marketing capability')
    if allow_single and not allow_gift:
        raise ValueError('single-discount capability requires gift capability')
    now = int(time.time()) if now is None else now
    device_id = str(UUID(device_id))
    # A fenced attempt may be redelivered only after its lease expires. A late
    # result from that attempt is rejected and cannot replace the new receipt.
    expired = session.scalars(select(RpaTask).where(_overdue(now)).order_by(RpaTask.lease_until)
        .with_for_update(skip_locked=True).limit(100)).all()
    for old in expired:
        _expire(session, old, now)
    session.flush()
    # Consider the oldest pending task for each shop. Limiting raw task rows
    # lets a backlog for one busy shop hide all work for other shops.
    def unsupported(task):
        if not allow_marketing:
            return task.kind != 'marketing'
        promotion = func.coalesce(task.request['promotion_type'].as_string(), 'full_discount')
        if not allow_gift:
            return or_(task.kind != 'marketing', promotion != 'newcomer_gift')
        if not allow_single:
            return or_(task.kind != 'marketing', promotion != 'single_discount')
        return None

    earlier = aliased(RpaTask)
    earlier_filter, task_filter = unsupported(earlier), unsupported(RpaTask)
    waiting_states = (('pending', 'pending_v2', 'pending_v3') if allow_single
                      else ('pending', 'pending_v2') if allow_gift else ('pending',))
    if allow_product_actions:
        waiting_states += ('pending_action',)
    has_earlier = exists(select(1).where(earlier.device_id == RpaTask.device_id,
        earlier.platform_shop_id == RpaTask.platform_shop_id, earlier.state.in_(waiting_states),
        *([earlier_filter] if earlier_filter is not None else []),
        or_(earlier.created_at < RpaTask.created_at,
            and_(earlier.created_at == RpaTask.created_at, earlier.id < RpaTask.id))))
    candidates = session.scalars(select(RpaTask).where(RpaTask.device_id == device_id,
        RpaTask.state.in_(waiting_states), or_(RpaTask.lease_until.is_(None), RpaTask.lease_until <= now),
        *([task_filter] if task_filter is not None else []),
        ~has_earlier).order_by(RpaTask.created_at, RpaTask.id)
        .with_for_update(of=RpaTask, skip_locked=True)).all()
    for task in candidates:
        if task.kind == 'store_action' and task.created_at <= now - PRODUCT_QUEUE_TTL:
            continue
        running = session.scalar(select(RpaTask.id).where(RpaTask.platform_shop_id == task.platform_shop_id,
                                                          RpaTask.state == 'running').limit(1))
        if running is not None:
            continue
        previous = session.scalar(select(RpaTask).where(RpaTask.platform_shop_id == task.platform_shop_id,
            RpaTask.state == 'done', RpaTask.finished_at.is_not(None))
            .order_by(RpaTask.finished_at.desc(), RpaTask.id.desc()).limit(1))
        if previous is not None and now < previous.finished_at + _gap(previous, task):
            continue
        task.state, task.attempt, task.credential_hash = 'running', task.attempt + 1, credential_hash
        task.lease_until, task.updated_at = now + LEASE_SECONDS, now
        if task.kind == 'store_action':
            action = session.get(StoreProductAction, task.dispatch_id, with_for_update=True)
            if not allow_product_actions or action is None or action.state != 'queued' or task.attempt != 1:
                raise QueueConflict('store action is no longer available')
            action.state, action.updated_at = 'running', now
        if task.kind == 'marketing':
            from app.marketing.models import MarketingRun
            run = session.scalar(select(MarketingRun).where(MarketingRun.id == task.dispatch_id).with_for_update())
            if run is None or run.state not in ('queued', 'running'):
                raise QueueConflict('marketing run is no longer available')
            run.state, run.updated_at = 'running', now
        try:
            session.flush()
        except IntegrityError:
            # Another device won this shop's unique running slot.
            session.rollback()
            return None
        return {'task_id': task.id, 'skill_id': task.skill_id, 'input': task.request,
                'lease_until': datetime.fromtimestamp(task.lease_until, UTC).isoformat(),
                'local_shops': [{'local_shop_id': task.local_shop_id, 'platform': 'douyin',
                                 'platform_shop_id': task.platform_shop_id}],
                'assets': [], 'result_delivery': 'operations_direct', 'direct_attempt': task.attempt}
    return None


def current(session: Session, task_id: str, device_id: str, credential_hash: str, attempt: int,
            *, now: int | None = None, allow_done: bool = False, allow_expired: bool = False) -> RpaTask:
    now = int(time.time()) if now is None else now
    task = session.scalar(select(RpaTask).where(RpaTask.id == str(UUID(task_id))).with_for_update())
    if (task is None or task.device_id != str(UUID(device_id)) or task.attempt != attempt
            or task.credential_hash is None or not hmac.compare_digest(task.credential_hash, credential_hash)
            or task.state not in (('running', 'done') if allow_done else ('running',))
            or (task.state == 'running' and (task.lease_until is None
                or (task.lease_until <= now and not allow_expired)))):
        raise QueueConflict('task lease is no longer valid')
    return task


def renew(session: Session, task_id: str, device_id: str, credential_hash: str, attempt: int,
          *, now: int | None = None) -> int:
    now = int(time.time()) if now is None else now
    task = current(session, task_id, device_id, credential_hash, attempt, now=now)
    task.lease_until, task.updated_at = now + LEASE_SECONDS, now
    return task.lease_until
