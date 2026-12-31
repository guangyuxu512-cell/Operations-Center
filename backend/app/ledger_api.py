"""Authenticated observation API. No queue or platform client is reachable here."""
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field, ValidationError
from sqlalchemy import and_, column, false, func, literal_column, or_, select, table, text, true
from sqlalchemy.exc import IntegrityError

from app import ledger_actions as actions
from app import ledger_batches as batches
from app import ledger_types as types
from app import ledger_products as products
from app import ledger_listing as listing
from app.marketing import ledger_links as promotions, shop_pricing
from app.ledger_recovery import registration_pending
from app.ledger_rules import CANDIDATE_TASKS, SOURCE, SOURCING, Strict, bindings, entries, load_policy, promotion_shops
from app.reporting.events import digest, event_id
from app.reporting.models import ReportingOutbox
from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.collection_ledger import automatic_collection
from app.selection.models import Candidate, Group
from app.selection.service import DomainError, accessible
from app.sourcing.ledger import task_for_new_job
from app.task_ledger import DAY, Task, TaskType, advance, current, registration, visible_state

router = APIRouter(prefix='/api/v1/task-ledger', tags=['task-ledger'])
Reporter = Annotated[Principal, Depends(require_permission('ledger.report'))]
Reader = Annotated[Principal, Depends(require_api_access)]
Code = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_-]{0,39}$')]
Reason = Literal['expired','verify','network','missing_data','rule','rejected','unconfirmed','conflict','system']


class Observation(Strict):
    eventId: str = Field(pattern=r'^[a-zA-Z0-9._:-]{1,128}$')
    attemptId: UUID
    observedAt: int = Field(strict=True, gt=0)


class Register(Observation):
    kind: Code
    source: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')
    groupId: UUID | None = None
    objectId: str = Field(pattern=r'^[a-zA-Z0-9:_-]{1,160}$')
    shopId: str | None = Field(default=None, pattern=r'^[1-9][0-9]{0,31}$')
    goal: Code
    windowId: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    previousTaskId: UUID | None = None
    requestKey: UUID | None = None


class Change(Observation):
    taskId: UUID
    sequence: int = Field(strict=True, ge=2, le=2147483647)
    state: Literal['running','retry','review','completed','failed']
    step: Code
    reason: Reason | None = None
    resultType: Literal['executed','reused','business'] | None = None
    evidenceSha256: str | None = Field(default=None, pattern='^[0-9a-f]{64}$')
    previousAttemptId: UUID | None = None
    outcome: Code | None = None
    verified: bool = False
    windowId: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    shopId: str | None = Field(default=None, pattern=r'^[1-9][0-9]{0,31}$')


def _policy(settings, principal):
    if not settings.shared_ledger:
        raise DomainError(403, '未开放此来源的账本访问')
    try:
        policy = load_policy(settings)
    except (OSError, ValidationError):
        raise DomainError(503, '账本授权配置不可用') from None
    identity = 'master' if principal.master else principal.token_id
    grants = [g for g in policy.grants if g.principal == identity]
    if settings.marketing_shop_scope and not principal.master:
        shops = promotion_shops(policy, principal)
        grants = [g if g.kind != 'promotion' else g.model_copy(
                  update={'shops': tuple(s for s in g.shops if s in shops)}) for g in grants]
        grants = [g for g in grants if g.kind != 'promotion' or g.shops]
    choices = {}
    if all(principal.has(p) for p in ('ledger.candidate', 'group.read', 'candidate.read', 'ledger.read')):
        choices = {k: v for k, v in CANDIDATE_TASKS.items() if k not in policy.templates}
    return policy, grants, choices


