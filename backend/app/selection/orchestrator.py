"""Advance persisted selection runs using bounded, task-scoped Worker requests."""
import asyncio
from collections import Counter
from datetime import UTC, date, datetime
import logging
import time
from uuid import uuid4

from sqlalchemy import or_, select

from app.selection.category_catalog import active_query, category_tree, latest_response, matches_category, usable_tree
from app.selection.center_client import CenterClient, CenterError, EligibleShop
from app.selection.execution import (ACTIVE_DISPATCH_STATES, choose_shop, dispatch_categories, new_dispatch,
                                     submit_creating_dispatches)
from app.selection.models import (SelectionBasicItem, SelectionBasicRequest, SelectionDispatch, SelectionItem,
                                  SelectionRun, SelectionScheduleRun)
from app.selection.request_mapping import SelectionMappingError, prepare_selection, validate_category_path
from app.selection.schemas import StrategyConditions
from app.selection.service import DomainError


logger = logging.getLogger(__name__)
_REASSIGNABLE = {'SHOP_SESSION_EXPIRED', 'RPA_SESSION_UNAVAILABLE', 'PLATFORM_BUSINESS_REJECTED'}
_BASIC_REASSIGNABLE = {'SHOP_SESSION_EXPIRED', 'RPA_SESSION_UNAVAILABLE'}
_BASIC_MAX_REDISPATCHES = 3
_BASIC_PERMISSION_MESSAGE = '平台返回无权限'


def _basic_permission_denied(step, settings):
    result = step.result if isinstance(step.result, dict) else {}
    platform_code = result.get('platform_code')
    return (step.error_code == 'PLATFORM_BUSINESS_REJECTED'
            and type(platform_code) in (str, int)
            and ((str(platform_code) == '600002' and step.error_message == _BASIC_PERMISSION_MESSAGE)
                 or str(platform_code) in settings.compass_basic_permission_codes))


def _basic_retry_on_other_shop(step, settings):
    if step.error_code in _BASIC_REASSIGNABLE or _basic_permission_denied(step, settings):
        return True
    # A 600002 without an explicit permission message is still a rejection for
    # this product on this shop. Try a different shop, but do not infer a
    # category-wide permission failure from the code alone.
    result = step.result if isinstance(step.result, dict) else {}
    platform_code = result.get('platform_code')
    return (step.error_code == 'PLATFORM_BUSINESS_REJECTED'
            and type(platform_code) in (str, int) and str(platform_code) == '600002')


def _exhausted(failures, shops):
    """Try each eligible platform shop at most once for this request."""
    eligible = {shop.platform_shop_id for shop in shops}
    attempted = {step.platform_shop_id for step in failures}
    return bool(eligible) and eligible.issubset(attempted)


def _category_names(raw, prefix=(), output=None):
    output = {} if output is None else output
    for node in raw:
        path = (*prefix, node['name'])
        output[node['category_id']] = list(path)
        _category_names(node['children'], path, output)
    return output


def _fail(run, code):
    run.state, run.error_code, run.updated_at = 'failed', code, int(time.time())
    if run.writeback_state in ('pending', 'running'):
        run.writeback_state, run.writeback_error, run.writeback_at = 'failed', 'SELECTION_FAILED', run.updated_at
    from sqlalchemy.orm import object_session
    from app.reporting.events import selection_status
    selection_status(object_session(run), run)


def _fail_rank(session, run, code):
    if session.scalar(select(SelectionItem.id).where(SelectionItem.run_id == run.id).limit(1)):
        run.state, run.error_code, run.updated_at = 'partial', code, int(time.time())
        from app.reporting.events import selection_status
        selection_status(session, run)
    else:
        _fail(run, code)


def _ensure_categories(session, settings, run, shop):
    now = int(time.time())
    cached = latest_response(session, shop, now)
    if not usable_tree(cached):
        # Other plans already waiting when this shop was refused share that
        # result. A subsequent request or new round can try again.
        if cached and cached.state == 'failed' and cached.updated_at >= run.created_at:
            _fail_rank(session, run, cached.error_code or 'CATEGORY_REQUEST_FAILED')
            session.commit()
        else:
            new_dispatch(session, shop, 'categories', {}, run.id, direct=settings.direct_rpa_enabled)
        return
    _use_categories(session, run, shop, cached, now)


