import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.center_client import CenterClient, CenterError
from app.selection.service import DomainError
from app.selection.worker_delivery import _session
from app.marketing.schemas import ReconcileInput
from app.store_products.models import StoreProductAction, StoreSync
from app.store_products.schemas import ActionInput, BatchActionInput, BatchGroupSelection, GroupInput, GroupSelection, SyncInput
from app.store_products import actions, service


router = APIRouter(prefix='/api/v1', tags=['store-products'])
DatabaseSession = Annotated[Session, Depends(_session)]
Reader = Annotated[Principal, Depends(require_permission('store_product.read'))]
Syncer = Annotated[Principal, Depends(require_permission('store_product.sync'))]
Grouper = Annotated[Principal, Depends(require_permission('store_product.group'))]


@router.get('/store-product-shops')
async def shops(request: Request, principal: Reader):
    service.require_unscoped(principal)
    settings = request.app.state.settings
    if not settings.center_origin or not settings.center_token:
        raise DomainError(503, '中控连接尚未配置')
    try:
        rows = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            skill_id=service.SKILL_ID, require_compass=False, minimum_worker=(0, 5, 19))
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    return {'shops': [{'deviceId': row.device_id, 'deviceName': row.device_name, 'localShopId': row.local_shop_id,
        'platformShopId': row.platform_shop_id, 'shopName': row.shop_name,
        'available': row.available, 'reason': row.reason,
        'productActionsAvailable': actions.available(row)} for row in rows]}


@router.post('/store-product-actions', status_code=202)
async def create_action(body: ActionInput | BatchActionInput, request: Request, session: DatabaseSession, principal: Reader):
    service.require_unscoped(principal)
    if not principal.has('store_product.' + body.operation):
        raise DomainError(403, '没有此商品操作权限')
    previous = actions.existing(session, body)
    if previous:
        return previous
    settings = request.app.state.settings
    if not (settings.direct_rpa_enabled and settings.native_workstation_operations_enabled
            and settings.center_origin and settings.center_token and settings.public_origin):
        raise DomainError(503, '工作站商品操作尚未启用')
    try:
        rows = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            include_unavailable=False, skill_id=service.SKILL_ID, require_compass=False)
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    targets = [row for row in rows if actions.available(row) and
               (row.device_id, row.local_shop_id, row.platform_shop_id) ==
               (str(body.device_id), body.local_shop_id, body.platform_shop_id)]
    if len(targets) != 1:
        raise DomainError(409, '工作站未具备商品操作能力或店铺不可用')
    return actions.submit(session, body, principal.token_id or 'master')


@router.get('/store-product-actions/{action_id}')
def get_action(action_id: UUID, session: DatabaseSession, principal: Reader):
    service.require_unscoped(principal)
    row = session.get(StoreProductAction, str(action_id))
    if row is None:
        raise DomainError(404, '商品操作不存在')
    return actions.view(row)


@router.post('/store-product-actions/{action_id}/acknowledge')
def reconcile_action(action_id: UUID, body: ReconcileInput, session: DatabaseSession,
                     principal: Annotated[Principal, Depends(require_permission('store_product.reconcile'))]):
    service.require_unscoped(principal)
    row = session.get(StoreProductAction, str(action_id), with_for_update=True)
    if row is None:
        raise DomainError(404, '商品操作不存在')
    if row.state != 'unknown':
        raise DomainError(409, '该操作无需核对')
    row.state, row.updated_at = 'resolved', int(time.time())
    row.result = {'observedState': body.observed_state, 'actor': principal.token_id or 'master'}
    session.commit()
    return actions.view(row)


