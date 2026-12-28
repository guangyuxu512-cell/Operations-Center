"""AI-selected candidate/SKU reads, no orders or implicit match edits."""
import json
import re
import time
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Request
from pydantic import Field, StrictBool
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.ledger_actions import _observe
from app.ledger_batches import verify_holder
from app.ledger_recovery import action_key
from app.ledger_rules import SOURCING
from app.reporting.models import ReportingOutbox
from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import enqueue
from app.selection.api import Service
from app.selection.models import Candidate, CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.captured_product import project
from app.sourcing.jiancent import Actor, ID, REGION, Preview, Search, search_picture
from app.sourcing.jiancent_pool import PROTOCOL, SHOP_ERRORS, live, permitted, pilot
from app.sourcing.ledger_logs import link_execution
from app.task_ledger import Task, advance, current, registration

router = APIRouter(prefix='/api/v1/candidates/{candidate_id}/sourcing/jiancent/pilot', tags=['sourcing'])
RECHECK_AFTER = 30 * 60


class Decision(Input):
    requestId: UUID
    match: StrictBool
    sameProduct: StrictBool
    sameSpec: StrictBool
    basis: Literal['image_and_spec', 'appearance_differs', 'spec_differs', 'insufficient']
    offerId: ID | None = None
    skuId: ID | None = None


def _id(*parts):
    return str(uuid5(NAMESPACE_URL, json.dumps(['jc-v1', *parts], separators=(',', ':'))))


def _candidate(svc, principal, candidate_id, request, *, write=False):
    scope = pilot(request.app.state.settings)
    if not scope:
        raise DomainError(404, '智能店长查询未启用')
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    c = svc.candidate(principal, str(candidate_id), lock=write, snapshot=not write)
    if scope.items is not None and c.id not in scope.items:
        raise DomainError(403, '商品不在本次小批中')
    return c, live(svc.session, scope, int(time.time()))


def _visible_read(row, scope):
    # Only completed, verified reads from the explicitly named handoff peer
    # can follow a handoff. Claiming and accepting receipts remain device-bound.
    return (row.kind == 'jiancent' and permitted(scope, row.request) and
            (row.device_id == scope.device or (
                scope.peer_device is not None and row.device_id == scope.peer_device and
                row.state == 'done' and row.request.get('verifiedPool') is True)))


def _task(session, task_id, scope, candidate):
    row = session.get(RpaTask, str(task_id))
    if (not row or not _visible_read(row, scope) or row.request['candidateId'] != candidate.id):
        raise DomainError(404, '找货源任务不存在')
    return row


class Reference(Input):
    ledgerTaskId: UUID | None = None
    attemptId: UUID | None = None
    confirmRetryOf: UUID | None = None


class PictureSearch(Search, Reference):
    # Optional only for replay of requests created by the old pilot.
    imageUrl: str | None = Field(default=None, min_length=1, max_length=4096)


class QuoteRequest(Preview, Reference):
    pass


def _view(session, row):
    data = row.request
    ledger_id = data.get('ledgerTaskId')
    ledger = session.get(Task, ledger_id) if ledger_id else None
    linked = ledger and ledger.detail.get('sourceJobs', {}).get(row.id) == 'jiancent'
    return dict(taskId=row.id, requestId=data.get('requestId'), ledgerTaskId=ledger_id if linked else None,
                state=row.state, candidateId=data['candidateId'], captureVersion=data['captureVersion'],
                skuId=data['candidateSkuId'], skuSpec=data['skuSpec'], imageIndex=data.get('imageIndex'),
                operation=data['operation'], receipt=row.shadow_result)


def _queue(session, scope, ref, data):
    local, shop = scope.shops[0]
    return enqueue(session, kind='jiancent', dispatch_id=ref, device_id=scope.device, local_shop_id=local,
                   platform_shop_id=shop, pace_scope=scope.batch, request={**data, 'correlation_id':ref})


def _search(session, c, body):
    if not body.imageUrl:
        raise DomainError(422, '请指定本次图搜使用的采集图片')
    product = project(session, c)['product']
    sku = next((s for s in product['skus'] if s['skuId'] == body.skuId), None)
    if not sku:
        raise DomainError(409, '采集规格不存在')
    # AI chooses one captured image. No inferred image order or arbitrary URL forwarding.
    pictures = [*product['mainImages'], *product['detailImages'], *(s['imageUrl'] for s in product['skus'])]
    if body.imageUrl not in pictures or not search_picture(body.imageUrl):
        raise DomainError(409, '图片不属于该候选或不支持此图片地址')
    return dict(candidateSkuId=body.skuId, skuSpec=sku['name'], img=body.imageUrl, title=product['title'])


