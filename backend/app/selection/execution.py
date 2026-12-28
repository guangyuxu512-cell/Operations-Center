"""Persist selection requests and dispatch only through existing Worker APIs."""
from datetime import UTC, date, datetime
import hashlib
import time
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.selection.category_catalog import ACTIVE_DISPATCH_STATES, active_query, catalog, latest_response, usable_tree
from app.selection.center_client import CenterClient, CenterError, EligibleShop
from app.selection.models import Group, READY_GROUP_ID, SelectionDispatch, SelectionItem, SelectionRun, Strategy
from app.selection.request_mapping import SelectionMappingError, prepare_selection
from app.selection.schemas import StrategyConditions
from app.selection.service import DomainError


def run_read(row: SelectionRun) -> dict:
    return {'runId': row.id, 'submissionKey': row.submission_key, 'strategyId': row.strategy_id, 'strategyVersion': row.strategy_version,
            'state': row.state, 'errorCode': row.error_code, 'createdAt': row.created_at, 'updatedAt': row.updated_at,
            'targetGroupId':row.target_group_id, 'writebackState':row.writeback_state,
            'written':row.writeback_written, 'dup':row.writeback_dup, 'skippedTerminal':row.writeback_skipped_terminal,
            'failed':row.writeback_failed, 'writebackAt':row.writeback_at, 'writebackErrorCode':row.writeback_error}


def create_run(session: Session, settings: Settings, strategy_id: str, submission_key: str, expected_version: int,
               *, end_date: date | None = None, commit: bool = True) -> dict:
    if not settings.selection_enabled:
        raise DomainError(503, 'Worker 选品尚未启用')
    existing = session.scalar(select(SelectionRun).where(SelectionRun.submission_key == submission_key))
    if existing:
        if (existing.strategy_id != strategy_id or existing.strategy_version != expected_version
                or existing.conditions.get('endDate') != (end_date.isoformat() if end_date else None)):
            raise DomainError(409, '提交标识已用于其他选品任务')
        return run_read(existing)
    strategy = session.scalar(select(Strategy).where(Strategy.id == strategy_id, Strategy.deleted_at.is_(None))
                              .with_for_update().execution_options(populate_existing=True))
    if strategy is None:
        raise DomainError(404, '选品策略不存在')
    if strategy.version != expected_version:
        raise DomainError(409, '策略已更新，请刷新后重试')
    if not strategy.enabled:
        raise DomainError(409, '策略已停用')
    try:
        conditions = StrategyConditions.model_validate(strategy.conditions)
        prepare_selection(conditions, datetime.now(UTC), end_date=end_date)
    except (ValueError, SelectionMappingError):
        raise DomainError(422, '选品条件不受支持或不完整') from None
    if not conditions.platform_shop_id:
        raise DomainError(409, '请先为策略选择店铺')
    target_group_id = strategy.target_group_id or READY_GROUP_ID
    if session.scalar(select(Group.id).where(Group.id == target_group_id).with_for_update()) is None:
        raise DomainError(409, '策略目标分组已不存在')
    if strategy.auto_writeback and (conditions.ai_criteria or conditions.bad_comment_rate_max is not None
                                    or conditions.first_on_shelf_after is not None):
        raise DomainError(422, '自动入池包含未自动判断的条件')
    now = int(time.time())
    run_conditions = dict(strategy.conditions)
    if end_date is not None:
        run_conditions['endDate'] = end_date.isoformat()
    row = SelectionRun(id=str(uuid4()), submission_key=submission_key, strategy_id=strategy.id,
        strategy_version=strategy.version, conditions=run_conditions, target_group_id=target_group_id,
        writeback_state='pending' if settings.selection_auto_writeback_enabled and strategy.auto_writeback else 'disabled',
        state='queued', created_at=now, updated_at=now)
    session.add(row)
    from app.reporting.events import selection_status
    selection_status(session, row)
    try:
        if commit:
            session.commit()
        else:
            session.flush()
    except IntegrityError:
        session.rollback()
        if not commit:
            raise
        existing = session.scalar(select(SelectionRun).where(SelectionRun.submission_key == submission_key))
        if (existing and existing.strategy_id == strategy_id and existing.strategy_version == expected_version
                and existing.conditions.get('endDate') == (end_date.isoformat() if end_date else None)):
            return run_read(existing)
        raise DomainError(409, '提交标识已用于其他选品任务') from None
    return run_read(row)


