"""A bounded set of explicit candidate/SKU reads, no orders or implicit match edits."""
import json
import re
import time
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Request
from pydantic import StrictBool
from sqlalchemy import select

from app.ledger_actions import _observe
from app.ledger_rules import SOURCING
from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import enqueue
from app.selection.api import Service
from app.selection.models import Candidate, CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.captured_product import project, search_image
from app.sourcing.jiancent import Actor, ID, REGION, Search, image_sequence
from app.sourcing.jiancent_pool import PROTOCOL, SHOP_ERRORS, permitted, pilot
from app.sourcing.ledger_logs import link_execution
from app.task_ledger import advance, current, registration

router = APIRouter(prefix='/api/v1/candidates/{candidate_id}/sourcing/jiancent/pilot', tags=['sourcing'])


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


def _locked(svc, principal, candidate_id, request):
    scope = pilot(request.app.state.settings)
    if not scope:
        raise DomainError(404, '找货源小批未启用')
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    c = svc.candidate(principal, str(candidate_id), lock=True)
    if c.id not in scope.items:
        raise DomainError(403, '商品不在本次小批中')
    return c, scope


def _task(session, task_id, scope, candidate):
    row = session.get(RpaTask, str(task_id))
    if (not row or row.kind != 'jiancent' or row.device_id != scope.device or
            row.request['candidateId'] != candidate.id or not permitted(scope, row.request)):
        raise DomainError(404, '任务不在本次小批中')
    return row


def _view(row):
    data = row.request
    return dict(taskId=row.id, state=row.state, candidateId=data['candidateId'], captureVersion=data['captureVersion'],
                skuId=data['candidateSkuId'], skuSpec=data['skuSpec'], imageIndex=data['imageIndex'],
                operation=data['operation'], receipt=row.shadow_result)


def _queue(session, scope, ref, data):
    local, shop = scope.shops[0]
    return enqueue(session, kind='jiancent', dispatch_id=ref, device_id=scope.device, local_shop_id=local,
                   platform_shop_id=shop, pace_scope=scope.batch, request={**data, 'correlation_id':ref})


def _images(session, candidate, sku):
    return list(image_sequence(project(session, candidate)['product'], sku))


@router.post('', status_code=202)
def start(candidate_id: UUID, body: Search, request: Request, svc: Service, principal: Actor):
    c, scope = _locked(svc, principal, candidate_id, request)
    session = svc.session
    cap = session.get(CapturedProduct, c.id)
    if not cap or cap.payload_sha256 != scope.items[c.id]['version'] or body.skuId not in scope.items[c.id]['skus']:
        raise DomainError(409, '采集版本或规格不在小批清单中')
    ref = _id(scope.batch, c.id, body.skuId)
    # One start per SKU in the batch, even after a client restarts with a new request number.
    existing = session.scalar(select(RpaTask).where(RpaTask.kind == 'jiancent', RpaTask.dispatch_id == ref))
    if existing:
        return _view(_task(session, existing.id, scope, c))
    # A bounded comparison must never conclude an unrelated in-flight business round.
    active = current(session, SOURCING, 'candidate', c.id)
    if active and active.detail.get('jiancent') != scope.batch:
        raise DomainError(409, '该商品已有其他找货源任务，请先核实原任务')
    images = _images(session, c, body.skuId)
    if not images:
        raise DomainError(409, '没有可用的规格图或前两张主图')
    task = _queue(session, scope, ref, dict(protocol=PROTOCOL, batch=scope.batch, operation='search',
        candidateId=c.id, captureVersion=cap.payload_sha256, candidateSkuId=body.skuId,
        expected=len(scope.items[c.id]['skus']), requestId=str(body.requestId), imageIndex=0, **images[0]))
    observe(session, task, 'pending', start=True)
    svc.commit()
    return _view(task)


@router.get('/{task_id}')
def read(candidate_id: UUID, task_id: UUID, request: Request, svc: Service, principal: Actor):
    c, scope = _locked(svc, principal, candidate_id, request)
    return _view(_task(svc.session, task_id, scope, c))