def _preview(session, c, scope, body, version):
    parent = _task(session, body.searchId, scope, c)
    data, receipt = parent.request, parent.shadow_result or {}
    if data['captureVersion'] != version:
        raise DomainError(409, '采集版本已变化，请用当前商品资料重新图搜')
    local = parent.local_shop_id
    if parent.device_id != scope.device:
        # The platform shop ID is stable. Never use the other machine's local ID.
        local = next((key for key, shop in scope.shops
                      if scope.snapshot and shop == parent.platform_shop_id), None)
    if (parent.state != 'done' or data['operation'] != 'search' or receipt.get('error') or
            receipt.get('review') or receipt.get('fallbackJobId') or receipt.get('decision') or
            (local, parent.platform_shop_id) not in scope.shops):
        raise DomainError(409, '请核对原图搜任务、回执及店铺授权')
    choices = [s for o in receipt.get('offers', ()) if o['offerId'] == body.offerId
               for s in (o['skus'] or ()) if s['skuId'] == body.skuId]
    if (len(choices) != 1 or choices[0].get('itemId', body.offerId) != body.offerId
            or not choices[0]['specId'] or not choices[0]['spec']):
        raise DomainError(409, '规格不属于原图搜回执')
    sku = choices[0]
    return dict(candidateSkuId=data['candidateSkuId'], skuSpec=data['skuSpec'], searchId=parent.id,
                quotedLocal=local, quotedBy=parent.platform_shop_id,
                offerId=body.offerId, skuId=body.skuId, specId=sku['specId'],
                region=REGION, unitFen=sku['unitFen'], supplierSpec=sku['spec'])


def _round(session, c, scope, body, principal):
    active = current(session, SOURCING, 'candidate', c.id)
    if body.ledgerTaskId and (not active or str(body.ledgerTaskId) != active.id):
        raise DomainError(409, '请核实原账本编号')
    if active:
        if active.state in ('completed', 'failed') or active.detail.get('jiancent', scope.batch) != scope.batch:
            raise DomainError(409, '请核实原找货源任务')
        if active.origin == 'external':
            if not principal.has('ledger.report'):
                raise DomainError(403, '关联 AI 任务需要原账本上报权限')
            if not body.ledgerTaskId or not body.attemptId or str(body.attemptId) != active.attempt_id:
                raise DomainError(409, '请带上 AI 原账本编号和本次领取编号')
            if active.batch_id:
                verify_holder(active, principal, body.attemptId, int(time.time()))
        elif not active.detail.get('jiancent') and active.origin != 'entry' and not (
                active.origin in ('baseline', 'reconciled') and active.state == 'pending'
                and active.sequence == 1 and not active.detail.get('sourceJobs') and not active.detail.get('evidence')):
            raise DomainError(409, '该商品已有其他找货源任务，请先核实原任务')
        return active
    return None


def _confirmed_retry(svc, scope, active, body, query, now):
    """Only an explicit, same-round reread can replace a lost read, never a business write."""
    old_id = str(body.confirmRetryOf)
    reads = active.detail.get('openReads', {}) if active else {}
    blocked = [key for key, item in reads.items() if item.get('query') == query
               and item['reason'] in (None, 'unconfirmed')]
    if not body.confirmRetryOf:
        if blocked:
            raise DomainError(409, '同一请求仍在执行或结果未确认，请回读原任务')
        return None
    if (not active or str(body.ledgerTaskId) != active.id or blocked != [old_id]
            or old_id in active.detail.get('readRetries', {})):
        raise DomainError(409, '请核实待确认的原任务、账本和查询内容')
    # Receipts lock the queue row first. Never treat a concurrent receipt as a missing row.
    try:
        old = svc.session.get(RpaTask, old_id, with_for_update={'nowait':True}, populate_existing=True)
    except OperationalError as exc:
        if getattr(exc.orig, 'sqlstate', None) != '55P03':
            raise
        raise DomainError(409, '原任务正在更新，请稍后回读') from None
    entry = reads[old_id]
    if old:
        data, result = old.request, old.shadow_result or {}
        if (not _visible_read(old, scope)
                or data.get('ledgerTaskId') != active.id or data.get('readKey') != query
                or data.get('candidateId') != active.object_id or data.get('requestId') == str(body.requestId)
                or old.state != 'done' or entry['reason'] != 'unconfirmed' or not result.get('error')
                or set(result) - {'error', 'diagnostic'}):
            raise DomainError(409, '原任务仍在执行、已有结果或信息不符，请回读')
        since, reason = old.finished_at or old.updated_at, 'no_result'
    else:
        since, reason = entry.get('since'), 'task_missing'
        if since is None:
            # Older orphaned entries have no trustworthy start time.
            active.detail = {**active.detail, 'openReads': {**reads, old_id: {**entry, 'since': now}}}
            svc.commit()
            raise DomainError(409, '首次核实原任务缺失，请在 30 分钟后再次确认')
    if now < since + RECHECK_AFTER:
        raise DomainError(409, f'原请求尚在核实期，{since + RECHECK_AFTER - now} 秒后可确认重发')
    return reason


