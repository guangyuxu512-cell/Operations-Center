"""Accept only task-bound, non-sensitive marketing receipts."""
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.marketing.models import MarketingRun
from app.marketing.schemas import CouponTerms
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


class CouponSummary(Receipt):
    activity_id: ProductId
    name: str
    kind: Literal['discount', 'threshold', 'instant']
    activity_status: int


class CouponList(ListData):
    items: list[CouponSummary]


class CouponDetail(ListData):
    activity_id: ProductId
    coupon: CouponTerms
    activity_status: int
    items: list[ProductId]

    @model_validator(mode='after')
    def coherent_page(self):
        available = max(0, self.total - (self.page - 1) * self.page_size)
        if len(self.items) != min(available, self.page_size) or len(set(self.items)) != len(self.items):
            raise ValueError('inconsistent coupon membership')
        return self


class CouponWrite(AddData):
    coupon: CouponTerms
    requested_product_ids: list[ProductId] = Field(min_length=1)
    added_product_ids: list[ProductId]
    already_product_ids: list[ProductId]


class GiftActivity(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    activity_status: int
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)
    product_count: int = Field(ge=0)


class GiftListData(Receipt):
    items: list[GiftActivity] = Field(max_length=100)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class GiftDetailProduct(Receipt):
    product_id: ProductId
    amount_fen: int = Field(ge=0)
    amount_yuan: int | None = Field(ge=0)

    @model_validator(mode='after')
    def coherent_amount(self):
        if self.amount_yuan != (self.amount_fen // 100 if self.amount_fen % 100 == 0 else None):
            raise ValueError('inconsistent gift amount')
        return self


class GiftDetailData(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    items: list[GiftDetailProduct] = Field(max_length=100)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)

    @model_validator(mode='after')
    def coherent_page(self):
        if len(self.items) > self.page_size or len(self.items) > self.total:
            raise ValueError('inconsistent gift page')
        if len({item.product_id for item in self.items}) != len(self.items):
            raise ValueError('duplicate gift products')
        return self


class GiftAmount(Receipt):
    product_id: ProductId
    amount_yuan: int = Field(ge=1, le=90071992547409)


class GiftAddData(Receipt):
    activity_id: ProductId
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    product_amounts: list[GiftAmount] = Field(min_length=1, max_length=50)
    added_product_ids: list[ProductId] = Field(max_length=50)
    updated_product_ids: list[ProductId] = Field(max_length=50)
    already_product_ids: list[ProductId] = Field(max_length=50)
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)
    preserved_originals: bool

    @model_validator(mode='after')
    def coherent_counts(self):
        requested = set(self.requested_product_ids)
        parts = [self.added_product_ids, self.updated_product_ids, self.already_product_ids]
        grouped = [set(values) for values in parts]
        if (len(requested) != len(self.requested_product_ids)
                or any(len(values) != len(grouped[index]) for index, values in enumerate(parts))
                or sum(map(len, grouped)) != len(set().union(*grouped)) or set().union(*grouped) != requested
                or [item.product_id for item in self.product_amounts] != self.requested_product_ids
                or self.preserved_originals is not True or self.after_count != self.before_count + len(grouped[0])):
            raise ValueError('inconsistent gift receipt')
        return self


class GiftCreateData(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    product_amounts: list[GiftAmount] = Field(min_length=1, max_length=50)
    after_count: int = Field(ge=1)
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)
    renew_switch_on: bool

    @model_validator(mode='after')
    def coherent_counts(self):
        if (len(set(self.requested_product_ids)) != len(self.requested_product_ids)
                or self.after_count != len(self.requested_product_ids)
                or [item.product_id for item in self.product_amounts] != self.requested_product_ids):
            raise ValueError('inconsistent gift create receipt')
        return self


class SingleActivity(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    mode: str = Field(pattern=r'^(fixed_price|amount_off)$')
    activity_status: int
    start_time: int = Field(ge=0)
    end_time: int = Field(ge=0)
    product_count: int = Field(ge=0)
    renew: bool


class SingleListData(Receipt):
    items: list[SingleActivity] = Field(max_length=100)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)


class SingleSkuPrice(Receipt):
    product_id: ProductId
    sku_id: ProductId
    origin_price_fen: int = Field(ge=1)
    activity_price_fen: int = Field(ge=1)
    user_limit: int = Field(ge=0)

    @model_validator(mode='after')
    def price_below_origin(self):
        if self.activity_price_fen >= self.origin_price_fen:
            raise ValueError('inconsistent single-discount price')
        return self


