"""Narrow input contracts for warehouse online/offline operations."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RunInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)

    request_key: UUID = Field(alias='requestKey')
    device_id: UUID = Field(alias='deviceId')
    local_shop_id: str = Field(alias='localShopId', min_length=1, max_length=160)
    platform_shop_id: str = Field(alias='platformShopId', pattern=r'^[0-9]{1,32}$', strict=True)
    # 'delete' is accepted by the schema only so the API can reject it with
    # an explicit not-enabled error instead of a generic validation error.
    operation: Literal['online', 'offline', 'delete']
    product_id: str = Field(alias='productId', pattern=r'^[0-9]{1,32}$', strict=True)


class ReconcileInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    observed_state: Literal['applied', 'not_applied', 'other'] = Field(alias='observedState')
    execution_stopped: Literal[True] = Field(alias='executionStopped')
