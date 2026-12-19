from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class LedgerBinding(Input):
    ledger_rule: str | None = Field(None, alias='ledgerRule', max_length=48)
    ledger_window: int | None = Field(None, alias='ledgerWindow', strict=True, ge=1, le=2147483647)


class GroupCreate(LedgerBinding):
    name: str = Field(min_length=1, max_length=100)
    purpose: Literal["sourcing", "ready", "custom"] = "custom"


class GroupRename(Input):
    name: str = Field(min_length=1, max_length=100)


class CandidateCreate(Input):
    platform: Literal["douyin"] = "douyin"
    product_id: Annotated[StrictStr, Field(pattern=r"^[0-9]{1,32}$", alias="productId")]
    category_path: list[str] = Field(default_factory=list, max_length=12, alias="categoryPath")
    group_id: UUID | None = Field(default=None, alias="groupId")
    selection_run_id: UUID | None = Field(default=None, alias="selectionRunId")

    @field_validator("category_path")
    @classmethod
    def validate_path(cls, value):
        if any(not part.strip() or len(part) > 100 for part in value):
            raise ValueError("类目路径无效")
        return [part.strip() for part in value]


class CandidateMove(Input):
    group_id: UUID = Field(alias="groupId")


class CollectionOptions(Input):
    browser_id: Annotated[StrictStr | None, Field(default=None, pattern=r'^[a-f0-9]{32}$', alias='browserId')]
    group_id: UUID | None = Field(default=None, alias='groupId')
    retry: bool = Field(default=False, strict=True)


class CandidateSelection(Input):
    selection_run_id: UUID = Field(alias="selectionRunId")


class SourceDecision(Input):
    status: Literal["pending", "approved", "rejected"]
    reference: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def approved_needs_reference(self):
        if self.status == "approved" and not self.reference:
            raise ValueError("确认货源时需要货源标识或链接")
        return self


class StrategyConditions(Input):
    platform_shop_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=160, alias="platformShopId")]
    channel: Literal["short-video", "baiying"] = "short-video"
    period: Literal["realtime", "1d", "7d", "30d"] = "7d"
    industry_id: Annotated[StrictStr, Field(pattern=r"^[0-9]{1,32}$", alias="industryId")]
    category_ids: list[Annotated[StrictStr, Field(pattern=r"^[0-9]{1,32}$")]] = Field(
        min_length=1, max_length=3, alias="categoryIds"
    )
    brand: Literal["all", "known", "unknown"] = "all"
    price_mode: Literal["all", "custom"] = Field(default="all", alias="priceMode")
    price_above: str | None = Field(default=None, pattern=r"^\d{1,10}(\.\d{1,2})?$", alias="priceAbove")
    price_below: str | None = Field(default=None, pattern=r"^\d{1,10}(\.\d{1,2})?$", alias="priceBelow")
    first_listed_only: bool = Field(default=False, alias="firstListedOnly", strict=True)
    rank_from: int = Field(default=1, ge=1, le=200, alias="rankFrom", strict=True)
    rank_to: int = Field(default=10, ge=1, le=200, alias="rankTo", strict=True)
    bad_comment_rate_max: Decimal | None = Field(default=None, ge=0, le=100, alias="badCommentRateMaxPercent")
    first_on_shelf_after: date | None = Field(default=None, alias="firstOnShelfAfter")
    ai_criteria: str | None = Field(default=None, max_length=2000, alias="aiCriteria")

    @model_validator(mode="after")
    def validate_ranges(self):
        if self.rank_from > self.rank_to:
            raise ValueError("排名范围无效")
        if self.price_mode == "all" and (self.price_above is not None or self.price_below is not None):
            raise ValueError("不限价格时不能设置价格范围")
        if self.price_mode == "custom":
            if self.price_above is None or self.price_below is None:
                raise ValueError("自定义价格需要上下限")
            try:
                if Decimal(self.price_above) > Decimal(self.price_below):
                    raise ValueError("价格范围无效")
            except InvalidOperation:
                raise ValueError("价格范围无效") from None
        return self


class StrategyCreate(Input):
    name: str = Field(min_length=1, max_length=120)
    conditions: StrategyConditions
    enabled: bool = Field(default=True, strict=True)
    target_group_id: UUID | None = Field(default=None, alias='targetGroupId')
    auto_writeback: bool = Field(default=False, strict=True, alias='autoWriteback')


class StrategyUpdate(StrategyCreate):
    expected_version: int = Field(ge=1, strict=True, alias="expectedVersion")


class CategoryQueryInput(Input):
    platform_shop_id: Annotated[StrictStr, Field(min_length=1, max_length=160, alias="platformShopId")]


class RunSubmission(Input):
    submission_key: UUID = Field(alias='submissionKey')
    expected_version: int = Field(ge=1, strict=True, alias='expectedVersion')
    end_date: date | None = Field(default=None, alias='endDate')


class DirectRunSubmission(Input):
    conditions: StrategyConditions
    submission_key: UUID = Field(default_factory=uuid4, alias='submissionKey')
    end_date: date | None = Field(default=None, alias='endDate')


class BasicSubmission(Input):
    product_ids: list[Annotated[StrictStr, Field(pattern=r'^[0-9]{1,32}$')]] = Field(
        min_length=1, max_length=200, alias='productIds')
    run_id: UUID | None = Field(default=None, alias='runId')
    platform_shop_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=160, alias='platformShopId')]
    request_key: UUID | None = Field(default=None, alias='requestKey')

    @field_validator('product_ids')
    @classmethod
    def unique_products(cls, value):
        if len(value) != len(set(value)):
            raise ValueError('商品 ID 不能重复')
        return value


class ScheduledSubmission(Input):
    strategy_id: UUID = Field(alias='strategyId')
    submission_key: UUID = Field(alias='submissionKey')


class ScheduleUpdate(Input):
    enabled: bool = Field(default=False, strict=True)
    kind: Literal['daily', 'hourly']
    local_time: str | None = Field(default=None, pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    interval_hours: int | None = Field(default=None, ge=1, le=24, strict=True)

    @model_validator(mode='after')
    def valid_rule(self):
        if self.kind == 'daily' and (self.local_time is None or self.interval_hours is not None):
            raise ValueError('每日计划需要时间')
        if self.kind == 'hourly' and (self.local_time is not None or self.interval_hours is None):
            raise ValueError('小时计划需要间隔')
        return self
