from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import Principal
from sqlalchemy import select

from app.selection import collector_logs
from app.selection.schemas import BasicSubmission, CandidateCreate, CandidateMove, CandidateSelection, CategoryQueryInput, CollectionOptions, DirectRunSubmission, GroupCreate, GroupRename, LedgerBinding, RunSubmission, ScheduleUpdate, ScheduledSubmission, SourceDecision, StrategyCreate, StrategyUpdate
from app.selection.basic import create_basic_request, read_basic_request
from app.selection.category_catalog import catalog
from app.selection.execution import (
    categories_result, create_categories, create_direct_run, create_run, recent_runs,
    refresh_missing_categories, run_read, run_result, selection_routes, selection_shops,
)
from app.selection.center_client import CenterClient, CenterError
from app.selection.models import SelectionRun, Strategy
from app.selection.collector import status as collection_status, submit as submit_collection
from app.selection.collector import windows as collection_windows
from app.selection import attribute_backfill, capture_correction
from app.selection.native_schemas import AttributeBackfillBatch, NativeWorkerSync
from app.selection.service import DomainError, SelectionService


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
            "selectionAutoWriteback": settings.selection_auto_writeback_enabled,
            "centralSchedule": bool(settings.local_schedule_enabled or (settings.central_schedule_enabled and settings.center_origin
                                    and settings.center_token and settings.center_team_id)), "collector": bool(settings.collector_enabled and
                                         (settings.native_collector_enabled or (settings.collector_origin and
                                          (settings.collector_submit_token or settings.collector_dispatch_token)))),
            "collectorMultiWindow": bool(settings.collector_enabled and (settings.native_collector_enabled or
                                         (settings.collector_origin and settings.collector_dispatch_token))),
            "collectorNative": bool(settings.collector_enabled and settings.native_collector_enabled)}


@router.get("/groups")
@router.get("/product-groups")
def groups(svc: Service, principal: Annotated[Principal, Depends(require_permission("group.read"))]):
    result = {"groups": svc.groups(principal)}
    from app.ledger_rules import category_groups, group_rules
    if svc.session.info.get('shared_ledger') and not category_groups(svc.session) and principal.has("group.create"):
        result['ledgerRules'] = [dict(value=k, label=v[0]) for k,v in group_rules(svc.session).items()]
    return result


@router.post("/groups", status_code=201)
def create_group(body: GroupCreate, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("group.create"))]):
    return svc.create_group(principal, body.name, body.purpose, body.ledger_rule, body.ledger_window)


@router.put("/groups/{group_id}/ledger-rule")
def bind_group(group_id: UUID, body: LedgerBinding, svc: Service,
               principal: Annotated[Principal, Depends(require_permission("group.update"))]):
    return svc.bind_group(principal, str(group_id), body.ledger_rule, body.ledger_window)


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
               today: bool = False, selected_date: Annotated[date | None, Query(alias="selectedDate")] = None,
               ranking_date: Annotated[date | None, Query(alias="rankingDate")] = None,
               capture_incomplete: Annotated[bool, Query(alias="captureIncomplete")] = False,
               offset: Annotated[int, Query(ge=0)] = 0,
               limit: Annotated[int, Query(ge=1, le=200)] = 20):
    return svc.candidates(principal, str(group_id) if group_id else None, today, offset, limit, selected_date,
                          ranking_date, capture_incomplete)


@router.post("/candidates", status_code=201)
def create_candidate(body: CandidateCreate, svc: Service,
                     principal: Annotated[Principal, Depends(require_permission("candidate.write"))]):
    return svc.create_candidate(principal, body)


@router.get("/candidates/{candidate_id}")
def candidate(candidate_id: UUID, svc: Service,
              principal: Annotated[Principal, Depends(require_permission("candidate.read"))]):
    return svc.candidate_view(svc.candidate(principal, str(candidate_id)), principal)


@router.patch("/candidates/{candidate_id}/selection")
def set_candidate_selection(candidate_id: UUID, body: CandidateSelection, svc: Service,
                            principal: Annotated[Principal, Depends(require_permission("candidate.write"))]):
    return svc.set_candidate_selection(principal, str(candidate_id), str(body.selection_run_id))


@router.delete("/candidates/{candidate_id}", status_code=204)
def delete_candidate(candidate_id: UUID, svc: Service,
                     principal: Annotated[Principal, Depends(require_permission("candidate.delete"))]):
    svc.delete_candidate(principal, str(candidate_id))
    return Response(status_code=204)


