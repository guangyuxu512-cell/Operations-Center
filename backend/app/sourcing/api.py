import asyncio
import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.models import Candidate, CapturedProduct
from app.sourcing import jiancent_pool, service
from app.sourcing.ai_draft import DraftInput, SalePriceInput, read as read_ai_draft, save as save_ai_draft, set_sale_price
from app.sourcing.transfer import TransferInput, transfer as transfer_product
from app.sourcing.schemas import MatchEdit, MatchInput, MatchSelection, OfferInput
from app.sourcing.models import SourceMatch, SourceOffer
from app.sourcing import pricing, pricing_correction, product_pricing
from app.sourcing.product_library import image as product_image
from app.sourcing.supplier_images import supplier_sku_images
from app.sourcing.sku_delete import DeleteSkus, delete_skus
from app.selection.service import DomainError

router = APIRouter(prefix='/api/v1/candidates/{candidate_id}/sourcing', tags=['sourcing'])
lookup_router = APIRouter(prefix='/api/v1/sourcing', tags=['sourcing'])
legacy_router = APIRouter(prefix='/api/v1', tags=['legacy-pricing'])
Reader = Annotated[Principal, Depends(require_permission('candidate.read'))]
Writer = Annotated[Principal, Depends(require_permission('candidate.source'))]


@lookup_router.get('/jiancent/pool')
def shop_pool(request: Request, response: Response, svc: Service, principal: Writer):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    scope = jiancent_pool.pilot(request.app.state.settings)
    if not scope:
        raise DomainError(503, '智能店长店铺池未启用或配置无效')
    response.headers['Cache-Control'] = 'no-store'
    now = int(time.time())
    scope = jiancent_pool.live(svc.session, scope, now)
    shops = jiancent_pool.availability(svc.session, scope, now, direct=True)
    return dict(asOf=now, shopCount=len(shops), readyCount=sum(s['state'] == 'ready' for s in shops),
                shops=shops)


@router.post('/skus/delete')
def remove_local_skus(candidate_id: UUID, body: DeleteSkus, svc: Service, principal: Writer):
    return delete_skus(svc, principal, str(candidate_id), body)


@legacy_router.get('/sourcing/products/{product_id}/skus/{merchant_code}/pricing')
async def product_sku_pricing(product_id: str, merchant_code: str, request: Request, response: Response, svc: Service, principal: Reader):
    response.headers['Cache-Control'] = 'no-store'
    return await pricing.read_by_product(svc, principal, product_id, merchant_code, request.app.state.settings,
                                         getattr(request.app.state, 'product_library_transport', None))


@legacy_router.get('/candidates/{candidate_id}/sourcing/skus/{sku_id}/pricing-plan')
def get_pricing_plan(candidate_id: UUID, sku_id: str, response: Response, svc: Service, principal: Reader):
    response.headers['Cache-Control'] = 'no-store'
    return pricing.read(svc, principal, str(candidate_id), sku_id)


@legacy_router.get('/candidates/{candidate_id}/sourcing/pricing-plan')
def get_product_pricing_plan(candidate_id: UUID, response: Response, svc: Service, principal: Reader):
    response.headers['Cache-Control'] = 'no-store'
    return product_pricing.read(svc, principal, str(candidate_id))


@legacy_router.put('/candidates/{candidate_id}/sourcing/pricing-plan')
def put_product_pricing_plan(candidate_id: UUID, body: product_pricing.ProductPricingInput, svc: Service, principal: Writer):
    return product_pricing.save(svc, principal, str(candidate_id), body)


@legacy_router.post('/candidates/{candidate_id}/sourcing/pricing-correction')
async def correct_transferred_pricing(candidate_id: UUID, body: pricing_correction.CorrectionInput,
                                      request: Request, svc: Service, principal: Writer):
    return await run_in_threadpool(lambda: asyncio.run(pricing_correction.correct(
        svc, principal, str(candidate_id), body, request.app.state.settings,
        getattr(request.app.state, 'product_library_transport', None))))


@legacy_router.put('/candidates/{candidate_id}/sourcing/skus/{sku_id}/pricing-plan')
def put_pricing_plan(candidate_id: UUID, sku_id: str, body: pricing.PricingInput, svc: Service, principal: Writer):
    return pricing.save(svc, principal, str(candidate_id), sku_id, body)


