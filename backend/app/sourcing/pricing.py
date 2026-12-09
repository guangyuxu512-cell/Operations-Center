"""Per-SKU listing price and planned newcomer-gift stages."""
import time
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import Field, StrictStr, model_validator
from sqlalchemy import select

from app.selection.models import Candidate, CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.models import ProductPricingPlan, SourceMatch, SkuPricingPlan, SourcingDraft, SourcingTransfer
from app.sourcing.sku_codes import with_merchant_codes
from app.sourcing.product_library import _PRODUCT_ID, _token
from app.selection.worker_delivery import _safe_origin

Money = Annotated[Decimal, Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)]
PositiveMoney = Annotated[Decimal, Field(gt=0, le=9999999999, max_digits=12, decimal_places=2)]
Discount = Annotated[Decimal, Field(gt=0, le=10, max_digits=4, decimal_places=2)]
CENT = Decimal('0.01')


class StageInput(Input):
    id: Annotated[StrictStr, Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=64)]
    name: Annotated[StrictStr, Field(min_length=1, max_length=80)]
    gift: Money


class PromotionInput(Input):
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    expected_version: Annotated[int, Field(ge=0, alias='expectedVersion', strict=True)]
    discount_zhe: Discount = Field(alias='discountZhe')
    stages: list[StageInput] = Field(default_factory=list, max_length=50)

    @model_validator(mode='after')
    def unique_stages(self):
        if len({stage.id for stage in self.stages}) != len(self.stages):
            raise ValueError('阶段标识重复')
        return self


class PricingInput(PromotionInput):
    normal_price: PositiveMoney = Field(alias='normalPrice')

    @model_validator(mode='after')
    def validate_gifts(self):
        if any(stage.gift > self.normal_price for stage in self.stages):
            raise ValueError('新人礼金不能超过常规售价')
        return self


@dataclass(frozen=True)
class Promotion:
    status: str
    discount: Decimal | None
    stages: list
    version: int = 0
    updated_at: int | None = None


def _amount(value):
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), '.2f')


def listing_price(normal_price, discount_zhe):
    result = (normal_price * 10 / discount_zhe).quantize(CENT, rounding=ROUND_HALF_UP)
    if result > Decimal('9999999999.99'):
        raise DomainError(422, '计算出的上货价过大')
    return result


def normal_price_for_listing(listing, discount):
    return (listing * discount / 10).quantize(CENT, rounding=ROUND_HALF_UP)


def stage_values(stages):
    return [{'id': stage.id, 'name': stage.name, 'gift': _amount(stage.gift)} for stage in stages]


def promotion_terms(discount, stages):
    # Old SKU plans generated their stage IDs independently.
    return discount, tuple((item['name'], Decimal(item['gift'])) for item in stages)


def read_promotion(session, candidate_id, capture_version, *, legacy_plans=None):
    shared = session.get(ProductPricingPlan, candidate_id, populate_existing=True)
    if shared is not None:
        return Promotion('configured', shared.discount_zhe, shared.stages, shared.version, shared.updated_at)
    if legacy_plans is None:
        legacy_plans = session.scalars(select(SkuPricingPlan).where(
            SkuPricingPlan.candidate_id == candidate_id,
            SkuPricingPlan.capture_sha256 == capture_version).order_by(SkuPricingPlan.sku_id)).all()
    if not legacy_plans:
        return Promotion('not_configured', None, [])
    first = legacy_plans[0]
    terms = promotion_terms(first.discount_zhe, first.stages)
    if any(promotion_terms(plan.discount_zhe, plan.stages) != terms for plan in legacy_plans[1:]):
        return Promotion('needs_review', None, [])
    return Promotion('legacy', first.discount_zhe, first.stages)


def write_promotion(session, candidate_id, discount, stages, now):
    shared = session.get(ProductPricingPlan, candidate_id)
    if shared is None:
        shared = ProductPricingPlan(candidate_id=candidate_id, version=0)
        session.add(shared)
    shared.discount_zhe, shared.stages = discount, stages
    shared.version += 1
    shared.updated_at = now


def _require_read(principal):
    if not principal.has('candidate.read') or not principal.has('collection.read'):
        raise DomainError(403, '需要候选商品和采集结果读取权限')


def _capture_sku(session, candidate, sku_id):
    capture = session.get(CapturedProduct, candidate.id)
    if not capture:
        raise DomainError(404, '没有采集资料')
    payload = with_merchant_codes(candidate, capture.payload, session)
    matches = [row for row in payload.get('skus', []) if isinstance(row, dict) and row.get('skuId') == sku_id]
    if len(matches) != 1 or not matches[0].get('merchantCode'):
        raise DomainError(404, '商品 SKU 不存在或没有编码')
    return capture, matches[0]


