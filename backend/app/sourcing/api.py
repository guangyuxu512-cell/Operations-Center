from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.sourcing import service
from app.sourcing.ai_draft import DraftInput, read as read_ai_draft, save as save_ai_draft
from app.sourcing.transfer import TransferInput, transfer as transfer_product
from app.sourcing.schemas import MatchEdit, MatchInput, MatchSelection, OfferInput
from app.sourcing.product_library import image as product_image
from app.selection.service import DomainError

router = APIRouter(prefix='/api/v1/candidates/{candidate_id}/sourcing', tags=['sourcing'])
Reader = Annotated[Principal, Depends(require_permission('candidate.read'))]
Writer = Annotated[Principal, Depends(require_permission('candidate.source'))]


@router.get('/ai-draft')
def get_ai_draft(candidate_id: UUID, svc: Service, principal: Reader):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    return read_ai_draft(svc, principal, str(candidate_id))


@router.put('/ai-draft')
def put_ai_draft(candidate_id: UUID, body: DraftInput, svc: Service, principal: Writer):
    return save_ai_draft(svc, principal, str(candidate_id), body)


@router.post('/transfer')
async def transfer(candidate_id: UUID, body: TransferInput, request: Request, svc: Service, principal: Writer):
    return await transfer_product(svc, principal, str(candidate_id), body, request.app.state.settings,
                                  getattr(request.app.state, 'product_library_transport', None))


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
    return await service.add_match(svc, principal, str(candidate_id), str(offer_id), body, request.app.state.settings,
                                   getattr(request.app.state, 'product_library_transport', None))


@router.put('/matches/{match_id}')
def edit_match(candidate_id: UUID, match_id: UUID, body: MatchEdit, svc: Service, principal: Writer):
    return service.edit_match(svc, principal, str(candidate_id), str(match_id), body)


@router.patch('/matches/{match_id}/selection')
async def select_match(candidate_id: UUID, match_id: UUID, body: MatchSelection, request: Request, svc: Service, principal: Writer):
    return await service.select_match(svc, principal, str(candidate_id), str(match_id), body.selected,
                                      request.app.state.settings, getattr(request.app.state, 'product_library_transport', None))


@router.delete('/matches/{match_id}', status_code=204)
def delete_match(candidate_id: UUID, match_id: UUID, svc: Service, principal: Writer):
    service.delete_match(svc, principal, str(candidate_id), str(match_id))
    return Response(status_code=204)