def _use_categories(session, run, shop, cached, now, *, routed_from=None, refusal=None):
    request = {'operation': 'categories', 'sourceQueryId': cached.id}
    if routed_from:
        # Persist routing and the verified tree together. Never edit the schedule/strategy.
        request.update(routedFromShopId=routed_from, routeReason='CATEGORY_NOT_VISIBLE')
        if refusal:
            request.update(routeReason='SHOP_REQUEST_REJECTED', refusedQueryId=refusal.id,
                           refusedOperation=refusal.operation, platformCode=str(refusal.result['platform_code']))
        run.conditions = {**run.conditions, 'platformShopId': shop.platform_shop_id}
    session.add(SelectionDispatch(id=str(uuid4()), run_id=run.id, device_id=shop.device_id,
        local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id, operation='categories',
        request=request, state='success', result=cached.result,
        created_at=now, updated_at=now))
    run.state, run.error_code, run.updated_at = 'running', None, now
    from app.reporting.events import selection_status
    selection_status(session, run)
    session.commit()


def _route_refusal(session, settings, run, conditions, shops, steps, refused):
    # Only completed, read-only business refusals. Network uncertainty, challenges,
    # throttling, manual queries and later pages never cause a cross-shop retry.
    result = refused.result or {}
    if (refused.error_code != 'PLATFORM_BUSINESS_REJECTED' or not isinstance(result, dict)
            or result.get('http_status') != 200
            or (refused.operation, str(result.get('platform_code'))) not in {
                ('categories', '1000011'), ('rank', '100704')}
            or refused.platform_shop_id != conditions.platform_shop_id
            or any(s.operation == 'rank' and (s.state != 'failed' or s.request.get('page_no') != 1)
                   for s in steps)):
        return False
    return _route_scheduled(session, settings, run, conditions, shops, steps, refusal=refused)


def _route_scheduled(session, settings, run, conditions, shops, steps, *, refusal=None):
    """Route only this schedule occurrence, preserving every attempt and its shop."""
    original = conditions.platform_shop_id
    if not original or not session.scalar(select(SelectionScheduleRun.id).where(
            SelectionScheduleRun.submission_key == run.submission_key,
            SelectionScheduleRun.operations_run_id == run.id, SelectionScheduleRun.state == 'sent')):
        return False

    if not shops:
        return True  # No current inventory. Wait for the selected workstation to reconnect.
    now = int(time.time())
    matched, missing = {}, []
    refreshing = False
    visited = {original}
    for step in steps:
        visited.add(step.platform_shop_id)
        visited.add(step.request.get('routedFromShopId'))
    for shop in shops:
        if shop.platform_shop_id in visited:
            continue
        if active_query(session, shop):
            refreshing = True
            continue
        latest = latest_response(session, shop, now)
        if latest is None:
            missing.append(shop)
            continue
        tree = usable_tree(latest)
        if tree and matches_category(conditions, tree):
            matched[shop] = latest

    if not matched:
        if refreshing:
            return True
        if not missing:
            return False
    # Include reservations by earlier runs that haven't dispatched their first page yet.
    loads = Counter(session.scalars(select(SelectionRun.conditions['platformShopId'].as_string())
                                    .where(SelectionRun.state.in_(('queued', 'running')))))
    chosen = choose_shop(session, list(matched) or missing, loads=loads,
                         interval=settings.shop_interval_seconds, interval_max=settings.shop_interval_max_seconds,
                         device_limit=settings.compass_basic_device_limit)
    if chosen is not None:
        if matched:
            _use_categories(session, run, chosen, matched[chosen], now, routed_from=original, refusal=refusal)
        else:
            dispatch_categories(session, settings, chosen)
    return True


def _shop_for_step(shops, step):
    return next((shop for shop in shops if (shop.device_id, shop.local_shop_id, shop.platform_shop_id)
                 == (step.device_id, step.local_shop_id, step.platform_shop_id)), None)


