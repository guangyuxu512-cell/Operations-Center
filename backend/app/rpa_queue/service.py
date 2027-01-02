"""Device-bound queue shared by selection and store-product reads."""
from datetime import UTC, datetime
import hashlib
import hmac
import time
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.rpa_queue import recheck
from app.rpa_queue.models import RpaTask
from app.sourcing import jiancent_pool


LEASE_SECONDS = 180
SKILLS = {'selection': 'douyin.compass_selection', 'store': 'douyin.merchant_products',
          'marketing': 'douyin.marketing', 'warehouse': 'douyin.merchant_products', 'jiancent': 'douyin.jiancent'}


class QueueConflict(ValueError):
    pass


def pending_state(kind: str, request: dict) -> str:
    # Old servers only claim "pending", so they cannot take a v2 gift task;
    # single-discount tasks and newcomer-gift creation additionally require a
    # v3 workstation (the skill 3.1.0 floor for gift creation is enforced at
    # submission, and the queue is device-bound), and warehouse writes
    # require a merchant_products v2 executor. Older executors therefore
    # never claim a write they cannot perform.
    if kind == 'jiancent':
        return 'pending_jc'
    if kind == 'warehouse':
        return 'pending_wh'
    if kind == 'marketing' and (request.get('promotion_type') in ('single_discount', 'product_coupon')
                                 or (request.get('promotion_type') == 'newcomer_gift'
                                     and request.get('operation') == 'create')):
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


def _expire_write(session: Session, task: RpaTask, now: int) -> None:
    if task.pace_scope == recheck.RECHECK:
        recheck.finish(task, now, retry=True)
        return
    run = recheck.locked_run(session, task)
    if task.kind == 'warehouse' or task.request.get('operation') in ('add', 'create', 'remove'):
        # The platform may have committed a write even when the device went offline.
        if run is not None and run.state in ('queued', 'running'):
            recheck.schedule(session, task, run, run.updated_at, now)
            run.state, run.updated_at = 'unknown', now
            run.error_code = ('WAREHOUSE_RESULT_UNKNOWN' if task.kind == 'warehouse'
                              else 'MARKETING_RESULT_UNKNOWN')
        task.state, task.finished_at, task.updated_at = 'done', now, now
    else:
        if run is not None and run.state == 'running':
            run.state, run.updated_at = 'queued', now
        task.state, task.credential_hash, task.lease_until, task.updated_at = pending_state(task.kind, task.request), None, None, now


def expire_write_leases(session: Session, *, now: int) -> int:
    """Settle expired write attempts without waiting for a device to reconnect."""
    expired = session.scalars(select(RpaTask).where(RpaTask.kind.in_(('marketing', 'warehouse')),
        RpaTask.state == 'running', RpaTask.lease_until <= now).order_by(RpaTask.lease_until)
        .with_for_update(skip_locked=True).limit(100)).all()
    for task in expired:
        _expire_write(session, task, now)
    session.flush()
    return len(expired)


# Backwards-compatible alias for the marketing-only name.
expire_marketing_leases = expire_write_leases