@router.patch("/candidates/{candidate_id}/source")
def decide_source(candidate_id: UUID, body: SourceDecision, svc: Service,
                  principal: Annotated[Principal, Depends(require_permission("candidate.source"))]):
    return svc.decide_source(principal, str(candidate_id), body)


@router.patch("/candidates/{candidate_id}/group")
def move_candidate(candidate_id: UUID, body: CandidateMove, svc: Service, request: Request,
                   principal: Annotated[Principal, Depends(require_permission("candidate.move"))]):
    request.state.log_context = {}
    return svc.move_candidate(principal, str(candidate_id), str(body.group_id), audit=request.state.log_context)


@router.post('/candidates/{candidate_id}/collection', status_code=202)
async def collect_candidate(candidate_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.submit'))], body: CollectionOptions | None = None):
    return await submit_collection(svc, principal, str(candidate_id), request.app.state.settings,
                                   browser_id=body.browser_id if body else None,
                                   group_id=str(body.group_id) if body and body.group_id else None,
                                   retry=body.retry if body else False,
                                   transport=getattr(request.app.state, 'collector_transport', None))


@router.get('/candidates/{candidate_id}/collection')
async def get_candidate_collection(candidate_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.read'))]):
    return await collection_status(svc, principal, str(candidate_id), request.app.state.settings,
                                    transport=getattr(request.app.state, 'collector_transport', None))


@router.get('/collection/windows')
async def get_collection_windows(request: Request, svc: Service, principal: Annotated[Principal, Depends(require_permission('collection.read'))]):
    return await collection_windows(principal, request.app.state.settings, service=svc,
                                    transport=getattr(request.app.state, 'collector_transport', None))


@router.get('/collection/attribute-backfill')
def list_attribute_backfill(svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.read'))],
        group_id: Annotated[UUID | None, Query(alias='groupId')] = None,
        cursor: UUID | None = None,
        state: Literal['missing', 'queued', 'running', 'saved', 'failed', 'all'] = 'missing',
        limit: Annotated[int, Query(ge=1, le=100)] = 50):
    return attribute_backfill.list_jobs(svc, principal, group_id=str(group_id) if group_id else None,
                                       after=str(cursor) if cursor else None, state=state, limit=limit)


@router.post('/collection/attribute-backfill', status_code=202)
def submit_attribute_backfill(body: AttributeBackfillBatch, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.submit'))]):
    settings = request.app.state.settings
    if not settings.collector_enabled or not settings.native_collector_enabled:
        raise DomainError(503, '运营中心采集尚未启用')
    return attribute_backfill.enqueue(svc, principal, [str(value) for value in body.candidate_ids],
                                      browser_id=body.browser_id, retry=body.retry)


@router.post('/collection/worker/logs')
def collector_observation(body: collector_logs.Observation, request: Request, svc: Service,
                          principal: Annotated[Principal, Depends(require_api_access)]):
    log = getattr(request.app.state, 'log_agent', None)
    return collector_logs.submit(svc.session, principal, body, log if hasattr(log, 'collector') else None)


@router.post('/collection/worker/sync')
def sync_native_worker(body: NativeWorkerSync, request: Request, svc: Service,
                       principal: Annotated[Principal, Depends(require_api_access)]):
    if not request.app.state.settings.collector_enabled or not request.app.state.settings.native_collector_enabled:
        raise DomainError(503, '运营中心采集尚未启用')
    from app.selection.native_collector import sync
    return sync(svc, principal, body, process_images=request.app.state.settings.capture_image_processing_enabled,
                extension_version=request.headers.get('X-Collector-Version'),
                update_ticket=request.headers.get('X-Collector-Update'))


@router.get('/candidates/{candidate_id}/capture')
def get_native_capture(candidate_id: UUID, svc: Service,
                       principal: Annotated[Principal, Depends(require_permission('collection.read'))]):
    from app.selection.native_collector import capture
    return capture(svc, principal, str(candidate_id))


@router.post('/candidates/{candidate_id}/capture/correction')
def correct_native_capture(candidate_id: UUID, body: capture_correction.CorrectionInput, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('collection.submit'))]):
    settings = request.app.state.settings
    if not settings.collector_enabled or not settings.native_collector_enabled:
        raise DomainError(503, '运营中心采集尚未启用')
    return capture_correction.correct(svc, principal, str(candidate_id), body)


@router.get("/strategies")
def strategies(svc: Service, principal: Annotated[Principal, Depends(require_permission("strategy.read"))],
               target_group_id: Annotated[UUID | None, Query(alias='targetGroupId')] = None):
    return {"items": svc.strategies(principal, str(target_group_id) if target_group_id else None)}


@router.post("/strategies", status_code=201)
def create_strategy(body: StrategyCreate, svc: Service,
                    principal: Annotated[Principal, Depends(require_permission("strategy.write"))]):
    return svc.create_strategy(principal, body)


@router.put("/strategies/{strategy_id}")
def update_strategy(strategy_id: UUID, body: StrategyUpdate, svc: Service,
                    principal: Annotated[Principal, Depends(require_permission("strategy.write"))]):
    return svc.update_strategy(principal, str(strategy_id), body)


@router.delete("/strategies/{strategy_id}", status_code=204)
def delete_strategy(strategy_id: UUID, svc: Service,
                    principal: Annotated[Principal, Depends(require_permission("strategy.write"))]):
    svc.delete_strategy(principal, str(strategy_id))
    return Response(status_code=204)


def _schedule_strategy(svc: SelectionService, principal: Principal, strategy_id: UUID) -> Strategy:
    return svc.strategy(principal, str(strategy_id))


async def _center_schedule(request: Request, method: str, strategy_id: UUID, *, body=None, runs=False):
    settings = request.app.state.settings
    if not settings.central_schedule_enabled or not settings.center_team_id:
        raise DomainError(503, '定时选品尚未启用')
    center = CenterClient(settings, transport=getattr(request.app.state, 'center_transport', None))
    path = f'/api/v1/operations-selection-schedules/{strategy_id}' + ('/runs' if runs else '')
    try:
        return await center._request(method, path, body=body)
    except CenterError as error:
        if error.code == 'CENTER_ACCESS_DENIED':
            raise DomainError(503, '中控定时授权不可用') from None
        raise DomainError(503 if error.retryable else 502, '中控定时暂不可用') from None


@router.get('/strategies/{strategy_id}/schedule')
async def strategy_schedule(strategy_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('strategy.schedule'))]):
    strategy = _schedule_strategy(svc, principal, strategy_id)
    if request.app.state.settings.local_schedule_enabled:
        from app.selection.schedules import read_schedule
        return {'schedule': read_schedule(svc.session, strategy)}
    return await _center_schedule(request, 'GET', strategy_id)


