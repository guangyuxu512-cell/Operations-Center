"""Narrow input contracts for existing discount and newcomer-gift activities."""
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class GiftProduct(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    product_id: str = Field(alias='productId', pattern=r'^[0-9]{1,32}$', strict=True)
    amount_yuan: int = Field(alias='amountYuan', ge=1, le=90071992547409, strict=True)


class RunInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)

    request_key: UUID = Field(alias='requestKey')
    device_id: UUID = Field(alias='deviceId')
    local_shop_id: str = Field(alias='localShopId', min_length=1, max_length=160)
    platform_shop_id: str = Field(alias='platformShopId', pattern=r'^[0-9]{1,32}$', strict=True)
    operation: Literal['list', 'add']
    promotion_type: Literal['full_discount', 'newcomer_gift'] = Field(default='full_discount', alias='promotionType')
    page: int = Field(default=1, ge=1, le=100, strict=True)
    page_size: int = Field(default=20, alias='pageSize', ge=1, le=100, strict=True)
    activity_id: str | None = Field(default=None, alias='activityId', pattern=r'^[0-9]{1,32}$', strict=True)
    discount: Decimal | None = Field(default=None, ge=Decimal('0.1'), le=Decimal('9.9'), decimal_places=1)
    product_ids: list[Annotated[str, Field(pattern=r'^[0-9]{1,32}$', strict=True)]] = Field(
        default_factory=list, alias='productIds', max_length=50)
    gift_products: list[GiftProduct] = Field(default_factory=list, alias='giftProducts', max_length=50)

    @field_validator('product_ids')
    @classmethod
    def distinct_products(cls, values):
        if len(values) != len(set(values)):
            raise ValueError('商品不能重复')
        return values

    @model_validator(mode='after')
    def operation_fields(self):
        if self.operation == 'list':
            if (self.discount is not None or self.product_ids or self.gift_products
                    or (self.promotion_type == 'full_discount' and self.activity_id is not None)):
                raise ValueError('查询活动不接受添加商品参数')
        else:
            if self.promotion_type == 'full_discount':
                if self.activity_id is None or self.discount is None or not self.product_ids or self.gift_products:
                    raise ValueError('添加商品需要活动、折扣及商品')
            elif (self.activity_id is None or self.discount is not None or self.product_ids or not self.gift_products
                  or len({item.product_id for item in self.gift_products}) != len(self.gift_products)):
                raise ValueError('新人礼金需要活动、商品和整数元金额，商品不能重复')
            if self.page != 1 or self.page_size != 20:
                raise ValueError('添加商品不接受分页参数')
        return self


class ReconcileInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    observed_state: Literal['applied', 'not_applied', 'other'] = Field(alias='observedState')
    execution_stopped: Literal[True] = Field(alias='executionStopped')
