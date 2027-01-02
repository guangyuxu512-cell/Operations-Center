"""Submit only device-bound, explicitly authorised marketing operations."""
import time
import re
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ledger_rules import load_policy, promotion_shops
from app.marketing.models import MarketingRun
from app.marketing.schemas import ReconcileInput, RunInput
from app.rpa_queue.service import enqueue
from app.security.access import require_api_access, require_permission
from app.marketing import shop_pricing
from app.security.scoped_tokens import Principal
from app.selection.center_client import CenterClient, CenterError, _supported_worker
from app.selection.service import DomainError
from app.selection.worker_delivery import _session


router = APIRouter(prefix='/api/v1/marketing', tags=['marketing'])
Database = Annotated[Session, Depends(_session)]
Reader = Annotated[Principal, Depends(require_permission('marketing.read'))]
Writer = Annotated[Principal, Depends(require_permission('marketing.write'))]
Reconciler = Annotated[Principal, Depends(require_permission('marketing.reconcile'))]
SKILL_ID = 'douyin.marketing'


def _gift_available(shop):
    version = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-(dev|mac)\.(\d+))?', shop.workstation_version or '')
    if not version or not _supported_worker(shop.skill_version, (2, 0, 0)):
        return False
    base = tuple(map(int, version.group(1, 2, 3)))
    # The first native Mac executor shipped in mac.3. Channel build numbers are independent.
    if base != (0, 6, 0) or version.group(4) is None:
        return base >= (0, 6, 0)
    minimum = 3 if version.group(4) == 'mac' else 113
    return int(version.group(5)) >= minimum


def _single_available(shop):
    # Capability v3 workstations declare skill 3.0.0; they build on the v2 gift floor.
    return _gift_available(shop) and _supported_worker(shop.skill_version, (3, 0, 0))


def _coupon_available(shop):
    # The Mac host gained the coupon transport in mac.14. A skill alone cannot add routes.
    v = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)-mac\.(\d+)', shop.workstation_version or '')
    return bool(v and tuple(map(int, v.groups())) >= (0, 6, 0, 14)
                and _supported_worker(shop.skill_version, (3, 3, 0)))


def _gift_create_available(shop):
    # Creating a newcomer-gift activity needs skill 3.1.0 on the v3 tier;
    # older gift skills only list and add to existing activities.
    return _gift_available(shop) and _supported_worker(shop.skill_version, (3, 1, 0))


def _shops(request, principal: Principal):
    if principal.groups is not None:
        raise DomainError(403, '限定候选分组的 Token 不能访问店铺营销')
    settings = request.app.state.settings
    if principal.master or not settings.marketing_shop_scope:
        return None
    try:
        allowed = promotion_shops(load_policy(settings), principal)
    except (OSError, ValueError):
        raise DomainError(503, '营销店铺授权暂不可用') from None
    if not allowed:
        raise DomainError(403, '未授权营销店铺')
    return allowed


def _run_access(request, principal, shop):
    allowed = _shops(request, principal)
    if allowed is not None and shop not in allowed:
        raise DomainError(403, '未授权此店铺')


def _view(run: MarketingRun):
    return {'runId': run.id, 'requestKey': run.request_key, 'deviceId': run.device_id,
            'platformShopId': run.platform_shop_id, 'operation': run.operation,
            'activityId': run.activity_id, 'state': run.state, 'result': run.result,
            'errorCode': run.error_code, 'createdAt': run.created_at, 'updatedAt': run.updated_at}


def _existing(session: Session, body: RunInput):
    row = session.scalar(select(MarketingRun).where(MarketingRun.request_key == str(body.request_key)))
    if row is not None:
        try:
            previous = RunInput.model_validate(row.request).model_dump(mode='json', by_alias=True)
        except ValueError:
            raise DomainError(409, '已有营销请求格式无法核对') from None
        if previous != body.model_dump(mode='json', by_alias=True):
            raise DomainError(409, '请求标识已用于其他营销操作')
    return row


PricingActor = Annotated[Principal, Depends(require_api_access)]


@router.get('/shop-pricing')
async def shop_terms(request: Request, response: Response, session: Database, principal: PricingActor,
                     platformShopId: shop_pricing.ShopId | None = None):
    if not (principal.has('marketing.read') or principal.has('warehouse.read')):
        raise DomainError(403, '需要店铺营销或仓库上架读取权限')
    response.headers['Cache-Control'] = 'no-store'
    scope = await shops(request, principal)
    return shop_pricing.read(session, scope['shops'], principal, platformShopId)