def visible(settings, principal, *, task_id=None):
    if principal.master:
        return true()
    if not principal.has('ledger.read'):
        raise DomainError(403, '没有账本读取权限')
    policy, grants, choices = _policy(settings, principal)
    dynamic = and_(Task.source_scope == SOURCE, Task.object_type == 'candidate', Task.shop_id == '',
                   or_(Task.kind.in_(list(choices)), Task.kind.in_(select(TaskType.kind)))) if choices else false()
    ranges = [dynamic]
    for source in policy.productReporters:
        if products.permitted(policy, principal, source):
            ranges.append(and_(Task.source_scope == source, Task.origin == 'product-ai',
                               Task.object_type == 'product', Task.shop_id == ''))
    # The mirror reads back a single committed receipt by ID. No general
    # cross-shop list, manual write or summary capability follows from it.
    since = settings.ledger_shop_since
    if task_id and listing.reader(policy, principal, since):
        sources = [g.source for g in grants if listing.feed(policy, g.source, since)]
        ranges.append(and_(Task.id == str(task_id), Task.kind == 'listing', Task.origin == 'receipt',
                           Task.source_scope.in_(sources), Task.detail['receiptId'].as_string().is_not(None)))
    for g in grants:
        criteria = [Task.kind == g.kind, Task.source_scope == g.source,
                    Task.shop_id.in_(g.shops or ('',))]
        if not g.allGroups:
            criteria.append(Task.group_id.in_([str(i) for i in g.groups]))
        if g.windowId:
            criteria.append(Task.detail['windowId'].as_string() == g.windowId)
        if g.shops and g.window is not None:
            criteria.append(Task.owner_window == g.window)
        ranges.append(and_(*criteria))
    scope = or_(*ranges)
    if principal.groups is None:
        return scope
    live = select(Candidate.id).where(Candidate.id == Task.object_id, Candidate.group_id.in_(principal.groups))
    return and_(scope, Task.group_id.in_(principal.groups), or_(Task.object_type != 'candidate', live.exists()))


def _authority(session, settings, principal, kind, source, gid, shop, *, worker=None, task=None, join=None):
    policy, grants, choices = join or _policy(settings, principal)
    if not accessible(principal, gid):
        raise DomainError(403, '任务范围未授权')
    matches = [g for g in grants if (g.kind,g.source)==(kind,source) and (g.allGroups or gid and UUID(gid) in g.groups)
               and shop in (g.shops or ('',)) and g.windowId == worker]
    if worker and not matches:
        raise DomainError(403, '上架窗口与店铺不匹配')
    if source == SOURCE and not shop and choices and types.custom(kind) and kind not in policy.templates:
        return types.resolve(session, kind), None, True
    if source == SOURCE and not shop and kind in choices and len(matches) <= 1:
        return choices[kind][1], matches[0] if matches else None, True
    if not policy.template(kind) or len(matches)!=1:
        raise DomainError(403, '任务范围未授权')
    grant = matches[0]
    if task and shop and (task.detail.get('windowId') != worker and not (task.origin == 'receipt' and not worker)
                          or grant.window is not None and grant.window != task.owner_window):
        raise DomainError(403, '无权操作此窗口的任务')
    if join:
        if not policy.observes(kind, source, shop) or shop not in policy.promotion_windows():
            raise DomainError(409, '该店铺未启用逐笔优惠记账')
    elif policy.observes(kind, source, shop):
        raise DomainError(409, '该店铺由优惠回执自动登记，请只读查询')
    return policy.template(kind), grant, False


@router.get('/options')
def options(request: Request, response: Response, svc: Service, principal: Reporter):
    """Resolve live groups and scopes together so clients never guess a group by name."""
    policy, grants, choices = _policy(request.app.state.settings, principal)
    if not principal.has('group.read'):
        raise DomainError(403, '没有分组读取权限')
    response.headers['Cache-Control'] = 'no-store'
    rules = bindings(svc.session)
    query = select(Group.id, Group.name, Group.ledger_rule).order_by(Group.name, Group.id)
    if principal.groups is not None:
        query = query.where(Group.id.in_(principal.groups))
    groups = {gid: (name, rule) for gid, name, rule in svc.session.execute(query)}
    options = []

    def add(kind, source, label, template, ids, shops=(), **extra):
        if ids:
            options.append(dict(kind=kind, source=source, label=label, objectType=template.objectType,
                                steps=template.steps, outcomes=template.outcomes, groupIds=ids, shopIds=shops, **extra))

    for kind, (label, rule) in choices.items():
        add(kind, SOURCE, label, rule, list(groups))
    if choices and request.app.state.settings.ledger_custom_types:
        for row in svc.session.scalars(select(TaskType).order_by(TaskType.name_key)):
            if not types.custom(row.kind):
                continue
            rule = types.Definition.model_validate(row.definition)
            add(row.kind, SOURCE, rule.label, rule, list(groups),
                completion=rule.completion, ruleVersion=rule.version)
    for grant in grants:
        rule = policy.template(grant.kind)
        if not rule or (grant.source == SOURCE and grant.kind in choices):
            continue
        ids = [str(g) for g in grant.groups if accessible(principal, str(g))
               and (grant.source != SOURCE or str(g) in groups and groups[str(g)][1] == grant.kind)]
        shops = tuple(s for s in grant.shops if not policy.observes(grant.kind, grant.source, s))
        if not grant.shops or shops:
            if grant.allGroups:
                options.append(dict(kind=grant.kind, source=grant.source, label=rule.label or grant.kind,
                     objectType=rule.objectType, steps=rule.steps, outcomes=rule.outcomes, groupIds=[],
                     allGroups=True, shopIds=shops, windowId=grant.windowId))
                continue
            add(grant.kind, grant.source, rule.label or grant.kind, rule, ids, shops,
                **({'windowId': grant.windowId} if grant.windowId else {}))
    allowed = {gid for item in options if item['source'] == SOURCE for gid in item['groupIds']}
    return {'groups': [dict(groupId=gid, name=name, automaticRule=rules[gid].key
                            if gid in rules and rules[gid].mode in ('entry','continue','review','terminal') else None)
                       for gid, (name, _) in groups.items() if gid in allowed], 'taskTypes': options}


