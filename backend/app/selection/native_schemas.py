"""The bounded, credential-free collection payload accepted from browser workers."""
import re
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)


def image_url(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 4096 or re.search(r'[\x00-\x20\x7f]', value):
        raise ValueError('图片地址无效')
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment
                or any(key.lower() in {'cookie','token','mstoken','a_bogus','authorization','sessionid','verifyfp','fp','_lid'}
                       for key, _ in parse_qsl(parsed.query, keep_blank_values=True))):
            raise ValueError('图片地址无效')
        _ = parsed.port
    except (TypeError, ValueError):
        raise ValueError('图片地址无效') from None
    return value


class CapturedSpec(Input):
    value_id: Annotated[StrictStr, Field(default='', max_length=128, alias='valueId')]
    name: Annotated[StrictStr | None, Field(default=None, max_length=200)]
    value: Annotated[StrictStr | None, Field(default=None, max_length=200)]
    image: str | None = None

    _image = field_validator('image')(image_url)


class CapturedSku(Input):
    sku_id: Annotated[StrictStr, Field(default='', max_length=128, alias='skuId')]
    image: str | None = None
    specs: list[CapturedSpec] = Field(default_factory=list, max_length=20)

    _image = field_validator('image')(image_url)


AttributeValue = Annotated[StrictStr, Field(min_length=1, max_length=500)]
AttributePropertyId = Annotated[StrictStr, Field(pattern=r'^[0-9]{1,32}$')]


class CapturedAttribute(Input):
    property_id: Annotated[AttributePropertyId | None, Field(alias='propertyId')] = None
    name: Annotated[StrictStr, Field(min_length=1, max_length=200)]
    values: list[AttributeValue] = Field(min_length=1, max_length=100)


class Capture(Input):
    product_id: Annotated[StrictStr, Field(pattern=r'^\d{5,30}$', alias='productId')]
    title: Annotated[StrictStr | None, Field(default=None, max_length=1000)]
    main_images: list[str] = Field(default_factory=list, max_length=200, alias='mainImages')
    detail_images: list[str] = Field(default_factory=list, max_length=200, alias='detailImages')
    skus: list[CapturedSku] = Field(min_length=1, max_length=2000)
    attributes: list[CapturedAttribute] = Field(default_factory=list, max_length=200)

    @field_validator('main_images', 'detail_images')
    @classmethod
    def images_are_https(cls, values):
        return [image_url(value) for value in values]


class NativeReport(Input):
    task_id: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{32}$', alias='taskId')]
    status: Literal['collecting', 'saved', 'failed', 'skipped']
    message: Annotated[StrictStr, Field(default='', max_length=300)]
    capture: Capture | None = None

    @model_validator(mode='after')
    def capture_matches_state(self):
        if (self.status == 'saved') != (self.capture is not None):
            raise ValueError('只有采集成功时才提交商品资料')
        return self


class NativeWorkerSync(Input):
    browser_id: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{32}$', alias='browserId')]
    instance_id: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{32}$', alias='instanceId')]
    name: Annotated[StrictStr, Field(default='', max_length=80)]
    state: Literal['ready', 'busy', 'paused', 'setup']
    reason: Annotated[StrictStr, Field(default='', max_length=200)]
    group_id: UUID | None = Field(default=None, alias='groupId')
    reports: list[NativeReport] = Field(default_factory=list, max_length=1)


class AttributeBackfillBatch(Input):
    candidate_ids: list[UUID] = Field(min_length=1, max_length=20, alias='candidateIds')
    browser_id: Annotated[StrictStr | None, Field(default=None, pattern=r'^[a-f0-9]{32}$', alias='browserId')]
    retry: bool = Field(default=False, strict=True)
