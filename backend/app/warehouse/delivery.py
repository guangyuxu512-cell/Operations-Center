"""Accept only task-bound, non-sensitive warehouse receipts."""
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.selection.worker_delivery import Terminal
from app.store_products.schemas import _reject_credentials
from app.warehouse.models import WarehouseRun


ProductId = Annotated[str, Field(pattern=r'^[0-9]{1,32}$', strict=True)]


class WarehouseData(BaseModel):
    """Read-back receipt: platform status 0 = on sale, 1 = offline.

    Success is only reported once the product reads back in the target
    state, or was already there before any write (outcome='already').
    """
    model_config = ConfigDict(extra='forbid', strict=True)
    product_id: ProductId
    outcome: Literal['applied', 'already']
    before_status: int = Field(ge=0, le=1)
    after_status: int = Field(ge=0, le=1)


# Only failures that the worker detects before the write may release the
# product for a new request. All other write failures require reconciliation.
_BEFORE_WRITE = {'SESSION_INVALID', 'SHOP_MISMATCH', 'SIGNER_UNAVAILABLE', 'PLATFORM_READ_FAILED',
                 'PRODUCT_NOT_FOUND', 'PRODUCT_INELIGIBLE', 'PREFLIGHT_REJECTED',
                 'VERIFICATION_REQUIRED'}


def apply_warehouse_result(session: Session, device_id: UUID, context: dict, terminal: Terminal) -> None:
    run = session.scalar(select(WarehouseRun).where(WarehouseRun.id == context['correlation_id']).with_for_update())
    if (run is None or run.device_id != str(device_id) or run.local_shop_id != context['local_shop_id']
            or run.platform_shop_id != context['platform_shop_id'] or run.operation != context['operation']
            or run.product_id != context.get('product_id')
            or run.state not in ('queued', 'running', 'unknown')):
        raise HTTPException(409, '仓库任务状态已变化')
    result = terminal.result
    try:
        _reject_credentials(result)
    except (ValueError, RecursionError):
        raise HTTPException(422, '仓库结果包含敏感字段') from None
    if terminal.status == 'success':
        if (not isinstance(result, dict)
                or set(result) != {'kind', 'operation', 'platform_shop_id', 'product_id', 'data'}
                or result['kind'] != 'douyin.merchant_products' or result['operation'] != run.operation
                or result['platform_shop_id'] != run.platform_shop_id
                or result['product_id'] != run.product_id):
            raise HTTPException(422, '仓库结果与任务不一致')
        try:
            parsed = WarehouseData.model_validate(result['data'])
        except (ValueError, ValidationError, TypeError):
            raise HTTPException(422, '仓库结果格式无效') from None
        target = 0 if run.operation == 'online' else 1
        expected_before = target if parsed.outcome == 'already' else 1 - target
        if (parsed.product_id != run.product_id or parsed.after_status != target
                or parsed.before_status != expected_before):
            raise HTTPException(422, '仓库结果与请求商品状态不一致')
        run.state, run.error_code, run.result = 'succeeded', None, parsed.model_dump(mode='json')
    else:
        if result is not None and (set(result) != {'kind'} or result['kind'] != 'douyin.merchant_products'):
            raise HTTPException(422, '仓库失败结果无效')
        uncertain = terminal.error_code not in _BEFORE_WRITE
        run.state = 'unknown' if uncertain else 'failed'
        run.error_code = 'WAREHOUSE_RESULT_UNKNOWN' if uncertain else terminal.error_code
        run.result = None
    run.updated_at = int(time.time())
