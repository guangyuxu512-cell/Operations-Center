"""Correct a transferred product's pricing without changing its transfer receipt."""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import time
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import Field, StrictStr, model_validator

from app import ledger_actions
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.selection.worker_delivery import _safe_origin
from app.sourcing.models import ProductPricingPlan
from app.sourcing.pricing import (CENT, Money, PositiveMoney, _amount, _library_identities, _library_sku_id,
                                  _require_read, correction_for, listing_price, selected_goods_cost)
from app.sourcing.product_library import _PRODUCT_ID, _token
from app.sourcing.product_pricing import _context, _promotion, read


class CorrectionSku(Input):
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    normal_price: PositiveMoney = Field(alias='normalPrice')
    shipping: Money
    expected_goods_cost: Money = Field(alias='expectedGoodsCost')


class CorrectionInput(Input):
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    expected_version: Annotated[int, Field(ge=0, strict=True, alias='expectedVersion')]
    request_id: UUID = Field(alias='requestId')
    skus: Annotated[list[CorrectionSku], Field(min_length=1, max_length=2000)]

    @model_validator(mode='after')
    def unique_skus(self):
        if len({item.sku_id for item in self.skus}) != len(self.skus):
            raise ValueError('SKU 重复')
        return self


def _request_hash(body):
    value = body.model_dump(mode='json', by_alias=True)
    value['skus'] = sorted(value['skus'], key=lambda item: item['skuId'])
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


async def _verified_library_prices(settings, product_id, requested, transport=None):
    if not _PRODUCT_ID.fullmatch(product_id):
        raise DomainError(409, '商品库商品标识无效')
    try:
        origin = _safe_origin(settings.product_library_origin)
    except HTTPException:
        raise DomainError(503, '商品库地址未配置') from None
    url = origin + '/api/v1/products/' + quote(product_id, safe='')
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False, transport=transport,
                headers={'Authorization':'Bearer ' + _token(settings), 'User-Agent':'Operations-Center/1.0'}) as client:
            async def fetch(path):
                response = await client.get(url + path)
                if response.status_code != 200:
                    raise DomainError(503, '商品库价格核验不可用')
                return response.json()
            before = await fetch('/sku-identities')
            product = await fetch('')
            after = await fetch('/sku-identities')
    except (httpx.HTTPError, OSError, ValueError):
        raise DomainError(503, '商品库价格核验不可用') from None
    before, after = _library_identities(before, product_id), _library_identities(after, product_id)
    if before['version'] != after['version']:
        raise DomainError(409, '商品库商品已变化，请重新核对')
    if (not isinstance(product, dict) or not isinstance(product.get('product'), dict) or
            product['product'].get('product_id') != product_id or not isinstance(product.get('skus'), list) or
            len(product['skus']) > 2000):
        raise DomainError(502, '商品库商品或价格结果无效')
    seen = set()
    for code, expected in requested.items():
        sku_id = _library_sku_id(before, code)
        if _library_sku_id(after, code) != sku_id:
            raise DomainError(409, '商品库中的 SKU 身份已变化')
        if sku_id in seen:
            raise DomainError(409, '商品库中的 SKU 身份不唯一')
        seen.add(sku_id)
        rows = [item for item in product['skus'] if isinstance(item, dict) and item.get('sku_id') == sku_id]
        if len(rows) != 1 or isinstance(rows[0].get('current_price'), bool):
            raise DomainError(409, '商品库中的 SKU 价格无法唯一确认')
        try:
            current = Decimal(str(rows[0].get('current_price')))
            if not current.is_finite() or current <= 0 or current != current.quantize(CENT):
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            raise DomainError(409, '商品库中的 SKU 价格无效') from None
        if current != expected + Decimal('1.00'):
            raise DomainError(409, '商品库现价与修正上货价不一致，请重新核对')
    return before['version']


async def correct(svc, principal, candidate_id, body, settings, transport=None):
    _require_read(principal)
    candidate = svc.candidate(principal, candidate_id, lock=True)
    context = _context(svc.session, candidate)
    transfer = context.transfer
    if transfer is None:
        raise DomainError(409, '商品尚未转入商品库')
    if not transfer.product_id:
        raise DomainError(409, '商品正在转入商品库，请稍后再试')
    if (context.capture.payload_sha256 != body.capture_version or transfer.capture_sha256 != body.capture_version or
            context.draft is None or context.draft.capture_sha256 != body.capture_version):
        raise DomainError(409, '采集资料已变化，请重新核对')
    promo = _promotion(svc, candidate, context)
    shared = svc.session.get(ProductPricingPlan, candidate_id)
    if shared is None or promo.status != 'configured' or promo.discount is None:
        raise DomainError(409, '商品定价方案尚未确认')
    digest = _request_hash(body)
    request_id = str(body.request_id)
    for match in context.matches.values():
        marker = match.ai_info.get('pricingCorrection') if isinstance(match.ai_info, dict) else None
        if isinstance(marker, dict) and marker.get('requestId') == request_id and marker.get('requestHash') != digest:
            raise DomainError(409, '修正请求标识已用于其他内容')
    entries, prices = [], {}
    for item in body.skus:
        if item.sku_id not in context.skus or not context.matched(item.sku_id):
            raise DomainError(409, 'SKU 货源未匹配或已变化')
        sku, match, plan = context.skus[item.sku_id], context.matches.get(item.sku_id), context.current_plan(item.sku_id)
        code = sku.get('merchantCode')
        if not match or not plan or not code or match.merchant_code != code:
            raise DomainError(409, 'SKU 编码或定价方案已变化')
        if selected_goods_cost(match) != item.expected_goods_cost:
            raise DomainError(409, '货款与审计不一致，请核对规格和数量')
        if any(Decimal(stage['gift']) > item.normal_price for stage in promo.stages):
            raise DomainError(422, '新人礼金不能超过常规售价')
        calculated = listing_price(item.normal_price, promo.discount)
        if code in prices:
            raise DomainError(409, '商品 SKU 编码不唯一')
        prices[code] = calculated
        entries.append((item, code, match, plan, calculated))
    replay = all((marker := correction_for(match, transfer, body.capture_version, code, plan)) is not None
        and marker.get('requestId') == request_id and marker.get('requestHash') == digest
        and marker['shippingAmount'] == item.shipping
        and marker['normalAmount'] == item.normal_price and marker['listingAmount'] == calculated
        for item, code, match, plan, calculated in entries)
    if promo.version != body.expected_version and not replay:
        raise DomainError(409, '商品定价方案已更新，请刷新后重试')
    library_version = await _verified_library_prices(settings, transfer.product_id, prices, transport)
    if not replay:
        now = int(time.time())
        for item, code, match, plan, calculated in entries:
            plan.version += 1
            plan.updated_at = now
            info = dict(match.ai_info or {})
            info['pricingCorrection'] = {'version':1, 'captureVersion':body.capture_version,
                'productLibraryId':transfer.product_id, 'productLibraryVersion':library_version,
                'merchantCode':code, 'normalPrice':_amount(item.normal_price), 'listingPrice':_amount(calculated),
                'discountZhe':_amount(promo.discount), 'planVersion':plan.version, 'shipping':_amount(item.shipping),
                'expectedGoodsCost':_amount(item.expected_goods_cost), 'requestId':request_id,
                'requestHash':digest, 'recordedAt':now}
            match.ai_info = info
        shared.version += 1
        shared.updated_at = now
        ledger_actions.pricing(svc, candidate, now, request_id=request_id)
        svc.commit()
    return {**read(svc, principal, candidate_id), 'correctionRequestId':request_id,
            'productLibraryVersion':library_version, 'replayed':replay}
