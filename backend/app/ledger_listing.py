"""Read-only listing observations; no business retry, movement or platform client."""
import hashlib
import json
import time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import func, select, text

from app.ledger_batches import begin_write
from app.ledger_rules import Strict
from app.reporting.events import digest
from app.selection.service import DomainError, accessible
from app.sourcing.ledger_logs import link_product
from app.store_products.models import StoreProduct
from app.task_ledger import DAY, Task, advance, current, registration

Number = Annotated[str, Field(pattern=r'^[1-9][0-9]{0,31}$')]
Hash = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
Spec = Annotated[str, Field(min_length=1, max_length=200)]
Timestamp = Annotated[int, Field(strict=True, gt=0)]
STATES = {'published': 'on_sale', 'warehouse_saved': 'offline', 'draft_saved': 'draft'}


class Link(Strict):
    librarySkuId: Spec | None
    specIds: list[Spec] = Field(min_length=1, max_length=3)
    platformSkuId: Number


class Receipt(Strict):
    eventId: Hash
    receiptId: Hash
    attemptId: UUID
    workerId: str = Field(pattern=r'^[a-f0-9]{32}$')
    source: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')
    objectId: str = Field(pattern=r'^[a-zA-Z0-9:_-]{1,128}$')
    groupId: UUID
    shopId: Number
    goal: Literal['published', 'warehouse_saved', 'draft_saved']
    status: Literal['unconfirmed', 'failed', 'vendor_success']
    observedAt: Timestamp
    startedAt: Timestamp
    versionMatched: bool
    evidenceSha256: Hash
    verifiedShopId: Number | None
    vendorProductId: Number | None
    confirmedAt: Timestamp | None
    skuCount: int = Field(strict=True, ge=0, le=1000)
    skuLinks: list[Link] = Field(max_length=1000)

    @model_validator(mode='after')
    def checked(self):
        links = self.skuLinks
        ids = [x.librarySkuId for x in links if x.librarySkuId]
        if (self.startedAt > self.observedAt or self.status != 'vendor_success' and self.vendorProductId
                or self.confirmedAt and (not self.verifiedShopId or not self.vendorProductId
                                        or self.confirmedAt < self.startedAt)
                or links and not self.confirmedAt or len(links) > self.skuCount
                or len({x.platformSkuId for x in links}) != len(links)
                or len({tuple(x.specIds) for x in links}) != len(links) or len(set(ids)) != len(ids)):
            raise ValueError('上架证据或规格对应关系有冲突')
        return self


def lock(session, item):
    begin_write(session, digest(['listing', item.source, item.shopId, item.objectId]))


def feed(policy, source, since):
    """Only the dedicated product service consumes the authenticated relay feed.
    Window/partner-specific reporters keep their existing narrower contract.
    """
    if not since or not policy.listingSince or policy.listingReporter == 'master':
        return None
    grants = [g for g in policy.grants if g.principal == policy.listingReporter
              and g.kind == 'listing' and g.source == source]
    if len(grants) == 1 and not (grants[0].windowId or grants[0].partnerId or grants[0].window):
        return grants[0]


def reader(policy, principal, since):
    return bool(since and principal.token_id == policy.listingReporter and not principal.master
                and principal.groups is None and not principal.ancestors
                and principal.permissions == {'ledger.report', 'ledger.read'})