def _continue(session, row, scope, data):
    child = _queue(session, scope, _id(row.id, 'next'), data)
    row.shadow_result = {**row.shadow_result, 'nextTaskId':child.id}
    observe(session, child, 'pending')


def _next_image(session, row, c, scope):
    from app.sourcing.jobs import JobInput, queue_read
    data = row.request
    sku = data['candidateSkuId']
    cap = session.get(CapturedProduct, c.id)
    if not cap or cap.payload_sha256 != data['captureVersion']:
        raise DomainError(409, '采集版本已变化')
    images = _images(session, c, sku)
    index = data['imageIndex'] + 1
    if index < len(images):
        request = {**data, **images[index], 'imageIndex':index}
        request.pop('skipShop', None)
        _continue(session, row, scope, request)
        return
    # Only definitive empty results or an explicit negative AI decision enter the original queue.
    if not images:
        raise DomainError(409, '采集版本已变化')
    image = images[0]['img']
    use_sku = next((s.get('imageUrl') == image for s in project(session, c)['product']['skus'] if s['skuId'] == sku), False)
    body = JobInput(operation='search', skuId=sku if use_sku else None, imageUrl=image)
    source = search_image(session, c, body.sku_id, image)
    job = queue_read(session, c, cap, body, source)
    row.shadow_result = {**row.shadow_result, 'fallbackJobId': job.id}
    observe(session, row, 'legacy')


@router.post('/{task_id}/decision', status_code=202)
def decide(candidate_id: UUID, task_id: UUID, body: Decision, request: Request, svc: Service, principal: Actor):
    c, scope = _locked(svc, principal, candidate_id, request)
    session = svc.session
    row = _task(session, task_id, scope, c)
    data, result = row.request, row.shadow_result or {}
    if row.state != 'done' or data['operation'] != 'search' or not result.get('offers') or result.get('error'):
        raise DomainError(409, '没有可判定的搜索结果')
    verdict = body.model_dump(mode='json')
    if 'decision' in result:
        if result['decision'] != verdict:
            raise DomainError(409, '已有判定，不能重复派发')
        return _view(row)
    cap = session.get(CapturedProduct, c.id)
    if not cap or cap.payload_sha256 != data['captureVersion']:
        raise DomainError(409, '请核实采集版本')
    row.shadow_result = {**result, 'decision':verdict}
    if not body.match:
        if body.offerId or body.skuId or body.basis == 'image_and_spec' or (body.sameProduct and body.sameSpec):
            raise DomainError(422, '不匹配判定冲突')
        _next_image(session, row, c, scope)
    else:
        if not (body.sameProduct and body.sameSpec and body.basis == 'image_and_spec'):
            raise DomainError(422, '必须先确认同款和具体规格')
        choices = [s for o in result['offers'] if o['offerId'] == body.offerId
                   for s in o['skus'] if s['skuId'] == body.skuId]
        if len(choices) != 1:
            raise DomainError(409, '选择的商品规格不在本次可代发清单')
        sku = choices[0]
        # A preview must belong to the shop that supplied the original quote.
        if (row.local_shop_id, row.platform_shop_id) not in scope.shops:
            raise DomainError(409, '原报价店铺未授权')
        fields = {k:data[k] for k in ('protocol','batch','candidateId','captureVersion','candidateSkuId',
                                       'expected','imageIndex','skuSpec')}
        _continue(session, row, scope, dict(fields, operation='preview', region=REGION, searchId=row.id,
            quotedBy=row.platform_shop_id, offerId=body.offerId, skuId=body.skuId, specId=sku['specId'],
            unitFen=sku['unitFen'], supplierSpec=sku['spec']))
    svc.commit()
    return _view(row)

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
    scope = pilot(settings)
    error = task.shadow_result.get('error')
    if error:
        task.shadow_result = {**task.shadow_result, 'diagnostic':_diagnostic(task, terminal)}
    c = session.get(Candidate, data['candidateId'], with_for_update=True)
    if not c:
        return
    if (not scope or not permitted(scope, data) or task.device_id != scope.device or
            (task.local_shop_id, task.platform_shop_id) not in scope.shops):
        task.shadow_result = {**task.shadow_result, 'review':'POOL_CHANGED'}
        observe(session, task, 'review', 'changed')
    elif error:
        if (error in SHOP_ERRORS and error != 'JC_IDENTITY' and data['operation'] == 'search'
                and len(scope.shops) > 1 and not data.get('skipShop')):
            # Only an explicitly localized rejection. No account hopping after a challenge or uncertain result.
            _continue(session, task, scope, dict(data, skipShop=task.platform_shop_id))
        else:
            reason = {'JC_AUTH':'expired','JC_SESSION_LOST':'expired','JC_BINDING':'account',
                      'JC_COOLDOWN':'verify','CAPTURE_CHANGED':'changed'}.get(error, 'unconfirmed')
            observe(session, task, 'review', reason)
    elif data['operation'] == 'search':
        if task.shadow_result['offers']:
            observe(session, task, 'judgment')
        else:
            try:
                _next_image(session, task, c, scope)
            except DomainError:
                task.shadow_result = {**task.shadow_result, 'review':'IMAGE_CHANGED'}
                observe(session, task, 'review', 'changed')
    elif task.shadow_result['priceChanged']:
        task.shadow_result = {**task.shadow_result, 'review':'PRICE_CHANGED'}
        observe(session, task, 'review', 'changed')
    else:
        observe(session, task, 'quoted')