def _advance(session, settings, run_id, shops):
    run = session.scalar(select(SelectionRun).where(SelectionRun.id == run_id).with_for_update())
    if run is None or run.state not in ('queued', 'running'):
        return
    try:
        snapshot = dict(run.conditions)
        raw_end_date = snapshot.pop('endDate', None)
        end_date = date.fromisoformat(raw_end_date) if raw_end_date is not None else None
        conditions = StrategyConditions.model_validate(snapshot)
        prepared = prepare_selection(conditions, datetime.fromtimestamp(run.created_at, UTC), end_date=end_date)
    except (TypeError, ValueError):
        _fail(run, 'SELECTION_CONDITIONS_INVALID')
        session.commit()
        return
    # The selected platform shop scopes category and ranking requests. Basic
    # product details may still be distributed across other eligible shops.
    ranking_shops = ([shop for shop in shops if shop.platform_shop_id == conditions.platform_shop_id]
                     if conditions.platform_shop_id else shops)
    unavailable_code = 'SELECTED_SHOP_UNAVAILABLE' if conditions.platform_shop_id else 'NO_AVAILABLE_WORKER'
    steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run.id)
                            .where(or_(SelectionDispatch.basic_request_id.is_(None), SelectionDispatch.operation != 'basic'))
                            .order_by(SelectionDispatch.created_at, SelectionDispatch.id)).all()
    if any(step.state in ACTIVE_DISPATCH_STATES and step.operation in ('categories', 'rank') for step in steps):
        run.state, run.updated_at = 'running', int(time.time())
        from app.reporting.events import selection_status
        selection_status(session, run)
        session.commit()
        return
    categories = [step for step in steps if step.operation == 'categories'
                  and (not conditions.platform_shop_id or step.platform_shop_id == conditions.platform_shop_id)]
    successful = [step for step in categories if step.state == 'success']
    if not successful:
        failed = [step for step in categories if step.state == 'failed']
        if failed and _route_refusal(session, settings, run, conditions, shops, steps, failed[-1]):
            return
        if failed and (failed[-1].error_code not in _REASSIGNABLE or _exhausted(failed, ranking_shops)):
            _fail_rank(session, run, failed[-1].error_code or 'CATEGORY_REQUEST_FAILED')
            session.commit()
            return
        if not failed and conditions.platform_shop_id and ranking_shops:
            # Reuse the refusal even while the original shop is still busy.
            previous = latest_response(session, ranking_shops[0], int(time.time()))
            if (previous and previous.state == 'failed' and previous.updated_at >= run.created_at
                    and _route_refusal(session, settings, run, conditions, shops, steps, previous)):
                return
        excluded = {step.platform_shop_id for step in failed}
        shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds,
                           interval_max=settings.shop_interval_max_seconds,
                           excluded_platform_ids=excluded, device_limit=settings.compass_basic_device_limit)
        if shop is None:
            run.error_code = unavailable_code
            session.commit()
            return
        _ensure_categories(session, settings, run, shop)
        return
    category_step = successful[-1]
    tree = usable_tree(category_step)
    if tree is None or not matches_category(conditions, tree):
        before_rank = not any(step.operation == 'rank' for step in steps)
        if tree and before_rank and _route_scheduled(session, settings, run, conditions, shops, steps):
            return
        _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
        session.commit()
        return
    category_names = _category_names(category_step.result['data']['nodes'])

    # Consume each Worker result once; results are not automatically added to the candidate pool.
    for step in steps:
        if step.operation == 'rank' and step.state == 'success':
            try:
                data = step.result['data']
                if data['page_result']['page_no'] != step.request['page_no']:
                    raise ValueError('page mismatch')
                if step.request['page_no'] == 1 and not data['data_result'] and data['page_result']['total'] != 0:
                    raise ValueError('inconsistent empty page')
                existing = set(session.scalars(select(SelectionItem.product_id).where(SelectionItem.run_id == run.id)).all())
                pending_items = []
                for record in data['data_result']:
                    info = record['product_info']
                    product_id, rank = info['id'], info.get('rank')
                    if (not isinstance(product_id, str) or type(rank) is not int or not prepared.rank_from <= rank <= prepared.rank_to
                            or prepared.first_listed_only and info.get('newly_on_ranking') is not True or product_id in existing):
                        continue
                    pending_items.append(SelectionItem(id=str(uuid4()), run_id=run.id, product_id=product_id, rank=rank,
                        rank_dispatch_id=step.id if step.execution_owner == 'direct' else None,
                        rank_data=record, category_path=category_names.get(info.get('leaf_category_id')),
                        basic_state='not_requested', created_at=int(time.time())))
                    existing.add(product_id)
                session.add_all(pending_items)
                step.state = 'processed'
            except (KeyError, TypeError, ValueError):
                _fail_rank(session, run, 'PLATFORM_RESPONSE_INVALID')
                session.commit()
                return
        elif step.operation == 'basic' and step.state == 'success':
            product_id = step.request.get('product_id')
            item = session.scalar(select(SelectionItem).where(SelectionItem.run_id == run.id,
                                                               SelectionItem.product_id == product_id))
            data = step.result.get('data') if isinstance(step.result, dict) else None
            if item is None or not isinstance(data, dict) or data.get('product_id') != product_id:
                _fail(run, 'PLATFORM_RESPONSE_INVALID')
                session.commit()
                return
            item.basic_data, item.basic_state = data, 'success'
            if isinstance(data.get('cid_info'), list) and all(isinstance(v, str) and v.strip() for v in data['cid_info']):
                item.category_path = data['cid_info']
            step.state = 'processed'
    session.flush()
    rank_steps = [step for step in steps if step.operation == 'rank'
                  and (not conditions.platform_shop_id or step.platform_shop_id == conditions.platform_shop_id)]
    first_primary = next((step for step in rank_steps if step.request.get('page_no') == 1
                          and step.request.get('begin_date') == prepared.primary['begin_date']), None)
    use_backup = bool(prepared.backup and first_primary and (
        first_primary.state == 'processed' and first_primary.result['data']['page_result']['total'] == 0
        or first_primary.state == 'failed' and first_primary.error_code == 'PLATFORM_BUSINESS_REJECTED'
        and isinstance(first_primary.result, dict) and first_primary.result.get('platform_code') in (621000704, '621000704')
        and conditions.brand == 'all' and conditions.price_mode == 'all'))
    scope = prepared.backup if use_backup else prepared.primary
    rank_steps = [step for step in rank_steps if step.request.get('begin_date') == scope['begin_date']]
    completed_pages = {step.request.get('page_no') for step in rank_steps if step.state == 'processed'}
    first_page = next((step for step in rank_steps if step.request.get('page_no') == 1 and step.state == 'processed'), None)
    total = first_page.result['data']['page_result']['total'] if first_page else None
    for page in prepared.page_numbers:
        if page != 1 and total is not None and page > (total + 9) // 10:
            continue
        if page in completed_pages:
            continue
        failures = [step for step in rank_steps if step.request.get('page_no') == page and step.state == 'failed']
        if failures:
            if _route_refusal(session, settings, run, conditions, shops, steps, failures[-1]):
                return
            if failures[-1].error_code not in _REASSIGNABLE or _exhausted(failures, ranking_shops):
                _fail_rank(session, run, failures[-1].error_code or 'RANK_REQUEST_FAILED')
                session.commit()
                return
            # A different store must supply and validate its own category tree.
            prior = {step.platform_shop_id for step in failures}
            other = [step for step in successful if step.platform_shop_id not in prior]
            if not other:
                shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds,
                                   interval_max=settings.shop_interval_max_seconds,
                                   excluded_platform_ids=prior, device_limit=settings.compass_basic_device_limit)
                if shop is None:
                    run.error_code = unavailable_code
                    session.commit()
                    return
                _ensure_categories(session, settings, run, shop)
                return
            category_step = other[-1]
            try:
                other_data = category_step.result['data']
                validate_category_path(conditions, category_step.platform_shop_id,
                    category_tree(category_step.platform_shop_id, other_data))
            except (KeyError, TypeError, ValueError, SelectionMappingError):
                _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
                session.commit()
                return
        if _shop_for_step(ranking_shops, category_step) is None:
            # A category tree is scoped to its shop. If that Worker goes offline,
            # obtain and validate a tree from an available shop before continuing.
            available = [step for step in successful if _shop_for_step(ranking_shops, step) is not None]
            if not available:
                shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds,
                                   interval_max=settings.shop_interval_max_seconds, device_limit=settings.compass_basic_device_limit)
                if shop is None:
                    run.error_code = 'WAITING_FOR_WORKER'
                    session.commit()
                    return
                _ensure_categories(session, settings, run, shop)
                return
            category_step = available[-1]
            try:
                other_data = category_step.result['data']
                validate_category_path(conditions, category_step.platform_shop_id,
                    category_tree(category_step.platform_shop_id, other_data))
            except (KeyError, TypeError, ValueError, SelectionMappingError):
                _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
                session.commit()
                return
        shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds,
                           interval_max=settings.shop_interval_max_seconds,
                           preferred=(category_step.device_id, category_step.local_shop_id),
                           device_limit=settings.compass_basic_device_limit, run_id=run.id, page_no=page)
        if shop is None:
            run.error_code = 'WAITING_FOR_WORKER'
            session.commit()
            return
        values = {key: scope[key] for key in ('industry_id', 'category_id', 'brand_type', 'price_bin',
                                                         'begin_date', 'end_date', 'date_type')}
        new_dispatch(session, shop, 'rank', {**values, 'page_no': page}, run.id,
                     direct=settings.direct_rpa_enabled)
        return

    # Drain already claimed legacy basic work, but do not dispatch any new
    # basic requests as a side effect of a rank run.
    if any(step.operation == 'basic' and step.state in ACTIVE_DISPATCH_STATES for step in steps):
        run.state, run.updated_at = 'running', int(time.time())
        from app.reporting.events import selection_status
        selection_status(session, run)
        session.commit()
        return
    items = session.scalars(select(SelectionItem).where(SelectionItem.run_id == run.id)).all()
    requested = set(session.scalars(select(SelectionBasicItem.product_id).join(
        SelectionBasicRequest, SelectionBasicItem.request_id == SelectionBasicRequest.id).where(
            SelectionBasicRequest.run_id == run.id, SelectionBasicItem.state == 'pending')).all())
    for item in items:
        if item.basic_state == 'pending' and item.product_id not in requested:
            item.basic_state = 'not_requested'
    run.state = 'partial' if any(item.basic_state == 'failed' for item in items) else 'succeeded'
    run.error_code, run.updated_at = None, int(time.time())
    from app.reporting.events import selection_status
    selection_status(session, run)
    session.commit()


