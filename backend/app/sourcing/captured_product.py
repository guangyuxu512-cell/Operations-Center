"""Project the operations-owned capture into the existing sourcing workspace."""

from app.selection.models import CapturedProduct
from app.selection.service import DomainError
from app.sourcing.sku_codes import with_merchant_codes


def project(session, candidate):
    captured = session.get(CapturedProduct, candidate.id)
    if captured is None:
        return None
    payload = with_merchant_codes(candidate, captured.payload)
    if not isinstance(payload, dict) or payload.get('productId') != candidate.product_id:
        raise DomainError(409, '采集资料与候选商品不一致')
    skus = payload.get('skus')
    if not isinstance(skus, list) or not skus or len(skus) > 2000:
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
        picture = sku.get('image') or next((item.get('image') for item in specs
                    if isinstance(item, dict) and item.get('image')), None)
        if picture and picture not in [item['imageUrl'] for item in gallery]:
            gallery.append({'imageUrl': picture, 'imageIndex': None})
        # The collector's 10.00 preset is not a supplier price or an AI price.
        price = sku.get('price') if sku.get('priceSource') != 'preset' else None
        rows.append({'skuId': sku_id, 'merchantCode': sku.get('merchantCode'), 'name': name, 'price': price,
                     'priceSource': sku.get('priceSource'), 'specs': specs,
                     'imageUrl': picture, 'imageIndex': None})
    images = payload.get('mainImages') or []
    record_id = 'operations:' + candidate.id
    return {'state': 'available', 'product': {
        # Kept for the existing workspace contract; this identifies an operations capture.
        'productLibraryId': record_id, 'productRecordId': record_id, 'origin': 'operations',
        'title': str(payload.get('title') or ''), 'imageUrl': images[0] if images else None,
        'mainImages': images, 'detailImages': payload.get('detailImages') or [],
        'skus': rows, 'skuImages': gallery, 'capturedAt': captured.captured_at,
        'captureVersion': captured.payload_sha256,
    }}
