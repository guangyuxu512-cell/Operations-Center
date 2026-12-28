"""Read-only inquiries. Single-store shadow and bounded, device-authorized pilot."""
from dataclasses import replace
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictBool, StrictInt, StrictStr, ValidationError, model_validator

from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import QueueConflict, enqueue
from app.security.access import require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.models import CapturedProduct
from app.selection.native_schemas import image_url
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.captured_product import project
from app.sourcing.schemas import SupplyQuantity

router = APIRouter(prefix='/api/v1/candidates/{candidate_id}/sourcing/jiancent', tags=['sourcing'])
# The only verified destination for this comparison. Never silently substitute a different address.
REGION = {'code': '445202', 'province': '广东省', 'city': '揭阳市', 'area': '榕城区'}
ID = Annotated[StrictStr, Field(pattern=r'^[0-9]{5,30}$')]
Spec = Annotated[StrictStr, Field(pattern=r'^[a-zA-Z0-9_-]{1,128}$')]
Price = Annotated[StrictInt, Field(ge=0, le=9999999999)]
Actor = Annotated[Principal, Depends(require_permission('candidate.source'))]


class Search(Input):
    operation: Literal['search']
    requestId: UUID
    skuId: Annotated[StrictStr, Field(min_length=1, max_length=200)]


class Preview(Input):
    operation: Literal['preview']
    requestId: UUID
    searchId: UUID
    offerId: ID
    skuId: ID


Image = Annotated[StrictStr, Field(max_length=2048, pattern=r'^https://[a-z0-9.-]+\.(alicdn|1688)\.com/[^?#]*$')]
Text = Annotated[StrictStr, Field(min_length=1, max_length=500)]


class Sku(Input):
    skuId: ID
    specId: Spec
    spec: Text
    unitFen: Price
    image: Image | None


class Offer(Input):
    rank: Annotated[StrictInt, Field(ge=1, le=20)]
    offerId: ID
    title: Text
    image: Image | None
    skus: list[Sku] = Field(min_length=1, max_length=2000)


class SearchReceipt(Input):
    operation: Literal['search']
    found: Annotated[StrictInt, Field(ge=0, le=20)]
    offers: list[Offer] = Field(max_length=20)

    @model_validator(mode='after')
    def distinct(self):
        if (len({o.offerId for o in self.offers}) != len(self.offers)
                or len({o.rank for o in self.offers}) != len(self.offers)
                or any(o.rank > self.found or len({k.skuId for k in o.skus}) != len(o.skus)
                       or len({k.specId for k in o.skus}) != len(o.skus) for o in self.offers)):
            raise ValueError('货源编号或规格不唯一')
        return self


class ObservedSku(Input):
    itemId: ID | None
    skuId: ID | None
    specId: Spec | None
    spec: Text | None
    image: Image | None
    unitFen: Annotated[StrictInt, Field(ge=0)] | None
    stock: StrictInt | None


class ObservedOffer(Input):
    rank: Annotated[StrictInt, Field(ge=1)]
    offerId: ID | None
    title: Text | None
    image: Image | None
    supportsDs: StrictBool | None
    supportsEncryptedOrder: StrictBool | None
    supportsDouyin: StrictBool | None
    skus: list[ObservedSku] | None


class PageReceipt(Input):
    operation: Literal['search']
    dataOnly: StrictBool
    found: StrictInt
    offers: list[ObservedOffer]

    @model_validator(mode='after')
    def complete(self):
        if (not self.dataOnly or self.found != len(self.offers)
                or any(o.rank != n for n, o in enumerate(self.offers, 1))):
            raise ValueError('图搜页行数或顺序不一致')
        return self


class Quote(Input):
    operation: Literal['preview']
    offerId: ID
    skuId: ID
    specId: Spec
    region: StrictStr
    quantity: SupplyQuantity
    unitFen: Price
    shippingFen: Annotated[StrictInt, Field(ge=0, le=9999999999)]
    totalFen: Price
    priceChanged: StrictBool


def checked_quote(data, result):
    q = Quote.model_validate(result)
    quantity = data.get('quantity', 1)  # Legacy requests only supported one unit.
    if ((q.offerId, q.skuId, q.specId, q.region) != (data['offerId'], data['skuId'], data['specId'], data['region']['code'])
            or type(quantity) is not int or q.quantity != quantity
            or q.totalFen != q.unitFen * q.quantity + q.shippingFen
            or q.priceChanged != (q.unitFen != data['unitFen'])):
        raise ValueError('报价与原规格不一致')
    return q


def binding(settings):
    parts = settings.jiancent_shadow_target.split('/')
    if settings.native_workstation_operations_enabled and settings.direct_rpa_enabled and len(parts) == 3 and all(parts):
        try:
            return (str(UUID(parts[0])), parts[1], parts[2])
        except ValueError:
            return None
    return None


def claim_scope(settings, device, shop, results=None, workstation=None, sequence=None):
    from app.sourcing.jiancent_pool import LIVE, PROTOCOL, pilot
    if shop in (PROTOCOL, LIVE):
        scope = pilot(settings, background=True)
        if not scope or scope.device != device:
            return None
        if shop == LIVE:
            if (not workstation or scope.items is not None or not sequence or
                    not sequence.isascii() or not sequence.isdigit() or len(sequence) > 16):
                return None
            scope = replace(scope, snapshot=(str(workstation[0]), workstation[1], int(sequence)))
        return replace(scope, full_page=results == 'page-v1')
    target = binding(settings)
    if target and target[0] == device and target[2] == shop:
        return target[1:]
    return None