def _set_basic_item(session, request, item, state, data=None, error=None, shop_id=None):
    item.state, item.data, item.error_code = state, data, error
    item.source_shop_id, item.updated_at = shop_id, int(time.time())
    if request.run_id:
        source = session.scalar(select(SelectionItem).where(SelectionItem.run_id == request.run_id,
                                                            SelectionItem.product_id == item.product_id))
        if source is not None:
            source.basic_state, source.basic_data = state, data


def _advance_basic(session, settings, request_id, shops):
    request = session.scalar(select(SelectionBasicRequest).where(SelectionBasicRequest.id == request_id).with_for_update())
    if request is None or request.state not in ('queued', 'running'):
        return
    items = session.scalars(select(SelectionBasicItem).where(SelectionBasicItem.request_id == request.id)
                            .order_by(SelectionBasicItem.created_at, SelectionBasicItem.id)).all()
    steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.basic_request_id == request.id)
                            .order_by(SelectionDispatch.created_at, SelectionDispatch.id)).all()
    by_product = {item.product_id: item for item in items}
    for step in steps:
        if step.state != 'success':
            continue
        product_id = step.request.get('product_id')
        item = by_product.get(product_id)
        data = step.result.get('data') if isinstance(step.result, dict) else None
        if item is None:
            continue
        if not isinstance(data, dict) or data.get('product_id') != product_id:
            _set_basic_item(session, request, item, 'failed', error='PLATFORM_RESPONSE_INVALID')
        else:
            _set_basic_item(session, request, item, 'success', data=data, shop_id=step.platform_shop_id)
        step.state = 'processed'
    session.flush()
    # Multiple batches from one rank run share its negative observations;
    # a new rank run (or an independent batch) starts with a clean slate.
    scope_steps = steps
    scope_items = items
    if request.run_id:
        scope_ids = list(session.scalars(select(SelectionBasicRequest.id).where(
            SelectionBasicRequest.run_id == request.run_id)).all())
        scope_steps = session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.basic_request_id.in_(scope_ids), SelectionDispatch.state == 'failed')).all()
        scope_items = session.scalars(select(SelectionBasicItem).where(SelectionBasicItem.request_id.in_(scope_ids))).all()
    unavailable_shops = {step.platform_shop_id for step in scope_steps if step.state == 'failed'
                         and step.error_code in _BASIC_REASSIGNABLE}
    category_for_product = {item.product_id: item.category_id for item in scope_items}
    unavailable_categories = {}
    for step in scope_steps:
        if step.state != 'failed' or not _basic_permission_denied(step, settings):
            continue
        category = category_for_product.get(step.request.get('product_id'))
        if category:
            unavailable_categories.setdefault(category, set()).add(step.platform_shop_id)
    waiting = False
    for item in items:
        if item.state != 'pending':
            continue
        if any(step.request.get('product_id') == item.product_id
               and step.state in ACTIVE_DISPATCH_STATES for step in steps):
            continue
        failures = [step for step in steps if step.request.get('product_id') == item.product_id and step.state == 'failed']
        if failures and (any(not _basic_retry_on_other_shop(step, settings) for step in failures)
                         or len(failures) > _BASIC_MAX_REDISPATCHES):
            _set_basic_item(session, request, item, 'failed', error=failures[-1].error_code)
            continue
        attempted = {step.platform_shop_id for step in failures}
        category_exclusions = unavailable_categories.get(item.category_id, set())
        eligible = [shop for shop in shops if shop.platform_shop_id not in unavailable_shops | attempted | category_exclusions
                    and (not request.platform_shop_id or shop.platform_shop_id == request.platform_shop_id)]
        if not eligible and (failures or category_exclusions):
            _set_basic_item(session, request, item, 'failed', error=failures[-1].error_code if failures else 'PLATFORM_BUSINESS_REJECTED')
            continue
        shop = choose_shop(session, eligible, interval=settings.compass_basic_shop_interval_seconds,
                           interval_max=settings.shop_interval_max_seconds,
                           basic=True, device_limit=settings.compass_basic_device_limit)
        if shop is None:
            waiting = True
            continue
        new_dispatch(session, shop, 'basic', {'product_id': item.product_id}, request.run_id,
                     basic_request_id=request.id, commit=False, direct=settings.direct_rpa_enabled)
        # Fill the currently available device/shop slots in this dispatcher
        # pass. Waiting for the next three-second tick after every dispatch
        # can serialize real requests that finish in less than one tick.
    if any(item.state == 'pending' for item in items):
        request.state, request.error_code, request.updated_at = 'running', 'WAITING_FOR_WORKER' if waiting else None, int(time.time())
        session.commit()
        return
    failed = sum(item.state == 'failed' for item in items)
    request.state = 'failed' if failed == len(items) else 'partial' if failed else 'succeeded'
    request.error_code, request.updated_at = None, int(time.time())
    session.commit()