@router.post('', status_code=202)
def start(candidate_id: UUID, body: PictureSearch | QuoteRequest, request: Request, svc: Service, principal: Actor):
    c, scope = _candidate(svc, principal, candidate_id, request, write=True)
    session = svc.session
    ref = _id(scope.batch, c.id, 'read', str(body.requestId))
    if isinstance(body, PictureSearch) and not body.imageUrl:
        ref = _id(scope.batch, c.id, body.skuId)
    # Keep old request fingerprints byte-compatible when no retry was requested.
    fingerprint = _id(body.model_dump(mode='json', exclude={'confirmRetryOf'} if not body.confirmRetryOf else set()))
    existing = session.scalar(select(RpaTask).where(RpaTask.kind == 'jiancent', RpaTask.dispatch_id == ref))
    if existing:
        if existing.request.get('queryKey', fingerprint) != fingerprint:
            raise DomainError(409, '请求编号已用于其他内容')
        return _view(session, _task(session, existing.id, scope, c))

    if not scope.shops:
        raise DomainError(503, '暂无已核验的智能店长店铺，请检查工作站登录')
    if isinstance(body, PictureSearch) and not scope.can_search():
        raise DomainError(409, 'JC_PRODUCT：暂无已同步可用于图搜的本店商品，未发起图搜')
    cap = session.get(CapturedProduct, c.id)
    if not cap:
        raise DomainError(409, '候选商品缺少采集资料')
    if scope.items is not None:
        item = scope.items[c.id]
        if cap.payload_sha256 != item['version']:
            raise DomainError(409, '采集版本不在小批清单中')
        if isinstance(body, PictureSearch) and body.skuId not in item['skus']:
            raise DomainError(409, '规格不在小批清单中')
    active = _round(session, c, scope, body, principal)
    if body.attemptId and (not active or active.attempt_id != str(body.attemptId)):
        raise DomainError(409, '执行尝试不一致')
    query = _id(body.model_dump(mode='json', exclude={'requestId', 'ledgerTaskId', 'attemptId', 'confirmRetryOf'}))
    if isinstance(body, PictureSearch):
        fields = _search(session, c, body)
    else:
        fields = _preview(session, c, scope, body, cap.payload_sha256)
        source = session.get(RpaTask, fields['searchId'])
        if source.request.get('ledgerTaskId') != (active.id if active else None):
            raise DomainError(409, '原图搜不属于本轮任务')
    ledger_id = active.id if active else None
    if session.info.get('shared_ledger') and not ledger_id:
        # A workstation pool lasts across rounds. Reuse a deferred registration until it is projected.
        pending = session.get(ReportingOutbox, action_key(SOURCING, c.id))
        actions = pending.payload['actions'] if pending else ()
        ledger_id = next((a['ledger_id'] for a in actions if a.get('jiancent') == scope.batch
                          and a.get('start') and a.get('ledger_id')), _id('ledger', ref))
    now = int(time.time())
    retry_reason = _confirmed_retry(svc, scope, active, body, query, now)
    if retry_reason:
        fields['replaces'] = str(body.confirmRetryOf)
    task = _queue(session, scope, ref, dict(protocol=PROTOCOL, batch=scope.batch, operation=body.operation,
        candidateId=c.id, captureVersion=cap.payload_sha256, requestId=str(body.requestId), queryKey=fingerprint,
        dataOnly=True, readKey=query, ledgerTaskId=ledger_id,
        ledgerAttempt=str(body.attemptId) if body.attemptId else None, **fields))
    if retry_reason:
        old_id = fields['replaces']
        retries = dict(active.detail.get('readRetries', {}))
        retries[old_id] = dict(reason=retry_reason, at=now, replacement=task.id)
        active.detail = {**active.detail, 'readRetries':retries}
    observe(session, task, 'pending', start=True)
    svc.commit()
    return _view(session, task)


