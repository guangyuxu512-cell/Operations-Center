"""Explicit AI decisions over an operations capture; no model credentials here."""
import re
import time
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, StrictStr, field_validator, model_validator
from sqlalchemy import select

from app.selection.models import CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.models import SourcingDraft, SourcingJob, SourcingTransfer


Money = Annotated[Decimal, Field(gt=0, le=9999999999, max_digits=12, decimal_places=2)]
OptionalCost = Annotated[Decimal, Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)]


class SkuDecision(Input):
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    status: Literal['matched', 'uncertain', 'not_found']
    supplier_sku_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=200, alias='supplierSkuId')]
    supplier_spec: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=300, alias='supplierSpec')]
    unit_price: OptionalCost | None = Field(default=None, alias='unitPrice')
    shipping: OptionalCost | None = None
    sale_price: Money | None = Field(default=None, alias='salePrice')
    reason: Annotated[StrictStr, Field(default='', max_length=500)]

    @model_validator(mode='after')
    def complete_match(self):
        if self.status == 'matched' and (not self.supplier_sku_id or not self.supplier_spec):
            raise ValueError('匹配成功需要提供对应的货源规格')
        if self.status != 'matched' and (self.supplier_sku_id or self.supplier_spec or self.sale_price is not None):
            raise ValueError('未确认的规格不能填写匹配或销售价格')
        return self


class DraftInput(Input):
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    offer_url: Annotated[StrictStr, Field(min_length=1, max_length=512, alias='offerUrl')]
    skus: list[SkuDecision] = Field(min_length=1, max_length=2000)

    @field_validator('offer_url')
    @classmethod
    def canonical_offer_url(cls, value):
        try:
            parsed = urlsplit(value)
            if (parsed.scheme != 'https' or parsed.hostname != 'detail.1688.com' or parsed.port not in (None, 443)
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or re.fullmatch(r'/offer/\d{5,30}\.html', parsed.path) is None):
                raise ValueError('货源链接无效')
        except ValueError:
            raise ValueError('货源链接无效') from None
        return value


def read(svc, principal, candidate_id):
    svc.candidate(principal, candidate_id)
    row = svc.session.get(SourcingDraft, candidate_id)
    if row is None:
        return None
    capture = svc.session.get(CapturedProduct, candidate_id)
    return {'captureVersion': row.capture_sha256, 'stale': capture is None or capture.payload_sha256 != row.capture_sha256,
            'updatedAt': row.updated_at, **row.payload}


def save(svc, principal, candidate_id, body: DraftInput):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    svc.candidate(principal, candidate_id, lock=True)
    if svc.session.get(SourcingTransfer, candidate_id) is not None:
        raise DomainError(409, '商品正在转入商品库或已转入，不能修改本次匹配结果')
    capture = svc.session.scalar(select(CapturedProduct).where(CapturedProduct.candidate_id == candidate_id).with_for_update())
    if capture is None:
        raise DomainError(409, '请先采集商品到运营中心')
    if capture.payload_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请重新匹配')
    original = capture.payload.get('skus') if isinstance(capture.payload, dict) else None
    if not isinstance(original, list):
        raise DomainError(409, '采集规格无效')
    sku_ids = [item.get('skuId') for item in original if isinstance(item, dict)]
    submitted = [item.sku_id for item in body.skus]
    if (len(sku_ids) != len(original) or any(not isinstance(item, str) or not item for item in sku_ids)
            or len(set(sku_ids)) != len(sku_ids) or len(set(submitted)) != len(submitted)
            or set(sku_ids) != set(submitted)):
        raise DomainError(409, '结果必须对应采集商品的全部 SKU')
    original_skus = {item['skuId']:item for item in original}
    offer_id = re.fullmatch(r'/offer/(\d{5,30})\.html', urlsplit(body.offer_url).path).group(1)
    details = svc.session.scalars(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
        SourcingJob.capture_sha256 == body.capture_version, SourcingJob.operation == 'detail',
        SourcingJob.offer_id == offer_id, SourcingJob.state == 'success')
        .order_by(SourcingJob.updated_at.desc())).all()
    if not details:
        raise DomainError(409, '请先读取该货源的规格详情')
    detail = details[0].result or {}
    if detail.get('onePiece') is False or detail.get('douyinWaybill') is False:
        raise DomainError(409, '该货源不满足一件代发或抖音面单条件')
    source_skus = {item.get('skuId'): item for item in detail.get('skus', [])}
    for item in body.skus:
        if item.status != 'matched':
            continue
        source = source_skus.get(item.supplier_sku_id)
        if source is None:
            raise DomainError(409, '匹配的货源 SKU 不在已读取的详情中')
        captured_sku = original_skus[item.sku_id]
        has_image = captured_sku.get('image') or any(spec.get('image') for spec in captured_sku.get('specs', []) if isinstance(spec, dict))
        if not has_image or not source.get('imageUrl'):
            raise DomainError(409, 'SKU 图片不足，不能确认匹配')
        if source.get('stock') == 0:
            raise DomainError(409, '匹配的货源 SKU 当前无库存')
        if source.get('spec') != item.supplier_spec:
            raise DomainError(409, '货源规格名称与已读取的 SKU 不一致')
        if item.unit_price is not None and (detail.get('priceSource') != 'dropship_selector'
                or source.get('unitPrice') is None or Decimal(str(source['unitPrice'])) != item.unit_price):
            raise DomainError(409, '货源单价与代发规格结果不一致')
    payload = {'offerUrl': body.offer_url, 'skus': [sku.model_dump(mode='json', by_alias=True) for sku in body.skus]}
    payload['ready'] = all(item.status == 'matched' and item.unit_price is not None
                           and item.sale_price is not None for item in body.skus)
    row = svc.session.get(SourcingDraft, candidate_id)
    if row is None:
        row = SourcingDraft(candidate_id=candidate_id, capture_sha256=body.capture_version,
                            payload=payload, updated_at=int(time.time()))
        svc.session.add(row)
    else:
        row.capture_sha256, row.payload, row.updated_at = body.capture_version, payload, int(time.time())
    svc.commit()
    return read(svc, principal, candidate_id)