def claim(session: Session, device_id: str, credential_hash: str, *, now: int | None = None,
          allow_marketing: bool = False, allow_gift: bool = False, allow_single: bool = False, allow_coupon: bool = False,
          allow_warehouse: bool = False, workstation: bool = False,
          jiancent_shop: tuple[str, str] | jiancent_pool.Pilot | None = None,
          jiancent_direct: bool = False) -> dict | None:
    if allow_gift and not allow_marketing:
        raise ValueError('gift capability requires marketing capability')
    if allow_single and not allow_gift:
        raise ValueError('single-discount capability requires gift capability')
    now = int(time.time()) if now is None else now
    device_id = str(UUID(device_id))
    # A fenced attempt may be redelivered only after its lease expires. A late
    # result from that attempt is rejected and cannot replace the new receipt.
    expired = session.scalars(select(RpaTask).where(RpaTask.state == 'running',
        RpaTask.lease_until <= now).order_by(RpaTask.lease_until)
        .with_for_update(skip_locked=True).limit(100)).all()
    for old in expired:
        if old.kind in ('marketing', 'warehouse'):
            _expire_write(session, old, now)
        elif old.kind == 'jiancent':
            # A lost quote is inconclusive. Don't keep reopening the browser.
            old.state, old.finished_at, old.updated_at = 'done', now, now
            old.shadow_result = {'error': 'JC_LEASE_EXPIRED'}
            if old.request.get('protocol') == jiancent_pool.PROTOCOL:
                from app.sourcing.jiancent_route import observe
                observe(session, old, 'review', 'unconfirmed')
        else:
            old.state, old.credential_hash, old.lease_until, old.updated_at = 'pending', None, None, now
    session.flush()
    # Consider the oldest pending task for each shop. Limiting raw task rows
    # lets a backlog for one busy shop hide all work for other shops.
    def claimable(task):
        parts = [task.kind.in_(('selection', 'store'))]
        if allow_marketing:
            promotion = func.coalesce(task.request['promotion_type'].as_string(), 'full_discount')
            promotions = ['full_discount']
            if allow_gift:
                promotions.append('newcomer_gift')
            if allow_single:
                promotions.append('single_discount')
                if allow_coupon and workstation:
                    promotions.append('product_coupon')
            parts.append(and_(task.kind == 'marketing', promotion.in_(promotions)))
        if allow_warehouse:
            parts.append(task.kind == 'warehouse')
        return or_(*parts)

    earlier = aliased(RpaTask)
    waiting_states = (['pending'] + (['pending_v2'] if allow_gift else [])
                      + (['pending_v3'] if allow_single else [])
                      + (['pending_wh'] if allow_warehouse else []))
    has_earlier = exists(select(1).where(earlier.device_id == RpaTask.device_id,
        earlier.platform_shop_id == RpaTask.platform_shop_id, earlier.state.in_(waiting_states),
        claimable(earlier),
        or_(earlier.created_at < RpaTask.created_at,
            and_(earlier.created_at == RpaTask.created_at, earlier.id < RpaTask.id))))
    candidates = session.scalars(select(RpaTask).where(RpaTask.device_id == device_id,
        RpaTask.state.in_(waiting_states), or_(RpaTask.lease_until.is_(None), RpaTask.lease_until <= now),
        claimable(RpaTask),
        ~has_earlier).order_by(RpaTask.created_at, RpaTask.id)
        .with_for_update(of=RpaTask, skip_locked=True)).all()
    # Live work has priority. A delayed verification never heads the write queue.
    if workstation:
        candidates.extend(task for task in recheck.due(session, device_id, now, marketing=allow_single,
                                                    warehouse=allow_warehouse)
                          if allow_coupon or task.request.get('promotion_type') != 'product_coupon')
    # Do not let an earlier comparison block a live job, including work for another capability.
    if workstation and isinstance(jiancent_shop, jiancent_pool.Pilot) and not candidates:
        if jiancent_shop.device == device_id:
            selected = jiancent_pool.assign(session, jiancent_shop, now, direct=jiancent_direct)
            if selected:
                candidates.append(selected)
    elif workstation and jiancent_shop and not candidates:
        local, shop = jiancent_shop
        busy = exists(select(1).where(earlier.device_id == device_id, earlier.platform_shop_id == shop,
                             earlier.state.in_(('pending', 'pending_wh', 'pending_v2', 'pending_v3'))))
        candidates.extend(session.scalars(select(RpaTask).where(RpaTask.device_id == device_id,
            RpaTask.kind == 'jiancent', RpaTask.state == 'pending_jc', RpaTask.pace_scope.is_(None), ~busy,
            RpaTask.local_shop_id == local, RpaTask.platform_shop_id == shop)
            .order_by(RpaTask.created_at, RpaTask.id).limit(1).with_for_update(skip_locked=True)))
    for task in candidates:
        running = session.scalar(select(RpaTask.id).where(RpaTask.platform_shop_id == task.platform_shop_id,
            RpaTask.state == 'running', or_(RpaTask.kind != 'jiancent',
                func.coalesce(RpaTask.request['executorMode'].as_string(), '') != 'direct-v1')).limit(1))
        if running is not None and not (task.kind == 'jiancent' and jiancent_direct):
            continue
        # AI schedules Jiancent reads. They neither inherit nor reset the other skills' pacing.
        if task.kind != 'jiancent':
            previous = session.scalar(select(RpaTask).where(RpaTask.platform_shop_id == task.platform_shop_id,
                RpaTask.kind != 'jiancent', RpaTask.state == 'done', RpaTask.finished_at.is_not(None))
                .order_by(RpaTask.finished_at.desc(), RpaTask.id.desc()).limit(1))
            if previous is not None and now < previous.finished_at + _gap(previous, task):
                continue
        if task.pace_scope == recheck.RECHECK:
            if recheck.outstanding(session, task) is None:
                continue
        elif task.kind in ('marketing', 'warehouse'):
            run = recheck.locked_run(session, task)
            if run is None or run.state not in ('queued', 'running'):
                raise QueueConflict(f'{task.kind} run is no longer available')
            run.state, run.updated_at = 'running', now
        if task.kind == 'jiancent' and jiancent_direct:
            task.request = {**task.request, 'executorMode':'direct-v1'}
        task.state, task.attempt, task.credential_hash = 'running', task.attempt + 1, credential_hash
        task.lease_until, task.updated_at = now + LEASE_SECONDS, now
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
