"""Stable merchant codes derived without changing collector receipts."""

import hashlib
import json
from copy import deepcopy

from app.selection.service import DomainError


def merchant_code(candidate, sku):
    existing = sku.get('merchantCode')
    if isinstance(existing, str) and existing.strip():
        code = existing.strip()
        if len(code) > 200 or any(ord(char) < 32 for char in code):
            raise DomainError(409, '商品 SKU 编码无效')
        return code
    sku_id = sku.get('skuId')
    if not isinstance(sku_id, str) or not sku_id:
        return None
    # Product and original SKU identify the same code even if a candidate is
    # removed and later recreated.  Never derive it from ordering or a vendor.
    seed = f'operations-sku-v1\0{candidate.platform}\0{candidate.product_id}\0{sku_id}'
    return 'SY' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:32].upper()


def with_merchant_codes(candidate, payload):
    result = deepcopy(payload)
    if not isinstance(result, dict) or not isinstance(result.get('skus'), list):
        return result
    seen = set()
    for sku in result['skus']:
        if not isinstance(sku, dict):
            continue
        if not sku.get('skuId'):
            specs = sku.get('specs')
            if isinstance(specs, list) and specs and all(isinstance(spec, dict) and
                    (str(spec.get('value') or '').strip() or str(spec.get('valueId') or '').strip())
                    for spec in specs):
                identity = [{'name':str(spec.get('name') or '').strip(),
                             'value':str(spec.get('value') or '').strip(),
                             'valueId':str(spec.get('valueId') or '').strip()} for spec in specs]
                seed = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                sku['skuId'] = 'local-' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:32]
        code = merchant_code(candidate, sku)
        if code is not None:
            if code in seen:
                raise DomainError(409, '商品 SKU 编码重复')
            seen.add(code)
            sku['merchantCode'] = code
    return result
