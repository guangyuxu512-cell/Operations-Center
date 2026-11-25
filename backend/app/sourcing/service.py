from hashlib import sha256
import time
from uuid import uuid4

from sqlalchemy import select, update

from app.security.scoped_tokens import Principal
from app.selection.service import DomainError, SelectionService
from app.sourcing.models import SourceMatch, SourceOffer
from app.sourcing.product_library import product
from app.sourcing.schemas import MatchEdit, MatchInput, OfferInput


def offer_read(row: SourceOffer):
    return {'offerId': row.id, 'candidateId': row.candidate_id, 'platform': row.platform, 'url': row.url,
            'title': row.title, 'createdAt': row.created_at, 'updatedAt': row.updated_at}


def match_read(row: SourceMatch):
    goods_cost = row.unit_price * row.quantity if row.unit_price is not None else None
    total_cost = goods_cost + row.shipping if goods_cost is not None and row.shipping is not None else None
    return {'matchId': row.id, 'offerId': row.offer_id, 'libraryProductId': row.library_product_id,
            'skuId': row.sku_id, 'skuName': row.sku_name, 'sourceSpec': row.source_spec,
            'unitPrice': str(row.unit_price) if row.unit_price is not None else None, 'quantity': row.quantity,
            'shipping': str(row.shipping) if row.shipping is not None else None, 'priceRecordedAt': row.price_recorded_at,
            'goodsCost': format(goods_cost, '.2f') if goods_cost is not None else None,
            'totalCost': format(total_cost, '.2f') if total_cost is not None else None,
            'selected': row.selected, 'createdAt': row.created_at, 'updatedAt': row.updated_at}


def workspace(svc: SelectionService, principal: Principal, candidate_id: str):
    candidate = svc.candidate(principal, candidate_id)
    offers = svc.session.scalars(select(SourceOffer).where(SourceOffer.candidate_id == candidate.id)
                                 .order_by(SourceOffer.created_at, SourceOffer.id)).all()
    matches = svc.session.scalars(select(SourceMatch).where(SourceMatch.candidate_id == candidate.id)
                                  .order_by(SourceMatch.created_at, SourceMatch.id)).all()
    return {'candidate': svc.candidate_view(candidate, principal), 'offers': [offer_read(row) for row in offers],
            'matches': [match_read(row) for row in matches],
            'previousSource': {'status': candidate.source_status, 'reference': candidate.source_reference,
                               'note': candidate.source_note}}


def _offer(svc, candidate_id, offer_id):
    row = svc.session.scalar(select(SourceOffer).where(SourceOffer.candidate_id == candidate_id, SourceOffer.id == offer_id))
    if row is None:
        raise DomainError(404, '货源不存在')
    return row


def _match(svc, candidate_id, match_id):
    row = svc.session.scalar(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id, SourceMatch.id == match_id))
    if row is None:
        raise DomainError(404, 'SKU 对应关系不存在')
    return row


def add_offer(svc, principal, candidate_id, body: OfferInput):
    candidate = svc.candidate(principal, candidate_id, lock=True)
    now = int(time.time())
    row = SourceOffer(id=str(uuid4()), candidate_id=candidate.id, platform=body.platform, url=body.url,
                      url_hash=sha256(body.url.encode('utf-8')).hexdigest(), title=body.title, created_at=now, updated_at=now)
    svc.session.add(row)
    try:
        svc.commit()
    except DomainError as error:
        if error.status == 409:
            raise DomainError(409, '该货源链接已添加') from None
        raise
    return offer_read(row)


def edit_offer(svc, principal, candidate_id, offer_id, body: OfferInput):
    svc.candidate(principal, candidate_id, lock=True)
    row = _offer(svc, candidate_id, offer_id)
    has_matches = svc.session.scalar(select(SourceMatch.id).where(SourceMatch.offer_id == row.id).limit(1))
    if has_matches and (row.url != body.url or row.platform != body.platform):
        raise DomainError(409, '已有 SKU 对应关系，请新增货源链接')
    row.platform, row.url, row.url_hash, row.title, row.updated_at = (
        body.platform, body.url, sha256(body.url.encode('utf-8')).hexdigest(), body.title, int(time.time()))
    svc.commit()
    return offer_read(row)


