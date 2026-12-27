"""Join marketing work to verified shop products. Nothing here sends a command."""
import time
from uuid import UUID

from sqlalchemy import bindparam, or_, select, text

from app.ledger_batches import begin_write
from app.ledger_listing import PRODUCT_KEY
from app.ledger_rules import PROMOTION_SOURCE, TEMPLATES
from app.marketing.models import MarketingRun
from app.selection.service import DomainError, accessible
from app.task_ledger import Task, registration


SCOPE = "kind='promotion' AND detail ->> 'promotionRequestKey' IS NOT NULL"
LIBRARY = "detail ->> 'productLibraryId'"


def products(run):
    items = run.request.get('discountProducts') or run.request.get('giftProducts')
    return [row['productId'] for row in items] if items else run.request['productIds']


def matches(session, shop, ids, key, run_id=None):
    # An operation can contain up to 50 products. Lock the operation, not the whole shop.
    begin_write(session, 'promotion:' + key)
    request_key = Task.detail['promotionRequestKey'].as_string()
    same_order = request_key == key
    if run_id:
        same_order = or_(same_order, request_key.is_(None) & (Task.attempt_id == run_id))
    return session.scalars(select(Task).where(
        Task.kind == 'promotion', Task.source_scope == PROMOTION_SOURCE, Task.object_type == 'product',
        Task.shop_id == shop, Task.object_id.in_(ids), same_order).with_for_update()).all()


def new_task(session, shop, pid, key, window, now, attempt):
    # Group is a location, never an input to the stable event ID.
    rule = TEMPLATES['promotion']
    task = registration(kind='promotion', window=window, object_type='product', object_id=pid,
                        group='', origin='marketing', now=now, step=rule.steps[0], event=f'{shop}:{key}')
    task.shop_id, task.attempt_id, task.source_scope = shop, attempt, PROMOTION_SOURCE
    task.detail = dict(initialAttempt=attempt, goal='verified', promotionRequestKey=key,
                       platformShopId=shop, platformProductId=pid, linkState='pending', **rule.snapshot())
    session.add(task)
    return task


def attach(session, tasks, *, late=False):
    targets = {(t.shop_id, t.object_id) for t in tasks if t.detail.get('linkState') == 'pending'}
    if not targets:
        return
    # One indexed lookup per page. Never bind via a source ID, shop name, or a JST shop ID.
    query = select(Task).where(text("kind='listing'"),
        text(PRODUCT_KEY + " IN :pids").bindparams(bindparam('pids', expanding=True)),
        Task.detail['platformShopId'].as_string().in_({shop for shop, _ in targets}),
        Task.detail['linkState'].as_string().in_(('partial', 'verified'))
    ).order_by(Task.created_at.desc(), Task.id.desc())
    links = {}
    for item in session.scalars(query, {'pids': list({pid for _, pid in targets})}):
        pair = item.detail['platformShopId'], item.detail['platformProductId']
        if pair in targets:
            links.setdefault(pair, {}).setdefault((item.source_scope, item.object_id), item)
    for task in tasks:
        found = links.get((task.shop_id, task.object_id), {})
        if len(found) != 1 or task.detail.get('linkState') != 'pending':
            continue
        item = next(iter(found.values()))
        task.group_id = item.group_id
        task.detail = {**task.detail, 'linkState':'verified', 'productLibraryId':item.object_id,
                       'listingTaskId':item.id}
        if late:
            task.sequence += 1


def register(session, principal, policy, grant, body):
    """Optional prior AI intent uses the exact same key as POST /marketing/runs."""
    shop, pid, key = body.shopId, body.objectId, str(body.requestKey)
    if not pid.isascii() or not pid.isdigit() or len(pid) > 32 or body.observedAt < policy.promotionSince:
        raise DomainError(422, '请使用本次接入后的自家抖店商品编号与请求号')
    run = session.scalar(select(MarketingRun).where(MarketingRun.request_key == key))
    if run and (run.platform_shop_id != shop or run.operation == 'list' or pid not in products(run)
                or run.created_at < policy.promotionSince):
        raise DomainError(409, '优惠请求与店铺、商品或接入时间不符')
    tasks = matches(session, shop, [pid], key, run.id if run else None)
    if tasks:
        task, = tasks
        if task.detail.get('promotionRequestKey') != key:
            raise DomainError(409, '原优惠已记账，请按原编号回读')
    else:
        if run and run.ledger_state is not None:
            raise DomainError(409, '该请求已有记账记录，不能新建')
        task = new_task(session, shop, pid, key, policy.promotion_windows()[shop],
                        run.created_at if run else min(body.observedAt, int(time.time())), str(body.attemptId))
        attach(session, [task])
    if (not accessible(principal, task.group_id) or
            not grant.allGroups and (not task.group_id or UUID(task.group_id) not in grant.groups)
            or grant.window is not None and grant.window != task.owner_window):
        raise DomainError(403, '请先核对商品归属与授权范围')
    return task


def fields(detail):
    if 'promotionRequestKey' not in detail:
        return {}
    keys = ('marketingRunId', 'listingTaskId', 'activityId', 'operation', 'promotionType')
    return {'requestKey':detail['promotionRequestKey'], **{k:detail[k] for k in keys if k in detail}}


def follow_links(session, after, shops, since, business_since=None):
    # The leading NULL in the library index selects only missing links. Never replay marketing.
    covered = Task.shop_id.in_(shops)
    if business_since:
        covered = or_(covered, Task.created_at >= business_since)
    query = select(Task).where(text(SCOPE), text(LIBRARY + ' IS NULL'), covered, Task.created_at >= since)
    if after:
        query = query.where(Task.id > after)
    batch = session.scalars(query.order_by(Task.id).limit(100).with_for_update(skip_locked=True)).all()
    attach(session, batch, late=True)
    return batch[-1].id if len(batch) == 100 else None
