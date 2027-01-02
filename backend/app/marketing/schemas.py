"""Narrow input contracts for existing discount, newcomer-gift and single-discount activities."""
import math
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


Positive = Annotated[int, Field(strict=True, gt=0)]


class CouponTerms(BaseModel):
    """Only the business terms of an ordinary, specified-product coupon."""
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)

    name: str = Field(min_length=1)
    kind: Literal['discount', 'threshold', 'instant']
    discountTenths: int | None = Field(default=None, ge=1, le=99)
    thresholdFen: Positive | None = None
    creditFen: Positive | None = None
    claimStart: Positive
    claimEnd: Positive
    useStart: Positive | None = None
    useEnd: Positive | None = None
    validPeriod: Positive | None = None
    totalAmount: Positive | None
    maxApplyTimes: Positive | None
    renewSwitchOn: bool = False

    @model_validator(mode='after')
    def consistent(self):
        supplied = (self.discountTenths is not None, self.thresholdFen is not None, self.creditFen is not None)
        if supplied != (self.kind == 'discount', self.kind == 'threshold', self.kind != 'discount'):
            raise ValueError('折扣券填折扣，满减券填门槛和减免，立减券只填减免')
        if self.claimStart >= self.claimEnd:
            raise ValueError('请核对领券时间')
        if self.validPeriod is None:
            if not self.useStart or not self.useEnd or self.useStart >= self.useEnd:
                raise ValueError('请核对用券时间')
        elif self.useStart is not None or self.useEnd is not None:
            raise ValueError('相对有效期与指定用券时间不能混用')
        return self


