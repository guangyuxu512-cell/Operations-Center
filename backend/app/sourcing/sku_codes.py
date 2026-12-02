"""Stable merchant codes derived without changing collector receipts."""

import hashlib
import json
import re
from copy import deepcopy

from sqlalchemy import select, text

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


def with_merchant_codes(candidate, payload, session=None):
    result = deepcopy(payload)
    if not isinstance(result, dict) or not isinstance(result.get('skus'), list):
        return result
    assigned = {}
    if session is not None:
        from app.sourcing.models import SkuCodeAssignment
        rows = session.scalars(select(SkuCodeAssignment).where(
            SkuCodeAssignment.platform == candidate.platform,
            SkuCodeAssignment.product_id == candidate.product_id)).all()
        assigned = {row.sku_id: row.merchant_code for row in rows}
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
        code = assigned.get(sku.get('skuId')) or merchant_code(candidate, sku)
        if code is not None:
            if code in seen:
                raise DomainError(409, '商品 SKU 编码重复')
            seen.add(code)
            sku['merchantCode'] = code
    return result


def category_abbreviation(category_path):
    """Use up to two pinyin initials of the most specific known category."""
    from pypinyin import Style, lazy_pinyin
    parts = [str(part).strip() for part in category_path or [] if str(part).strip()]
    if not parts:
        return 'WFL'
    initials = ''.join(lazy_pinyin(parts[-1], style=Style.FIRST_LETTER, errors='default')).upper()
    initials = re.sub('[^A-Z0-9]', '', initials)
    return initials[:2] or 'WFL'


def assign_new_capture_codes(session, candidate, payload, now):
    """Allocate only for newly accepted captures, in the receipt transaction.

    Old captures without an assignment continue to use their original stable
    hash. The raw receipt and its original digest are never modified.
    """
    from app.sourcing.models import SkuCodeAssignment, SourceMatch
    original = payload.get('skus') if isinstance(payload, dict) else None
    if not isinstance(original, list):
        return
    normalized = with_merchant_codes(candidate, payload, session)['skus']
    if not any(isinstance(raw, dict) and not raw.get('merchantCode') for raw in original):
        return
    # Lock before checking identities so concurrent receipts of the same SKU
    # cannot both observe it absent and issue conflicting assignments.
    session.execute(text('INSERT INTO ops_sku_code_sequence (id, last_value) VALUES (1, 0) ON CONFLICT (id) DO NOTHING'))
    session.execute(text('UPDATE ops_sku_code_sequence SET last_value = last_value WHERE id = 1'))
    assigned = {row.sku_id for row in session.scalars(select(SkuCodeAssignment).where(
        SkuCodeAssignment.platform == candidate.platform,
        SkuCodeAssignment.product_id == candidate.product_id))}
    pending = sorted({sku['skuId'] for raw, sku in zip(original, normalized)
                      if isinstance(raw, dict) and isinstance(sku, dict) and sku.get('skuId')
                      and not raw.get('merchantCode') and sku['skuId'] not in assigned})
    if not pending:
        return
    abbreviation = category_abbreviation(candidate.category_path)
    reserved = {str(sku.get('merchantCode')) for sku in original if isinstance(sku, dict) and sku.get('merchantCode')}
    last = session.execute(text('UPDATE ops_sku_code_sequence SET last_value = last_value + :count '
                                'WHERE id = 1 RETURNING last_value'), {'count': len(pending)}).scalar_one()
    proposed = [f'SY{abbreviation}{serial:06d}' for serial in range(last - len(pending) + 1, last + 1)]
    existing = set()
    for start in range(0, len(proposed), 500):
        existing.update(session.scalars(select(SourceMatch.merchant_code).where(
            SourceMatch.merchant_code.in_(proposed[start:start + 500]))).all())
    for sku_id, code in zip(pending, proposed):
        while code in reserved or code in existing:
            serial = session.execute(text('UPDATE ops_sku_code_sequence SET last_value = last_value + 1 '
                                          'WHERE id = 1 RETURNING last_value')).scalar_one()
            code = f'SY{abbreviation}{serial:06d}'
            if session.scalar(select(SourceMatch.id).where(SourceMatch.merchant_code == code).limit(1)):
                existing.add(code)
        reserved.add(code)
        session.add(SkuCodeAssignment(platform=candidate.platform, product_id=candidate.product_id,
                                      sku_id=sku_id, merchant_code=code, created_at=now))
