"""Read-only quotes on authorized workstations and shops."""
from dataclasses import dataclass, replace
from itertools import chain
import json
import re
from uuid import UUID

from sqlalchemy import func, or_, select, text
from app.rpa_queue.models import JiancentPoolSnapshot, RpaTask
from app.selection.service import DomainError

PROTOCOL = 'pool-v1'
LIVE = 'pool-v2'  # Capability only. The request and receipt schemas stay pool-v1.
FRESH = 90  # Same window as workstation availability in selection.center_client.
SHOP_ERRORS = {'JC_SHOP_LIMIT', 'JC_AUTH', 'JC_SESSION_LOST', 'JC_IDENTITY', 'JC_BINDING', 'JC_PRODUCT'}
PAUSE = 1800


@dataclass(frozen=True)
class Pilot:
    device: str
    shops: tuple[tuple[str, str], ...]
    batch: str
    # Older installations keep their explicit manifest until the operator changes the config.
    items: dict[str, dict] | None
    full_page: bool = False
    snapshot: tuple[str, int, int] | None = None
    peer_device: str | None = None
    no_products: frozenset[str] = frozenset()

    def can_search(self, excluding=None):
        return any(shop != excluding and shop not in self.no_products for _, shop in self.shops)


def pilot(settings, *, background=False):
    if not (settings.native_workstation_operations_enabled and settings.direct_rpa_enabled and
            settings.jiancent_pilot and not settings.jiancent_shadow_target):
        return None
    try:
        raw = json.loads(settings.jiancent_pilot)
        shops = tuple((v['local'], v['platform']) for v in raw.get('shops', []))
        if raw.get('scope') == 'authorized':
            if 'items' in raw or 'maxItems' in raw:
                raise DomainError(503, '按权限查询时请移除旧商品清单和清单数量设置')
            items = None
        else:
            items = raw['items']
            if 'scope' in raw or not isinstance(items, dict) or not items:
                return None
        if ((not shops and items is not None) or
                len({s[0] for s in shops}) != len(shops) or len({s[1] for s in shops}) != len(shops)
                or any(not re.fullmatch(r'[\w-]{1,160}', a) or not re.fullmatch('[0-9]{5,30}', b)
                       for a, b in shops)):
            return None
        issues = []
        for key, label, size in (('maxItems', '商品', len(items or {})), ('maxShops', '店铺', len(shops))):
            if key not in raw:
                continue
            limit = raw[key]
            if type(limit) is not int or limit < 1:
                issues.append(f'{label}上限 {key} 必须是正整数')
            elif size > limit:
                issues.append(f'{label}共 {size}，上限 {limit}，超出 {size - limit}')
        if issues:
            raise DomainError(503, '智能店长配置错误，' + '，'.join(issues))
        for cid, item in (items or {}).items():
            skus = item['skus']
            if (str(UUID(cid)) != cid or not re.fullmatch('[0-9a-f]{64}', item['version']) or
                    not isinstance(skus, list) or not 1 <= len(skus) <= 2000 or
                    any(not isinstance(k, str) or not 1 <= len(k) <= 200 for k in skus) or
                    len(set(skus)) != len(skus)):
                return None
        device = str(UUID(raw['device']))
        peer = raw.get('peerDevice')
        if peer is not None:
            peer = str(UUID(peer))
            if peer == device or items is not None:
                return None
        return Pilot(device, shops, str(UUID(raw['batch'])), items, peer_device=peer)
    except DomainError:
        if background:  # A bad pool must not interrupt unrelated workstation claims.
            return None
        raise
    except (AttributeError, ValueError, KeyError, TypeError):
        return None


def _serialize(session, device):
    if session.get_bind().dialect.name == 'postgresql':
        # Serialize the short compare-and-set with assignment, never the network calls.
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:device, 0))'),
                        {'device': 'jiancent:' + device})


def publish(session, scope, instance, generation, sequence, pairs, now, empty=()):
    _serialize(session, scope.device)
    row = session.get(JiancentPoolSnapshot, scope.device)
    if not row:
        row = JiancentPoolSnapshot(device_id=scope.device)
        session.add(row)
    elif (generation < row.generation or (generation == row.generation and
          (row.instance_id != instance or sequence <= row.sequence))):
        # A delayed heartbeat cannot bring an expired or removed store back.
        return False
    row.instance_id, row.generation, row.sequence = instance, generation, sequence
    # Only inventory-verified shops in this exact heartbeat can report an empty catalog.
    # The next heartbeat replaces the entire observation, including on client rollback.
    missing = [shop for _, shop in pairs if shop in empty]
    row.shops = dict(v=2, pairs=pairs, noProducts=missing) if missing else pairs
    row.batch_id, row.updated_at = scope.batch, now
    session.flush()
    return True


def live(session, scope, now):
    if scope.items is not None:
        return scope
    row = session.get(JiancentPoolSnapshot, scope.device)
    if row is None or row.batch_id != scope.batch:
        return replace(scope, snapshot=None)
    saved = row.shops if 0 <= now - row.updated_at < FRESH else []
    empty = frozenset()
    if isinstance(saved, dict):
        if saved.get('v') != 2:
            return replace(scope, shops=(), snapshot=None)
        empty = frozenset(saved['noProducts'])
        saved = saved['pairs']
    return replace(scope, shops=tuple(map(tuple, saved)), no_products=empty,
                   snapshot=(row.instance_id, row.generation, row.sequence))


def permitted(scope, data):
    if data.get('protocol') != PROTOCOL or scope.batch != data.get('batch'):
        return False
    if scope.items is None:
        return True
    item = scope.items.get(data['candidateId'])
    return bool(item and item['version'] == data['captureVersion'] and data['candidateSkuId'] in item['skus'])