class GiftProduct(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    product_id: str = Field(alias='productId', pattern=r'^[0-9]{1,32}$', strict=True)
    amount_yuan: int = Field(alias='amountYuan', ge=1, le=90071992547409, strict=True)


class SkuPrice(BaseModel):
    """One merchant-coded SKU with its listing price and target activity price, in fen."""
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    sku_id: str = Field(alias='skuId', pattern=r'^[0-9]{1,32}$', strict=True)
    listing_price_fen: int = Field(alias='listingPriceFen', ge=2, le=9007199254740991, strict=True)
    activity_price_fen: int = Field(alias='activityPriceFen', ge=1, le=9007199254740991, strict=True)

    @model_validator(mode='after')
    def discount_meets_platform_floor(self):
        # Ordinary price-cut promotions require at least 99折 and at least ¥1 off.
        cut = self.listing_price_fen - self.activity_price_fen
        if cut < max(100, math.ceil(self.listing_price_fen / 100)):
            raise ValueError('直降额须至少1元且达到99折')
        return self


class DiscountProduct(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    product_id: str = Field(alias='productId', pattern=r'^[0-9]{1,32}$', strict=True)
    skus: list[SkuPrice] = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def distinct_skus(self):
        if len({item.sku_id for item in self.skus}) != len(self.skus):
            raise ValueError('SKU不能重复')
        return self


class RunInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)

    request_key: UUID = Field(alias='requestKey')
    device_id: UUID = Field(alias='deviceId')
    local_shop_id: str = Field(alias='localShopId', min_length=1, max_length=160)
    platform_shop_id: str = Field(alias='platformShopId', pattern=r'^[0-9]{1,32}$', strict=True)
    operation: Literal['list', 'add', 'create', 'remove']
    promotion_type: Literal['full_discount', 'newcomer_gift', 'single_discount', 'product_coupon'] = Field(
        default='full_discount', alias='promotionType')
    page: int = Field(default=1, ge=1, le=100, strict=True)
    page_size: int = Field(default=20, alias='pageSize', ge=1, le=100, strict=True)
    activity_id: str | None = Field(default=None, alias='activityId', pattern=r'^[0-9]{1,32}$', strict=True)
    discount: Decimal | None = Field(default=None, ge=Decimal('0.1'), le=Decimal('9.9'), decimal_places=1)
    coupon: CouponTerms | None = None
    product_ids: list[Annotated[str, Field(pattern=r'^[0-9]{1,32}$', strict=True)]] = Field(
        default_factory=list, alias='productIds')
    gift_products: list[GiftProduct] = Field(default_factory=list, alias='giftProducts', max_length=50)
    discount_products: list[DiscountProduct] = Field(default_factory=list, alias='discountProducts', max_length=50)
    title: str | None = Field(default=None, min_length=1, max_length=25)
    # None means "not supplied": single-discount create defaults to 365 days,
    # newcomer-gift create to 90. Explicit values are range-checked per type.
    duration_days: int | None = Field(default=None, alias='durationDays', ge=1, le=365, strict=True)
    renew_switch_on: bool = Field(default=False, alias='renewSwitchOn', strict=True)

    @field_validator('product_ids')
    @classmethod
    def distinct_products(cls, values):
        if len(values) != len(set(values)):
            raise ValueError('商品不能重复')
        return values

    @model_validator(mode='after')
    def operation_fields(self):
        if self.promotion_type == 'product_coupon':
            if (self.gift_products or self.discount_products or self.discount is not None
                    or self.renew_switch_on or self.duration_days is not None or self.title is not None):
                raise ValueError('商品券只接受商品券参数')
            if self.operation == 'list':
                if self.coupon or self.product_ids:
                    raise ValueError('查询商品券不接受写入参数')
            elif self.operation == 'create':
                if not self.coupon or not self.product_ids or self.activity_id:
                    raise ValueError('新建商品券需要券规则和商品')
            elif self.operation != 'add' or not self.product_ids or not self.activity_id or self.coupon:
                raise ValueError('追加只需券编号和商品，沿用原券规则')
            return self
        if self.coupon is not None or len(self.product_ids) > 50:
            raise ValueError('请核对活动参数')
        if self.promotion_type == 'single_discount':
            self._single_discount_fields()
        elif self.promotion_type == 'newcomer_gift' and self.operation == 'create':
            self._gift_create_fields()
        elif self.operation in ('create', 'remove'):
            raise ValueError('该优惠类型不支持新建或移除操作')
        elif self.operation == 'list':
            if (self.discount is not None or self.product_ids or self.gift_products or self.discount_products
                    or self.title is not None or self.duration_days not in (None, 365) or self.renew_switch_on
                    or (self.promotion_type == 'full_discount' and self.activity_id is not None)):
                raise ValueError('查询活动不接受添加商品参数')
            self.duration_days = None
        else:
            if self.promotion_type == 'full_discount':
                if self.activity_id is None or self.discount is None or not self.product_ids or self.gift_products:
                    raise ValueError('添加商品需要活动、折扣及商品')
            elif (self.activity_id is None or self.discount is not None or self.product_ids or not self.gift_products
                  or len({item.product_id for item in self.gift_products}) != len(self.gift_products)):
                raise ValueError('新人礼金需要活动、商品和整数元金额，商品不能重复')
            if self.discount_products or self.title is not None or self.duration_days not in (None, 365) \
                    or self.renew_switch_on:
                raise ValueError('该优惠类型不接受普通降价参数')
            if self.page != 1 or self.page_size != 20:
                raise ValueError('添加商品不接受分页参数')
            self.duration_days = None
        return self

    def _gift_create_fields(self):
        if (self.activity_id is not None or self.discount is not None or self.product_ids
                or self.discount_products or self.title is None or not self.gift_products
                or len({item.product_id for item in self.gift_products}) != len(self.gift_products)):
            raise ValueError('创建新人礼金活动需要名称及商品整数元金额，商品不能重复')
        if self.page != 1 or self.page_size != 20:
            raise ValueError('写操作不接受分页参数')
        if self.duration_days is None:
            self.duration_days = 90
        elif self.duration_days > 180:
            raise ValueError('新人礼金活动时长须为1–180天')

    def _single_discount_fields(self):
        if self.discount is not None or self.gift_products or self.renew_switch_on:
            raise ValueError('普通降价促销不接受折扣或礼金参数')
        if self.operation == 'list':
            if self.discount_products or self.product_ids or self.title is not None \
                    or self.duration_days not in (None, 365):
                raise ValueError('查询活动不接受添加商品参数')
            self.duration_days = 365
            return
        if self.page != 1 or self.page_size != 20:
            raise ValueError('写操作不接受分页参数')
        if self.operation == 'create':
            if self.activity_id is not None or not self.discount_products or self.product_ids or self.title is None:
                raise ValueError('创建活动需要名称及带SKU价格的商品')
            if self.duration_days is None:
                self.duration_days = 365
        elif self.operation == 'add':
            if self.activity_id is None or not self.discount_products or self.product_ids or self.title is not None \
                    or self.duration_days not in (None, 365):
                raise ValueError('添加商品需要活动及带SKU价格的商品')
            self.duration_days = 365
        else:  # remove
            if self.activity_id is None or not self.product_ids or self.discount_products \
                    or self.title is not None or self.duration_days not in (None, 365):
                raise ValueError('移除商品需要活动及商品')
            self.duration_days = 365
        if len({item.product_id for item in self.discount_products}) != len(self.discount_products):
            raise ValueError('商品不能重复')


class ReconcileInput(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True)
    observed_state: Literal['applied', 'not_applied', 'other'] = Field(alias='observedState')
    execution_stopped: Literal[True] = Field(alias='executionStopped')