class SingleDetailProduct(Receipt):
    product_id: ProductId
    skus: list[SingleSkuPrice] = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def coherent_skus(self):
        if len({item.sku_id for item in self.skus}) != len(self.skus) \
                or any(item.product_id != self.product_id for item in self.skus):
            raise ValueError('inconsistent single-discount detail')
        return self


class SingleDetailData(Receipt):
    activity_id: ProductId
    name: str = Field(max_length=200)
    mode: str = Field(pattern=r'^(fixed_price|amount_off)$')
    items: list[SingleDetailProduct] = Field(max_length=100)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)

    @model_validator(mode='after')
    def coherent_page(self):
        if len(self.items) > self.page_size or len(self.items) > self.total:
            raise ValueError('inconsistent single-discount page')
        if len({item.product_id for item in self.items}) != len(self.items):
            raise ValueError('duplicate single-discount products')
        return self


class SingleSkuReceipt(Receipt):
    product_id: ProductId
    sku_id: ProductId
    activity_price_fen: int = Field(ge=1)
    # Buyer-price preview recorded by the skill before writing (optional for
    # receipts produced by older skill versions).
    general_final_price_fen: int | None = Field(default=None, ge=0)
    lowest_final_price_fen: int | None = Field(default=None, ge=0)


class SingleAddData(Receipt):
    activity_id: ProductId
    campaign_id: ProductId
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    sku_prices: list[SingleSkuReceipt] = Field(min_length=1, max_length=10000)
    added_product_ids: list[ProductId] = Field(max_length=50)
    updated_product_ids: list[ProductId] = Field(max_length=50)
    already_product_ids: list[ProductId] = Field(max_length=50)
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)
    preserved_originals: bool

    @model_validator(mode='after')
    def coherent_counts(self):
        requested = set(self.requested_product_ids)
        parts = [self.added_product_ids, self.updated_product_ids, self.already_product_ids]
        grouped = [set(values) for values in parts]
        priced = [(item.product_id, item.sku_id) for item in self.sku_prices]
        if (len(requested) != len(self.requested_product_ids)
                or any(len(values) != len(grouped[index]) for index, values in enumerate(parts))
                or sum(map(len, grouped)) != len(set().union(*grouped)) or set().union(*grouped) != requested
                or self.preserved_originals is not True
                or self.after_count != self.before_count + len(grouped[0])
                or len(priced) != len(set(priced)) or {item[0] for item in priced} != requested):
            raise ValueError('inconsistent single-discount receipt')
        return self


class SingleCreateData(Receipt):
    activity_id: ProductId
    campaign_id: ProductId
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    sku_prices: list[SingleSkuReceipt] = Field(min_length=1, max_length=10000)
    after_count: int = Field(ge=1)

    @model_validator(mode='after')
    def coherent_counts(self):
        priced = [(item.product_id, item.sku_id) for item in self.sku_prices]
        if (len(set(self.requested_product_ids)) != len(self.requested_product_ids)
                or self.after_count != len(self.requested_product_ids)
                or len(priced) != len(set(priced))
                or {item[0] for item in priced} != set(self.requested_product_ids)):
            raise ValueError('inconsistent single-discount create receipt')
        return self


class SingleRemoveData(Receipt):
    activity_id: ProductId
    requested_product_ids: list[ProductId] = Field(min_length=1, max_length=50)
    removed_product_ids: list[ProductId] = Field(max_length=50)
    absent_product_ids: list[ProductId] = Field(max_length=50)
    before_count: int = Field(ge=0)
    after_count: int = Field(ge=0)
    preserved_originals: bool

    @model_validator(mode='after')
    def coherent_counts(self):
        requested, removed, absent = map(set, (self.requested_product_ids, self.removed_product_ids,
                                               self.absent_product_ids))
        if (len(requested) != len(self.requested_product_ids) or len(removed) != len(self.removed_product_ids)
                or len(absent) != len(self.absent_product_ids) or removed & absent
                or removed | absent != requested or self.preserved_originals is not True
                or self.after_count != self.before_count - len(removed)):
            raise ValueError('inconsistent single-discount remove receipt')
        return self


