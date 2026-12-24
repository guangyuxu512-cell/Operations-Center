"""Read-only quotes on authorized workstations and shops."""
from dataclasses import dataclass
from itertools import chain
import json
import re
from uuid import UUID

from sqlalchemy import select, text
from app.rpa_queue.models import RpaTask
from app.selection.service import DomainError

PROTOCOL = 'pool-v1'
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


def pilot(settings, *, background=False):
    if not (settings.native_workstation_operations_enabled and settings.direct_rpa_enabled and
            settings.jiancent_pilot and not settings.jiancent_shadow_target):
        return None
    try:
        raw = json.loads(settings.jiancent_pilot)
        shops = tuple((v['local'], v['platform']) for v in raw['shops'])
        if raw.get('scope') == 'authorized':
            if 'items' in raw or 'maxItems' in raw:
                raise DomainError(503, '按权限查询时请移除旧商品清单和清单数量设置')
            items = None
        else:
            items = raw['items']
            if 'scope' in raw or not isinstance(items, dict) or not items:
                return None
        if (not shops or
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
        return Pilot(str(UUID(raw['device'])), shops, str(UUID(raw['batch'])), items)
    except DomainError:
        if background:  # A bad pool must not interrupt unrelated workstation claims.
            return None
        raise
    except (AttributeError, ValueError, KeyError, TypeError):
        return None


def permitted(scope, data):
    if data.get('protocol') != PROTOCOL or scope.batch != data.get('batch'):
        return False
    if scope.items is None:
        return True
    item = scope.items.get(data['candidateId'])
    return bool(item and item['version'] == data['captureVersion'] and data['candidateSkuId'] in item['skus'])


def assign(session, scope, now):
    """Allocate at claim, not enqueue. Persisted counters survive client and server restarts."""
    if session.get_bind().dialect.name == 'postgresql':
        got = session.scalar(text('SELECT pg_try_advisory_xact_lock(hashtextextended(:device, 0))'),
                             {'device': 'jiancent:' + scope.device})
        if not got:
            return None
    base = (RpaTask.device_id == scope.device, RpaTask.kind == 'jiancent')
    if session.scalar(select(RpaTask.id).where(*base, RpaTask.state == 'running').limit(1)):
        return None
    # Fetch in chunks without hiding eligible work behind a backlog of pinned quotes.
    pending = session.scalars(select(RpaTask).where(*base, RpaTask.state == 'pending_jc',
        RpaTask.pace_scope == scope.batch).order_by(RpaTask.created_at, RpaTask.id)
        .with_for_update(skip_locked=True).execution_options(yield_per=32))
    first = next(pending, None)
    if first is None:
        return None
    from app.rpa_queue.service import _gap
    ready = []
    # A device-wide verification or ambiguous rate response pauses every lane on this device.
    recent = session.execute(select(RpaTask.platform_shop_id, RpaTask.shadow_result['error'].as_string()).where(
        *base, RpaTask.state == 'done', RpaTask.finished_at > now - PAUSE))
    paused = set()
    for shop, code in recent:
        if code == 'JC_COOLDOWN':
            return None
        if code in SHOP_ERRORS:
            paused.add(shop)
    for local, shop in scope.shops:
        if shop in paused or session.scalar(select(RpaTask.id).where(
                RpaTask.platform_shop_id == shop, RpaTask.state.in_(
                    ['running', 'pending', 'pending_v2', 'pending_v3', 'pending_wh'])).limit(1)):
            continue
        last = session.scalar(select(RpaTask).where(RpaTask.platform_shop_id == shop,
            RpaTask.state == 'done', RpaTask.finished_at.is_not(None))
            .order_by(RpaTask.finished_at.desc(), RpaTask.id.desc()).limit(1))
        if last and now < last.finished_at + _gap(last, first):
            continue
        rotation = session.scalar(select(RpaTask.page_key).where(*base, RpaTask.platform_shop_id == shop,
            RpaTask.page_key.is_not(None)).order_by(RpaTask.page_key.desc()).limit(1))
        ready.append((last.finished_at if last else 0, local, shop, (rotation or 0)))
    if not ready:
        return None
    for job in chain((first,), pending):
        if not permitted(scope, job.request) or (job.request.get('dataOnly') and not scope.full_page):
            continue
        for _, local, shop, rotation in sorted(ready):
            if job.request.get('skipShop') == shop or job.request.get('quotedBy', shop) != shop:
                continue
            job.local_shop_id, job.platform_shop_id = local, shop
            if job.request['operation'] == 'search':
                job.page_key = rotation + 1
                job.request = {**job.request, 'rotation': rotation}
            return job
    return None