async def tick(app):
    from app.selection.writeback import process_pending
    with app.state.database.sessions() as session:
        process_pending(session)
    center = CenterClient(app.state.settings, transport=getattr(app.state, 'center_transport', None))
    attempted = await submit_creating_dispatches(app, center)
    with app.state.database.sessions() as session:
        run_ids = _next_active_batch(session, SelectionRun, app.state, 'selection_run_cursor')
        basic_ids = _next_active_batch(session, SelectionBasicRequest, app.state, 'selection_basic_cursor')
    if not run_ids and not basic_ids:
        return
    try:
        shops = await center.available_shops()
    except CenterError:
        return
    for run_id in run_ids:
        with app.state.database.sessions() as session:
            try:
                _advance(session, app.state.settings, run_id, shops)
            except DomainError as error:
                if error.status != 409:
                    raise
    for request_id in basic_ids:
        with app.state.database.sessions() as session:
            try:
                _advance_basic(session, app.state.settings, request_id, shops)
            except DomainError as error:
                if error.status != 409:
                    raise
    # Newly-created pages need not wait for the next scheduler tick.
    await submit_creating_dispatches(app, center, exclude_ids=attempted)


def _next_active_batch(session, model, state, cursor_name, limit=20):
    """Rotate over waiting runs so a busy store cannot starve later stores."""
    cursor = getattr(state, cursor_name, None)
    base = select(model.created_at, model.id).where(model.state.in_(('queued', 'running')))
    order = (model.created_at.asc(), model.id.asc())
    if cursor is None:
        rows = list(session.execute(base.order_by(*order).limit(limit)).all())
    else:
        after = or_(model.created_at > cursor[0],
                    (model.created_at == cursor[0]) & (model.id > cursor[1]))
        rows = list(session.execute(base.where(after).order_by(*order).limit(limit)).all())
        if len(rows) < limit:
            rows += list(session.execute(base.where(~after).order_by(*order).limit(limit - len(rows))).all())
    if rows:
        setattr(state, cursor_name, (rows[-1].created_at, rows[-1].id))
    return [row.id for row in rows]


async def run_forever(app):
    while True:
        try:
            await tick(app)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Selection dispatcher failed (%s)', type(error).__name__)
        await asyncio.sleep(3)
