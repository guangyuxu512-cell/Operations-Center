from ipaddress import ip_address
import re
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from app.selection.native_schemas import image_url


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, str_strip_whitespace=True)


class SyncInput(Input):
    device_id: UUID = Field(alias='deviceId')
    local_shop_id: str = Field(alias='localShopId', min_length=1, max_length=160)
    platform_shop_id: str = Field(alias='platformShopId', min_length=1, max_length=160)
    request_key: UUID = Field(alias='requestKey', default_factory=uuid4)


ProductId = Annotated[str, Field(pattern=r'^[1-9][0-9]{0,31}$', strict=True)]


class BatchActionInput(SyncInput):
    request_key: UUID = Field(alias='requestKey')
    operation: Literal['relist', 'delist']
    product_ids: list[ProductId] = Field(alias='productIds', min_length=2, max_length=20)

    @field_validator('product_ids')
    @classmethod
    def unique_ids(cls, values):
        if len(set(values)) != len(values):
            raise ValueError('商品 ID 不能重复')
        return values


class ActionInput(SyncInput):
    request_key: UUID = Field(alias='requestKey')
    operation: Literal['relist', 'delist', 'delete']
    product_id: ProductId = Field(alias='productId')
    confirm_delete_id: str | None = Field(default=None, alias='confirmDeleteId', strict=True)

    @model_validator(mode='after')
    def check_delete(self):
        if self.operation == 'delete':
            if self.confirm_delete_id != self.product_id:
                raise ValueError('删除时请再次确认同一商品 ID')
        elif 'confirm_delete_id' in self.model_fields_set:
            raise ValueError('上下架不能携带删除确认')
        return self


class GroupInput(Input):
    name: str = Field(min_length=1, max_length=100)


class GroupSelection(Input):
    group_id: UUID | None = Field(alias='groupId')


class BatchGroupSelection(GroupSelection):
    platform_shop_id: str = Field(alias='platformShopId', min_length=1, max_length=160, strict=True)
    product_ids: list[Annotated[str, Field(pattern=r'^[0-9]{1,32}$', strict=True)]] = Field(
        alias='productIds', min_length=1, max_length=1000)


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


_PRIVATE_KEYS = {'account', 'accounts', 'authorization', 'cookie', 'cookies', 'password', 'private', 'secret',
    'session', 'sessionid', 'token', 'mstoken', 'abogus', 'verifyfp', 'fp', 'lid', 'apikey', 'accesskey',
    'accesstoken', 'refreshtoken', 'loginidentifier', 'svwebid', 'bdticketguardclientdata', 'odintt',
    'ttwid', 'csrf', 'csrftoken', 'xsrftoken', 'sidguard', 'passportauthstatus', 'signature',
    'preferredverificationchannel', '登录账号', '登录密码', '店铺列表'}


def _private_key(key):
    normalized = re.sub(r'[^a-z0-9\u4e00-\u9fff]', '', str(key).lower())
    return (normalized in _PRIVATE_KEYS or any(part in normalized for part in
        ('cookie', 'token', 'password', 'secret', 'session', 'authorization',
         'credential', 'apikey', 'accesskey', 'abogus', 'verifyfp')))


def _reject_credentials(value, depth=0):
    if depth > 60:
        raise ValueError('商品数据层级过深')
    if isinstance(value, dict):
        for key, child in value.items():
            if _private_key(key):
                raise ValueError('商品数据包含认证字段')
            _reject_credentials(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _reject_credentials(child, depth + 1)
    elif isinstance(value, str):
        parsed = urlsplit(value)
        if (parsed.scheme in ('http', 'https') or value.startswith('//')) and parsed.netloc and (
                parsed.username or parsed.password or any(_private_key(key) for key, _ in
                                                         parse_qsl(parsed.query, keep_blank_values=True))):
            raise ValueError('商品地址包含认证信息')


class ProductItem(Input):
    product_id: str = Field(pattern=r'^[0-9]{1,32}$', strict=True)
    name: str = Field(max_length=256, strict=True)
    image_url: str | None = Field(default=None, max_length=900)
    product_url: str | None = Field(default=None, max_length=900)
    platform_data: dict[str, JsonValue] | None = None

    @field_validator('platform_data')
    @classmethod
    def validate_platform_data(cls, value):
        if value is not None:
            _reject_credentials(value)
        return value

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
    page_size: int = Field(ge=1, le=100, strict=True)
    total: int = Field(ge=0, strict=True)
    items: list[ProductItem] = Field(max_length=100)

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