def create_direct_run(session: Session, settings: Settings, conditions: StrategyConditions, submission_key: str,
                      *, end_date: date | None = None) -> dict:
    """Run the existing selection flow without creating a reusable strategy."""
    if not settings.selection_enabled:
        raise DomainError(503, 'Worker 选品尚未启用')
    data = conditions.model_dump(mode='json', by_alias=True)
    if end_date is not None:
        data['endDate'] = end_date.isoformat()
    existing = session.scalar(select(SelectionRun).where(SelectionRun.submission_key == submission_key))
    if existing:
        if existing.strategy_id is not None or existing.conditions != data:
            raise DomainError(409, '提交标识已用于其他选品任务')
        return run_read(existing)
    try:
        prepare_selection(conditions, datetime.now(UTC), end_date=end_date)
    except (ValueError, SelectionMappingError):
        raise DomainError(422, '选品条件不受支持或不完整') from None
    if not conditions.platform_shop_id:
        raise DomainError(409, '请先选择店铺')
    now = int(time.time())
    row = SelectionRun(id=str(uuid4()), submission_key=submission_key, strategy_id=None, strategy_version=None,
        conditions=data, state='queued', created_at=now, updated_at=now)
    session.add(row)
    from app.reporting.events import selection_status
    selection_status(session, row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(SelectionRun).where(SelectionRun.submission_key == submission_key))
        if existing and existing.strategy_id is None and existing.conditions == data:
            return run_read(existing)
        raise DomainError(409, '提交标识已用于其他选品任务') from None
    return run_read(row)


def run_result(session: Session, run_id: str, offset: int = 0, limit: int | None = None) -> dict:
    row = session.get(SelectionRun, run_id)
    if row is None:
        raise DomainError(404, '选品任务不存在')
    item_query = select(SelectionItem).where(SelectionItem.run_id == run_id).order_by(
        SelectionItem.rank.asc().nullslast(), SelectionItem.product_id)
    total = None
    if limit is not None:
        total = session.scalar(select(func.count()).select_from(SelectionItem).where(SelectionItem.run_id == run_id)) or 0
        item_query = item_query.offset(offset).limit(limit)
    items = session.scalars(item_query).all()
    errors = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run_id,
        SelectionDispatch.state == 'failed').order_by(SelectionDispatch.updated_at, SelectionDispatch.id)).all()
    request = SelectionDispatch.request
    if session.get_bind().dialect.name == 'postgresql':
        begin_is_string = func.json_typeof(request['begin_date']) == 'string'
        end_is_string = func.json_typeof(request['end_date']) == 'string'
    else:
        begin_is_string = func.json_type(request, '$.begin_date') == 'text'
        end_is_string = func.json_type(request, '$.end_date') == 'text'
    ranges = set(session.execute(select(request['begin_date'].as_string(), request['end_date'].as_string())
        .where(SelectionDispatch.run_id == run_id, SelectionDispatch.operation == 'rank',
               SelectionDispatch.state == 'processed', begin_is_string, end_is_string)
        .distinct().limit(3)).all())
    # The only alternate scope is the existing seven-day window shifted one day earlier.
    actual = min(ranges) if 0 < len(ranges) <= 2 else None
    date_range = {'beginDate': actual[0], 'endDate': actual[1]} if actual else None
    result = {**run_read(row), 'actualDateRange': date_range, 'errorDetails': [
        {'operation': step.operation, 'code': step.error_code,
         'platformCode': step.result.get('platform_code') if isinstance(step.result, dict) else None}
        for step in errors], 'items': [
        {'productId': item.product_id, 'rank': item.rank, 'categoryPath': item.category_path,
         'rankData': item.rank_data, 'basicData': item.basic_data, 'basicState': item.basic_state}
        for item in items]}
    result['shopChanges'] = shop_changes(session, [run_id]).get(run_id, [])
    if limit is not None:
        result.update({'itemsTotal': total, 'itemsOffset': offset, 'itemsLimit': limit,
                       'itemsHasMore': offset + len(items) < total})
    return result