# Only failures that the Workstation detects before the write may release the
# activity for a new request. All other write failures require reconciliation.
_BEFORE_WRITE = {'SESSION_INVALID', 'SHOP_MISMATCH', 'SIGNER_UNAVAILABLE', 'PLATFORM_READ_FAILED',
                 'ACTIVITY_CHANGED', 'ACTIVITY_MISMATCH', 'PRODUCT_INELIGIBLE', 'BODY_TOO_LARGE',
                 'PREFLIGHT_REJECTED', 'MARKETING_VALIDATION_FAILED',
                 'ACTIVITY_NOT_FOUND', 'PRICE_GUARDRAIL'}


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
        promotion = run.request.get('promotionType', 'full_discount')
        gift = promotion == 'newcomer_gift'
        single = promotion == 'single_discount'
        coupon = promotion == 'product_coupon'
        detail = (gift or single or coupon) and run.operation == 'list' and run.activity_id is not None
        if coupon:
            model = CouponWrite if run.operation != 'list' else CouponDetail if detail else CouponList
        elif single:
            model = {'list': SingleDetailData if detail else SingleListData, 'add': SingleAddData,
                     'create': SingleCreateData, 'remove': SingleRemoveData}[run.operation]
        elif gift:
            model = (GiftDetailData if detail else GiftListData if run.operation == 'list'
                     else GiftCreateData if run.operation == 'create' else GiftAddData)
        else:
            model = ListData if run.operation == 'list' else AddData
        try:
            parsed = model.model_validate(result['data'])
        except (ValueError, ValidationError, TypeError):
            raise HTTPException(422, '营销结果格式无效') from None
        if coupon and run.operation == 'create':
            if (parsed.requested_product_ids != run.request['productIds'] or parsed.before_count
                    or parsed.already_product_ids or parsed.coupon.model_dump() != run.request['coupon']):
                run.activity_id = parsed.activity_id
                run.state, run.error_code, run.result = 'unknown', 'MARKETING_RESULT_UNKNOWN', None
                run.updated_at = int(time.time())
                return
        elif single and run.operation in ('add', 'create'):
            wanted = run.request['discountProducts']
            ids = [item['productId'] for item in wanted]
            expected = {(item['productId'], sku['skuId']): sku['activityPriceFen']
                        for item in wanted for sku in item['skus']}
            received = {(item.product_id, item.sku_id): item.activity_price_fen for item in parsed.sku_prices}
            if (parsed.requested_product_ids != ids or received != expected
                    or (run.operation == 'add' and parsed.activity_id != run.activity_id)):
                raise HTTPException(422, '营销结果与请求商品不一致')
        elif gift and run.operation == 'create':
            wanted = run.request['giftProducts']
            if (parsed.requested_product_ids != [item['productId'] for item in wanted]
                    or [item.model_dump() for item in parsed.product_amounts] != [
                        {'product_id': item['productId'], 'amount_yuan': item['amountYuan']} for item in wanted]):
                # The activity may already exist on the platform with amounts
                # other than requested: lock for manual reconciliation instead
                # of recording success or releasing the shop for a new create.
                run.activity_id = parsed.activity_id
                run.state, run.error_code, run.result = 'unknown', 'MARKETING_RESULT_UNKNOWN', None
                run.updated_at = int(time.time())
                return
        elif run.operation == 'add':
            wanted = run.request.get('giftProducts', []) if gift else run.request['productIds']
            ids = [item['productId'] for item in wanted] if gift else wanted
            if (parsed.activity_id != run.activity_id or parsed.requested_product_ids != ids
                    or (gift and [item.model_dump() for item in parsed.product_amounts] != [
                        {'product_id': item['productId'], 'amount_yuan': item['amountYuan']} for item in wanted])):
                raise HTTPException(422, '营销结果与请求商品不一致')
        if single and run.operation == 'remove':
            if (parsed.activity_id != run.activity_id
                    or parsed.requested_product_ids != run.request['productIds']):
                raise HTTPException(422, '营销结果与请求商品不一致')
        if detail and parsed.activity_id != run.activity_id:
            raise HTTPException(422, '营销结果与请求活动不一致')
        if run.operation == 'list' and (parsed.page != run.request['page']
                or parsed.page_size != run.request['pageSize'] or len(parsed.items) > parsed.page_size):
            raise HTTPException(422, '营销分页结果与请求不一致')
        if run.operation == 'create':
            run.activity_id = parsed.activity_id
        run.state, run.error_code, run.result = 'succeeded', None, parsed.model_dump(mode='json')
    else:
        if result is not None and (set(result) != {'kind'} or result['kind'] != 'douyin.marketing'):
            raise HTTPException(422, '营销失败结果无效')
        uncertain = run.operation in ('add', 'create', 'remove') and terminal.error_code not in _BEFORE_WRITE
        run.state = 'unknown' if uncertain else 'failed'
        run.error_code = 'MARKETING_RESULT_UNKNOWN' if uncertain else terminal.error_code
        run.result = None
    run.updated_at = int(time.time())
