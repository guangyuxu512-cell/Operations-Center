from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field, StrictStr, field_validator

from app.selection.schemas import Input
from app.selection.native_schemas import image_url as validate_image_url

Money = Annotated[Decimal, Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)]


class OfferInput(Input):
    platform: Literal['pinduoduo', '1688', 'other']
    url: Annotated[StrictStr, Field(min_length=1, max_length=2048)]
    title: Annotated[StrictStr, Field(max_length=200)] = ''
    ai_score: Annotated[int | None, Field(default=None, strict=True, ge=0, le=100, alias='aiScore')]
    image_url: str | None = Field(default=None, alias='imageUrl')
    _image = field_validator('image_url')(validate_image_url)

    @field_validator('url')
    @classmethod
    def safe_link(cls, value):
        try:
            parsed = urlsplit(value)
            keys = {key.lower() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
            if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)
                    or keys & {'access_token', 'authorization', 'cookie', 'password', 'session', 'sessionid'}):
                raise ValueError('货源链接无效')
            _ = parsed.port
        except ValueError:
            raise ValueError('货源链接无效') from None
        return value


class MatchInput(Input):
    library_product_id: Annotated[StrictStr, Field(min_length=1, max_length=160, alias='libraryProductId')]
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    source_spec: Annotated[StrictStr, Field(min_length=1, max_length=300, alias='sourceSpec')]
    unit_price: Money | None = Field(default=None, alias='unitPrice')
    quantity: Annotated[int, Field(strict=True, ge=1, le=100000)] = 1
    shipping: Money | None = None
    supplier_sku_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=200, alias='supplierSkuId')]
    ai_score: Annotated[int | None, Field(default=None, strict=True, ge=0, le=100, alias='aiScore')]
    reason: Annotated[StrictStr, Field(default='', max_length=500)]


class MatchEdit(Input):
    source_spec: Annotated[StrictStr, Field(min_length=1, max_length=300, alias='sourceSpec')]
    unit_price: Money | None = Field(default=None, alias='unitPrice')
    quantity: Annotated[int, Field(strict=True, ge=1, le=100000)] = 1
    shipping: Money | None = None
    supplier_sku_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=200, alias='supplierSkuId')]
    ai_score: Annotated[int | None, Field(default=None, strict=True, ge=0, le=100, alias='aiScore')]
    reason: Annotated[StrictStr, Field(default='', max_length=500)]


class MatchSelection(Input):
    selected: bool = Field(strict=True)