@router.put('/strategies/{strategy_id}/schedule')
async def update_strategy_schedule(strategy_id: UUID, body: ScheduleUpdate, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('strategy.schedule'))]):
    local_schedule = request.app.state.settings.local_schedule_enabled
    strategy = svc.strategy(principal, str(strategy_id), lock=local_schedule)
    if body.enabled and not strategy.enabled:
        raise DomainError(409, '请先启用策略')
    if body.enabled and not (strategy.conditions or {}).get('platformShopId'):
        raise DomainError(409, '请先为策略选择店铺')
    if local_schedule:
        from app.selection.schedules import update_schedule
        return {'schedule': update_schedule(svc.session, strategy, body)}
    return await _center_schedule(request, 'PUT', strategy_id,
        body={'name': strategy.name, **body.model_dump()})


@router.get('/strategies/{strategy_id}/schedule/runs')
async def strategy_schedule_runs(strategy_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('strategy.schedule'))]):
    _schedule_strategy(svc, principal, strategy_id)
    if request.app.state.settings.local_schedule_enabled:
        from app.selection.schedules import list_runs
        return {'items': list_runs(svc.session, str(strategy_id))}
    return await _center_schedule(request, 'GET', strategy_id, runs=True)


@router.post('/internal/scheduled-selection', status_code=202)
def scheduled_selection(body: ScheduledSubmission, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.schedule.trigger'))]):
    svc.allow_strategies(principal)
    existing = svc.session.scalar(select(SelectionRun).where(SelectionRun.submission_key == str(body.submission_key)))
    if existing:
        if existing.strategy_id != str(body.strategy_id) or existing.conditions.get('endDate') is not None:
            raise DomainError(409, '提交标识已用于其他选品任务')
        return run_read(existing)
    if request.app.state.settings.local_schedule_enabled:
        # Allow acknowledgement of an already accepted legacy submission,
        # but never start a second run from the retired central scheduler.
        raise DomainError(409, '原中控定时入口已停用')
    strategy = _schedule_strategy(svc, principal, body.strategy_id)
    if not strategy.enabled:
        raise DomainError(409, '策略已停用')
    return create_run(svc.session, request.app.state.settings, str(body.strategy_id),
                      str(body.submission_key), strategy.version)


@router.post("/strategies/{strategy_id}/runs", status_code=202)
def run_strategy(strategy_id: UUID, body: RunSubmission, request: Request, svc: Service,
                 principal: Annotated[Principal, Depends(require_permission("selection.run"))]):
    svc.strategy(principal, str(strategy_id))
    return create_run(svc.session, request.app.state.settings, str(strategy_id),
                      str(body.submission_key), body.expected_version, end_date=body.end_date)


@router.post('/selection-runs', status_code=202)
def run_direct(body: DirectRunSubmission, request: Request, svc: Service,
               principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    svc.allow_strategies(principal)
    return create_direct_run(svc.session, request.app.state.settings, body.conditions, str(body.submission_key),
                             end_date=body.end_date)


@router.post('/selection-basic', status_code=202)
def request_basic(body: BasicSubmission, request: Request, svc: Service,
                  principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    svc.allow_strategies(principal)
    return create_basic_request(svc.session, request.app.state.settings, body)


@router.get('/selection-basic/{request_id}')
def basic_request(request_id: UUID, svc: Service,
                  principal: Annotated[Principal, Depends(require_permission('selection.read'))]):
    svc.allow_strategies(principal)
    return read_basic_request(svc.session, str(request_id))


@router.get('/selection-shops')
async def mapped_selection_shops(request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    return await selection_shops(request.app.state.settings,
                                 transport=getattr(request.app.state, 'center_transport', None))


@router.get('/selection-categories')
async def category_catalog(request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.read'))],
        include_plans: bool = Query(False, alias='includePlans')):
    if not principal.has('selection.run'):
        raise DomainError(403, '当前 Token 没有查看选品店铺的权限')
    if include_plans and not (principal.has('strategy.read') and principal.has('strategy.schedule')):
        raise DomainError(403, '当前 Token 没有查看选品策略和定时计划的权限')
    settings = request.app.state.settings
    if include_plans and not settings.local_schedule_enabled:
        raise DomainError(503, '运营中心本地定时选品尚未启用')
    shops = await selection_routes(settings, transport=getattr(request.app.state, 'center_transport', None))
    return catalog(svc.session, shops, plans_for=principal if include_plans else None)


@router.post('/selection-categories/refresh', status_code=202)
async def refresh_catalog(request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    settings = request.app.state.settings
    routes = await selection_routes(settings, transport=getattr(request.app.state, 'center_transport', None))
    return refresh_missing_categories(svc.session, settings, routes)


@router.post('/selection-categories', status_code=202)
async def request_categories(request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.run'))],
        body: CategoryQueryInput | None = None):
    return await create_categories(svc.session, request.app.state.settings,
                                   platform_shop_id=body.platform_shop_id if body else None,
                                   transport=getattr(request.app.state, 'center_transport', None))


@router.get('/selection-categories/{query_id}')
def get_categories(query_id: UUID, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.read'))]):
    return categories_result(svc.session, str(query_id))


@router.get('/selection-runs/{run_id}')
def get_run(run_id: UUID, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.read'))],
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int | None, Query(ge=1, le=200)] = None):
    run = svc.session.get(SelectionRun, str(run_id))
    if run is None or (principal.groups is not None and run.target_group_id not in principal.groups):
        raise DomainError(404, '选品任务不存在')
    if offset and limit is None:
        raise DomainError(422, '分页需要指定 limit')
    return run_result(svc.session, str(run_id), offset, limit)


@router.post('/selection-runs/{run_id}/writeback/retry', status_code=202)
def retry_writeback(run_id: UUID, request: Request, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('selection.run'))]):
    if not principal.has('candidate.write'):
        raise DomainError(403, '需要候选商品写入权限')
    run = svc.session.scalar(select(SelectionRun).where(SelectionRun.id == str(run_id)).with_for_update())
    if run is None or (principal.groups is not None and run.target_group_id not in principal.groups):
        raise DomainError(404, '选品任务不存在')
    if not request.app.state.settings.selection_auto_writeback_enabled or run.writeback_state == 'disabled':
        raise DomainError(409, '该任务未启用自动入池')
    if run.state not in ('succeeded', 'partial'):
        raise DomainError(409, '选品任务尚未结束')
    if run.writeback_state == 'partial':
        run.writeback_state, run.writeback_error = 'pending', None
        svc.commit()
    return run_read(run)


@router.get('/selection-runs')
def list_runs(svc: Service, principal: Annotated[Principal, Depends(require_permission('selection.read'))],
              limit: Annotated[int, Query(ge=1, le=100)] = 30):
    return recent_runs(svc.session, limit, principal.groups)
