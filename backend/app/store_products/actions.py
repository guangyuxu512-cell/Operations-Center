"""Single-product commands. The store snapshot remains owned by full synchronisation."""
import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.rpa_queue.service import enqueue
from app.selection.center_client import _supported_worker, supports_workstation
from app.selection.service import DomainError
from app.store_products.models import StoreProduct, StoreProductAction
from app.store_products.schemas import ActionInput, BatchActionInput
from app.store_products.service import SKILL_ID


TRANSITIONS = {'relist': ('offline', 'on_sale'), 'delist': ('on_sale', 'offline'), 'delete': ('offline', 'deleted')}
UNKNOWN = 'PRODUCT_ACTION_UNKNOWN'
_BEFORE_WRITE = {'SKILL_INPUT_INVALID', 'PRODUCT_ACTION_UNAVAILABLE', 'PRODUCT_STATE_MISMATCH',
                 'PRODUCT_IDENTITY_MISMATCH', 'PRODUCT_READ_FAILED', 'PRODUCT_LEASE_EXPIRED',
                 'SHOP_SESSION_EXPIRED', 'RPA_SESSION_UNAVAILABLE'}


def available(shop):
    return (shop.available and shop.executor_kind == 'workstation'
            and supports_workstation(shop.workstation_version, 120)
            and _supported_worker(shop.skill_version, (2, 0, 0)) and shop.skill_version.startswith('2.'))


def view(row):
    return {'actionId': row.id, 'requestKey': row.request_key, 'deviceId': row.device_id,
            'localShopId': row.local_shop_id, 'platformShopId': row.platform_shop_id,
            'productId': row.product_id, 'operation': row.operation, 'state': row.state,
            'errorCode': row.error_code, 'result': row.result,
            'createdAt': row.created_at, 'updatedAt': row.updated_at}


def _ids(body):
    return body.product_ids if isinstance(body, BatchActionInput) else [body.product_id]


def _response(rows):
    if len(rows) == 1:
        return view(rows[0])
    return {'requestKey': rows[0].request_key, 'items': [view(row) for row in rows]}


def existing(session: Session, body: ActionInput | BatchActionInput):
    rows = session.scalars(select(StoreProductAction).where(StoreProductAction.request_key == str(body.request_key))
                           .order_by(StoreProductAction.item_index)).all()
    if not rows:
        return None
    target = (str(body.device_id), body.local_shop_id, body.platform_shop_id, body.operation)
    if [row.product_id for row in rows] != _ids(body) or any(
            (row.device_id, row.local_shop_id, row.platform_shop_id, row.operation) != target for row in rows):
        raise DomainError(409, '请求标识已用于其他商品操作')
    return _response(rows)


def submit(session: Session, body: ActionInput | BatchActionInput, actor: str):
    # 整批校验并原子入队，工作站逐件复查、执行和回读，互不代报结果。
    ids = _ids(body)
    states = {tuple(row) for row in session.execute(select(StoreProduct.product_id, StoreProduct.state).where(
        StoreProduct.platform_shop_id == body.platform_shop_id, StoreProduct.product_id.in_(ids),
        StoreProduct.visible.is_(True)))}
    if states != {(pid, TRANSITIONS[body.operation][0]) for pid in ids}:
        raise DomainError(409, '商品状态不符，请先同步店铺商品')
    now = int(time.time())
    rows = [StoreProductAction(id=str(uuid4()), request_key=str(body.request_key), device_id=str(body.device_id),
        local_shop_id=body.local_shop_id, platform_shop_id=body.platform_shop_id, product_id=pid, item_index=index,
        operation=body.operation, actor=actor, state='queued', created_at=now, updated_at=now)
        for index, pid in enumerate(ids)]
    try:
        session.add_all(rows)
        session.flush()
        for row in rows:
            payload = {'correlation_id': row.id, 'operation': row.operation, 'product_id': row.product_id}
            if body.operation == 'delete':
                payload['confirm_delete_id'] = body.confirm_delete_id
            enqueue(session, kind='store_action', dispatch_id=row.id, device_id=row.device_id,
                    local_shop_id=row.local_shop_id, platform_shop_id=row.platform_shop_id, request=payload)
        session.commit()
    except IntegrityError:
        session.rollback()
        previous = existing(session, body)
        if previous:
            return previous
        raise DomainError(409, '该商品有未完成或待核对的操作') from None
    return _response(rows)


def apply_result(session, task, terminal):
    row = session.get(StoreProductAction, task.dispatch_id, with_for_update=True)
    if row is None or (row.device_id, row.local_shop_id, row.platform_shop_id, row.operation, row.product_id) != (
            task.device_id, task.local_shop_id, task.platform_shop_id,
            task.request.get('operation'), task.request.get('product_id')):
        raise HTTPException(409, '商品操作与任务不一致')
    if row.state not in ('running', 'unknown'):
        raise HTTPException(409, '商品操作已核对')
    if terminal.status == 'success':
        before, after = TRANSITIONS[row.operation]
        data = {'product_id': row.product_id, 'before': before, 'after': after}
        expected = {'kind': SKILL_ID, 'operation': row.operation,
                    'platform_shop_id': row.platform_shop_id, 'data': data}
        if terminal.result != expected:
            raise HTTPException(422, '商品操作结果与请求不一致')
        row.state, row.result, row.error_code = 'succeeded', data, None
    else:
        if terminal.result is not None:
            raise HTTPException(422, '商品错误回执无效')
        known = terminal.error_code in _BEFORE_WRITE
        row.state = 'failed' if known else 'unknown'
        row.error_code = terminal.error_code if known else UNKNOWN
    row.updated_at = int(time.time())
