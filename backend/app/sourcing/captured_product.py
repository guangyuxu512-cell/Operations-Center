"""Project the operations-owned capture into the existing sourcing workspace."""

from app.selection.attribute_backfill import with_supplement
from app.selection.candidate_context import source_category_for_candidate
from app.selection.capture_images import image_slots
from app.selection.capture_links import replacements
from app.selection.models import CapturedProduct
from app.selection.native_schemas import image_url as validate_image_url
from app.selection.service import DomainError
from app.sourcing.sku_codes import with_merchant_codes


def _sku_images(sku):
    images = []
    values = [sku.get('image')]
    specs = sku.get('specs')
    if isinstance(specs, list):
        values.extend(spec.get('image') for spec in specs if isinstance(spec, dict))
    for value in values:
        if isinstance(value, str) and value and value not in images:
            images.append(value)
    return images


def projected_payload(session, candidate, captured):
    # with_merchant_codes returns a private copy. Never edit the stored receipt.
    payload = with_merchant_codes(candidate, captured.payload, session)
    if session is None or not isinstance(payload, dict):
        return payload
    slots = list(image_slots(payload))
    links = replacements(session, (item[key] for item, key in slots))
    for item, key in slots:
        if item[key] in links:
            item[key] = links[item[key]]
    return with_supplement(session, captured, payload)


def project(session, candidate):
    captured = session.get(CapturedProduct, candidate.id)
    if captured is None:
        return None
    payload = projected_payload(session, candidate, captured)
    if not isinstance(payload, dict) or payload.get('productId') != candidate.product_id:
        raise DomainError(409, '采集资料与候选商品不一致')
    skus = payload.get('skus')
    if not isinstance(skus, list) or len(skus) > 2000:
        raise DomainError(409, '采集资料缺少可用规格')
    rows, seen, gallery = [], set(), []
    for sku in skus:
        if not isinstance(sku, dict):
            raise DomainError(409, '采集规格格式无效')
        sku_id = sku.get('skuId')
        if not isinstance(sku_id, str) or not sku_id or len(sku_id) > 200 or sku_id in seen:
            raise DomainError(409, '采集规格标识缺失或重复')
        seen.add(sku_id)
        specs = sku.get('specs')
        if not isinstance(specs, list):
            raise DomainError(409, '采集规格格式无效')
        parts = [str(item.get('value') or '').strip() for item in specs if isinstance(item, dict)]
        name = ' / '.join(part for part in parts if part)
        if not name or len(name) > 500:
            raise DomainError(409, '采集规格名称缺失或过长')
        pictures = _sku_images(sku)
        picture = pictures[0] if pictures else None
        if picture and picture not in [item['imageUrl'] for item in gallery]:
            gallery.append({'imageUrl': picture, 'imageIndex': None})
        # The collector's 10.00 preset is not a supplier price or an AI price.
        price = sku.get('price') if sku.get('priceSource') != 'preset' else None
        rows.append({'skuId': sku_id, 'merchantCode': sku.get('merchantCode'), 'name': name, 'price': price,
                     'priceSource': sku.get('priceSource'), 'specs': specs,
                     'imageUrl': picture, 'imageIndex': None})
    images = payload.get('mainImages') or []
    record_id = 'operations:' + candidate.id
    product = {
        # Kept for the existing workspace contract; this identifies an operations capture.
        'productLibraryId': record_id, 'productRecordId': record_id, 'origin': 'operations',
        'title': str(payload.get('title') or ''), 'imageUrl': images[0] if images else None,
        'mainImages': images, 'detailImages': payload.get('detailImages') or [],
        'skus': rows, 'skuImages': gallery, 'capturedAt': captured.captured_at,
        'captureVersion': captured.payload_sha256,
    }
    if 'attributes' in payload:
        product['attributes'] = payload['attributes']
    category = source_category_for_candidate(session, candidate)
    if category:
        product['sourceCategory'] = category
    return {'state': 'available', 'product': product}


def _original(session, choices, image):
    # Old clients and already queued jobs retain the original identity for deduplication.
    if image is None or image in choices:
        return image
    links = replacements(session, choices)
    return next((url for url in choices if links.get(url) == image), image)


def search_image(session, candidate, sku_id=None, image=None):
    """Resolve an explicitly chosen image from this product's captured receipt."""
    captured = session.get(CapturedProduct, candidate.id)
    if captured is None:
        raise DomainError(409, '请先采集商品到运营中心')
    payload = with_merchant_codes(candidate, captured.payload, session) if sku_id is not None else captured.payload
    if not isinstance(payload, dict) or payload.get('productId') != candidate.product_id:
        raise DomainError(409, '采集资料与候选商品不一致')
    if sku_id is None and image is None:
        main = payload.get('mainImages')
        if not isinstance(main, list) or not main or not isinstance(main[0], str):
            raise DomainError(409, '采集商品缺少主图')
        return main[0]

    skus = payload.get('skus') if isinstance(payload.get('skus'), list) else []
    if sku_id is not None:
        matches = [sku for sku in skus if isinstance(sku, dict) and sku.get('skuId') == sku_id]
        if not matches:
            raise DomainError(404, '该商品没有此 SKU')
        if len(matches) != 1:
            raise DomainError(409, '商品 SKU 无法唯一识别')
        choices = _sku_images(matches[0])
        if not choices:
            raise DomainError(409, '该 SKU 没有采集到图片')
        if image is None and len(choices) != 1:
            raise DomainError(409, '该 SKU 有多张图片，请指定 imageUrl')
        image = _original(session, choices, image)
        if image is not None and image not in choices:
            raise DomainError(409, '指定图片不属于该 SKU')
        selected = image if image is not None else choices[0]
    else:
        choices = []
        for key in ('mainImages', 'detailImages'):
            if isinstance(payload.get(key), list):
                choices.extend(value for value in payload[key] if isinstance(value, str))
        for sku in skus:
            if isinstance(sku, dict):
                choices.extend(_sku_images(sku))
        image = _original(session, choices, image)
        if image not in choices:
            raise DomainError(409, '指定图片不属于当前商品采集资料')
        selected = image
    try:
        return validate_image_url(selected)
    except ValueError:
        raise DomainError(409, '采集图片地址无效') from None
