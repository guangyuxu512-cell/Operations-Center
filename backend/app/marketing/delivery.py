"""Accept only task-bound, non-sensitive marketing receipts."""
import time
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.marketing.models import MarketingRun
from app.selection.worker_delivery import Terminal


ProductId = Annotated[str, Field(pattern=r'^[0-9]{1,32}$', strict=True)]


class Receipt(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Activity(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    discount_tenths: int | None = Field(ge=1, le=99)
    product_count: int | None = Field(default=None, ge=0)
    activity_status: int
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)


class ListData(Receipt):
    items: list[Activity] = Field(max_length=100)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class AddData(Receipt):
    activity_id: ProductId
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    added_product_ids: list[ProductId] = Field(max_length=50)
    already_product_ids: list[ProductId] = Field(max_length=50)
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)
    preserved_originals: bool

    @model_validator(mode='after')
    def coherent_counts(self):
        requested, added, already = map(set, (self.requested_product_ids, self.added_product_ids,
                                              self.already_product_ids))
        if (len(requested) != len(self.requested_product_ids) or len(added) != len(self.added_product_ids)
                or len(already) != len(self.already_product_ids) or added & already
                or added | already != requested or self.preserved_originals is not True
                or self.after_count != self.before_count + len(added)):
            raise ValueError('inconsistent marketing receipt')
        return self


# Only failures that the Workstation detects before the write may release the
# activity for a new request. All other write failures require reconciliation.
_BEFORE_WRITE = {'SESSION_INVALID', 'SHOP_MISMATCH', 'SIGNER_UNAVAILABLE', 'PLATFORM_READ_FAILED',
                 'ACTIVITY_CHANGED', 'ACTIVITY_MISMATCH', 'PRODUCT_INELIGIBLE', 'BODY_TOO_LARGE',
                 'PREFLIGHT_REJECTED', 'MARKETING_VALIDATION_FAILED'}


def apply_marketing_result(session: Session, device_id: UUID, context: dict, terminal: Terminal) -> None:
    run = session.scalar(select(MarketingRun).where(MarketingRun.id == context['correlation_id']).with_for_update())
    if (run is None or run.device_id != str(device_id) or run.local_shop_id != context['local_shop_id']
            or run.platform_shop_id != context['platform_shop_id'] or run.operation != context['operation']
            or run.state not in ('queued', 'running', 'unknown')):
        raise HTTPException(409, '营销任务状态已变化')
    result = terminal.result
    if terminal.status == 'success':
        if (not isinstance(result, dict) or set(result) != {'kind', 'operation', 'platform_shop_id', 'data'}
                or result['kind'] != 'douyin.marketing' or result['operation'] != run.operation
                or result['platform_shop_id'] != run.platform_shop_id):
            raise HTTPException(422, '营销结果与任务不一致')
        try:
            parsed = (ListData if run.operation == 'list' else AddData).model_validate(result['data'])
        except (ValueError, ValidationError, TypeError):
            raise HTTPException(422, '营销结果格式无效') from None
        if run.operation == 'add' and (parsed.activity_id != run.activity_id
                or parsed.requested_product_ids != run.request['productIds']):
            raise HTTPException(422, '营销结果与请求商品不一致')
        if run.operation == 'list' and (parsed.page != run.request['page']
                or parsed.page_size != run.request['pageSize'] or len(parsed.items) > parsed.page_size):
            raise HTTPException(422, '营销分页结果与请求不一致')
        run.state, run.error_code, run.result = 'succeeded', None, parsed.model_dump(mode='json')
    else:
        if result is not None and (set(result) != {'kind'} or result['kind'] != 'douyin.marketing'):
            raise HTTPException(422, '营销失败结果无效')
        uncertain = run.operation == 'add' and terminal.error_code not in _BEFORE_WRITE
        run.state = 'unknown' if uncertain else 'failed'
        run.error_code = 'MARKETING_RESULT_UNKNOWN' if uncertain else terminal.error_code
        run.result = None
    run.updated_at = int(time.time())
