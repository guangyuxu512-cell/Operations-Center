"""Read-only projections of real Compass responses. A run's copy is never a new observation."""
import time

from sqlalchemy import select

from app.selection.models import READY_GROUP_ID, SelectionDispatch, SelectionSchedule, Strategy
from app.selection.request_mapping import CategoryNode, SelectionMappingError, ShopCategories, validate_category_path
from app.selection.schemas import StrategyConditions
from app.selection.service import accessible


CATEGORY_CACHE_SECONDS = 24 * 60 * 60
ACTIVE_DISPATCH_STATES = ('creating', 'pending', 'running')


def _nodes(raw, depth=0):
    if depth > 8 or not isinstance(raw, list):
        raise SelectionMappingError('CATEGORY_TREE_INVALID')
    nodes = []
    for value in raw:
        if not isinstance(value, dict) or not isinstance(value.get('category_id'), str) or not isinstance(value.get('name'), str):
            raise SelectionMappingError('CATEGORY_TREE_INVALID')
        nodes.append(CategoryNode(value['category_id'], tuple(_nodes(value.get('children'), depth + 1))))
    return nodes


def category_tree(platform_id, data):
    if not isinstance(data, dict) or not isinstance(data.get('industry_id'), str):
        raise SelectionMappingError('CATEGORY_TREE_INVALID')
    return ShopCategories(platform_id, data['industry_id'], tuple(_nodes(data.get('nodes'))))


def _scope(shop):
    return select(SelectionDispatch).where(
        SelectionDispatch.platform_shop_id == shop.platform_shop_id, SelectionDispatch.operation == 'categories',
        SelectionDispatch.device_id == shop.device_id, SelectionDispatch.local_shop_id == shop.local_shop_id)


def active_query(session, shop):
    return session.scalar(_scope(shop).where(SelectionDispatch.state.in_(ACTIVE_DISPATCH_STATES)))


def latest_response(session, shop, now):
    # Run snapshots have no center_task_id, even in older versions. A newer failure
    # supersedes a successful response and must never look like an empty catalog.
    return session.scalar(_scope(shop).where(
        SelectionDispatch.center_task_id.is_not(None), SelectionDispatch.state.in_(('success', 'failed')),
        SelectionDispatch.updated_at > now - CATEGORY_CACHE_SECONDS)
        .order_by(SelectionDispatch.updated_at.desc(), SelectionDispatch.id.desc()).limit(1))


def usable_tree(row):
    if row is None or row.state != 'success' or not isinstance(row.result, dict):
        return None
    try:
        return category_tree(row.platform_shop_id, row.result.get('data'))
    except SelectionMappingError:
        return None


def matches_category(conditions, tree):
    try:
        validate_category_path(conditions, tree.platform_shop_id, tree)
    except SelectionMappingError:
        return False
    return True


def plan_coverage(session, principal, trees, statuses):
    query = (select(SelectionSchedule.id, Strategy).join(Strategy, Strategy.id == SelectionSchedule.strategy_id)
             .where(SelectionSchedule.enabled, Strategy.enabled, Strategy.deleted_at.is_(None))
             .order_by(SelectionSchedule.id))
    plans = []
    for schedule_id, strategy in session.execute(query):
        if not accessible(principal, strategy.target_group_id or READY_GROUP_ID):
            continue
        entry = {'scheduleId': schedule_id, 'strategyId': strategy.id, 'matchingShopIds': []}
        plans.append(entry)
        try:
            conditions = StrategyConditions.model_validate(strategy.conditions)
        except ValueError:
            entry['state'] = 'invalid'
            continue
        shop_id = conditions.platform_shop_id
        matches = [key for key, tree in trees.items() if matches_category(conditions, tree)]
        status = statuses.get(shop_id, 'unavailable')
        if shop_id in trees:
            status = 'matched' if shop_id in matches else 'not_visible'
        entry.update(platformShopId=shop_id, industryId=conditions.industry_id,
                     categoryIds=conditions.category_ids, matchingShopIds=matches, state=status)
    return plans


def catalog(session, shops, *, plans_for=None):
    now = int(time.time())
    summaries, trees = [], {}
    for shop in shops:
        key = shop.platform_shop_id
        item = dict(platformShopId=key, shopName=shop.shop_name, state='unavailable', reason=shop.reason)
        summaries.append(item)
        if not shop.available:
            continue
        row = active_query(session, shop) or latest_response(session, shop, now)
        if row is None:
            item['state'] = 'missing'
        else:
            item.update(queryId=row.id, state=row.state)
            if row.state == 'success':
                tree = usable_tree(row)
                if tree:
                    trees[key] = tree
                    item.update(fetchedAt=row.updated_at, expiresAt=row.updated_at + CATEGORY_CACHE_SECONDS)
                else:
                    item.update(state='invalid', reason='CATEGORY_TREE_INVALID')
            elif row.state == 'failed':
                result = row.result if isinstance(row.result, dict) else {}
                item.update(reason=row.error_code, platformCode=result.get('platform_code'), failedAt=row.updated_at)
    result = {'shops': summaries}
    if plans_for is not None:
        statuses = {item['platformShopId']: item['state'] for item in summaries}
        result['plans'] = plan_coverage(session, plans_for, trees, statuses)
    return result