@router.get('/{task_id}')
def read(candidate_id: UUID, task_id: UUID, request: Request, svc: Service, principal: Actor):
    c, scope = _candidate(svc, principal, candidate_id, request)
    return _view(svc.session, _task(svc.session, task_id, scope, c))


@router.post('/{task_id}/decision', status_code=202)
def decide(candidate_id: UUID, task_id: UUID, body: Decision, request: Request, svc: Service, principal: Actor):
    # An old client may have lost its ACK. It cannot start another read or replay a decision.
    c, scope = _candidate(svc, principal, candidate_id, request)
    row = _task(svc.session, task_id, scope, c)
    if (row.shadow_result or {}).get('decision') != body.model_dump(mode='json'):
        raise DomainError(409, '仅可回读历史判定。请由 AI 选择图搜或报价，业务结果走原匹配通道')
    return _view(svc.session, row)


def quoted_detail(session, candidate_id, version, offer, candidate_sku, choice):
    """Only an explicit, verified single-unit preview can feed the existing AI draft."""
    from decimal import Decimal
    row = session.get(RpaTask, str(choice.quote_id))
    data = row.request if row else {}
    q = (row.shadow_result or {}) if row else {}
    if (not row or row.kind != 'jiancent' or row.state != 'done' or data.get('protocol') != PROTOCOL or
            data.get('operation') != 'preview' or data['candidateId'] != candidate_id or
            data['candidateSkuId'] != candidate_sku or data['captureVersion'] != version or
            offer.platform != '1688' or offer.url != f"https://detail.1688.com/offer/{data['offerId']}.html" or
            choice.quantity != 1 or choice.unit_price is None or q.get('operation') != 'preview' or
            q.get('review') or q.get('priceChanged') is not False or q['skuId'] != choice.supplier_sku_id or
            q['region'] != REGION['code'] or row.platform_shop_id != data['quotedBy']):
        raise DomainError(409, '报价与商品、规格或采集版本不符')
    return {'priceSource':'jiancent_preview', 'shippingRegionCode':q['region'], 'skus':[{
        'skuId':q['skuId'], 'spec':data['supplierSpec'], 'unitPrice':Decimal(q['unitFen'])/100,
        'shipping':Decimal(q['shippingFen'])/100}]}


def _diagnostic(task, terminal):
    try:
        fields = json.loads(terminal.error_message or '{}')
        reason = fields.get('reason', '')
        product = fields.get('productId')
    except (ValueError, TypeError, AttributeError):
        reason, product = '', None
    if not isinstance(reason, str) or not re.fullmatch(r'(?:[\u4e00-\u9fff，。！？；、（） …]{1,120}|HTTP [1-5]\d\d)', reason):
        reason = task.shadow_result['error']
    return dict(at=task.updated_at, shop=task.platform_shop_id, candidate=task.request['candidateId'],
                taskId=task.id, reason=reason, offerId=task.request.get('offerId'),
                productId=product if isinstance(product,str) and re.fullmatch('[0-9]{5,30}', product) else None)


