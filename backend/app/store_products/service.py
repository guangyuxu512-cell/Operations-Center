"""Persist isolated per-shop snapshots without modifying platform products."""
import math
import time
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, defer

from app.security.scoped_tokens import Principal
from app.selection.service import DomainError, name_key
from app.store_products.models import StoreDispatch, StoreObservation, StoreProduct, StoreProductAssignment, StoreProductGroup, StoreSync


SKILL_ID = 'douyin.merchant_products'
STATES = ('on_sale', 'offline', 'forbidden', 'draft')
PAGE_SIZE = 20
MAX_ATTEMPTS = 3
# Warehouse online/offline writes ship in merchant_products 2.0.0; older
# skill versions only implement the read-only list operation.
WAREHOUSE_MIN_SKILL = (2, 0, 0)


def warehouse_available(shop) -> bool:
    from app.selection.center_client import _supported_worker
    return _supported_worker(getattr(shop, 'skill_version', ''), WAREHOUSE_MIN_SKILL)


def require_unscoped(principal: Principal):
    # Candidate-group grants do not implicitly authorize unrelated shop data.
    if principal.groups is not None:
        raise DomainError(403, '限定候选分组的 Token 不能访问店铺商品')


def sync_view(row: StoreSync) -> dict:
    return {'syncId': row.id, 'platformShopId': row.platform_shop_id, 'deviceId': row.device_id,
            'state': row.state, 'errorCode': row.error_code, 'createdAt': row.created_at, 'updatedAt': row.updated_at}


def _new_dispatch(session: Session, sync: StoreSync, state: str, page: int, *, attempt=1, delay=0):
    now = int(time.time())
    row = StoreDispatch(id=str(uuid4()), sync_id=sync.id, product_state=state, page=page, attempt=attempt,
                        state='creating', created_at=now, updated_at=now + delay)
    session.add(row)
    return row


def start_sync(session: Session, shop, request_key: str, *, direct: bool = False) -> StoreSync:
    existing = session.scalar(select(StoreSync).where(StoreSync.request_key == request_key))
    if existing:
        if (existing.device_id, existing.local_shop_id, existing.platform_shop_id) != (
                shop.device_id, shop.local_shop_id, shop.platform_shop_id):
            raise DomainError(409, '提交标识已用于其他店铺')
        return existing
    active = session.scalar(select(StoreSync).where(StoreSync.platform_shop_id == shop.platform_shop_id,
                                                    StoreSync.state.in_(('queued', 'running'))))
    if active:
        return active
    now = int(time.time())
    include_platform_data = bool(getattr(shop, 'full_product_data', False))
    row = StoreSync(id=str(uuid4()), request_key=request_key, device_id=shop.device_id,
                    local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id,
                    state='queued', created_at=now, updated_at=now,
                    page_size=100 if include_platform_data else PAGE_SIZE,
                    include_platform_data=include_platform_data, execution_owner='direct' if direct else 'legacy')
    session.add(row)
    try:
        session.flush()
        _new_dispatch(session, row, STATES[0], 0)
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(StoreSync).where(StoreSync.request_key == request_key))
        if existing and (existing.device_id, existing.local_shop_id, existing.platform_shop_id) != (
                shop.device_id, shop.local_shop_id, shop.platform_shop_id):
            raise DomainError(409, '提交标识已用于其他店铺') from None
        if existing:
            return existing
        active = session.scalar(select(StoreSync).where(StoreSync.platform_shop_id == shop.platform_shop_id,
                                                        StoreSync.state.in_(('queued', 'running'))))
        if active:
            return active
        raise DomainError(409, '店铺同步状态已变化') from None
    return row


def fail_dispatch(session: Session, sync: StoreSync, dispatch: StoreDispatch, code: str):
    now = int(time.time())
    dispatch.state, dispatch.error_code, dispatch.updated_at = 'failed', code, now
    sync.updated_at = now
    if code in {'PLATFORM_REQUEST_FAILED', 'WORKER_TASK_LOST'} and dispatch.attempt < MAX_ATTEMPTS:
        if code == 'WORKER_TASK_LOST':
            dispatch.state = 'superseded'
        _new_dispatch(session, sync, dispatch.product_state, dispatch.page,
                      attempt=dispatch.attempt + 1, delay=3 * dispatch.attempt)
    else:
        sync.state, sync.error_code = 'failed', code
        session.execute(delete(StoreObservation).where(StoreObservation.sync_id == sync.id))


