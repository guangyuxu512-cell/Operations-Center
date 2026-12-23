"""Fill missing Douyin capture fields from an already collected result."""
import time
from typing import Annotated

from pydantic import Field, StrictStr, field_validator, model_validator
from sqlalchemy import select

from app.selection.capture_completeness import missing_in, repair_blocker
from app.selection.models import (CandidateTerminal, CaptureCorrection, CapturedProduct, NativeCaptureImages,
                                  NativeCollectionJob)
from app.selection.native_collector import capture_digest, fill_capture_fields, set_report_result
from app.selection.native_schemas import Input, image_url
from app.selection.service import DomainError
from app.sourcing.models import ProductPricingPlan


class CorrectionInput(Input):
    product_id: Annotated[StrictStr, Field(alias='productId', pattern=r'^[0-9]{5,30}$')]
    source: Annotated[StrictStr, Field(min_length=1, max_length=64, pattern=r'^[\w .-]+$')]
    captured_at: int = Field(alias='capturedAt', strict=True, gt=0)
    title: Annotated[StrictStr, Field(min_length=1, max_length=1000, pattern=r'^[^\x00]+$')] | None = None
    main_images: list[StrictStr] | None = Field(default=None, alias='mainImages', min_length=1, max_length=200)

    @field_validator('main_images')
    @classmethod
    def validate_images(cls, values):
        if values is None:
            raise ValueError('主图不能为空')
        return [image_url(value) for value in values]

    @model_validator(mode='after')
    def valid_patch(self):
        if self.captured_at > int(time.time()) + 300:
            raise ValueError('采集时间应为实际采集时的 Unix 秒')
        if self.title is None and ('title' in self.model_fields_set or self.main_images is None):
            raise ValueError('请仅提供需要补齐的非空标题或主图')
        return self


def correct(service, principal, candidate_id, body):
    if not principal.has('collection.read'):
        raise DomainError(403, '补齐已有资料需要采集结果读取权限')
    candidate = service.candidate(principal, candidate_id, lock=True)
    session = service.session
    job = session.scalar(select(NativeCollectionJob).where(
        NativeCollectionJob.candidate_id == candidate_id).with_for_update())
    row = session.get(CapturedProduct, candidate_id, with_for_update=True)
    if row is None or job is None:
        raise DomainError(404, '没有可补齐的原生采集资料')
    if (candidate.platform != 'douyin' or row.submission_id != job.id or
            candidate.product_id != body.product_id or row.payload.get('productId') != body.product_id):
        raise DomainError(409, '抖音商品编号或采集记录不一致')

    data = body.model_dump(by_alias=True, exclude_none=True)
    patch = {k: data[k] for k in ('title', 'mainImages') if k in data}
    digest = capture_digest(data)
    receipt = session.get(CaptureCorrection, (candidate_id, digest))
    replayed = receipt is not None
    if not replayed:
        if (job.state != 'completed' or job.item_status not in ('saved', 'failed', 'skipped')
                or session.scalar(select(NativeCaptureImages.task_id).where(NativeCaptureImages.job_id == job.id))):
            raise DomainError(409, '采集或图片处理尚未结束')
        if candidate.source_status == 'rejected' or session.get(CandidateTerminal, ('douyin', body.product_id)):
            raise DomainError(409, '候选商品已终止处理')
        blocked = repair_blocker(session, candidate_id)
        if blocked or session.get(ProductPricingPlan, candidate_id):
            raise DomainError(409, blocked or '已有商品定价，不能补齐')
        # A blank first entry must never authorize replacing later images.
        if not patch.keys() <= set(missing_in(row.payload)) or ('mainImages' in patch and row.payload.get('mainImages')):
            raise DomainError(409, '不能覆盖已有标题或主图')
        now = int(time.time())
        before = row.payload_sha256
        previous = {k: row.payload.get(k) for k in patch}
        fill_capture_fields(row, patch)
        complete = not missing_in(row.payload)
        if complete:
            set_report_result(session, candidate, job, 'saved', now, message='已补齐标题和主图', repair=True)
        receipt = CaptureCorrection(candidate_id=candidate_id, product_id=body.product_id,
            request_sha256=digest, actor_id=principal.token_id or 'admin', source=body.source,
            captured_at=body.captured_at, recorded_at=now, previous_fields=previous,
            before_sha256=before, after_sha256=row.payload_sha256)
        session.add(receipt)
        session.flush()
        session.refresh(row)
        session.refresh(receipt)
        if complete:
            from app.selection.collection_ledger import track
            track(session, candidate, job)

    if any(row.payload.get(k) != v for k, v in patch.items()):
        raise DomainError(409, '补齐字段回读不一致，请重新核对')
    result = {'candidateId': candidate_id, 'productId': row.payload['productId'],
              'captureVersion': row.payload_sha256, 'title': row.payload.get('title'),
              'mainImages': row.payload.get('mainImages') or [], 'missingFields': missing_in(row.payload),
              'filledFields': list(receipt.previous_fields), 'recordedAt': receipt.recorded_at, 'replayed': replayed}
    if not replayed:
        service.commit()
    return result