def delete_offer(svc, principal, candidate_id, offer_id):
    svc.candidate(principal, candidate_id, lock=True)
    svc.session.delete(_offer(svc, candidate_id, offer_id))
    svc.commit()


async def current_product(svc, principal, candidate_id, settings, transport=None):
    if not principal.has('candidate.read') or not principal.has('collection.read'):
        raise DomainError(403, '需要候选商品和采集结果读取权限')
    candidate = svc.candidate(principal, candidate_id)
    return await product(svc, candidate, settings, transport=transport)


def _current_sku(value, product_id, sku_id):
    current = value.get('product') if isinstance(value, dict) else None
    if not current or current.get('productLibraryId') != product_id:
        raise DomainError(409, '商品库商品已变化，请刷新后重新对应')
    sku = next((row for row in current['skus'] if row['skuId'] == sku_id), None)
    if sku is None:
        raise DomainError(409, '商品库中没有该 SKU，请刷新后重新对应')
    return sku


async def add_match(svc, principal, candidate_id, offer_id, body: MatchInput, settings, transport=None):
    svc.candidate(principal, candidate_id)
    _offer(svc, candidate_id, offer_id)
    current = await current_product(svc, principal, candidate_id, settings, transport)
    sku = _current_sku(current, body.library_product_id, body.sku_id)
    svc.candidate(principal, candidate_id, lock=True)
    _offer(svc, candidate_id, offer_id)
    now = int(time.time())
    row = SourceMatch(id=str(uuid4()), offer_id=offer_id, candidate_id=candidate_id,
        library_product_id=body.library_product_id, sku_id=body.sku_id, sku_name=sku['name'],
        source_spec=body.source_spec, unit_price=body.unit_price, quantity=body.quantity, shipping=body.shipping,
        price_recorded_at=now if body.unit_price is not None or body.shipping is not None else None,
        selected=False, created_at=now, updated_at=now)
    svc.session.add(row)
    try:
        svc.commit()
    except DomainError as error:
        if error.status == 409:
            raise DomainError(409, '该 SKU 和货源规格已对应') from None
        raise
    return match_read(row)


def edit_match(svc, principal, candidate_id, match_id, body: MatchEdit):
    svc.candidate(principal, candidate_id, lock=True)
    row = _match(svc, candidate_id, match_id)
    now = int(time.time())
    if row.source_spec != body.source_spec and row.selected:
        raise DomainError(409, '请先取消选用，再修改货源规格')
    if row.unit_price != body.unit_price or row.shipping != body.shipping:
        row.price_recorded_at = now if body.unit_price is not None or body.shipping is not None else None
    row.source_spec, row.unit_price, row.quantity, row.shipping, row.updated_at = (
        body.source_spec, body.unit_price, body.quantity, body.shipping, now)
    svc.commit()
    return match_read(row)


async def select_match(svc, principal, candidate_id, match_id, selected, settings, transport=None):
    svc.candidate(principal, candidate_id)
    row = _match(svc, candidate_id, match_id)
    if selected:
        current = await current_product(svc, principal, candidate_id, settings, transport)
        _current_sku(current, row.library_product_id, row.sku_id)
    svc.candidate(principal, candidate_id, lock=True)
    row = _match(svc, candidate_id, match_id)
    now = int(time.time())
    if selected:
        svc.session.execute(update(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
            SourceMatch.library_product_id == row.library_product_id, SourceMatch.sku_id == row.sku_id,
            SourceMatch.id != row.id, SourceMatch.selected.is_(True)).values(selected=False, updated_at=now))
    row.selected, row.updated_at = selected, now
    svc.commit()
    return match_read(row)


def delete_match(svc, principal, candidate_id, match_id):
    svc.candidate(principal, candidate_id, lock=True)
    svc.session.delete(_match(svc, candidate_id, match_id))
    svc.commit()