def _publish_snapshot(session: Session, sync: StoreSync):
    """Swap only after all pages succeed; preserve user grouping on refresh."""
    now = int(time.time())
    session.execute(update(StoreProduct).where(StoreProduct.platform_shop_id == sync.platform_shop_id)
                    .values(visible=False))
    for state in STATES:
        last = ''
        while True:
            observations = list(session.scalars(select(StoreObservation).where(
                StoreObservation.sync_id == sync.id, StoreObservation.state == state,
                StoreObservation.product_id > last).order_by(StoreObservation.product_id).limit(500)))
            if not observations:
                break
            ids = [row.product_id for row in observations]
            existing = {row.product_id: row for row in session.scalars(select(StoreProduct).where(
                StoreProduct.platform_shop_id == sync.platform_shop_id, StoreProduct.state == state,
                StoreProduct.product_id.in_(ids)))}
            for observation in observations:
                product = existing.get(observation.product_id)
                if product is None:
                    product = StoreProduct(platform_shop_id=sync.platform_shop_id, product_id=observation.product_id,
                        name=observation.name, state=state, visible=True, fetched_at=now)
                    session.add(product)
                product.name, product.image_url, product.product_url = (
                    observation.name, observation.image_url, observation.product_url)
                if observation.platform_data is not None:
                    product.platform_data, product.platform_data_fetched_at = observation.platform_data, now
                product.state, product.visible, product.fetched_at = state, True, now
            last = ids[-1]
            session.flush()
    session.execute(delete(StoreObservation).where(StoreObservation.sync_id == sync.id))
    sync.state, sync.error_code, sync.updated_at = 'succeeded', None, now


def accept_page(session: Session, sync: StoreSync, dispatch: StoreDispatch, data):
    """Apply one validated receipt while holding the sync and dispatch locks."""
    if (data.state != dispatch.product_state or data.page != dispatch.page or data.page_size != sync.page_size):
        raise DomainError(422, '商品结果与任务不一致')
    if sync.include_platform_data and any(item.platform_data is None for item in data.items):
        raise DomainError(422, '商品业务数据缺失')
    now = int(time.time())
    if dispatch.state == 'superseded':
        # A delayed result from a timed-out attempt must not replace the retry.
        return
    if sync.state not in ('queued', 'running') or dispatch.state not in ('creating', 'pending'):
        raise DomainError(409, '商品同步状态已变化')
    if data.page == 0:
        sync.expected_total = data.total
    elif sync.expected_total != data.total:
        fail_dispatch(session, sync, dispatch, 'PLATFORM_PAGE_CHANGED')
        return
    for item in data.items:
        key = (sync.id, data.state, item.product_id)
        if session.get(StoreObservation, key) is not None:
            fail_dispatch(session, sync, dispatch, 'PLATFORM_PAGE_CHANGED')
            return
        session.add(StoreObservation(sync_id=sync.id, state=data.state, product_id=item.product_id,
                    name=item.name, image_url=item.image_url, product_url=item.product_url,
                    platform_data=item.platform_data))
    dispatch.state, dispatch.updated_at = 'success', now
    sync.state, sync.updated_at = 'running', now
    if data.page * data.page_size + len(data.items) < data.total:
        _new_dispatch(session, sync, data.state, data.page + 1)
        return
    index = STATES.index(data.state)
    sync.expected_total = None
    if index + 1 < len(STATES):
        _new_dispatch(session, sync, STATES[index + 1], 0)
    else:
        session.flush()
        _publish_snapshot(session, sync)


def groups(session: Session):
    visible_assignments = select(StoreProductAssignment.group_id.label('group_id'),
        StoreProductAssignment.platform_shop_id, StoreProductAssignment.product_id).join(StoreProduct,
        (StoreProduct.platform_shop_id == StoreProductAssignment.platform_shop_id)
        & (StoreProduct.product_id == StoreProductAssignment.product_id)).where(
        StoreProduct.visible.is_(True)).distinct().subquery()
    rows = session.execute(select(StoreProductGroup, func.count(visible_assignments.c.product_id))
        .outerjoin(visible_assignments, visible_assignments.c.group_id == StoreProductGroup.id)
        .group_by(StoreProductGroup.id).order_by(StoreProductGroup.name)).all()
    return [{'groupId': group.id, 'name': group.name, 'productCount': count} for group, count in rows]


def create_group(session: Session, name: str):
    row = StoreProductGroup(id=str(uuid4()), name=name, name_key=name_key(name), created_at=int(time.time()))
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '分组名称已存在') from None
    return {'groupId': row.id, 'name': row.name, 'productCount': 0}


def rename_group(session: Session, group_id: str, name: str):
    row = session.get(StoreProductGroup, group_id)
    if not row:
        raise DomainError(404, '分组不存在')
    row.name, row.name_key = name, name_key(name)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '分组名称已存在') from None
    count = session.scalar(select(func.count()).select_from(StoreProductAssignment).where(StoreProductAssignment.group_id == group_id))
    return {'groupId': row.id, 'name': row.name, 'productCount': count}


def delete_group(session: Session, group_id: str):
    row = session.scalar(select(StoreProductGroup).where(StoreProductGroup.id == group_id).with_for_update())
    if not row:
        raise DomainError(404, '分组不存在')
    visible = session.scalar(select(func.count()).select_from(StoreProductAssignment).join(StoreProduct,
        (StoreProduct.platform_shop_id == StoreProductAssignment.platform_shop_id)
        & (StoreProduct.product_id == StoreProductAssignment.product_id)).where(
        StoreProductAssignment.group_id == group_id, StoreProduct.visible.is_(True)))
    if visible:
        raise DomainError(409, '分组内还有商品，请先移动商品')
    try:
        session.execute(delete(StoreProductAssignment).where(StoreProductAssignment.group_id == group_id))
        session.delete(row)
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '分组内还有商品，请先移动商品') from None