@router.post('/store-product-syncs', status_code=202)
async def create_sync(body: SyncInput, request: Request, session: DatabaseSession, principal: Syncer):
    service.require_unscoped(principal)
    existing = session.scalar(select(StoreSync).where(StoreSync.request_key == str(body.request_key)))
    if existing:
        if (existing.device_id, existing.local_shop_id, existing.platform_shop_id) != (
                str(body.device_id), body.local_shop_id, body.platform_shop_id):
            raise DomainError(409, '提交标识已用于其他店铺')
        return service.sync_view(existing)
    settings = request.app.state.settings
    if not settings.center_origin or not settings.center_token or not settings.public_origin:
        raise DomainError(503, 'Worker 店铺商品连接尚未启用')
    try:
        rows = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            include_unavailable=False, skill_id=service.SKILL_ID, require_compass=False, minimum_worker=(0, 5, 19))
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    chosen = [row for row in rows if (row.device_id, row.local_shop_id, row.platform_shop_id)
              == (str(body.device_id), body.local_shop_id, body.platform_shop_id)]
    if len(chosen) != 1:
        raise DomainError(409, '所选设备或店铺当前不可用')
    return service.sync_view(service.start_sync(session, chosen[0], str(body.request_key),
                                                direct=settings.direct_rpa_enabled))


@router.get('/store-product-syncs/{sync_id}')
def get_sync(sync_id: UUID, session: DatabaseSession, principal: Reader):
    service.require_unscoped(principal)
    row = session.get(StoreSync, str(sync_id))
    if not row:
        raise DomainError(404, '商品同步任务不存在')
    return service.sync_view(row)


@router.get('/store-product-syncs')
def latest_sync(session: DatabaseSession, principal: Reader,
                platform_shop_id: Annotated[str, Query(alias='platformShopId', min_length=1, max_length=160)]):
    service.require_unscoped(principal)
    row = session.scalar(select(StoreSync).where(StoreSync.platform_shop_id == platform_shop_id)
                         .order_by(StoreSync.created_at.desc(), StoreSync.id.desc()).limit(1))
    return {'sync': service.sync_view(row) if row else None}


@router.get('/store-product-groups')
def groups(session: DatabaseSession, principal: Reader):
    service.require_unscoped(principal)
    return {'groups': service.groups(session)}


@router.post('/store-product-groups', status_code=201)
def create_group(body: GroupInput, session: DatabaseSession, principal: Grouper):
    service.require_unscoped(principal)
    return service.create_group(session, body.name)


@router.patch('/store-product-groups/{group_id}')
def rename_group(group_id: UUID, body: GroupInput, session: DatabaseSession, principal: Grouper):
    service.require_unscoped(principal)
    return service.rename_group(session, str(group_id), body.name)


@router.delete('/store-product-groups/{group_id}', status_code=204)
def delete_group(group_id: UUID, session: DatabaseSession, principal: Grouper):
    service.require_unscoped(principal)
    service.delete_group(session, str(group_id))
    return Response(status_code=204)


@router.get('/store-products')
def products(session: DatabaseSession, principal: Reader,
             platform_shop_id: Annotated[str, Query(alias='platformShopId', min_length=1, max_length=160)],
             state: Literal['on_sale', 'warehouse', 'offline', 'forbidden', 'draft'] | None = None,
             group_id: Annotated[UUID | None, Query(alias='groupId')] = None,
             offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=200)] = 20,
             include_data: Annotated[bool, Query(alias='includeData')] = True):
    service.require_unscoped(principal)
    return service.product_page(session, platform_shop_id, state, str(group_id) if group_id else None, offset, limit,
                                include_data=include_data)


@router.patch('/store-products/group')
def move_products(body: BatchGroupSelection, session: DatabaseSession, principal: Grouper):
    service.require_unscoped(principal)
    updated = service.move_products(session, body.platform_shop_id, body.product_ids,
                                    str(body.group_id) if body.group_id else None)
    return {'updated': updated}


@router.patch('/store-products/{shop_id}/{product_id}/group', status_code=204)
def move_product(shop_id: str, product_id: str, body: GroupSelection, session: DatabaseSession, principal: Grouper):
    service.require_unscoped(principal)
    service.move_product(session, shop_id, product_id, str(body.group_id) if body.group_id else None)
    return Response(status_code=204)
