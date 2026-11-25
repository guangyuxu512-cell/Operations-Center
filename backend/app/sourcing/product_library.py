"""Read only the candidate's matching product and SKU projection from ProductDataCenter."""
import os
import re
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.config import Settings
from app.selection.models import Candidate, CollectionSubmission
from app.selection.service import DomainError, SelectionService
from app.selection.worker_delivery import _safe_origin

_PRODUCT_ID = re.compile(r'^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$', re.I | re.ASCII)


def _public_image(value):
    if not isinstance(value, str) or len(value) > 4096:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            return None
        _ = parsed.port
    except ValueError:
        return None
    return value


def _token(settings: Settings) -> str:
    path = settings.product_library_token_file
    try:
        if path is None or path.is_symlink() or not path.is_file() or (os.name != 'nt' and path.stat().st_mode & 0o077):
            raise ValueError('unavailable')
        value = path.read_text(encoding='utf-8').strip()
        if not value or len(value) > 4096 or any(char in value for char in '\r\n\0'):
            raise ValueError('unavailable')
        return value
    except (OSError, UnicodeError, ValueError):
        raise DomainError(503, '商品库只读连接未配置') from None


async def product(service: SelectionService, candidate: Candidate, settings: Settings, *, transport=None):
    try:
        origin = _safe_origin(settings.product_library_origin)
    except HTTPException:
        raise DomainError(503, '商品库地址未配置') from None
    token = _token(settings)
    submission = service.session.scalar(select(CollectionSubmission).where(CollectionSubmission.candidate_id == candidate.id))
    saved_id = (submission.product_library_id if submission and submission.state == 'completed'
                and submission.item_status in ('saved', 'exists') else None)
    headers = {'Authorization': 'Bearer ' + token, 'User-Agent': 'Operations-Center/1.0'}
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False,
                                     headers=headers, transport=transport) as client:
            if not saved_id:
                if not _PRODUCT_ID.fullmatch(candidate.product_id):
                    return {'state': 'not_found', 'product': None}
                response = await client.get(origin + '/api/v1/products', params={
                    'productId': candidate.product_id, 'platform': candidate.platform, 'limit': '2', 'includeTotal': 'false'})
                _check(response)
                listing = response.json()
                items = listing.get('items') if isinstance(listing, dict) else None
                if not isinstance(items, list):
                    raise ValueError('invalid list')
                matching = [row for row in items if isinstance(row, dict)
                            and row.get('source_platform') == candidate.platform
                            and candidate.product_id in (row.get('source_product_id'), row.get('product_id'))]
                if not matching:
                    return {'state': 'not_found', 'product': None}
                if len(matching) != 1 or len(items) != 1:
                    raise DomainError(409, '商品库中存在多个对应商品，请先核实')
                saved_id = matching[0].get('product_id')
            if not isinstance(saved_id, str) or not _PRODUCT_ID.fullmatch(saved_id):
                raise ValueError('invalid product id')
            response = await client.get(origin + '/api/v1/products/' + quote(saved_id, safe=''))
            if response.status_code == 404:
                return {'state': 'not_found', 'product': None}
            _check(response)
            detail = response.json()
    except (httpx.HTTPError, OSError):
        raise DomainError(503, '商品库暂时无法连接') from None
    except (TypeError, ValueError):
        raise DomainError(502, '商品库返回的数据无效') from None

    row = detail.get('product') if isinstance(detail, dict) else None
    skus = detail.get('skus') if isinstance(detail, dict) else None
    images = detail.get('images') if isinstance(detail, dict) else None
    if (not isinstance(row, dict) or row.get('product_id') != saved_id or row.get('source_platform') != candidate.platform
            or candidate.product_id not in (row.get('source_product_id'), row.get('product_id'))
            or not isinstance(skus, list) or len(skus) > 2000 or not isinstance(images, list)):
        raise DomainError(502, '商品库商品身份或规格无法确认')
    sku_images = [item for item in images if isinstance(item, dict) and item.get('image_type') == 'sku']
    if len(sku_images) > 2000:
        raise DomainError(502, '商品库图片数据无效')
    image_by_path = {item['rel_path']: item for item in sku_images
                     if isinstance(item.get('rel_path'), str) and item['rel_path']}
    projected, seen = [], set()
    for sku in skus:
        if not isinstance(sku, dict):
            raise DomainError(502, '商品库规格数据无效')
        sku_id, name = sku.get('sku_id'), sku.get('sku_name')
        if (not isinstance(sku_id, str) or not 1 <= len(sku_id) <= 200 or sku_id in seen
                or not isinstance(name, str) or len(name) > 500):
            raise DomainError(502, '商品库规格无法唯一识别')
        seen.add(sku_id)
        price = sku.get('current_price')
        image = image_by_path.get(sku.get('image_rel_path')) or {}
        image_url = _public_image(image.get('source_url'))
        position = image.get('sort_order')
        image_index = position if not image_url and isinstance(position, int) and 0 <= position <= 100000 else None
        projected.append({'skuId': sku_id, 'name': name, 'price': str(price) if price is not None else None,
                          'imageUrl': image_url, 'imageIndex': image_index})
    gallery = []
    for item in sku_images:
        url, position = _public_image(item.get('source_url')), item.get('sort_order')
        index = position if not url and isinstance(position, int) and 0 <= position <= 100000 else None
        if url or index is not None:
            gallery.append({'imageUrl': url, 'imageIndex': index})
    return {'state': 'available', 'product': {'productLibraryId': saved_id, 'title': str(row.get('title') or ''),
            'imageUrl': _public_image(row.get('main_image_url')), 'skus': projected, 'skuImages': gallery}}


def _check(response: httpx.Response):
    if response.status_code in (401, 403):
        raise DomainError(503, '商品库只读授权不可用')
    if response.status_code != 200:
        raise DomainError(503, '商品库暂时不可用')


async def image(service: SelectionService, candidate: Candidate, settings: Settings, position: int, *, transport=None):
    current = await product(service, candidate, settings, transport=transport)
    item = current.get('product')
    if not item or not any(row.get('imageIndex') == position for row in item['skuImages']):
        raise DomainError(404, '商品 SKU 图片不存在')
    try:
        origin = _safe_origin(settings.product_library_origin)
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False, transport=transport) as client:
            async with client.stream('GET', origin + '/api/v1/products/' + quote(item['productLibraryId'], safe='')
                    + f'/images/sku/{position}', headers={'Authorization': 'Bearer ' + _token(settings),
                                                          'User-Agent': 'Operations-Center/1.0'}) as response:
                _check(response)
                content_type = response.headers.get('content-type', '').split(';', 1)[0].lower()
                if content_type not in {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}:
                    raise DomainError(502, '商品库图片格式无效')
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 10 * 1024 * 1024:
                        raise DomainError(502, '商品库图片过大')
                return bytes(body), content_type
    except (httpx.HTTPError, OSError):
        raise DomainError(503, '商品库图片暂时不可用') from None
