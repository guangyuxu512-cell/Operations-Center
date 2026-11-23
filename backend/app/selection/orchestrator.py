"""Advance persisted selection runs using bounded, task-scoped Worker requests."""
import asyncio
from datetime import UTC, datetime
import logging
import time
from uuid import uuid4

from sqlalchemy import select

from app.selection.center_client import CenterClient, CenterError, EligibleShop
from app.selection.execution import ACTIVE_DISPATCH_STATES, CATEGORY_CACHE_SECONDS, choose_shop, new_dispatch, submit_creating_dispatches
from app.selection.models import SelectionDispatch, SelectionItem, SelectionRun
from app.selection.request_mapping import CategoryNode, SelectionMappingError, ShopCategories, prepare_selection, validate_category_path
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


def _basic_shop_unavailable(step, settings):
    return step.error_code in _BASIC_REASSIGNABLE or _basic_permission_denied(step, settings)


def _item_category(item):
    data = item.rank_data if isinstance(item.rank_data, dict) else {}
    product = data.get('product_info') if isinstance(data.get('product_info'), dict) else {}
    category = product.get('leaf_category_id')
    return category if isinstance(category, str) and category.strip() and category != '0' else None


def _exhausted(failures, shops):
    """Try each eligible platform shop at most once for this request."""
    eligible = {shop.platform_shop_id for shop in shops}
    attempted = {step.platform_shop_id for step in failures}
    return bool(eligible) and eligible.issubset(attempted)


def _nodes(raw, depth=0):
    if depth > 8 or not isinstance(raw, list):
        raise SelectionMappingError('CATEGORY_TREE_INVALID')
    nodes = []
    for value in raw:
        if not isinstance(value, dict) or not isinstance(value.get('category_id'), str) or not isinstance(value.get('name'), str):
            raise SelectionMappingError('CATEGORY_TREE_INVALID')
        nodes.append(CategoryNode(value['category_id'], tuple(_nodes(value.get('children'), depth + 1))))
    return nodes


def _category_names(raw, prefix=(), output=None):
    output = {} if output is None else output
    for node in raw:
        path = (*prefix, node['name'])
        output[node['category_id']] = list(path)
        _category_names(node['children'], path, output)
    return output


def _fail(run, code):
    run.state, run.error_code, run.updated_at = 'failed', code, int(time.time())


def _cached_categories(session, shop):
    return session.scalar(select(SelectionDispatch).where(
        SelectionDispatch.device_id == shop.device_id, SelectionDispatch.local_shop_id == shop.local_shop_id,
        SelectionDispatch.platform_shop_id == shop.platform_shop_id, SelectionDispatch.operation == 'categories',
        SelectionDispatch.state == 'success', SelectionDispatch.updated_at >= int(time.time()) - CATEGORY_CACHE_SECONDS)
        .order_by(SelectionDispatch.updated_at.desc()).limit(1))


def _shop_for_step(shops, step):
    return next((shop for shop in shops if (shop.device_id, shop.local_shop_id, shop.platform_shop_id)
                 == (step.device_id, step.local_shop_id, step.platform_shop_id)), None)