def shop_changes(session: Session, run_ids: list[str]) -> dict[str, list[dict]]:
    """Indexed by run_id. Return only route evidence, without platform payloads."""
    changes = {}
    if not run_ids:
        return changes
    d = SelectionDispatch
    routes = session.execute(select(d.run_id, d.request, d.platform_shop_id, d.created_at).where(
        d.run_id.in_(run_ids), d.operation == 'categories', d.request['routeReason'].as_string().is_not(None))
        .order_by(d.created_at, d.id))
    for run_id, r, shop, stamp in routes:
        if r.get('routedFromShopId'):
            changes.setdefault(run_id, []).append({'fromShopId': r['routedFromShopId'], 'toShopId': shop,
                'reason': r['routeReason'], 'operation': r.get('refusedOperation', 'categories'),
                'platformCode': r.get('platformCode'), 'sourceQueryId': r.get('refusedQueryId') or r.get('sourceQueryId'),
                'changedAt': stamp})
    return changes


def recent_runs(session: Session, limit: int = 30, allowed_groups=None) -> dict:
    query = select(SelectionRun, Strategy.name).outerjoin(Strategy, Strategy.id == SelectionRun.strategy_id)
    if allowed_groups is not None:
        query = query.where(SelectionRun.target_group_id.in_(allowed_groups))
    rows = session.execute(query.order_by(SelectionRun.created_at.desc(), SelectionRun.id.desc()).limit(limit)).all()
    return {'items': [{**run_read(row), 'strategyName': name or '临时选品'} for row, name in rows]}


def choose_shop(session: Session, shops: list[EligibleShop], *, interval: int,
                preferred: tuple[str, str] | None = None, excluded_platform_ids=(),
                basic: bool = False, device_limit: int = 5, interval_max: int | None = None,
                run_id: str | None = None, page_no: int | None = None,
                loads: dict[str, int] | None = None) -> EligibleShop | None:
    now = int(time.time())
    active = session.execute(select(SelectionDispatch.device_id, SelectionDispatch.operation).where(
        SelectionDispatch.state.in_(ACTIVE_DISPATCH_STATES))).all()
    active_counts = {}
    for device, _operation in active:
        active_counts[device] = active_counts.get(device, 0) + 1
    active_platforms = set(session.scalars(select(SelectionDispatch.platform_shop_id).where(
        SelectionDispatch.state.in_(ACTIVE_DISPATCH_STATES))).all())
    last_platform = {}
    for platform in {shop.platform_shop_id for shop in shops}:
        # Cached category trees are local records, not platform requests.
        last = session.execute(select(SelectionDispatch.id, SelectionDispatch.updated_at, SelectionDispatch.run_id,
                                      SelectionDispatch.operation, SelectionDispatch.request).where(
            SelectionDispatch.platform_shop_id == platform, SelectionDispatch.center_task_id.is_not(None),
            ~SelectionDispatch.state.in_(ACTIVE_DISPATCH_STATES))
            .order_by(SelectionDispatch.updated_at.desc(), SelectionDispatch.id.desc()).limit(1)).first()
        if last is not None:
            last_platform[platform] = last
    def ready_at(platform):
        last = last_platform.get(platform)
        if last is None:
            return 0
        previous = last.request if isinstance(last.request, dict) else {}
        next_page = (run_id is not None and page_no is not None and last.run_id == run_id
                     and last.operation == 'rank' and type(previous.get('page_no')) is int
                     and previous['page_no'] != page_no)
        lower = 3 if next_page else max(1, interval)
        upper = 6 if next_page else max(lower, interval_max if interval_max is not None else lower)
        # A stable sample per completion survives process/device changes.  The
        # extra second protects the lower bound despite integer timestamps.
        spread = max(1, upper - lower)
        gap = lower + int.from_bytes(hashlib.sha256(last.id.encode()).digest()[:4], 'big') % spread
        return last.updated_at + 1 + gap
    choices = [shop for shop in shops if active_counts.get(shop.device_id, 0) < device_limit
               and shop.platform_shop_id not in active_platforms
               and shop.platform_shop_id not in excluded_platform_ids
               and now >= ready_at(shop.platform_shop_id)
               and (preferred is None or (shop.device_id, shop.local_shop_id) == preferred)]
    if loads is not None:
        choices = [s for s in choices if s.compass_current] or choices
    loads = loads or {}
    return min(choices, key=lambda s: (loads.get(s.platform_shop_id, 0), ready_at(s.platform_shop_id),
                                       s.device_id, s.local_shop_id),
               default=None)