def observe(session, row, state, reason=None, *, start=False):
    if not session.info.get('shared_ledger'):
        return
    data = row.request
    c = session.get(Candidate, data['candidateId'])
    if not c:
        return
    _observe(session, c, SOURCING, dict(jiancent=data['batch'], at=int(time.time()), job=row.id, start=start,
        state=state, step='price' if data['operation']=='preview' else 'search', reason=reason,
        expected=data['expected'], sku=data['candidateSkuId'], shop=row.platform_shop_id if row.attempt else None))


def project_ledger(session, cid, fact):
    """Use the ordered, retryable observation outbox. Only this round can accept its late result."""
    task = current(session, SOURCING, 'candidate', cid)
    batch, now, job = fact['jiancent'], fact['at'], fact['job']
    if not task:
        if not fact['start']:
            return
        task = registration(kind=SOURCING, window=None, object_type='candidate', object_id=cid,
            group=fact['group'], origin='execution', now=now, step='search', event=batch)
        session.add(task)
    elif task.detail.get('jiancent') != batch:
        return  # A delayed recovery cannot take over another round.
    if task.state in ('completed','failed'):
        return
    task.origin, task.lease_until = 'execution', None
    items = {**task.detail.get('quotes', {}), fact['sku']:{'job':job,'status':fact['state'],'reason':fact['reason']}}
    task.detail = {**task.detail, 'jiancent':batch, 'quotes':items,
                   'sourceJobs':{**task.detail.get('sourceJobs', {}), job:'jiancent'}}
    pending = [item for item in items.values() if item['status'] == 'review']
    done = len(items) == fact['expected'] and all(item['status']=='quoted' for item in items.values())
    state = 'completed' if done else 'review' if pending else 'pending'
    step = 'judgment' if done or fact['state']=='judgment' else fact['step']
    advance(task, now, state, step, pending[0]['reason'] if pending else None,
            evidence=dict(job=job, shop=fact['shop'], scope='quote', count=len(items)))
    if done:
        # This round proves SKU prices/freight, not an approved supplier or a change to a prior decision.
        task.closed_at, task.result_type = task.finished_at, 'executed'
        task.detail = {**task.detail, 'outcome':'ready'}
    session.flush()
    link_execution(session, task, job, 'sourcing')