def _receipt(session, body, *, context=None):
    # Incoming IDs can be 64-byte hashes. Namespace once, retaining the original in the digest.
    key = event_id((context[0] if context else 'ledger-observation') + ':' + body.eventId)
    content = body.model_dump(mode='json')
    # Old clients must produce exactly their original receipt digest.
    optional = ('windowId', 'shopId') if isinstance(body, Change) else ('windowId', 'previousTaskId')
    if isinstance(body, Register) and body.requestKey is None:
        content.pop('requestKey', None)
    for name in optional:
        if content.get(name) is None:
            content.pop(name, None)
    sha = digest([context, content] if context else content)
    prior = session.get(ReportingOutbox, key)
    if prior and (prior.state != 'recorded' or prior.request_sha256 != sha):
        raise DomainError(409, '重复事件内容冲突')
    return key, sha, prior.payload if prior else None


def _record(session, key, sha, reply, ordering_key, sequence):
    now = int(time.time())
    session.add(ReportingOutbox(event_id=key, payload=reply, request_sha256=sha, state='recorded',
                                ordering_key=ordering_key, state_sequence=sequence, attempts=0,
                                created_at=now, available_at=now))
    session.flush()
    row = session.get(ReportingOutbox, key, populate_existing=True)
    if not row or row.payload != reply:
        raise DomainError(503, '账本回执核对失败')


def _save(session, body, task, key, sha, **extra):
    # Retain only a compact ACK and hash. The existing sender leases pending rows only.
    reply = dict(taskId=task.id, sequence=task.sequence, state=task.state, step=task.step, **extra)
    if task.origin != 'external' and task.object_type != 'batch':
        reply['automatic'] = True
    if task.batch_id:
        reply.update(batchId=task.batch_id, leaseUntil=task.lease_until)
    try:
        _record(session, key, sha, reply, 'ledger:'+task.id, task.sequence)
        session.refresh(task)
        if (task.batch_id and (task.batch_id != reply['batchId'] or task.lease_until != reply['leaseUntil']
                or task.attempt_id != reply.get('attemptId', task.attempt_id))):
            raise DomainError(503, '领取记录回读不一致')
        if (task.sequence, task.state, task.step) != (
                reply['sequence'], reply['state'], reply['step']):
            raise DomainError(503, '账本写后核对失败')
        session.commit()
    except IntegrityError:
        session.rollback()
        prior = session.get(ReportingOutbox, key)
        if prior and prior.state == 'recorded' and prior.request_sha256 == sha:
            return prior.payload
        raise DomainError(409, '当前对象已有任务，请先回读') from None
    return reply


def _define(session, settings, principal, body, kind=None, *, library=None):
    policy, _, choices = _policy(settings, principal)
    allowed = products.permitted(policy, principal, library) if library else choices
    if not settings.ledger_custom_types or not allowed or not principal.has('ledger.types'):
        raise DomainError(403, '未授权维护任务类型')
    batches.begin_write(session, 'type:' + body.eventId)
    # Different AI clients can discover the same missing type simultaneously.
    # Serialize only that normalized name for the duration of this transaction.
    batches.begin_write(session, f'type-name:{library or ""}:{types.name_key(body.label)}')
    context = (('product-type:' + library, body.actorRef, kind) if library else
               ('ledger-type', batches.holder(principal), kind))
    key, sha, prior = _receipt(session, body, context=context)
    if prior:
        return prior
    try:
        row = types.define(session, principal, policy, body, kind, library=library,
                           actor=body.actorRef if library else None)
        reply = dict(kind=row.kind, source=library or SOURCE, **row.definition)
        _record(session, key, sha, reply, 'ledger-type:' + row.kind, row.definition['version'])
        session.commit()
        return reply
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '名称已在使用，请回读已有类型') from None