def new_dispatch(session: Session, shop: EligibleShop, operation: str, values: dict, run_id: str | None = None,
                 *, basic_request_id: str | None = None, commit: bool = True,
                 direct: bool = False) -> SelectionDispatch:
    now, identifier = int(time.time()), str(uuid4())
    row = SelectionDispatch(id=identifier, run_id=run_id, basic_request_id=basic_request_id, device_id=shop.device_id,
        local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id, operation=operation,
        request={**values, 'operation': operation, 'correlation_id': identifier}, state='creating',
        execution_owner='direct' if direct else 'legacy',
        created_at=now, updated_at=now)
    session.add(row)
    if run_id and not basic_request_id:
        run = session.get(SelectionRun, run_id)
        if run is not None:
            run.state, run.error_code, run.updated_at = 'running', None, now
            from app.reporting.events import selection_status
            selection_status(session, run)
    try:
        if commit:
            session.commit()
        else:
            session.flush()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '店铺或设备正在执行选品，请稍后重试') from None
    return row


async def selection_routes(settings: Settings, *, transport=None):
    if not settings.selection_enabled:
        raise DomainError(503, 'Worker 选品尚未启用')
    try:
        mapped = await CenterClient(settings, transport=transport).mapped_shops()
    except CenterError:
        raise DomainError(503, '中控设备清单暂不可用') from None
    # Same per-shop tie-break as choose_shop, independent of inventory order.
    unique = {}
    for shop in sorted(mapped, key=lambda s: (not s.available, s.device_id, s.local_shop_id)):
        unique.setdefault(shop.platform_shop_id, shop)
    return sorted(unique.values(), key=lambda item: (item.shop_name, item.platform_shop_id))


async def selection_shops(settings: Settings, *, transport=None) -> dict:
    shops = await selection_routes(settings, transport=transport)
    return {'shops': [{'platformShopId': shop.platform_shop_id, 'shopName': shop.shop_name,
                       'available': shop.available, 'reason': shop.reason} for shop in shops]}


async def create_categories(session: Session, settings: Settings, *, platform_shop_id: str | None = None, transport=None) -> dict:
    if not settings.selection_enabled:
        raise DomainError(503, 'Worker 选品尚未启用')
    try:
        shops = await CenterClient(settings, transport=transport).available_shops()
    except CenterError:
        raise DomainError(503, '中控设备清单暂不可用') from None
    if platform_shop_id is not None:
        shops = [shop for shop in shops if shop.platform_shop_id == platform_shop_id]
        if not shops:
            raise DomainError(409, '所选店铺当前没有可用的罗盘会话')
    if not shops:
        raise DomainError(503, '没有可用的 Worker 店铺')
    shop = choose_shop(session, shops, interval=settings.shop_interval_seconds,
                       interval_max=settings.shop_interval_max_seconds, device_limit=settings.compass_basic_device_limit)
    target = shop or min(shops, key=lambda s: (s.device_id, s.local_shop_id))
    pending = active_query(session, target)
    if pending:
        return categories_result(session, pending.id)
    cached = latest_response(session, target, int(time.time()))
    if usable_tree(cached):
        return categories_result(session, cached.id)
    if shop is None:
        raise DomainError(503, '可用店铺正在执行任务，请稍后重试')
    return categories_result(session, dispatch_categories(session, settings, shop).id)


def dispatch_categories(session, settings, shop):
    try:
        return new_dispatch(session, shop, 'categories', {}, direct=settings.direct_rpa_enabled)
    except DomainError as error:
        # The existing per-shop unique index arbitrates simultaneous refreshes.
        row = active_query(session, shop) if error.status == 409 else None
        if not row:
            raise
        return row