def _advance(session, settings, run_id, shops):
    run = session.scalar(select(SelectionRun).where(SelectionRun.id == run_id).with_for_update())
    if run is None or run.state not in ('queued', 'running'):
        return
    try:
        conditions = StrategyConditions.model_validate(run.conditions)
        prepared = prepare_selection(conditions, datetime.fromtimestamp(run.created_at, UTC))
    except ValueError:
        _fail(run, 'SELECTION_CONDITIONS_INVALID')
        session.commit()
        return
    # The selected platform shop scopes category and ranking requests. Basic
    # product details may still be distributed across other eligible shops.
    ranking_shops = ([shop for shop in shops if shop.platform_shop_id == conditions.platform_shop_id]
                     if conditions.platform_shop_id else shops)
    unavailable_code = 'SELECTED_SHOP_UNAVAILABLE' if conditions.platform_shop_id else 'NO_AVAILABLE_WORKER'
    steps = session.scalars(select(SelectionDispatch).where(SelectionDispatch.run_id == run.id)
                            .order_by(SelectionDispatch.created_at, SelectionDispatch.id)).all()
    if any(step.state in ACTIVE_DISPATCH_STATES and step.operation in ('categories', 'rank') for step in steps):
        run.state, run.updated_at = 'running', int(time.time())
        session.commit()
        return
    categories = [step for step in steps if step.operation == 'categories'
                  and (not conditions.platform_shop_id or step.platform_shop_id == conditions.platform_shop_id)]
    successful = [step for step in categories if step.state == 'success']
    if not successful:
        failed = [step for step in categories if step.state == 'failed']
        if failed and (failed[-1].error_code not in _REASSIGNABLE or _exhausted(failed, ranking_shops)):
            _fail(run, failed[-1].error_code or 'CATEGORY_REQUEST_FAILED')
            session.commit()
            return
        excluded = {step.platform_shop_id for step in failed}
        shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds, excluded_platform_ids=excluded)
        if shop is None:
            run.error_code = unavailable_code
            session.commit()
            return
        cached = _cached_categories(session, shop)
        if cached and isinstance(cached.result, dict) and isinstance(cached.result.get('data'), dict):
            now = int(time.time())
            session.add(SelectionDispatch(id=str(uuid4()), run_id=run.id, device_id=shop.device_id,
                local_shop_id=shop.local_shop_id, platform_shop_id=shop.platform_shop_id, operation='categories',
                request={'operation': 'categories'}, state='success', result=cached.result,
                created_at=now, updated_at=now))
            run.state, run.error_code, run.updated_at = 'running', None, now
            session.commit()
        else:
            run.state, run.error_code = 'running', None
            new_dispatch(session, shop, 'categories', {}, run.id)
        return
    category_step = successful[-1]
    try:
        data = category_step.result['data']
        tree = ShopCategories(category_step.platform_shop_id, data['industry_id'], tuple(_nodes(data['nodes'])))
        validate_category_path(conditions, category_step.platform_shop_id, tree)
        category_names = _category_names(data['nodes'])
    except (KeyError, TypeError, ValueError, SelectionMappingError):
        _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
        session.commit()
        return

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
                for record in data['data_result']:
                    info = record['product_info']
                    product_id, rank = info['id'], info.get('rank')
                    if (not isinstance(product_id, str) or type(rank) is not int or not prepared.rank_from <= rank <= prepared.rank_to
                            or prepared.first_listed_only and info.get('newly_on_ranking') is not True or product_id in existing):
                        continue
                    session.add(SelectionItem(id=str(uuid4()), run_id=run.id, product_id=product_id, rank=rank,
                        rank_data=record, category_path=category_names.get(info.get('leaf_category_id')),
                        basic_state='pending', created_at=int(time.time())))
                    existing.add(product_id)
                step.state = 'processed'
            except (KeyError, TypeError, ValueError):
                _fail(run, 'PLATFORM_RESPONSE_INVALID')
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
    rank_steps = [step for step in steps if step.operation == 'rank']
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
            if failures[-1].error_code not in _REASSIGNABLE or _exhausted(failures, ranking_shops):
                _fail(run, failures[-1].error_code or 'RANK_REQUEST_FAILED')
                session.commit()
                return
            # A different store must supply and validate its own category tree.
            prior = {step.platform_shop_id for step in failures}
            other = [step for step in successful if step.platform_shop_id not in prior]
            if not other:
                shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds, excluded_platform_ids=prior)
                if shop is None:
                    run.error_code = unavailable_code
                    session.commit()
                    return
                new_dispatch(session, shop, 'categories', {}, run.id)
                return
            category_step = other[-1]
            try:
                other_data = category_step.result['data']
                validate_category_path(conditions, category_step.platform_shop_id,
                    ShopCategories(category_step.platform_shop_id, other_data['industry_id'], tuple(_nodes(other_data['nodes']))))
            except (KeyError, TypeError, ValueError, SelectionMappingError):
                _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
                session.commit()
                return
        if _shop_for_step(ranking_shops, category_step) is None:
            # A category tree is scoped to its shop. If that Worker goes offline,
            # obtain and validate a tree from an available shop before continuing.
            available = [step for step in successful if _shop_for_step(ranking_shops, step) is not None]
            if not available:
                shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds)
                if shop is None:
                    run.error_code = 'WAITING_FOR_WORKER'
                    session.commit()
                    return
                new_dispatch(session, shop, 'categories', {}, run.id)
                return
            category_step = available[-1]
            try:
                other_data = category_step.result['data']
                validate_category_path(conditions, category_step.platform_shop_id,
                    ShopCategories(category_step.platform_shop_id, other_data['industry_id'], tuple(_nodes(other_data['nodes']))))
            except (KeyError, TypeError, ValueError, SelectionMappingError):
                _fail(run, 'CATEGORY_PATH_UNCONFIRMED')
                session.commit()
                return
        shop = choose_shop(session, ranking_shops, interval=settings.shop_interval_seconds,
                           preferred=(category_step.device_id, category_step.local_shop_id))
        if shop is None:
            run.error_code = 'WAITING_FOR_WORKER'
            session.commit()
            return
        values = {key: scope[key] for key in ('industry_id', 'category_id', 'brand_type', 'price_bin',
                                                         'begin_date', 'end_date', 'date_type')}
        new_dispatch(session, shop, 'rank', {**values, 'page_no': page}, run.id)
        return

    items = session.scalars(select(SelectionItem).where(SelectionItem.run_id == run.id)
                            .order_by(SelectionItem.rank, SelectionItem.product_id)).all()
    # An expired session makes the whole store unusable. Explicit permission
    # refusals suppress the same store/category only for this selection run.
    unavailable_shops = {step.platform_shop_id for step in steps if step.operation == 'basic'
                         and step.state == 'failed' and step.error_code in _BASIC_REASSIGNABLE}
    category_for_product = {item.product_id: _item_category(item) for item in items}
    unavailable_categories = {}
    for step in steps:
        if step.operation != 'basic' or step.state != 'failed' or not _basic_permission_denied(step, settings):
            continue
        category = category_for_product.get(step.request.get('product_id'))
        if category:
            unavailable_categories.setdefault(category, set()).add(step.platform_shop_id)
    waiting = False
    for item in items:
        if item.basic_state != 'pending':
            continue
        if any(step.operation == 'basic' and step.request.get('product_id') == item.product_id
               and step.state in ACTIVE_DISPATCH_STATES for step in steps):
            continue
        failures = [step for step in steps if step.operation == 'basic'
                    and step.request.get('product_id') == item.product_id and step.state == 'failed']
        if failures and (any(not _basic_shop_unavailable(step, settings) for step in failures)
                         or len(failures) > _BASIC_MAX_REDISPATCHES):
            item.basic_state = 'failed'
            continue
        attempted = {step.platform_shop_id for step in failures}
        category_exclusions = unavailable_categories.get(_item_category(item), set())
        eligible = [shop for shop in shops if shop.platform_shop_id not in unavailable_shops | attempted | category_exclusions]
        if not eligible and (failures or category_exclusions):
            item.basic_state = 'failed'
            continue
        shop = choose_shop(session, eligible, interval=settings.compass_basic_shop_interval_seconds,
                           basic=True, device_limit=settings.compass_basic_device_limit)
        if shop is None:
            waiting = True
            continue
        new_dispatch(session, shop, 'basic', {'product_id': item.product_id}, run.id)
        # Fill the currently available device/shop slots in this dispatcher
        # pass. Waiting for the next three-second tick after every dispatch
        # can serialize real requests that finish in less than one tick.
    if any(item.basic_state == 'pending' for item in items):
        run.state, run.error_code, run.updated_at = 'running', 'WAITING_FOR_WORKER' if waiting else None, int(time.time())
        session.commit()
        return
    run.state = 'partial' if any(item.basic_state == 'failed' for item in items) else 'succeeded'
    run.error_code, run.updated_at = None, int(time.time())
    session.commit()


async def tick(app):
    center = CenterClient(app.state.settings, transport=getattr(app.state, 'center_transport', None))
    await submit_creating_dispatches(app, center)
    with app.state.database.sessions() as session:
        run_ids = list(session.scalars(select(SelectionRun.id).where(
            SelectionRun.state.in_(('queued', 'running'))).order_by(SelectionRun.created_at).limit(20)).all())
    if not run_ids:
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


async def run_forever(app):
    while True:
        try:
            await tick(app)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Selection dispatcher failed (%s)', type(error).__name__)
        await asyncio.sleep(3)