def move_product(session: Session, shop_id: str, product_id: str, group_id: str | None):
    move_products(session, shop_id, [product_id], group_id)


def move_products(session: Session, shop_id: str, product_ids: list[str], group_id: str | None):
    ids = sorted(set(product_ids))
    if group_id and not session.scalar(select(StoreProductGroup).where(
            StoreProductGroup.id == group_id).with_for_update()):
        raise DomainError(404, '分组不存在')
    # Lock in a consistent order so overlapping batches cannot deadlock each other.
    chunks = [ids[i:i + 200] for i in range(0, len(ids), 200)]
    found = set()
    for chunk in chunks:
        found.update(session.scalars(select(StoreProduct.product_id).where(
            StoreProduct.platform_shop_id == shop_id, StoreProduct.product_id.in_(chunk),
            StoreProduct.visible.is_(True)).order_by(StoreProduct.product_id, StoreProduct.state).with_for_update()))
    if found != set(ids):
        raise DomainError(404, '店铺商品不存在')
    try:
        for chunk in chunks:
            if group_id:
                make_insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
                statement = make_insert(StoreProductAssignment).values([
                    {'platform_shop_id': shop_id, 'product_id': item, 'group_id': group_id} for item in chunk])
                session.execute(statement.on_conflict_do_update(
                    index_elements=['platform_shop_id', 'product_id'], set_={'group_id': statement.excluded.group_id}))
            else:
                session.execute(delete(StoreProductAssignment).where(
                    StoreProductAssignment.platform_shop_id == shop_id, StoreProductAssignment.product_id.in_(chunk)))
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '分组状态已变化') from None
    return len(ids)


def product_page(session: Session, shop_id: str, state: str | None, group_id: str | None, offset: int, limit: int,
                 include_data: bool = True):
    query = select(StoreProduct, StoreProductAssignment.group_id, StoreProductGroup.name,
                   StoreProduct.platform_data['quality_score'].as_string(),
                   StoreProduct.platform_data['publish_time'].as_string()).outerjoin(
        StoreProductAssignment, (StoreProductAssignment.platform_shop_id == StoreProduct.platform_shop_id)
        & (StoreProductAssignment.product_id == StoreProduct.product_id)).outerjoin(
        StoreProductGroup, StoreProductGroup.id == StoreProductAssignment.group_id).where(
        StoreProduct.platform_shop_id == shop_id, StoreProduct.visible.is_(True))
    if not include_data:
        query = query.options(defer(StoreProduct.platform_data))
    if state == 'warehouse':
        query = query.where(StoreProduct.state.in_(('offline', 'forbidden')))
    elif state:
        query = query.where(StoreProduct.state == state)
    if group_id:
        query = query.where(StoreProductAssignment.group_id == group_id)
    # Counting should not read large platform JSON or join group names for every row.
    count_query = select(func.count()).select_from(StoreProduct).where(
        StoreProduct.platform_shop_id == shop_id, StoreProduct.visible.is_(True))
    if state == 'warehouse':
        count_query = count_query.where(StoreProduct.state.in_(('offline', 'forbidden')))
    elif state:
        count_query = count_query.where(StoreProduct.state == state)
    if group_id:
        count_query = count_query.join(StoreProductAssignment,
            (StoreProductAssignment.platform_shop_id == StoreProduct.platform_shop_id)
            & (StoreProductAssignment.product_id == StoreProduct.product_id)).where(
            StoreProductAssignment.group_id == group_id)
    total = session.scalar(count_query) or 0
    rows = session.execute(query.order_by(StoreProduct.product_id, StoreProduct.state).offset(offset).limit(limit)).all()
    return {'items': [{'platformShopId': row.platform_shop_id, 'productId': row.product_id,
        'name': row.name, 'imageUrl': row.image_url, 'productUrl': row.product_url, 'state': row.state,
        'groupId': group, 'groupName': name, 'fetchedAt': row.fetched_at, 'qualityScore': _quality_score(score),
        'publishTime': _publish_time(publish_time),
        **({'platformData': row.platform_data, 'platformDataFetchedAt': row.platform_data_fetched_at}
           if include_data else {})} for row, group, name, score, publish_time in rows],
        'total': total, 'offset': offset, 'limit': limit}


def _quality_score(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        score = float(value)
    except ValueError:
        return None
    if not math.isfinite(score):
        return None
    return int(score) if score.is_integer() else score


def _publish_time(value):
    # Platform list supplies Unix seconds; 0 and missing values are not a date.
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    try:
        timestamp = int(value)
    except ValueError:
        return None
    return timestamp if 0 < timestamp <= 253402300799 else None
