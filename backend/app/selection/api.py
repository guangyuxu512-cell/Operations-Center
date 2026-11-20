from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import Principal
from app.selection.schemas import CandidateCreate, CandidateMove, GroupCreate, GroupRename, RunSubmission, SourceDecision, StrategyCreate, StrategyUpdate
from app.selection.execution import categories_result, create_categories, create_run, recent_runs, run_result
from app.selection.collector import status as collection_status, submit as submit_collection
from app.selection.service import DomainError, SelectionService, candidate_read


router = APIRouter(prefix="/api/v1")


def service(request: Request):
    with request.app.state.database.session() as session:
        yield SelectionService(session)


Service = Annotated[SelectionService, Depends(service)]


@router.get("/capabilities")
def capabilities(request: Request, _principal: Annotated[Principal, Depends(require_api_access)]):
    settings = request.app.state.settings
    return {"selectionExecution": bool(settings.selection_enabled and settings.center_origin
                                        and settings.center_token and settings.public_origin),
            "centralSchedule": False, "collector": bool(settings.collector_enabled and settings.collector_origin
                                                             and settings.collector_submit_token)}


@router.get("/groups")
@router.get("/product-groups")
def groups(svc: Service, principal: Annotated[Principal, Depends(require_permission("group.read"))]):
    return {"groups": svc.groups(principal)}


@router.post("/groups", status_code=201)
def create_group(body: GroupCreate, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("group.create"))]):
    return svc.create_group(principal, body.name, body.purpose)


@router.patch("/groups/{group_id}")
def rename_group(group_id: UUID, body: GroupRename, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("group.update"))]):
    return svc.rename_group(principal, str(group_id), body.name)


@router.delete("/groups/{group_id}", status_code=204)
def delete_group(group_id: UUID, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("group.delete"))]):
    svc.delete_group(principal, str(group_id))
    return Response(status_code=204)


@router.get("/candidates")
def candidates(svc: Service, principal: Annotated[Principal, Depends(require_permission("candidate.read"))],
               group_id: Annotated[UUID | None, Query(alias="groupId")] = None,
               today: bool = False, offset: Annotated[int, Query(ge=0)] = 0,
               limit: Annotated[int, Query(ge=1, le=200)] = 20):
    return svc.candidates(principal, str(group_id) if group_id else None, today, offset, limit)


@router.post("/candidates", status_code=201)
def create_candidate(body: CandidateCreate, svc: Service,
                     principal: Annotated[Principal, Depends(require_permission("candidate.write"))]):
    return svc.create_candidate(principal, body)


@router.get("/candidates/{candidate_id}")
def candidate(candidate_id: UUID, svc: Service,
              principal: Annotated[Principal, Depends(require_permission("candidate.read"))]):
    return candidate_read(svc.candidate(principal, str(candidate_id)))


@router.patch("/candidates/{candidate_id}/source")
def decide_source(candidate_id: UUID, body: SourceDecision, svc: Service,
                  principal: Annotated[Principal, Depends(require_permission("candidate.source"))]):
    return svc.decide_source(principal, str(candidate_id), body)


@router.patch("/candidates/{candidate_id}/group")
def move_candidate(candidate_id: UUID, body: CandidateMove, svc: Service,
                   principal: Annotated[Principal, Depends(require_permission("candidate.move"))]):
    return svc.move_candidate(principal, str(candidate_id), str(body.group_id))


@router.post('/candidates/{candidate_id}/collection', status_code=202)
async def collect_candidate(candidate_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.submit'))]):
    return await submit_collection(svc, principal, str(candidate_id), request.app.state.settings,
                                   transport=getattr(request.app.state, 'collector_transport', None))


@router.get('/candidates/{candidate_id}/collection')
async def get_candidate_collection(candidate_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.read'))]):
    return await collection_status(svc, principal, str(candidate_id), request.app.state.settings,
                                    transport=getattr(request.app.state, 'collector_transport', None))


@router.get("/strategies")
def strategies(svc: Service, principal: Annotated[Principal, Depends(require_permission("strategy.read"))]):
    return {"items": svc.strategies(principal)}


@router.post("/strategies", status_code=201)
def create_strategy(body: StrategyCreate, svc: Service,
                    principal: Annotated[Principal, Depends(require_permission("strategy.write"))]):
    return svc.create_strategy(principal, body)


@router.put("/strategies/{strategy_id}")
def update_strategy(strategy_id: UUID, body: StrategyUpdate, svc: Service,
                    principal: Annotated[Principal, Depends(require_permission("strategy.write"))]):
    return svc.update_strategy(principal, str(strategy_id), body)


@router.post("/strategies/{strategy_id}/runs", status_code=202)
def run_strategy(strategy_id: UUID, body: RunSubmission, request: Request, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("selection.run"))]):
    svc.allow_strategies(principal)
    return create_run(svc.session, request.app.state.settings, str(strategy_id),
                      str(body.submission_key), body.expected_version)


@router.post('/selection-categories', status_code=202)
async def request_categories(request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    svc.allow_strategies(principal)
    return await create_categories(svc.session, request.app.state.settings,
                                   transport=getattr(request.app.state, 'center_transport', None))


@router.get('/selection-categories/{query_id}')
def get_categories(query_id: UUID, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.read'))]):
    svc.allow_strategies(principal)
    return categories_result(svc.session, str(query_id))


@router.get('/selection-runs/{run_id}')
def get_run(run_id: UUID, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.read'))]):
    svc.allow_strategies(principal)
    return run_result(svc.session, str(run_id))


@router.get('/selection-runs')
def list_runs(svc: Service, principal: Annotated[Principal, Depends(require_permission('selection.read'))],
              limit: Annotated[int, Query(ge=1, le=100)] = 30):
    svc.allow_strategies(principal)
    return recent_runs(svc.session, limit)