@router.post('/types')
def create_type(body: types.Define, request: Request, svc: Service, principal: Reporter):
    return _define(svc.session, request.app.state.settings, principal, body)


@router.put('/types/{kind}')
def edit_type(kind: Code, body: types.Edit, request: Request, svc: Service, principal: Reporter):
    return _define(svc.session, request.app.state.settings, principal, body, kind)


@router.get('/products/{source}/types')
def product_types(source: str, request: Request, response: Response, svc: Service, principal: Reader,
                  kind: products.Kind | None = None):
    settings = request.app.state.settings
    policy = _policy(settings, principal)[0]
    if not settings.ledger_custom_types or not products.permitted(policy, principal, source):
        raise DomainError(403, '商品库来源未授权')
    response.headers['Cache-Control'] = 'no-store'
    return {'source': source, 'items': products.definitions(svc.session, source, kind),
            'automatic': types.automatic_types()}


@router.post('/products/{source}/types')
def create_product_type(source: str, body: products.Define, request: Request, svc: Service, principal: Reporter):
    return _define(svc.session, request.app.state.settings, principal, body, library=source)


@router.put('/products/{source}/types/{kind}')
def edit_product_type(source: str, kind: products.Kind, body: products.Edit, request: Request,
                      svc: Service, principal: Reporter):
    return _define(svc.session, request.app.state.settings, principal, body, kind, library=source)


@router.post('/products/{source}/events')
def product_event(source: str, body: products.Event, request: Request, svc: Service, principal: Reporter):
    policy = _policy(request.app.state.settings, principal)[0]
    if not products.permitted(policy, principal, source):
        raise DomainError(403, '商品库来源未授权')
    session = svc.session
    batches.begin_write(session, f'product:{source}:{body.kind}:{body.productId}')
    key, sha, prior = _receipt(session, body, context=('product-event:' + source,))
    request.state.log_context = dict(ledger_task_id=str(body.taskId), attempt_id=str(body.attemptId),
                                     group_id=str(body.groupId) if body.groupId else None)
    if prior:
        return prior
    task = products.apply(session, source, body, key)
    return _save(session, body, task, key, sha, attemptId=task.attempt_id, eventId=body.eventId,
                 kind=task.kind, source=source, productId=task.object_id)


def _batch_access(session, settings, principal, kind, gid, *, issuing=False):
    if issuing and not settings.ledger_batches:
        raise DomainError(403, '未开放批次任务')
    rule, grant, candidate = _authority(session, settings, principal, kind, SOURCE, gid, '')
    if issuing and isinstance(rule, types.Definition) and not settings.ledger_custom_types:
        raise DomainError(403, '未开放自定义任务')
    if not candidate:
        raise DomainError(403, '仅限授权的候选商品任务')
    return rule, grant.window if grant else None


def _batch(session, settings, principal, batch_id, *, issuing=False):
    parent = session.get(Task, str(batch_id))
    if not parent or parent.object_type != 'batch':
        raise DomainError(404, '批次不存在')
    _batch_access(session, settings, principal, parent.kind, parent.group_id, issuing=issuing)
    return parent