@lookup_router.get('/sku/{merchant_code}')
def sku_sourcing(merchant_code: str, svc: Service, principal: Reader):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    if not merchant_code or len(merchant_code) > 200 or any(ord(char) < 32 for char in merchant_code):
        raise DomainError(404, 'SKU 货源不存在')
    query = (select(SourceMatch, Candidate, SourceOffer, CapturedProduct.payload_sha256)
             .join(Candidate, Candidate.id == SourceMatch.candidate_id)
             .join(SourceOffer, SourceOffer.id == SourceMatch.offer_id)
             .outerjoin(CapturedProduct, CapturedProduct.candidate_id == Candidate.id)
             .where(SourceMatch.merchant_code == merchant_code))
    if principal.groups is not None:
        query = query.where(Candidate.group_id.in_(principal.groups))
    rows = svc.session.execute(query.order_by(SourceMatch.created_at, SourceMatch.id)).all()
    keys = {(row.SourceMatch.candidate_id, row.SourceMatch.sku_id) for row in rows}
    if not keys:
        raise DomainError(404, 'SKU 货源不存在')
    if len(keys) != 1:
        raise DomainError(409, 'SKU 编码存在重复，请先核对')
    candidate_id, sku_id = next(iter(keys))
    images = supplier_sku_images(svc.session, candidate_id, [entry.SourceMatch for entry in rows],
                                 [entry.SourceOffer for entry in rows])
    matches = []
    for entry in rows:
        match = entry.SourceMatch
        stale = (entry.payload_sha256 is None or (match.ai_info or {}).get('captureVersion') != entry.payload_sha256)
        matches.append({**service.match_read(match, images.get(match.id)), 'offer':service.offer_read(entry.SourceOffer), 'stale':stale})
    selected = next((item for item in matches if item['selected'] and not item['stale']), None)
    return {'candidateId':candidate_id, 'skuId':sku_id, 'merchantCode':merchant_code,
            'selected':selected, 'candidates':matches}


@router.get('/ai-draft')
def get_ai_draft(candidate_id: UUID, svc: Service, principal: Reader):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    return read_ai_draft(svc, principal, str(candidate_id))


@router.put('/ai-draft')
def put_ai_draft(candidate_id: UUID, body: DraftInput, svc: Service, principal: Writer):
    return save_ai_draft(svc, principal, str(candidate_id), body)


@legacy_router.patch('/candidates/{candidate_id}/sourcing/skus/{sku_id}/sale-price')
def update_sale_price(candidate_id: UUID, sku_id: str, body: SalePriceInput, svc: Service, principal: Writer):
    return set_sale_price(svc, principal, str(candidate_id), sku_id, body)


@router.post('/transfer')
async def transfer(candidate_id: UUID, body: TransferInput, request: Request, svc: Service, principal: Writer):
    # The service uses synchronous database row locks as well as async HTTP.
    # Keep the whole operation off the ASGI event loop so a contending lock
    # cannot prevent another request from releasing its transaction.
    return await run_in_threadpool(lambda: asyncio.run(transfer_product(
        svc, principal, str(candidate_id), body, request.app.state.settings,
        getattr(request.app.state, 'product_library_transport', None))))


@router.get('')
def workspace(candidate_id: UUID, svc: Service, principal: Reader):
    return service.workspace(svc, principal, str(candidate_id))


@router.get('/product')
async def source_product(candidate_id: UUID, request: Request, svc: Service, principal: Reader):
    return await service.current_product(svc, principal, str(candidate_id), request.app.state.settings,
                                         getattr(request.app.state, 'product_library_transport', None))


@router.get('/product/images/{position}')
async def source_product_image(candidate_id: UUID, position: int, request: Request, svc: Service, principal: Reader):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    if not 0 <= position <= 100000:
        raise DomainError(404, '商品 SKU 图片不存在')
    candidate = svc.candidate(principal, str(candidate_id))
    content, content_type = await product_image(svc, candidate, request.app.state.settings, position,
        transport=getattr(request.app.state, 'product_library_transport', None))
    return Response(content, media_type=content_type, headers={'Cache-Control': 'private, no-store',
                                                               'X-Content-Type-Options': 'nosniff'})


@router.post('/offers', status_code=201)
def add_offer(candidate_id: UUID, body: OfferInput, svc: Service, principal: Writer):
    return service.add_offer(svc, principal, str(candidate_id), body)


@router.put('/offers/{offer_id}')
def edit_offer(candidate_id: UUID, offer_id: UUID, body: OfferInput, svc: Service, principal: Writer):
    return service.edit_offer(svc, principal, str(candidate_id), str(offer_id), body)


@router.delete('/offers/{offer_id}', status_code=204)
def delete_offer(candidate_id: UUID, offer_id: UUID, svc: Service, principal: Writer):
    service.delete_offer(svc, principal, str(candidate_id), str(offer_id))
    return Response(status_code=204)


@router.post('/offers/{offer_id}/matches', status_code=201)
async def add_match(candidate_id: UUID, offer_id: UUID, body: MatchInput, request: Request, svc: Service, principal: Writer):
    return await run_in_threadpool(lambda: asyncio.run(service.add_match(
        svc, principal, str(candidate_id), str(offer_id), body, request.app.state.settings,
        getattr(request.app.state, 'product_library_transport', None))))


@router.put('/matches/{match_id}')
def edit_match(candidate_id: UUID, match_id: UUID, body: MatchEdit, svc: Service, principal: Writer):
    return service.edit_match(svc, principal, str(candidate_id), str(match_id), body)


@router.patch('/matches/{match_id}/selection')
async def select_match(candidate_id: UUID, match_id: UUID, body: MatchSelection, request: Request, svc: Service, principal: Writer):
    return await run_in_threadpool(lambda: asyncio.run(service.select_match(
        svc, principal, str(candidate_id), str(match_id), body.selected, request.app.state.settings,
        getattr(request.app.state, 'product_library_transport', None))))


@router.delete('/matches/{match_id}', status_code=204)
def delete_match(candidate_id: UUID, match_id: UUID, svc: Service, principal: Writer):
    service.delete_match(svc, principal, str(candidate_id), str(match_id))
    return Response(status_code=204)