def availability(session, scope, now, *, direct=False, search=True):
    """A read-only snapshot. Only assign() can reserve a shop for a particular request."""
    if not scope.shops:
        return []
    recent = session.execute(select(RpaTask.platform_shop_id, RpaTask.finished_at,
        RpaTask.shadow_result['error'].as_string(), RpaTask.request['executorMode'].as_string()).where(RpaTask.device_id == scope.device,
        RpaTask.kind == 'jiancent', RpaTask.state == 'done', RpaTask.attempt > 0,
        RpaTask.finished_at > now - PAUSE))
    device_until = 0
    paused = {}
    for shop, finished, code, mode in recent:
        # Direct reads report the platform response to the AI. Do not apply the
        # legacy, fixed 30-minute wait to later requests without a platform time.
        if mode == 'direct-v1':
            continue
        if code == 'JC_COOLDOWN':
            device_until = max(device_until, finished + PAUSE)
        elif code in SHOP_ERRORS:
            paused[shop] = max(paused.get(shop, 0), finished + PAUSE)
    busy_query = select(RpaTask.platform_shop_id).where(
        RpaTask.platform_shop_id.in_([shop for _, shop in scope.shops]),
        RpaTask.state.in_(['running', 'pending', 'pending_v2', 'pending_v3', 'pending_wh']))
    if direct:
        busy_query = busy_query.where(or_(RpaTask.kind != 'jiancent',
            func.coalesce(RpaTask.request['executorMode'].as_string(), '') != 'direct-v1'))
    busy = set(session.scalars(busy_query.distinct()))
    slots = []
    for index, (_, shop) in enumerate(scope.shops, 1):
        until = max(device_until, paused.get(shop, 0))
        state = 'cooldown' if until else 'busy' if shop in busy else 'ready'
        if search and shop in scope.no_products:
            state = 'no_product'
        slots.append(dict(slot=index, state=state, cooldownUntil=until or None))
    return slots


def _eligible(data, local, shop):
    return (shop != data.get('skipShop') and data.get('quotedBy', shop) == shop and
            data.get('quotedLocal', local) == local)


def assign(session, scope, now, *, direct=False):
    """Allocate at claim, not enqueue. Persisted counters survive client and server restarts."""
    _serialize(session, scope.device)
    base = (RpaTask.device_id == scope.device, RpaTask.kind == 'jiancent')
    # Fetch in chunks without hiding eligible work behind a backlog of pinned quotes.
    pending = session.scalars(select(RpaTask).where(*base, RpaTask.state == 'pending_jc',
        RpaTask.pace_scope == scope.batch).order_by(RpaTask.created_at, RpaTask.id)
        .with_for_update(skip_locked=True).execution_options(yield_per=32))
    first = next(pending, None)
    if first is None:
        return None
    current = live(session, scope, now)
    if scope.snapshot != current.snapshot or (scope.snapshot and (not direct or not current.shops)):
        return None
    scope = current
    ready = []
    slots = availability(session, scope, now, direct=direct, search=False)
    for (local, shop), slot in zip(scope.shops, slots):
        if slot['state'] != 'ready':
            continue
        # Last use ranks free shops. Only a real cooldown or occupied shop blocks a read.
        last = session.scalar(select(RpaTask.finished_at).where(RpaTask.platform_shop_id == shop,
            RpaTask.state == 'done', RpaTask.attempt > 0, RpaTask.finished_at.is_not(None))
            .order_by(RpaTask.finished_at.desc()).limit(1))
        active = session.scalar(select(func.count()).select_from(RpaTask).where(*base,
            RpaTask.platform_shop_id == shop, RpaTask.state == 'running')) if direct else 0
        rotation = session.scalar(select(RpaTask.page_key).where(*base, RpaTask.platform_shop_id == shop,
            RpaTask.page_key.is_not(None)).order_by(RpaTask.page_key.desc()).limit(1))
        ready.append((active, last or 0, rotation or 0, local, shop))
    if not ready:
        return None
    for job in chain((first,), pending):
        data = job.request
        if not permitted(scope, data) or (data.get('dataOnly') and not scope.full_page):
            continue
        if scope.snapshot and (data.get('quotedBy') or data.get('skipShop')) and not any(
                _eligible(data, local, shop) for local, shop in scope.shops):
            # Never cross shops on a quote or replay a throttled read on the same shop.
            # A queued, not-yet-sent read can be retried by the AI after the binding returns.
            from app.sourcing.jiancent_route import observe
            job.state, job.finished_at, job.updated_at = 'done', now, now
            job.shadow_result = {'error': 'JC_POOL_CHANGED', 'review': 'POOL_CHANGED'}
            observe(session, job, 'review', 'changed')
            continue
        search = data['operation'] == 'search'
        if search and scope.no_products and not scope.can_search(data.get('skipShop')):
            # The last eligible catalog emptied while this read was waiting. No image was sent.
            from app.sourcing.jiancent_route import observe
            job.state, job.finished_at, job.updated_at = 'done', now, now
            job.shadow_result = {'error': 'JC_PRODUCT'}
            observe(session, job, 'judgment')
            continue
        for _, _, rotation, local, shop in sorted(ready):
            if search and shop in scope.no_products:
                continue
            if not _eligible(data, local, shop):
                continue
            job.local_shop_id, job.platform_shop_id = local, shop
            if scope.snapshot:
                job.request = {**job.request, 'verifiedPool': True}
            if job.request['operation'] == 'search':
                job.page_key = rotation + 1
                job.request = {**job.request, 'rotation': rotation}
            return job
    return None