def selected_goods_cost(selected):
    if selected and selected.unit_price is not None:
        return selected.unit_price * selected.quantity
    return None


def selected_cost(selected):
    goods_cost = selected_goods_cost(selected)
    if goods_cost is not None and selected.shipping is not None:
        return goods_cost + selected.shipping
    return None


def _render(session, candidate, capture, sku, row):
    promo = read_promotion(session, candidate.id, capture.payload_sha256)
    if row is None:
        return {'status': 'not_configured', 'candidateId': candidate.id, 'skuId': sku['skuId'],
                'merchantCode': sku['merchantCode'], 'captureVersion': capture.payload_sha256, 'version': 0,
                'promotionVersion': promo.version, 'promotionStatus': promo.status}
    stale = row.capture_sha256 != capture.payload_sha256 or row.merchant_code != sku['merchantCode']
    result = {'status': 'stale' if stale else 'configured', 'candidateId': candidate.id, 'skuId': sku['skuId'],
              'merchantCode': sku['merchantCode'], 'captureVersion': row.capture_sha256, 'version': row.version,
              'normalPrice': _amount(row.normal_price), 'listingPrice': _amount(row.listing_price),
              'promotionVersion': promo.version, 'promotionStatus': promo.status, 'updatedAt': row.updated_at}
    if promo.status == 'needs_review' and not stale:
        return {**result, 'status': 'needs_review', 'discountZhe': None, 'supplierCost': None, 'stages': []}
    selected = session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate.id,
        SourceMatch.library_product_id == 'operations:' + candidate.id, SourceMatch.sku_id == sku['skuId'],
        SourceMatch.selected.is_(True)))
    if selected and (selected.ai_info or {}).get('captureVersion') != capture.payload_sha256:
        selected = None
    cost = selected_cost(selected)
    discount, gift_stages = (row.discount_zhe, row.stages) if stale or promo.discount is None else (promo.discount, promo.stages)
    stages = []
    for item in gift_stages:
        gift = Decimal(item['gift'])
        buyer = row.normal_price - gift
        gross = buyer - cost if cost is not None else None
        rate = gross * 100 / buyer if gross is not None and buyer > 0 else None
        stages.append({'id': item['id'], 'name': item['name'], 'gift': _amount(gift),
                       'buyerPrice': _amount(buyer), 'grossProfit': _amount(gross) if gross is not None else None,
                       'grossMarginPercent': _amount(rate) if rate is not None else None})
    return {**result, 'discountZhe': _amount(discount), 'supplierCost': _amount(cost) if cost is not None else None,
            'stages': stages}


def read(svc, principal, candidate_id, sku_id):
    _require_read(principal)
    candidate = svc.candidate(principal, candidate_id)
    capture, sku = _capture_sku(svc.session, candidate, sku_id)
    plan = svc.session.get(SkuPricingPlan, (candidate_id, sku_id), populate_existing=True)
    return _render(svc.session, candidate, capture, sku, plan)


def save(svc, principal, candidate_id, sku_id, body):
    _require_read(principal)
    candidate = svc.candidate(principal, candidate_id, lock=True)
    capture, sku = _capture_sku(svc.session, candidate, sku_id)
    if capture.payload_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请刷新')
    draft = svc.session.get(SourcingDraft, candidate_id)
    if draft is None or draft.capture_sha256 != capture.payload_sha256:
        raise DomainError(409, '请先完成当前商品的货源匹配')
    data = dict(draft.payload)
    rows = [dict(item) for item in data.get('skus', [])]
    item = next((item for item in rows if item.get('skuId') == sku_id), None)
    if item is None or item.get('status') != 'matched':
        raise DomainError(409, '请先匹配该 SKU 的货源')
    calculated = listing_price(body.normal_price, body.discount_zhe)
    transfer = svc.session.get(SourcingTransfer, candidate_id)
    if transfer is not None:
        if not transfer.product_id:
            raise DomainError(409, '商品正在转入商品库，请稍后再试')
        if item.get('salePrice') is None or Decimal(str(item['salePrice'])) != calculated:
            raise DomainError(409, '商品已转入商品库，上货价不能在此修改')
    current = svc.session.get(SkuPricingPlan, (candidate_id, sku_id))
    if body.expected_version != (current.version if current else 0):
        raise DomainError(409, '定价方案已更新，请刷新后重试')
    if current and (current.capture_sha256 != capture.payload_sha256 or current.merchant_code != sku['merchantCode']):
        raise DomainError(409, '商品 SKU 已变化，请重新确认')
    stages = stage_values(body.stages)
    promo = read_promotion(svc.session, candidate_id, capture.payload_sha256)
    if len(capture.payload.get('skus', [])) > 1 and promo.status != 'not_configured':
        if promo.discount is None or promotion_terms(body.discount_zhe, stages) != promotion_terms(promo.discount, promo.stages):
            raise DomainError(409, '该商品的折扣和新人礼金统一设置，请修改商品定价方案')
        stages = promo.stages
    if transfer is None:
        item['salePrice'] = _amount(calculated)
        data['skus'] = rows
        if data.get('schemaVersion') != 2:
            data['ready'] = all(x.get('status') == 'matched' and x.get('unitPrice') is not None
                                and x.get('salePrice') is not None for x in rows)
        draft.payload, draft.updated_at = data, int(time.time())
    now = int(time.time())
    if current is None:
        current = SkuPricingPlan(candidate_id=candidate_id, sku_id=sku_id, capture_sha256=capture.payload_sha256,
                                 merchant_code=sku['merchantCode'], version=0, updated_at=now)
        svc.session.add(current)
    current.normal_price, current.discount_zhe, current.listing_price = body.normal_price, body.discount_zhe, calculated
    if current.version == 0:
        current.stages = []
    current.version += 1
    current.updated_at = now
    write_promotion(svc.session, candidate_id, body.discount_zhe, stages, now)
    svc.session.flush()
    from app.sourcing.ai_draft import report_ready
    report_ready(svc, principal, candidate_id)
    svc.commit()
    return read(svc, principal, candidate_id, sku_id)


