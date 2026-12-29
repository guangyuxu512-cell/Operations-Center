"""Delete explicitly selected local SKUs without losing surviving sourcing work."""
from copy import deepcopy
import hashlib
import json
import time
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import Field, StrictStr, field_validator
from sqlalchemy import delete, select

from app.selection.models import CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.models import (SkuDeletionReceipt, SkuPricingPlan, SourceMatch,
                                  SourcingDraft, SourcingJob, SourcingTransfer)
from app.sourcing.sku_codes import with_merchant_codes


class DeleteSkus(Input):
    request_id: UUID = Field(alias='requestId')
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    sku_ids: list[Annotated[StrictStr, Field(min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=2000, alias='skuIds')

    @field_validator('sku_ids')
    @classmethod
    def unique_ids(cls, value):
        if len(value) != len(set(value)):
            raise ValueError('SKU 不能重复')
        return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def delete_skus(svc, principal, candidate_id, body: DeleteSkus):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    candidate = svc.candidate(principal, candidate_id, lock=True)
    request_hash = _digest({'captureVersion':body.capture_version, 'skuIds':sorted(body.sku_ids)})
    receipt = svc.session.get(SkuDeletionReceipt, (candidate_id, str(body.request_id)))
    if receipt:
        if receipt.request_sha256 != request_hash:
            raise DomainError(409, '删除请求编号已用于其他内容')
        return receipt.result
    if svc.session.get(SourcingTransfer, candidate_id) is not None:
        raise DomainError(409, '商品正在转入商品库或已转入，不能删除 SKU')
    capture = svc.session.scalar(select(CapturedProduct).where(
        CapturedProduct.candidate_id == candidate_id).with_for_update())
    if capture is None:
        raise DomainError(404, '该商品还没有采集资料')
    if capture.payload_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请刷新后重试')
    active = svc.session.scalar(select(SourcingJob.id).where(SourcingJob.candidate_id == candidate_id,
        SourcingJob.capture_sha256 == capture.payload_sha256,
        SourcingJob.state.in_(('queued', 'running', 'waiting'))).limit(1))
    if active:
        raise DomainError(409, '货源任务尚未结束，请稍后删除 SKU')
    payload = with_merchant_codes(candidate, deepcopy(capture.payload), svc.session)
    skus = payload.get('skus') if isinstance(payload, dict) else None
    if not isinstance(skus, list):
        raise DomainError(409, '采集规格无效')
    ids = [item.get('skuId') for item in skus if isinstance(item, dict)]
    if len(ids) != len(skus) or any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
        raise DomainError(409, '采集规格标识无效')
    if not set(body.sku_ids).issubset(ids):
        raise DomainError(404, '商品 SKU 不存在')
    removed = set(body.sku_ids)
    payload['skus'] = [item for item in skus if item['skuId'] not in removed]
    old_version, new_version = capture.payload_sha256, _digest(payload)
    if capture.original_payload_sha256 is None:
        capture.original_payload_sha256 = old_version
    capture.payload, capture.payload_sha256 = payload, new_version
    svc.session.execute(delete(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
        SourceMatch.library_product_id == 'operations:' + candidate_id, SourceMatch.sku_id.in_(removed)))
    svc.session.execute(delete(SkuPricingPlan).where(SkuPricingPlan.candidate_id == candidate_id,
                                                       SkuPricingPlan.sku_id.in_(removed)))
    for match in svc.session.scalars(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
            SourceMatch.library_product_id == 'operations:' + candidate_id)).all():
        info = dict(match.ai_info or {})
        if info.get('captureVersion') == old_version:
            info['captureVersion'] = new_version
            match.ai_info = info
    for plan in svc.session.scalars(select(SkuPricingPlan).where(SkuPricingPlan.candidate_id == candidate_id)).all():
        if plan.capture_sha256 == old_version:
            plan.capture_sha256 = new_version
    draft = svc.session.get(SourcingDraft, candidate_id)
    if draft is not None:
        data = deepcopy(draft.payload)
        data['skus'] = [item for item in data.get('skus', []) if item.get('skuId') not in removed]
        if data.get('schemaVersion') not in (2, 3):
            data['ready'] = bool(data['skus']) and all(item.get('status') == 'matched'
                and item.get('unitPrice') is not None and item.get('salePrice') is not None for item in data['skus'])
        draft.payload = data
        if draft.capture_sha256 == old_version:
            draft.capture_sha256 = new_version
        draft.updated_at = int(time.time())
    # Supplier detail is independent of the removed local SKU. Preserve its
    # verified data under the new version without altering prior job receipts.
    for job in svc.session.scalars(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
            SourcingJob.capture_sha256 == old_version, SourcingJob.operation == 'detail',
            SourcingJob.state == 'success')).all():
        svc.session.add(SourcingJob(id=str(uuid4()), candidate_id=candidate_id, capture_sha256=new_version,
            operation='detail', offer_id=job.offer_id, state='success', result=deepcopy(job.result),
            result_sha256=job.result_sha256, attempts=0, created_at=job.created_at, updated_at=job.updated_at))
    svc.session.flush()
    if draft is not None and draft.capture_sha256 == new_version:
        from app.sourcing.ai_draft import report_ready
        report_ready(svc, principal, candidate_id)
        if svc.session.info.get('legacy_candidate_pricing') and data.get('schemaVersion') != 3:
            from app.ledger_actions import pricing
            pricing(svc, candidate, draft.updated_at, start=False)
    result = {'candidateId':candidate_id, 'captureVersion':new_version,
              'deletedSkuIds':body.sku_ids, 'remainingSkuCount':len(payload['skus'])}
    svc.session.add(SkuDeletionReceipt(candidate_id=candidate_id, request_id=str(body.request_id),
        request_sha256=request_hash, result=result, created_at=int(time.time())))
    svc.commit()
    return result
