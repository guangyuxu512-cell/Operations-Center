from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.selection.native_schemas import image_url


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)


class SyncInput(Input):
    device_id: UUID = Field(alias='deviceId')
    local_shop_id: str = Field(alias='localShopId', min_length=1, max_length=160)
    platform_shop_id: str = Field(alias='platformShopId', min_length=1, max_length=160)
    request_key: UUID = Field(alias='requestKey', default_factory=uuid4)


class GroupInput(Input):
    name: str = Field(min_length=1, max_length=100)


class GroupSelection(Input):
    group_id: UUID | None = Field(alias='groupId')


def _url(value, *, platform=False):
    value = image_url(value)
    if value is None:
        return None
    if len(value) > 900:
        raise ValueError('地址过长')
    parsed = urlsplit(value)
    host = (parsed.hostname or '').lower()
    if platform and parsed.port not in (None, 443):
        raise ValueError('商品链接无效')
    if not host or host == 'localhost' or '.' not in host:
        raise ValueError('地址无效')
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError('地址无效')
    if platform and not any(host == domain or host.endswith('.' + domain)
                            for domain in ('jinritemai.com', 'douyin.com')):
        raise ValueError('商品链接无效')
    return value


class ProductItem(Input):
    product_id: str = Field(pattern=r'^[0-9]{1,32}$', strict=True)
    name: str = Field(max_length=256, strict=True)
    image_url: str | None = Field(default=None, max_length=900)
    product_url: str | None = Field(default=None, max_length=900)

    @field_validator('image_url')
    @classmethod
    def validate_image(cls, value):
        return _url(value)

    @field_validator('product_url')
    @classmethod
    def validate_product_url(cls, value):
        return _url(value, platform=True)


class PageData(Input):
    state: Literal['on_sale', 'offline', 'forbidden', 'draft']
    page: int = Field(ge=0, le=100000, strict=True)
    page_size: int = Field(ge=1, le=20, strict=True)
    total: int = Field(ge=0, strict=True)
    items: list[ProductItem] = Field(max_length=20)

    @model_validator(mode='after')
    def valid_page(self):
        if len(self.items) > self.page_size or len({row.product_id for row in self.items}) != len(self.items):
            raise ValueError('商品列表无效')
        end = self.page * self.page_size + len(self.items)
        if end > self.total or (len(self.items) < self.page_size and end < self.total):
            raise ValueError('商品列表不完整')
        return self


class SkillResult(Input):
    summary: str = Field(min_length=1, max_length=1000)
    data: PageData


class MerchantResult(Input):
    kind: Literal['douyin.merchant_products']
    operation: Literal['list']
    platform_shop_id: str = Field(min_length=1, max_length=160)
    data: SkillResult