async def _verify_library_sku(settings, product_id, merchant_code, transport=None):
    if not _PRODUCT_ID.fullmatch(product_id):
        raise DomainError(404, '商品库商品标识无效')
    try:
        origin = _safe_origin(settings.product_library_origin)
    except HTTPException:
        raise DomainError(503, '商品库地址未配置') from None
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False, transport=transport,
                headers={'Authorization':'Bearer ' + _token(settings), 'User-Agent':'Operations-Center/1.0'}) as client:
            response = await client.get(origin + '/api/v1/products/' + quote(product_id, safe='') + '/sku-identities')
            if response.status_code != 200:
                raise DomainError(503, '商品库 SKU 身份核验不可用')
            body = response.json()
    except (httpx.HTTPError, OSError, ValueError):
        raise DomainError(503, '商品库 SKU 身份核验不可用') from None
    if not isinstance(body, dict) or body.get('productId') != product_id or not isinstance(body.get('skus'), list):
        raise DomainError(502, '商品库 SKU 身份结果无效')
    if len(body['skus']) > 2000 or not isinstance(body.get('version'), str) or not re.fullmatch(r'[a-f0-9]{64}', body['version']):
        raise DomainError(502, '商品库 SKU 身份结果无效')
    matches = [item for item in body['skus'] if isinstance(item, dict) and item.get('merchantCode') == merchant_code]
    if (len(matches) != 1 or not isinstance(matches[0].get('skuId'), str)
            or not 1 <= len(matches[0]['skuId']) <= 200 or any(ord(char) < 32 for char in matches[0]['skuId'])):
        raise DomainError(409, '商品库中的 SKU 编码已变化或不唯一，请重新核对')
    return matches[0]['skuId'], body['version']


async def read_by_product(svc, principal, product_id, merchant_code, settings, transport=None):
    _require_read(principal)
    query = select(SourcingTransfer, Candidate).join(Candidate, Candidate.id == SourcingTransfer.candidate_id).where(
        SourcingTransfer.product_id == product_id)
    if principal.groups is not None:
        query = query.where(Candidate.group_id.in_(principal.groups))
    matches = svc.session.execute(query).all()
    if not matches:
        raise DomainError(404, '商品库商品未关联运营中心货源')
    if len(matches) != 1:
        raise DomainError(409, '商品库商品关联不唯一')
    candidate = matches[0].Candidate
    capture = svc.session.get(CapturedProduct, candidate.id)
    if not capture:
        raise DomainError(409, '关联商品的采集资料不可用')
    payload = with_merchant_codes(candidate, capture.payload, svc.session)
    skus = [item for item in payload.get('skus', []) if isinstance(item, dict) and item.get('merchantCode') == merchant_code]
    if len(skus) != 1:
        raise DomainError(404 if not skus else 409, '该商品的 SKU 编码不存在或不唯一')
    library_sku_id, library_version = await _verify_library_sku(settings, product_id, merchant_code, transport)
    result = _render(svc.session, candidate, capture, skus[0],
                     svc.session.get(SkuPricingPlan, (candidate.id, skus[0]['skuId'])))
    return {**result, 'productLibraryId': product_id, 'productLibrarySkuId': library_sku_id,
            'productLibraryVersion': library_version}