@router.post('/batches')
def create_batch(body: batches.BatchRequest, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    batches.begin_write(session)
    rule, window = _batch_access(session, request.app.state.settings, principal, body.kind,
                                 str(body.groupId), issuing=True)
    context = ('ledger-batch', batches.holder(principal))
    key, sha, prior = _receipt(session, body, context=context)
    if prior:
        return prior
    try:
        parent = batches.create(session, body, rule, window, key, int(time.time()))
        return _save(session, body, parent, key, sha, total=body.size, ruleVersion=parent.rule_version)
    except (IntegrityError, DomainError) as exc:
        session.rollback()
        prior = _receipt(session, body, context=context)[2]
        if prior:
            return prior
        if isinstance(exc, IntegrityError):
            raise DomainError(409, '批次与已有执行冲突，请先回读') from None
        raise


@router.get('/batches/{batch_id}')
def batch_summary(batch_id: UUID, request: Request, svc: Service, principal: Reader):
    parent = _batch(svc.session, request.app.state.settings, principal, batch_id)
    return batches.summary(svc.session, parent)


@router.post('/batches/{batch_id}/claim')
def claim_item(batch_id: UUID, body: batches.Reservation, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    batches.begin_write(session, body.eventId)
    parent = _batch(session, request.app.state.settings, principal, batch_id, issuing=True)
    now = int(time.time())
    key, sha, prior = _receipt(session, body, context=('ledger-claim', parent.id, batches.holder(principal)))
    if prior:
        task = session.get(Task, prior['taskId'], with_for_update=True)
        if not task or task.origin != 'external' or task.state != 'running' or task.sequence != prior['sequence']:
            raise DomainError(409, '该次领取已变化，请先回读')
        svc.candidate(principal, task.object_id)
        batches.verify_holder(task, principal, prior['attemptId'], now)
        return prior
    task = batches.reserve(session, parent, principal, now)
    if task is None:
        return {'taskId': None}
    request.state.log_context = dict(ledger_task_id=task.id, attempt_id=task.attempt_id, group_id=task.group_id)
    return _save(session, body, task, key, sha, objectId=task.object_id, attemptId=task.attempt_id,
                 ruleVersion=task.rule_version)


@router.post('/listing-quote')
def listing_quote(body: shop_pricing.QuoteInput, request: Request, response: Response, svc: Service, principal: Reader):
    settings = request.app.state.settings
    policy, _, _ = _policy(settings, principal)
    since = settings.ledger_shop_since
    if not listing.reader(policy, principal, since) or not listing.feed(policy, body.source, since):
        raise DomainError(403, '仅商品库上架服务可读取逐店报价')
    response.headers['Cache-Control'] = 'no-store'
    return shop_pricing.quote(svc.session, body)


@router.post('/listing-receipts')
def listing_receipt(body: listing.Receipt, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    settings = request.app.state.settings
    policy, grants, _ = _policy(settings, principal)
    if (not policy.listingSince or policy.listingReporter != ('master' if principal.master else principal.token_id)
            or not principal.has('ledger.read')):
        raise DomainError(403, '未授权上架回执来源')
    grant = listing.feed_grant(policy, principal, body, settings.ledger_shop_since)
    if grant:
        rule = policy.template('listing')
    else:
        scoped = [g for g in grants if g.kind == 'listing' and g.source == body.source and body.shopId in g.shops
                  and (g.allGroups or body.groupId in g.groups) and (not g.windowId or g.windowId == body.workerId)]
        if len(scoped) != 1 or not accessible(principal, str(body.groupId)):
            raise DomainError(403, '上架回执超出窗口、店铺或分组权限')
        grant = scoped[0]
        rule, _, _ = _authority(session, settings, principal, 'listing', body.source, str(body.groupId),
                                 body.shopId, worker=grant.windowId)
    listing.lock(session, body)
    key, sha, prior = _receipt(session, body, context=['listing-receipt', body.source])
    # Keep identity reads from flushing a partial receipt before the atomic ACK.
    with session.no_autoflush:
        task = listing.apply(session, body, rule, grant, policy.listingSince, prior, principal)
    request.state.log_context = dict(ledger_task_id=task.id, attempt_id=task.attempt_id,
                                     shop_id=task.shop_id, group_id=task.group_id)
    if prior:
        # The original ACK is immutable. A later independent store sync may now prove ownership.
        session.commit()
        return prior
    return _save(session, body, task, key, sha, linkState=task.detail['linkState'], receiptId=body.receiptId)


@router.post('/register')
def register(body: Register, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    gid, shop = str(body.groupId or ''), body.shopId or ''
    if not gid and body.requestKey is None:
        raise DomainError(422, '请提供任务所在分组')
    settings = request.app.state.settings
    listing_enabled = body.kind == 'listing' and listing.enrollment(
        _policy(settings, principal)[0], body, settings.ledger_shop_since)
    if listing_enabled:
        listing.lock(session, body)
    if types.custom(body.kind):
        batches.begin_write(session)
    joining = _policy(settings, principal) if body.requestKey else None
    if joining and body.kind != 'promotion':
        raise DomainError(422, '请求号只用于对应优惠操作')
    rule, grant, self_service = _authority(session, settings, principal, body.kind, body.source, gid, shop,
                                           worker=body.windowId, join=joining)
    custom = isinstance(rule, types.Definition)
    action = self_service and body.kind in actions.KINDS and actions.enabled(session)
    if body.previousTaskId and not (custom or listing_enabled or (action and body.kind == 'pricing')):
        raise DomainError(422, '该任务不支持指定原任务号返工')
    window = grant.window if grant else None

    def observed(reply):
        request.state.log_context = dict(ledger_task_id=reply["taskId"], attempt_id=reply.get('attemptId', body.attemptId),
                                         shop_id=shop or None, group_id=gid or None)
        return reply

    key, sha, prior = _receipt(session, body)
    if prior:
        if rule.objectType == 'candidate':
            svc.candidate(principal, body.objectId)
        original = session.get(Task, prior['taskId'])
        if original and original.shop_id:
            _authority(session, settings, principal, original.kind, original.source_scope, original.group_id,
                       original.shop_id, worker=body.windowId, task=original, join=joining)
        return observed(prior)
    now = int(time.time())
    if not now - 90*DAY <= body.observedAt <= now + 60 or (not custom and body.goal not in rule.outcomes):
        raise DomainError(422, '任务目标或时间无效')
    if joining:
        task = promotions.register(session, principal, joining[0], grant, body)
        gid = task.group_id
        return observed(_save(session, body, task, key, sha, attemptId=task.attempt_id))
    if listing_enabled:
        matched = listing.match_registration(session, body, grant, listing_enabled)
        if matched:
            if not accessible(principal, matched.group_id):
                raise DomainError(403, '无权访问原上架任务')
            return observed(_save(session, body, matched, key, sha, attemptId=matched.attempt_id))
    if rule.objectType == 'candidate':
        # Same lock order as a move or job creation. Do not trust cached group options.
        candidate = svc.candidate(principal, body.objectId, lock=True)
        group = session.get(Group, gid)
        if candidate.group_id != gid or not group:
            raise DomainError(409, '候选商品已不在该分组，请刷新')
        if not self_service and group.ledger_rule != body.kind:
            raise DomainError(409, '候选分组与指定模板不一致')
        if action:
            if registration_pending(session, body.kind, candidate.id):
                raise DomainError(409, '系统正在补记此任务，请稍后回读')
            active = current(session, body.kind, 'candidate', candidate.id)
            last = active or actions.latest(session, body.kind, candidate.id)
            if body.previousTaskId:
                if active and active.detail.get('previousTaskId') != str(body.previousTaskId):
                    raise DomainError(409, '已有其他执行，请先回读')
                if not active:
                    types.check_rework(session, principal, body)
            if active or (last and last.origin == 'execution' and not body.previousTaskId):
                _authority(session, settings, principal, last.kind, SOURCE, last.group_id, '')
                extra = {'attemptId':last.attempt_id} if last.attempt_id and not last.batch_id else {}
                return observed(_save(session, body, last, key, sha, **extra))
        if self_service:
            member = current(session, body.kind, 'candidate', candidate.id)
            if member and member.batch_id:
                _batch_access(session, settings, principal, member.kind, member.group_id)
                return observed(_save(session, body, member, key, sha))
            if custom:
                if member:
                    if (not accessible(principal, member.group_id) or member.detail['goal'] != body.goal
                            or member.detail.get('previousTaskId') != (str(body.previousTaskId) if body.previousTaskId else None)):
                        raise DomainError(409, '已有其他执行，请先回读')
                    return observed(_save(session, body, member, key, sha, attemptId=member.attempt_id,
                                          ruleVersion=member.rule_version))
                if not settings.ledger_custom_types:
                    raise DomainError(403, '未开放自定义任务')
                if body.goal not in rule.outcomes:
                    raise DomainError(422, '任务目标无效')
                types.check_rework(session, principal, body)
        if body.source == SOURCE and body.kind == 'collection':
            task = automatic_collection(session, candidate.id)
            if task:
                if task.group_id != gid:
                    _authority(session, settings, principal, task.kind, task.source_scope, task.group_id, '')
                return observed(_save(session, body, task, key, sha))
        if body.source == SOURCE and body.kind == SOURCING:
            # Never start a parallel sourcing round. A just-enabled group may not
            # have been swept by the observer yet.
            target = bindings(session).get(gid)
            task = current(session, SOURCING, 'candidate', candidate.id)
            if target and target.mode == 'entry' and (not task or task.origin == 'external'):
                task = task_for_new_job(session, candidate, now)
            if task and task.origin != 'external':
                if task.group_id != gid:
                    _authority(session, settings, principal, task.kind, task.source_scope, task.group_id, '')
                if target and target.mode == 'entry' and (task.group_id != gid or task.left_at is not None):
                    raise DomainError(409, '正在核对重新入组的任务，请稍后回读')
                return observed(_save(session, body, task, key, sha))
            if target and target.mode in ('entry', 'continue', 'review', 'terminal'):
                raise DomainError(409, '此组由系统跟踪找货源，请回读原任务')
            if not task and session.scalar(select(Task.id).where(
                    Task.kind == SOURCING, Task.source_scope == SOURCE, Task.object_type == 'candidate',
                    Task.object_id == candidate.id, Task.shop_id == '', Task.origin != 'external',
                    Task.closed_at >= body.observedAt).limit(1)):
                raise DomainError(409, '该时间已有自动记账的找货源记录，请回读原任务')
        if (body.source == SOURCE and body.kind in (SOURCING, 'collection')
                and registration_pending(session, body.kind, candidate.id)):
            raise DomainError(409, '系统正在补记此任务，请稍后回读')
    if session.scalar(select(Task.id).where(Task.kind==body.kind, Task.source_scope==body.source,
            Task.object_type==rule.objectType, Task.object_id==body.objectId, Task.shop_id==shop,
            or_(Task.attempt_id==str(body.attemptId), Task.detail['initialAttempt'].as_string()==str(body.attemptId)))):
        prior = _receipt(session, body)[2]
        if prior:
            return observed(prior)
        raise DomainError(409, '执行尝试已登记，请先回读')
    if current(session, body.kind, rule.objectType, body.objectId, body.source, shop):
        prior = _receipt(session, body)[2]
        if prior:
            return observed(prior)
        raise DomainError(409, '上轮任务未结束，请先核实')
    task = registration(kind=body.kind, window=window, object_type=rule.objectType, object_id=body.objectId,
                        group=gid, origin='external', now=body.observedAt, step=rule.steps[0], event=key)
    task.source_scope, task.shop_id = body.source, shop
    task.attempt_id, task.rule_version = str(body.attemptId), rule.version
    task.detail = {'goal':body.goal, 'initialAttempt':str(body.attemptId), **rule.snapshot()}
    if action or listing_enabled:
        task.detail['businessReceipt'] = True
    if action and body.previousTaskId:
        task.detail['round'] = last.detail.get('round', 1) + 1
    if grant and grant.partnerId:
        task.detail['partnerId'] = str(grant.partnerId)
    if body.windowId:
        task.detail['windowId'] = body.windowId
    if body.previousTaskId:
        task.detail['previousTaskId'] = str(body.previousTaskId)
    session.add(task)
    extra = dict(attemptId=task.attempt_id, ruleVersion=rule.version) if custom else {}
    return observed(_save(session, body, task, key, sha, **extra))


@router.post('/events')
def change(body: Change, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    if request.app.state.settings.ledger_batches:
        batches.begin_write(session)
    task = session.get(Task, str(body.taskId))
    if not task or task.object_type == 'batch':
        raise DomainError(404, '未找到外部登记任务')
    if body.shopId is not None and body.shopId != task.shop_id:
        raise DomainError(403, '回报店铺与原任务不一致')
    _, _, self_service = _authority(session, request.app.state.settings, principal, task.kind, task.source_scope,
                                     task.group_id, task.shop_id, worker=body.windowId, task=task)
    request.state.log_context = dict(ledger_task_id=task.id, attempt_id=body.attemptId,
                                     shop_id=task.shop_id or None, group_id=task.group_id)
    # Use the same lock order as actual job creation and candidate moves.
    if task.source_scope == SOURCE and task.object_type == 'candidate':
        candidate = svc.candidate(principal, task.object_id, lock=True)
    key, sha, prior = _receipt(session, body)
    if prior:
        return prior
    if (task.source_scope == SOURCE and task.object_type == 'candidate' and task.origin == 'external'
            and task.kind in (SOURCING, 'collection', *actions.KINDS)):
        if ((not task.batch_id and task.kind == SOURCING and candidate.group_id in entries(session))
                or registration_pending(session, task.kind, candidate.id)):
            raise DomainError(409, '任务已由系统自动记账，请回读原任务')
    task = session.get(Task, str(body.taskId), with_for_update=True, populate_existing=True)
    if not task:
        raise DomainError(404, '未找到外部登记任务')
    if task.origin != 'external':
        raise DomainError(409, '任务已由系统自动记账，请回读原任务')
    if task.kind == 'listing' and task.detail.get('businessReceipt') and body.state in ('completed','failed'):
        raise DomainError(409, '上架终局由执行回执核实')
    if self_service and task.detail.get('businessReceipt') and body.state == 'completed':
        raise DomainError(409, '请先保存业务结果，系统核对后会按原任务号自动完成')
    if task.sequence >= body.sequence:
        prior = _receipt(session, body)[2]
        if prior:
            return prior
    if task.closed_at is not None or task.sequence+1 != body.sequence:
        raise DomainError(409, '任务已结束或序号不连续，请回读')
    steps = task.detail['steps']
    now = int(time.time())
    if task.batch_id:
        parent = _batch(session, request.app.state.settings, principal, task.batch_id)
        batches.verify_holder(task, principal, body.attemptId, now)
    if (body.step not in steps or not (task.progress_at or task.created_at) <= body.observedAt <= now+(0 if task.batch_id else 60)
            or body.observedAt < task.created_at):
        raise DomainError(409, '步骤或时间无效')
    terminal = body.state in ('completed','failed')
    attempt = str(body.attemptId)
    retry = attempt != task.attempt_id
    if retry:
        if (str(body.previousAttemptId) != task.attempt_id or task.state != 'retry' or body.state != 'running'
                or attempt in task.detail.get('pastAttempts', [])):
            raise DomainError(409, '执行尝试不匹配')
    elif body.previousAttemptId or steps.index(body.step) < steps.index(task.step) or (
            task.state == 'retry' and body.state == 'running'):
        raise DomainError(409, '过期尝试或步骤倒退')
    if task.state == 'review' and not (terminal and body.verified and body.evidenceSha256):
        raise DomainError(409, '结果待核实，只接受有证据的核实结论')
    if (body.reason in ('unconfirmed','conflict') and body.state!='review'
            or bool(body.reason) != (body.state in ('review','retry','failed'))):
        raise DomainError(422, '异常原因与状态不符')
    if terminal != bool(body.resultType) or terminal and not body.evidenceSha256:
        raise DomainError(422, '终态必须带结果类型和证据摘要')
    if body.state=='completed':
        outcomes = parent.detail['outcomes'] if task.batch_id else [task.detail['goal']]
        if body.step != steps[-1] or not body.verified or body.outcome not in outcomes:
            raise DomainError(409, '未核实目标结果')
    elif body.outcome or body.state in ('failed', 'retry') and not (body.verified and body.evidenceSha256):
        raise DomainError(409, '失败或重试前须核实执行结果')
    if retry:
        task.detail = {**task.detail, 'pastAttempts': [*task.detail.get('pastAttempts', []), task.attempt_id]}
        task.attempt_id = attempt
    if task.batch_id:
        batches.update_lease(task, body, now)
    advance(task, body.observedAt, body.state, body.step, body.reason,
            evidence={'digest':body.evidenceSha256}, retries=task.retries+int(retry), force=True)
    if terminal:
        task.result_type, task.closed_at = body.resultType, int(time.time())
        task.detail = {**task.detail, 'outcome':body.outcome}
        batches.finish(session, task, now)
    return _save(session, body, task, key, sha)


@router.get('/summary')
def summary(request: Request, svc: Service, principal: Reader, kind: str | None = None,
            groupId: UUID | None = None, shopId: str | None = None, window: int | None = None):
    state = visible_state(int(time.time()), request.app.state.settings.ledger_batches)
    dims = (Task.kind, state, Task.step, Task.result_type, Task.reason)
    # Keep the partial index usable even for PostgreSQL generic plans.
    query = select(*dims, func.count()).where(Task.object_type != literal_column("'batch'"),
                                               visible(request.app.state.settings, principal))
    for col, val in ((Task.kind, kind),(Task.group_id,str(groupId) if groupId else None),
                     (Task.shop_id,shopId),(Task.owner_window,window)):
        if val is not None:
            query = query.where(col==val)
    session = svc.session
    # Group and window restrictions still require the original, per-task
    # permission checks. Use the read model only for unrestricted totals.
    totals = (principal.master and groupId is None and window is None
              and session.get_bind().dialect.name == 'postgresql'
              and session.scalar(text("SELECT to_regclass('ops_ledger_counts')")))
    if totals:
        # A task can change state or reach its lease deadline between calls.
        # Read the settled and live parts in the same statement and snapshot.
        live = query.where(or_(Task.closed_at.is_(None), Task.state == literal_column("'running'")))
        counts = table('ops_ledger_counts', *(column(c) for c in
                       ('kind', 'state', 'step', 'result_type', 'reason', 'shop_id', 'total')))
        fields = counts.c
        closed = select(fields.kind, fields.state, fields.step, fields.result_type, fields.reason, fields.total)
        if shopId is not None:
            closed = closed.where(fields.shop_id == shopId)
        if kind is not None:
            closed = closed.where(fields.kind == kind)
        parts = live.group_by(*dims).union_all(closed).subquery()
        k, state, step, result, reason, n = parts.c
        dims = (k, state, step, result, reason)
        query = select(*dims, func.sum(n)).having(func.sum(n) > 0)
    return {'items': [dict(kind=k, state=s, step=p, resultType=r, reason=e, count=int(n))
                      for k, s, p, r, e, n in session.execute(query.group_by(*dims))]}