def received(session, task, terminal, settings):
    data = task.request
    scope = pilot(settings, background=True)
    error = task.shadow_result.get('error')
    if error:
        task.shadow_result = {**task.shadow_result, 'diagnostic':_diagnostic(task, terminal)}
    c = session.get(Candidate, data['candidateId'], with_for_update=True)
    if not c:
        return
    ledger = session.get(Task, data['ledgerTaskId']) if data.get('ledgerTaskId') else None
    if ledger and task.id in ledger.detail.get('readRetries', {}):
        return  # Keep late evidence on the old read without reopening it or dispatching again.
    # A logout can retire a shop for new reads, not discard a receipt already claimed by it.
    assigned = scope and (data.get('verifiedPool') or (task.local_shop_id, task.platform_shop_id) in scope.shops)
    if scope:
        scope = live(session, scope, int(time.time()))
    if not assigned or not permitted(scope, data) or task.device_id != scope.device:
        task.shadow_result = {**task.shadow_result, 'review':'POOL_CHANGED'}
        observe(session, task, 'review', 'changed')
    elif error:
        # Only a definitive shop-local refusal can move the same image once.
        # Quotes are pinned to their source shop. Ambiguous and device limits stop here.
        retry = (error in ('JC_SHOP_LIMIT', 'JC_PRODUCT') if data.get('dataOnly')
                 else error in SHOP_ERRORS and error != 'JC_IDENTITY')
        other = scope.can_search(task.platform_shop_id)
        if retry and data['operation'] == 'search' and other and not data.get('skipShop'):
            child = _queue(session, scope, _id(task.id, 'next'),
                           dict(data, skipShop=task.platform_shop_id, replaces=task.id))
            task.shadow_result = {**task.shadow_result, 'nextTaskId': child.id}
            observe(session, child, 'pending')
        elif error == 'JC_PRODUCT' and data['operation'] == 'search':
            # Proven pre-search condition, not an unknown submission or an AI decision.
            observe(session, task, 'judgment')
        else:
            reason = {'JC_AUTH':'expired','JC_SESSION_LOST':'expired','JC_BINDING':'account',
                      'JC_COOLDOWN':'verify','CAPTURE_CHANGED':'changed'}.get(error, 'unconfirmed')
            observe(session, task, 'review', reason)
    else:
        # Empty offers, prices and freight are facts. Only an AI/business decision settles sourcing.
        observe(session, task, 'judgment')


def observe(session, row, state, reason=None, *, start=False):
    if not session.info.get('shared_ledger'):
        return
    data = row.request
    c = session.get(Candidate, data['candidateId'])
    if not c:
        return
    _observe(session, c, SOURCING, dict(jiancent=data['batch'], at=int(time.time()), job=row.id, start=start,
        state=state, step='price' if data['operation']=='preview' else 'search', reason=reason,
        ledger_id=data.get('ledgerTaskId'), attempt=data.get('ledgerAttempt'), query=data.get('readKey'),
        replaces=data.get('replaces'), shop=row.platform_shop_id if row.attempt else None))


def project_ledger(session, cid, fact):
    """Project only this read, preserving the AI's claim, progress sequence and decision."""
    task = current(session, SOURCING, 'candidate', cid)
    batch, now, job = fact['jiancent'], fact['at'], fact['job']
    ledger_id = fact.get('ledger_id')
    if not task:
        if not fact['start'] or (ledger_id and session.get(Task, ledger_id)):
            return
        task = registration(kind=SOURCING, window=None, object_type='candidate', object_id=cid,
            group=fact['group'], origin='execution', now=now, step='search', event=ledger_id or batch)
        if ledger_id:
            task.id = ledger_id
        session.add(task)
    elif (ledger_id and task.id != ledger_id) or task.detail.get('jiancent', batch) != batch:
        return
    elif not fact['start'] and job not in task.detail.get('sourceJobs', {}) and not ledger_id:
        return
    if task.state in ('completed', 'failed') or (fact.get('attempt') and task.attempt_id != fact['attempt']):
        return
    open_reads = dict(task.detail.get('openReads', {}))
    open_reads.pop(fact.get('replaces'), None)
    if fact['state'] in ('judgment', 'quoted'):
        open_reads.pop(job, None)
    else:
        open_reads[job] = {'step':fact['step'], 'reason':fact['reason'], 'query':fact.get('query'), 'since':now}
    task.detail = {**task.detail, 'jiancent': batch, 'openReads': open_reads,
                   'sourceJobs': {**task.detail.get('sourceJobs', {}), job: 'jiancent'}}
    # No software completion, even for a full set of prices. AI saves the actual business decision.
    if task.origin != 'external' and not task.batch_id:
        waiting = next((r for r in open_reads.values() if r['reason']), next(iter(open_reads.values()), {}))
        state = 'review' if waiting.get('reason') else 'pending'
        advance(task, now, state, waiting.get('step', 'judgment'), waiting.get('reason'),
                evidence=dict(job=job, shop=fact['shop'], scope='quote'))
    session.flush()
    link_execution(session, task, job, 'sourcing', shop_id=fact['shop'])
