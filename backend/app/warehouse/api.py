"""Submit only device-bound, explicitly authorised warehouse operations."""
import time
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.rpa_queue.service import enqueue
from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.center_client import CenterClient, CenterError
from app.selection.service import DomainError
from app.selection.worker_delivery import _session
from app.store_products.service import SKILL_ID, warehouse_available
from app.warehouse.models import WarehouseRun
from app.warehouse.schemas import ReconcileInput, RunInput


router = APIRouter(prefix='/api/v1/warehouse', tags=['warehouse'])
Database = Annotated[Session, Depends(_session)]
Reader = Annotated[Principal, Depends(require_permission('warehouse.read'))]
Writer = Annotated[Principal, Depends(require_permission('warehouse.write'))]
Reconciler = Annotated[Principal, Depends(require_permission('warehouse.reconcile'))]


def _unscoped(principal: Principal):
    if principal.groups is not None:
        raise DomainError(403, '限定候选分组的 Token 不能访问仓库商品操作')


def _view(run: WarehouseRun):
    return {'runId': run.id, 'requestKey': run.request_key, 'deviceId': run.device_id,
            'localShopId': run.local_shop_id, 'platformShopId': run.platform_shop_id,
            'operation': run.operation, 'productId': run.product_id, 'state': run.state,
            'result': run.result, 'errorCode': run.error_code,
            'createdAt': run.created_at, 'updatedAt': run.updated_at}


def _existing(session: Session, body: RunInput):
    row = session.scalar(select(WarehouseRun).where(WarehouseRun.request_key == str(body.request_key)))
    if row is not None:
        try:
            previous = RunInput.model_validate(row.request).model_dump(mode='json', by_alias=True)
        except ValueError:
            raise DomainError(409, '已有仓库请求格式无法核对') from None
        if previous != body.model_dump(mode='json', by_alias=True):
            raise DomainError(409, '请求标识已用于其他仓库操作')
    return row


@router.get('/shops')
async def shops(request: Request, principal: Reader):
    _unscoped(principal)
    settings = request.app.state.settings
    if not settings.center_origin or not settings.center_token:
        raise DomainError(503, '中控连接尚未配置')
    try:
        rows = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            skill_id=SKILL_ID, require_compass=False, minimum_worker=(0, 5, 19))
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    return {'shops': [{'deviceId': row.device_id, 'deviceName': row.device_name,
                       'localShopId': row.local_shop_id, 'platformShopId': row.platform_shop_id,
                       'shopName': row.shop_name, 'executorKind': row.executor_kind,
                       'available': row.available, 'reason': row.reason,
                       'warehouseAvailable': row.available and warehouse_available(row)}
                      for row in rows]}


@router.post('/runs', status_code=202)
async def create_run(body: RunInput, request: Request, session: Database, principal: Writer):
    _unscoped(principal)
    if body.operation == 'delete':
        raise DomainError(400, '仓库删除尚未启用')
    previous = _existing(session, body)
    if previous is not None:
        return _view(previous)
    settings = request.app.state.settings
    if not (settings.direct_rpa_enabled and settings.center_origin
            and settings.center_token and settings.public_origin):
        raise DomainError(503, '仓库操作连接尚未启用')
    try:
        shops = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            include_unavailable=False, skill_id=SKILL_ID, require_compass=False, minimum_worker=(0, 5, 19))
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    chosen = [shop for shop in shops if shop.available
              and (shop.device_id, shop.local_shop_id, shop.platform_shop_id)
              == (str(body.device_id), body.local_shop_id, body.platform_shop_id)]
    if len(chosen) != 1:
        raise DomainError(409, '所选设备或店铺当前不可用')
    if not warehouse_available(chosen[0]):
        raise DomainError(409, '设备尚未安装仓库上架/下架能力')
    now = int(time.time())
    run = WarehouseRun(id=str(uuid4()), request_key=str(body.request_key), device_id=str(body.device_id),
                       local_shop_id=body.local_shop_id, platform_shop_id=body.platform_shop_id,
                       operation=body.operation, product_id=body.product_id,
                       request=body.model_dump(mode='json', by_alias=True), state='queued',
                       created_at=now, updated_at=now)
    payload = {'correlation_id': run.id, 'operation': body.operation, 'product_id': body.product_id}
    session.add(run)
    try:
        session.flush()
        enqueue(session, kind='warehouse', dispatch_id=run.id, device_id=run.device_id,
                local_shop_id=run.local_shop_id, platform_shop_id=run.platform_shop_id, request=payload)
        session.commit()
    except IntegrityError:
        session.rollback()
        previous = _existing(session, body)
        if previous is not None:
            return _view(previous)
        raise DomainError(409, '该商品已有执行中或结果待确认的操作') from None
    return _view(run)


@router.get('/runs/{run_id}')
def get_run(run_id: UUID, session: Database, principal: Reader):
    _unscoped(principal)
    run = session.get(WarehouseRun, str(run_id))
    if run is None:
        raise DomainError(404, '仓库任务不存在')
    return _view(run)


@router.post('/runs/{run_id}/acknowledge')
def acknowledge(run_id: UUID, body: ReconcileInput, session: Database, principal: Reconciler):
    """Record an explicit review without asserting that an unknown write succeeded."""
    _unscoped(principal)
    run = session.scalar(select(WarehouseRun).where(WarehouseRun.id == str(run_id)).with_for_update())
    if run is None:
        raise DomainError(404, '仓库任务不存在')
    if run.state != 'unknown':
        raise DomainError(409, '该任务无需人工核对')
    now = int(time.time())
    run.state, run.updated_at = 'resolved', now
    run.result = {'acknowledged': True, 'observedState': body.observed_state,
                  'actor': principal.token_id or 'master', 'acknowledgedAt': now}
    session.commit()
    return _view(run)