@router.post('/shop-pricing/preview')
def preview_shop_terms(body: shop_pricing.Preview, principal: PricingActor):
    if not (principal.has('marketing.read') or principal.has('warehouse.read')):
        raise DomainError(403, '需要店铺营销或仓库上架读取权限')
    return shop_pricing.calculator(body.terms)(body.goodsCost, body.shipping)


@router.put('/shop-pricing')
async def save_shop_terms(request: Request, body: shop_pricing.SavePricing, session: Database,
                          principal: PricingActor):
    if not principal.master:
        raise DomainError(403, '仅管理员可以修改店铺定价与优惠')
    scope = await shops(request, principal)
    return shop_pricing.save(session, scope['shops'], principal, body)


@router.get('/shops')
async def shops(request: Request, principal: Reader):
    allowed = _shops(request, principal)
    settings = request.app.state.settings
    if not settings.center_origin or not settings.center_token:
        raise DomainError(503, '中控连接尚未配置')
    try:
        rows = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            skill_id=SKILL_ID, require_compass=False)
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    return {'shops': [{'deviceId': row.device_id, 'deviceName': row.device_name,
                       'localShopId': row.local_shop_id, 'platformShopId': row.platform_shop_id,
                       'shopName': row.shop_name, 'available': row.available, 'reason': row.reason,
                       'newcomerGiftAvailable': row.available and _gift_available(row),
                       'newcomerGiftCreateAvailable': row.available and _gift_create_available(row),
                       'productCouponAvailable': row.available and _coupon_available(row),
                       'singleDiscountAvailable': row.available and _single_available(row)}
                      for row in rows if row.executor_kind == 'workstation'
                      and (allowed is None or row.platform_shop_id in allowed)]}