def refresh_missing_categories(session, settings, routes):
    """One demand refresh for AI. Never probe unverified shops or replay refusals."""
    summary = catalog(session, routes)
    for shop, item in zip(routes, summary['shops'], strict=True):
        if item['state'] not in ('missing', 'invalid'):
            continue
        ready = choose_shop(session, [shop], interval=settings.shop_interval_seconds,
                            interval_max=settings.shop_interval_max_seconds,
                            device_limit=settings.compass_basic_device_limit)
        if not ready:
            item.update(state='busy', reason='WAITING_FOR_WORKER')
            continue
        try:
            row = dispatch_categories(session, settings, ready)
        except DomainError as error:
            if error.status != 409:
                raise
            item.update(state='busy', reason='WAITING_FOR_WORKER')
            continue
        item.update(queryId=row.id, state=row.state, reason=None)
    return summary


def categories_result(session: Session, query_id: str) -> dict:
    row = session.get(SelectionDispatch, query_id)
    if row is None or row.operation != 'categories':
        raise DomainError(404, '类目任务不存在')
    result = row.result if isinstance(row.result, dict) else {}
    return {'queryId': row.id, 'platformShopId': row.platform_shop_id, 'state': row.state,
            'fetchedAt': row.updated_at if row.center_task_id and row.state == 'success' else None,
            'data': result.get('data'),
            'errorCode': row.error_code, 'platformCode': result.get('platform_code')}


async def submit_creating_dispatches(app, center: CenterClient, *, exclude_ids=()) -> set[str]:
    """An uncertain POST is replayed with the same correlation ID, never a new task."""
    identifiers = set()
    if app.state.settings.direct_rpa_enabled:
        from app.rpa_queue.service import enqueue
        with app.state.database.sessions.begin() as session:
            query = select(SelectionDispatch).where(SelectionDispatch.state == 'creating',
                                                    SelectionDispatch.execution_owner == 'direct')
            if exclude_ids:
                query = query.where(SelectionDispatch.id.not_in(exclude_ids))
            rows = session.scalars(query.order_by(SelectionDispatch.created_at, SelectionDispatch.id)
                                   .with_for_update(skip_locked=True).limit(20)).all()
            for row in rows:
                scope = f'selection:{row.run_id}' if row.operation == 'rank' and row.run_id else None
                page = row.request.get('page_no') if scope else None
                task = enqueue(session, kind='selection', dispatch_id=row.id, device_id=row.device_id,
                               local_shop_id=row.local_shop_id, platform_shop_id=row.platform_shop_id,
                               request=dict(row.request), pace_scope=scope,
                               page_key=page if type(page) is int else None)
                row.center_task_id, row.state, row.updated_at = task.id, 'pending', int(time.time())
                identifiers.add(row.id)
    with app.state.database.sessions() as session:
        query = select(SelectionDispatch).where(SelectionDispatch.state == 'creating',
                                                SelectionDispatch.execution_owner == 'legacy')
        if exclude_ids:
            query = query.where(SelectionDispatch.id.not_in(exclude_ids))
        rows = session.scalars(query.order_by(SelectionDispatch.created_at).limit(20)).all()
        values = [(row.id, row.device_id, row.local_shop_id, row.platform_shop_id, dict(row.request)) for row in rows]
    for identifier, device_id, local_id, platform_id, params in values:
        try:
            result = await center.submit(EligibleShop(device_id, local_id, platform_id, ''), params)
            task_id = str(UUID(result['task_id']))
            if result.get('target_device_id') != device_id or result.get('skill_id') != 'douyin.compass_selection':
                raise CenterError('CENTER_RESPONSE_INVALID', False)
        except (KeyError, TypeError, ValueError):
            failure = CenterError('CENTER_RESPONSE_INVALID', False)
        except CenterError as error:
            failure = error
        else:
            failure = None
        with app.state.database.sessions.begin() as session:
            row = session.scalar(select(SelectionDispatch).where(SelectionDispatch.id == identifier).with_for_update())
            if row is None or row.state != 'creating':
                continue
            if failure is None:
                row.center_task_id, row.state = task_id, 'pending'
                row.updated_at = int(time.time())
            elif not failure.retryable:
                row.state, row.error_code = 'failed', failure.code
                row.updated_at = int(time.time())
    return identifiers | {item[0] for item in values}