def _access(request, principal):
    target = binding(request.app.state.settings)
    if not target:
        raise DomainError(404, '未开放试算')
    if not principal.master:
        raise DomainError(403, '试算仅限管理员')
    return target


def search_picture(img):
    try:
        parsed = urlsplit(image_url(img))
        return bool(parsed.hostname and parsed.hostname.endswith(('.ecombdimg.com', '.douyinpic.com', '.byteimg.com'))
                    and not parsed.path.lower().endswith(('.mp4', '.mov', '.m3u8')))
    except (TypeError, ValueError):
        return False


def image_sequence(product, sku_id):
    sku = next((s for s in product['skus'] if s['skuId'] == sku_id), None)
    if not sku:
        raise DomainError(409, '采集规格不存在')
    seen = set()
    for img in [sku.get('imageUrl'), *product['mainImages'][:2]]:
        if not img:
            continue
        if img not in seen and search_picture(img):
            seen.add(img)
            yield {'img': img, 'title': product['title'], 'skuSpec': sku['name']}


def search_fields(product, sku_id):
    first = next(image_sequence(product, sku_id), None)
    if not first:
        raise DomainError(409, '没有可用于试算的原始图片')
    return first


def _owned(session, task_id, target, candidate_id):
    task = session.get(RpaTask, str(task_id))
    if (not task or task.kind != 'jiancent' or task.request['candidateId'] != candidate_id
            or (task.device_id, task.local_shop_id, task.platform_shop_id) != target):
        raise DomainError(404, '试算不存在')
    return task


def _view(task):
    return {'taskId': task.id, 'state': task.state, 'candidateId': task.request['candidateId'],
            'captureVersion': task.request['captureVersion'], 'candidateSkuId': task.request['candidateSkuId'],
            'receipt': task.shadow_result}


@router.post('', status_code=202)
def submit(candidate_id: UUID, body: Search | Preview, request: Request, svc: Service, principal: Actor):
    target = _access(request, principal)
    candidate = svc.candidate(principal, str(candidate_id), lock=True)
    captured = svc.session.get(CapturedProduct, candidate.id)
    if not captured:
        raise DomainError(409, '需要已有采集记录')
    if isinstance(body, Search):
        source_sku = body.skuId
        fields = search_fields(project(svc.session, candidate)['product'], source_sku)
    else:
        parent = _owned(svc.session, body.searchId, target, candidate.id)
        if (parent.request['operation'] != 'search' or parent.request['captureVersion'] != captured.payload_sha256
                or parent.state != 'done' or not parent.shadow_result):
            raise DomainError(409, '原搜索结果不可用')
        source_sku = parent.request['candidateSkuId']
        found = [s for o in parent.shadow_result.get('offers', []) if o['offerId'] == body.offerId
                 for s in o['skus'] if s['skuId'] == body.skuId]
        if len(found) != 1:
            raise DomainError(409, '规格不属于原搜索结果')
        fields = {'offerId': body.offerId, 'skuId': body.skuId, 'specId': found[0]['specId'],
                  'unitFen': found[0]['unitFen'], 'region': REGION, 'searchId': parent.id}
    ref = str(uuid5(NAMESPACE_URL, f'jiancent:{candidate.id}:{body.requestId}'))
    data = {'operation': body.operation, 'candidateId': candidate.id, 'captureVersion': captured.payload_sha256,
            'candidateSkuId': source_sku, 'correlation_id': ref, **fields}
    try:
        task = enqueue(svc.session, kind='jiancent', dispatch_id=ref, device_id=target[0], local_shop_id=target[1],
                       platform_shop_id=target[2], request=data)
    except QueueConflict:
        raise DomainError(409, '试算请求编号已用于其他内容') from None
    svc.commit()
    return _view(task)


@router.get('/{task_id}')
def read(candidate_id: UUID, task_id: UUID, request: Request, svc: Service, principal: Actor):
    target = _access(request, principal)
    svc.candidate(principal, str(candidate_id))
    return _view(_owned(svc.session, task_id, target, str(candidate_id)))


def accept(session, task, terminal):
    data = task.request
    capture = session.get(CapturedProduct, data['candidateId'])
    if not capture or capture.payload_sha256 != data['captureVersion']:
        task.shadow_result = {'error': 'CAPTURE_CHANGED'}
        return
    if terminal.status == 'failed':
        task.shadow_result = {'error': terminal.error_code}
        return
    try:
        if data['operation'] == 'search':
            result = dict(terminal.result)
            pool = {}
            if data.get('protocol') == 'pool-v1':
                product_id = result.pop('productId', '')
                size = result.pop('poolSize', 0)
                if (not isinstance(product_id, str) or not product_id.isascii() or not product_id.isdigit()
                        or not 5 <= len(product_id) <= 30 or type(size) is not int or size < 1):
                    raise ValueError('来源店铺商品池不可核实')
                pool = dict(productId=product_id, poolSize=size)
            schema = PageReceipt if data.get('dataOnly') else SearchReceipt
            task.shadow_result = {**schema.model_validate(result).model_dump(), **pool}
        else:
            q = checked_quote(data, terminal.result)
            task.shadow_result = q.model_dump()
    except (ValidationError, ValueError):
        # Receipt acknowledged, quote rejected. A redelivery can't repair an invalid payload.
        task.shadow_result = {'error': 'JC_RECEIPT_INVALID'}
