from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import Principal
from app.selection.schemas import CandidateCreate, CandidateMove, GroupCreate, GroupRename, SourceDecision, StrategyCreate, StrategyUpdate
from app.selection.service import DomainError, SelectionService, candidate_read


router = APIRouter(prefix="/api/v1")


def service(request: Request):
    with request.app.state.database.session() as session:
        yield SelectionService(session)


Service = Annotated[SelectionService, Depends(service)]


@router.get("/capabilities")
def capabilities(_principal: Annotated[Principal, Depends(require_api_access)]):
    return {"selectionExecution": False, "centralSchedule": False, "collector": False}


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


@router.post("/strategies/{strategy_id}/runs")
def run_strategy(strategy_id: UUID, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("selection.run"))]):
    svc.allow_strategies(principal)
    if svc.repo.strategy(str(strategy_id)) is None:
        raise DomainError(404, "选品策略不存在")
    raise DomainError(503, "Worker 选品能力尚未接入")