def feed_grant(policy, principal, body, since):
    if not reader(policy, principal, since) or body.startedAt < since:
        return None
    grant = feed(policy, body.source, since)
    if not grant:
        return None
    # The product service checks the original worker/library/shop scope at
    # trace/ledger. Its event digest includes the entire normalized receipt.
    data = body.model_dump(mode='json', exclude={'eventId'})
    canonical = json.dumps(data, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(canonical).hexdigest() != body.eventId:
        raise DomainError(409, '上架回执内容与原事件不一致')
    return grant.model_copy(update=dict(shops=(body.shopId,), groups=(), allGroups=True, windowId=body.workerId))


def enrollment(policy, item, shop_since=None):
    if policy.listingSince and any(
            g.principal == policy.listingReporter and g.kind == 'listing' and g.source == item.source
            and item.shopId in g.shops and (g.allGroups or item.groupId in g.groups)
            and (not g.windowId or g.windowId == item.windowId) for g in policy.grants):
        return policy.listingSince
    if feed(policy, item.source, shop_since):
        return max(shop_since, policy.listingSince)


def _scope(item):
    return (Task.kind == 'listing', Task.object_type == 'product', Task.source_scope == item.source,
            Task.object_id == item.objectId, Task.shop_id == item.shopId)


def _check(task, body, grant):
    if (task.detail['goal'] != body.goal or grant.window is not None and task.owner_window != grant.window
            or task.detail.get('partnerId') != (str(grant.partnerId) if grant.partnerId else None)
            or not grant.allGroups and UUID(task.group_id) not in grant.groups):
        raise DomainError(409, '原任务范围或目标不一致')


def match_registration(session, body, grant, since):
    """An identical attempt, an open round or a concurrent report joins one row."""
    latest = session.scalar(select(Task).where(*_scope(body), Task.created_at >= since)
                            .order_by(Task.created_at.desc(), Task.id.desc()).limit(1))
    if not latest and body.previousTaskId:
        raise DomainError(409, '没有对应的上轮上架结果')
    if latest:
        _check(latest, body, grant)
        if body.windowId and latest.detail.get('windowId') != body.windowId:
            raise DomainError(409, '请回读已有上架任务')
        if body.previousTaskId and str(body.previousTaskId) != latest.detail.get('previousTaskId'):
            if str(body.previousTaskId) != latest.id or not latest.closed_at or body.observedAt <= latest.created_at:
                raise DomainError(409, '请核对上一次已经结束的上架任务')
            return None
        return latest


PRODUCT_KEY = "detail ->> 'platformProductId'"


def _identity(session, body):
    """A JST number, a name and a source product number never prove Douyin ownership."""
    if not body.versionMatched:
        return {}, False
    product = body.vendorProductId
    shop = body.verifiedShopId
    begin_write(session, 'listing-shop:' + body.shopId)
    known = session.scalar(select(Task.detail['platformShopId'].as_string()).where(
        text("kind='listing' AND shop_id <> ''"), Task.shop_id == body.shopId,
        Task.source_scope == body.source, text("detail ->> 'platformShopId' IS NOT NULL"))
        .order_by(Task.created_at.desc(), Task.id.desc()).limit(1))
    if shop and known and shop != known:
        return {}, True
    shop = shop or known
    mapping = {'platformShopId': shop} if shop else {}
    if not product:
        return mapping, False
    verified = body.confirmedAt
    if not verified:
        rows = session.execute(select(StoreProduct.platform_shop_id, StoreProduct.state, StoreProduct.fetched_at)
            .where(StoreProduct.product_id == product, StoreProduct.visible.is_(True)).limit(2)).all()
        if not rows:
            return mapping, False
        if len(rows) != 1:
            return {}, True
        owner, state, fetched = rows[0]
        if fetched < body.observedAt or state != STATES[body.goal]:
            return mapping, False
        if (shop and shop != owner or not owner.isascii() or not owner.isdigit()
                or owner.startswith('0') or not 1 <= len(owner) <= 32):
            return {}, True
        shop, verified = owner, fetched
    begin_write(session, 'listing-product:' + product)
    conflict = session.scalar(select(Task.id).where(text("kind='listing'"),
        text(PRODUCT_KEY + ' = :pid').bindparams(pid=product),
        (Task.detail['platformShopId'].as_string() != shop) | (Task.object_id != body.objectId) |
        (Task.source_scope != body.source) | (Task.shop_id != body.shopId)).limit(1))
    if conflict:
        return {}, True
    return dict(platformShopId=shop, platformProductId=product, confirmedAt=verified,
                skuLinks=[link.model_dump() for link in body.skuLinks]), False


def apply(session, body, rule, grant, since, prior, principal):
    now = int(time.time())
    if body.startedAt < since or max(body.observedAt, body.confirmedAt or 0) > now + 60:
        raise DomainError(409, '回执不在本轮接入范围')
    attempt = str(body.attemptId)
    task = session.scalar(select(Task).where(*_scope(body), Task.detail['receiptId'].as_string() == body.receiptId)
                          .with_for_update())
    if prior and (not task or prior['taskId'] != task.id):
        raise DomainError(409, '原回执已归档或身份不一致')
    if not task:
        task = current(session, 'listing', 'product', body.objectId, body.source, body.shopId)
        if task and (task.created_at < since or task.detail.get('receiptId') or task.created_at > body.startedAt):
            raise DomainError(409, '另一轮待核实，禁止替换')
    if not task:
        # A delayed identity lookup is not a second submission and must not
        # extend the original execution into a later, disjoint round.
        if body.startedAt < now - 90 * DAY:
            raise DomainError(409, '已过明细保留期，禁止重新建账')
        if session.scalar(select(Task.id).where(*_scope(body),
                (Task.attempt_id == attempt) | (Task.detail['relayAttempt'].as_string() == attempt)
                | (func.coalesce(Task.detail['receiptObservedAt'].as_integer(), Task.finished_at)
                   >= body.startedAt)).limit(1)):
            raise DomainError(409, '旧回执与现有执行不一致')
        task = registration(kind='listing', window=grant.window, object_type='product', object_id=body.objectId,
                            group=str(body.groupId), origin='receipt', now=body.startedAt,
                            step=rule.steps[0], event=body.receiptId)
        task.source_scope, task.shop_id, task.attempt_id = body.source, body.shopId, attempt
        task.rule_version = rule.version
        task.detail = dict(goal=body.goal, initialAttempt=attempt, **rule.snapshot())
        if grant.partnerId:
            task.detail['partnerId'] = str(grant.partnerId)
        session.add(task)
    _check(task, body, grant)
    if not accessible(principal, task.group_id):
        raise DomainError(403, '原任务不在授权分组')
    old = task.detail
    if (old.get('windowId', body.workerId) != body.workerId or old.get('relayAttempt', attempt) != attempt
            or not prior and old.get('receiptObservedAt', 0) > body.observedAt
            or not prior and old.get('receiptStatus') in ('failed','vendor_success') and old['receiptStatus'] != body.status
            or not prior and old.get('vendorCandidate') and old['vendorCandidate'] != body.vendorProductId):
        raise DomainError(409, '回执身份或终局冲突')
    if prior and (old.get('platformProductId') or task.state == 'failed' or old.get('receiptStatus') != body.status):
        return task
    identity, conflict = _identity(session, body)
    linked = 'platformProductId' in identity
    if prior and not linked:
        return task
    if old.get('platformProductId') and (identity.get('platformShopId') != old['platformShopId']
            or any(link not in identity.get('skuLinks', []) for link in old['skuLinks'])):
        raise DomainError(409, '已核实的店铺、商品或规格不可改写')
    link_state = 'pending'
    state, reason = 'review', 'unconfirmed'
    if conflict or not body.versionMatched:
        reason = 'conflict'
    elif body.status == 'failed':
        state, reason, link_state = 'failed', 'rejected', 'not_applicable'
    elif body.status == 'vendor_success':
        if body.goal != 'published' or linked:
            state, reason = 'completed', None
        if linked:
            link_state = 'verified' if body.skuCount and len(body.skuLinks) == body.skuCount else 'partial'
    if task.closed_at and (task.state != state or task.detail.get('outcome') != (
            body.goal if state == 'completed' else None)):
        raise DomainError(409, '不得变更已记终局')
    task.detail = {**old, **identity, 'productLibraryId': body.objectId, 'receiptId': body.receiptId,
        'receiptObservedAt': body.observedAt,
        'receiptStatus': body.status, 'vendorCandidate': body.vendorProductId, 'windowId': body.workerId,
        'relayAttempt': attempt, 'linkState': link_state}
    task.origin = 'receipt'
    task.group_id = str(body.groupId)
    if task.closed_at is None:
        advance(task, max(task.progress_at or task.created_at, body.observedAt, identity.get('confirmedAt', 0)),
                state, 'verify', reason, evidence={'digest':body.evidenceSha256})
        if state in ('completed', 'failed'):
            task.closed_at, task.result_type = now, 'executed'
            task.detail = {**task.detail, 'outcome':body.goal if state == 'completed' else None}
    elif task.detail != old:
        task.sequence += 1
    if task.detail != old:
        link_product(session, task, attempt)
    return task