@router.post('/runs', status_code=202)
async def create_run(body: RunInput, request: Request, session: Database, principal: Writer):
    _run_access(request, principal, body.platform_shop_id)
    previous = _existing(session, body)
    if previous is not None:
        return _view(previous)
    settings = request.app.state.settings
    if not (settings.direct_rpa_enabled and settings.native_workstation_operations_enabled
            and settings.center_origin and settings.center_token and settings.public_origin):
        raise DomainError(503, '工作站营销连接尚未启用')
    try:
        shops = await CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None)).mapped_shops(
            include_unavailable=False, skill_id=SKILL_ID, require_compass=False)
    except CenterError:
        raise DomainError(503, '设备店铺清单暂不可用') from None
    chosen = [shop for shop in shops if shop.executor_kind == 'workstation' and shop.available
              and (shop.device_id, shop.local_shop_id, shop.platform_shop_id)
              == (str(body.device_id), body.local_shop_id, body.platform_shop_id)]
    if len(chosen) != 1:
        raise DomainError(409, '所选工作站或店铺当前不可用')
    if body.promotion_type == 'product_coupon' and not _coupon_available(chosen[0]):
        raise DomainError(409, '该工作站尚未接入商品券，请核对工作站和营销技能版本')
    if body.promotion_type == 'newcomer_gift' and body.operation == 'create' \
            and not _gift_create_available(chosen[0]):
        raise DomainError(409, '工作站尚未安装新人礼金新建能力')
    if body.promotion_type == 'newcomer_gift' and not _gift_available(chosen[0]):
        raise DomainError(409, '工作站尚未安装新人礼金能力')
    if body.promotion_type == 'single_discount' and not _single_available(chosen[0]):
        raise DomainError(409, '工作站尚未安装普通降价促销能力')
    now = int(time.time())
    snapshot = body.model_dump(mode='json', by_alias=True)
    gift_create = body.promotion_type == 'newcomer_gift' and body.operation == 'create'
    if body.coupon is None:
        snapshot.pop('coupon')
    if body.promotion_type == 'full_discount':
        # Keep old requests readable by the earlier Operations release on rollback.
        snapshot.pop('promotionType')
        snapshot.pop('giftProducts')
    if body.promotion_type != 'single_discount' and not gift_create:
        snapshot.pop('discountProducts')
        snapshot.pop('title')
        snapshot.pop('durationDays')
    if gift_create:
        snapshot.pop('discountProducts')
    else:
        snapshot.pop('renewSwitchOn')
    run = MarketingRun(id=str(uuid4()), request_key=str(body.request_key), device_id=str(body.device_id),
                       local_shop_id=body.local_shop_id, platform_shop_id=body.platform_shop_id,
                       operation=body.operation, activity_id=body.activity_id,
                       request=snapshot, state='queued',
                       created_at=now, updated_at=now)
    payload = {'correlation_id': run.id, 'operation': body.operation}
    if body.promotion_type == 'product_coupon':
        payload['promotion_type'] = body.promotion_type
        if body.activity_id:
            payload['activity_id'] = body.activity_id
        if body.operation == 'list':
            payload.update(page=body.page, page_size=body.page_size)
        else:
            payload['product_ids'] = body.product_ids
            if body.coupon:
                payload['coupon'] = body.coupon.model_dump()
    elif body.promotion_type == 'single_discount':
        payload['promotion_type'] = 'single_discount'
        if body.operation == 'list':
            if body.activity_id is not None:
                payload['activity_id'] = body.activity_id
            payload.update(page=body.page, page_size=body.page_size)
        elif body.operation == 'create':
            payload.update(title=body.title, duration_days=body.duration_days,
                           discount_products=[item.model_dump() for item in body.discount_products])
        elif body.operation == 'add':
            payload.update(activity_id=body.activity_id,
                           discount_products=[item.model_dump() for item in body.discount_products])
        else:
            payload.update(activity_id=body.activity_id, product_ids=body.product_ids)
    elif body.promotion_type == 'newcomer_gift':
        payload['promotion_type'] = 'newcomer_gift'
        if body.operation == 'create':
            payload.update(title=body.title, duration_days=body.duration_days,
                           renew_switch_on=body.renew_switch_on,
                           gift_products=[item.model_dump() for item in body.gift_products])
        elif body.operation == 'add':
            payload.update(activity_id=body.activity_id,
                           gift_products=[item.model_dump() for item in body.gift_products])
        else:
            if body.activity_id is not None:
                payload['activity_id'] = body.activity_id
            payload.update(page=body.page, page_size=body.page_size)
    elif body.operation == 'add':
        payload.update(activity_id=body.activity_id, discount_tenths=int(body.discount * 10),
                       product_ids=body.product_ids)
    else:
        payload.update(page=body.page, page_size=body.page_size)
    # The shop mapping above is a remote call. Re-read the grant before local enqueue.
    _run_access(request, principal, run.platform_shop_id)
    session.add(run)
    try:
        session.flush()
        enqueue(session, kind='marketing', dispatch_id=run.id, device_id=run.device_id,
                local_shop_id=run.local_shop_id, platform_shop_id=run.platform_shop_id, request=payload)
        session.commit()
    except IntegrityError:
        session.rollback()
        previous = _existing(session, body)
        if previous is not None:
            return _view(previous)
        raise DomainError(409, '该活动已有执行中或结果待确认的操作') from None
    return _view(run)


@router.get('/runs/{run_id}')
def get_run(run_id: UUID, request: Request, session: Database, principal: Reader):
    run = session.get(MarketingRun, str(run_id))
    if run is None:
        raise DomainError(404, '营销任务不存在')
    _run_access(request, principal, run.platform_shop_id)
    return _view(run)


@router.post('/runs/{run_id}/acknowledge')
def acknowledge(run_id: UUID, body: ReconcileInput, request: Request, session: Database, principal: Reconciler):
    """Record an explicit review without asserting that an unknown write succeeded."""
    run = session.scalar(select(MarketingRun).where(MarketingRun.id == str(run_id)).with_for_update())
    if run is None:
        raise DomainError(404, '营销任务不存在')
    _run_access(request, principal, run.platform_shop_id)
    if run.operation not in ('add', 'create', 'remove') or run.state != 'unknown':
        raise DomainError(409, '该任务无需人工核对')
    now = int(time.time())
    run.state, run.updated_at = 'resolved', now
    run.result = {'acknowledged': True, 'observedState': body.observed_state,
                  'actor': principal.token_id or 'master', 'acknowledgedAt': now}
    session.commit()
    return _view(run)
