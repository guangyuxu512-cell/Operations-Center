"""Small task bridge between AI and local 1688 account workers."""
import re
import time
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictStr, ValidationError, field_validator, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from app.security.access import require_api_access, require_permission
from app.reporting.events import digest as result_digest
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.capture_links import public_copy
from app.selection.models import Candidate, CapturedProduct
from app.selection.native_schemas import image_url as validate_image_url
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.captured_product import search_image
from app.sourcing.ledger_logs import link_job, log_result, result_context
from app.sourcing.ledger import observe_result
from app.sourcing.models import SourcingAgentPresence, SourcingJob

router = APIRouter(prefix='/api/v1', tags=['sourcing-worker'])
LEASE_SECONDS = 600
MAX_ATTEMPTS = 3
PRESENCE_SECONDS = 90
VERIFICATION_RETRY_DELAY = 60
VERIFICATION_ERRORS = frozenset({'VERIFICATION_REQUIRED', 'SESSION_EXPIRED'})
WAITABLE_ERRORS = VERIFICATION_ERRORS | {'NO_AVAILABLE_ACCOUNT', 'DETAIL_RATE_LIMITED'}


class JobInput(Input):
    operation: Literal['search', 'detail']
    offer_id: Annotated[StrictStr | None, Field(default=None, pattern=r'^\d{5,30}$', alias='offerId')]
    offer_url: Annotated[StrictStr | None, Field(default=None, max_length=4096, alias='offerUrl')]
    sku_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=200, alias='skuId')]
    image_url: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=4096, alias='imageUrl')]

    _image = field_validator('image_url')(validate_image_url)

    @model_validator(mode='after')
    def operation_matches_offer(self):
        url_id = None
        if self.offer_url is not None:
            try:
                parsed = urlsplit(self.offer_url)
                match = re.fullmatch(r'/offer/(\d{5,30})\.html', parsed.path)
                if (parsed.scheme != 'https' or parsed.hostname != 'detail.1688.com'
                        or parsed.username or parsed.password or parsed.port not in (None, 443) or not match):
                    raise ValueError('invalid offer URL')
                url_id = match.group(1)
            except (ValueError, TypeError):
                raise ValueError('1688 货源链接无效') from None
        if self.offer_id is not None and url_id is not None and self.offer_id != url_id:
            raise ValueError('货源 ID 与链接不一致')
        self.offer_id = self.offer_id or url_id
        if (self.operation == 'detail') != (self.offer_id is not None):
            raise ValueError('货源详情需要商品 ID 或链接')
        if self.operation != 'search' and (self.sku_id is not None or self.image_url is not None):
            raise ValueError('指定采集图片仅用于图搜')
        return self


def _image(value):
    if value is None:
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        if (not isinstance(value, str) or len(value) > 2048 or parsed.scheme != 'https'
                or parsed.username or parsed.password or parsed.fragment or parsed.port not in (None, 443)
                or not (host == 'alicdn.com' or host.endswith('.alicdn.com')
                        or host == '1688.com' or host.endswith('.1688.com'))):
            raise ValueError('invalid image')
        if re.search(r'(?i)(?:token|cookie|password|session|sign)=', parsed.query):
            raise ValueError('invalid image')
    except (ValueError, TypeError):
        raise ValueError('图片地址无效') from None
    return value


class SearchOffer(Input):
    offer_id: Annotated[StrictStr, Field(pattern=r'^\d{5,30}$', alias='offerId')]
    title: Annotated[StrictStr, Field(default='', max_length=500)]
    image_url: str | None = Field(default=None, alias='imageUrl')
    monthly_dropship_text: Annotated[StrictStr | None, Field(default=None, max_length=64, alias='monthlyDropshipText')]
    seven_day_dropship_text: Annotated[StrictStr | None, Field(default=None, max_length=64, alias='sevenDayDropshipText')]
    _valid_image = field_validator('image_url')(_image)


class SearchResult(Input):
    offers: list[SearchOffer] = Field(max_length=10)

    @model_validator(mode='after')
    def unique_offers(self):
        ids = [item.offer_id for item in self.offers]
        if len(ids) != len(set(ids)):
            raise ValueError('货源商品重复')
        return self


def _search_result(value: dict) -> dict:
    validated = SearchResult.model_validate(value)
    result = validated.model_dump(mode='json', by_alias=True)
    # Old workers did not send these optional fields. Keep their canonical result
    # unchanged so a replay still matches receipts recorded before this change.
    for offer, stored in zip(validated.offers, result['offers'], strict=True):
        for field, alias in [('monthly_dropship_text', 'monthlyDropshipText'),
                             ('seven_day_dropship_text', 'sevenDayDropshipText')]:
            if field not in offer.model_fields_set:
                stored.pop(alias, None)
    return result


class SupplierSku(Input):
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    spec: Annotated[StrictStr, Field(min_length=1, max_length=300)]
    image_url: str | None = Field(default=None, alias='imageUrl')
    stock: Annotated[int | None, Field(default=None, ge=0, strict=True)]
    unit_price: Annotated[Decimal | None, Field(default=None, ge=0, le=9999999999, decimal_places=2, alias='unitPrice')]
    shipping: Annotated[Decimal | None, Field(default=None, ge=0, le=9999999999, decimal_places=2)]
    _valid_image = field_validator('image_url')(_image)


class DetailResult(Input):
    offer_id: Annotated[StrictStr, Field(pattern=r'^\d{5,30}$', alias='offerId')]
    title: Annotated[StrictStr, Field(default='', max_length=500)]
    image_urls: list[str] = Field(default_factory=list, max_length=30, alias='imageUrls')
    skus: list[SupplierSku] = Field(max_length=2000)
    one_piece: bool | None = Field(default=None, alias='onePiece')
    douyin_waybill: bool | None = Field(default=None, alias='douyinWaybill')
    price_source: Literal['dropship_selector', 'unavailable'] = Field(alias='priceSource')
    shipping_region_code: Annotated[StrictStr | None, Field(default=None, pattern=r'^\d{6}$', alias='shippingRegionCode')]

    @field_validator('image_urls')
    @classmethod
    def valid_images(cls, values):
        return [_image(value) for value in values]

    @model_validator(mode='after')
    def valid_skus(self):
        ids = [sku.sku_id for sku in self.skus]
        if len(ids) != len(set(ids)):
            raise ValueError('货源规格重复')
        if self.price_source == 'unavailable' and any(sku.unit_price is not None for sku in self.skus):
            raise ValueError('未确认的代发价不能作为代发价返回')
        return self


def _detail_result(value: dict) -> dict:
    validated = DetailResult.model_validate(value)
    result = validated.model_dump(mode='json', by_alias=True)
    # Preserve the canonical digest of results sent by older workers.
    if 'shipping_region_code' not in validated.model_fields_set:
        result.pop('shippingRegionCode', None)
    for sku, stored in zip(validated.skus, result['skus'], strict=True):
        if 'shipping' not in sku.model_fields_set:
            stored.pop('shipping', None)
    return result


class ClaimInput(Input):
    slot_id: UUID = Field(alias='slotId')
    installation_id: UUID | None = Field(default=None, alias='installationId')


class ResultInput(Input):
    slot_id: UUID = Field(alias='slotId')
    lease_id: UUID = Field(alias='leaseId')
    status: Literal['success', 'failed']
    result: dict | None = None
    error_code: Annotated[StrictStr | None, Field(default=None, pattern=r'^[A-Z][A-Z0-9_]{2,63}$', alias='errorCode')]

    @model_validator(mode='after')
    def valid_status(self):
        if self.status == 'success' and (self.result is None or self.error_code is not None):
            raise ValueError('成功结果格式无效')
        if self.status == 'failed' and (self.result is not None or self.error_code is None):
            raise ValueError('失败结果格式无效')
        return self


def _worker(principal):
    if principal.master or not principal.token_id or not principal.has('sourcing.worker'):
        raise DomainError(403, '请使用独立的 1688 Worker Token')


def _view(job, session):
    result = {'jobId':job.id, 'candidateId':job.candidate_id, 'captureVersion':job.capture_sha256,
            'operation':job.operation, 'offerId':job.offer_id, 'state':job.state,
            'result':job.result, 'errorCode':job.error_code, 'attempts':job.attempts}
    # Existing AI callers can continue polling queued/running.  The additional
    # field explains why this particular queued job cannot run yet.
    if job.state == 'waiting':
        result['state'] = 'queued'
        result['waitingReason'] = job.error_code
    if job.source_sku_id is not None:
        result['skuId'] = job.source_sku_id
    if job.source_image_url is not None:
        result['imageUrl'] = public_copy(session, job.source_image_url)
    return result


@router.post('/candidates/{candidate_id}/sourcing/jobs', status_code=202)
def create_job(candidate_id: UUID, body: JobInput, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('candidate.source'))]):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    candidate = svc.candidate(principal, str(candidate_id), lock=True)
    capture = svc.session.get(CapturedProduct, candidate.id)
    if capture is None:
        raise DomainError(409, '请先采集商品到运营中心')
    source_image_url = None
    if body.operation == 'search':
        selected_image = search_image(svc.session, candidate, body.sku_id, body.image_url)
        if body.sku_id is not None or body.image_url is not None:
            source_image_url = selected_image
    else:
        images = capture.payload.get('mainImages') if isinstance(capture.payload, dict) else None
        if not isinstance(images, list) or not images or not isinstance(images[0], str):
            raise DomainError(409, '采集商品缺少主图')
    job = queue_read(svc.session, candidate, capture, body, source_image_url)
    svc.commit()
    return _view(job, svc.session)


def queue_read(session, candidate, capture, body, source_image_url):
    """Reuse an identical outstanding sourcing read."""
    existing = session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate.id,
        SourcingJob.capture_sha256 == capture.payload_sha256, SourcingJob.operation == body.operation,
        SourcingJob.offer_id == body.offer_id, SourcingJob.source_sku_id == body.sku_id,
        SourcingJob.source_image_url == source_image_url,
        SourcingJob.state.in_(['queued', 'running', 'waiting']))
        .order_by(SourcingJob.created_at.desc()))
    if existing:
        return existing
    now = int(time.time())
    job = SourcingJob(id=str(uuid4()), candidate_id=candidate.id, capture_sha256=capture.payload_sha256,
        operation=body.operation, offer_id=body.offer_id, source_sku_id=body.sku_id,
        source_image_url=source_image_url,
        state='queued', attempts=0, created_at=now, updated_at=now)
    link_job(session, candidate, job)
    session.add(job)
    return job


@router.get('/candidates/{candidate_id}/sourcing/jobs/{job_id}')
def get_job(candidate_id: UUID, job_id: UUID, svc: Service,
        principal: Annotated[Principal, Depends(require_permission('candidate.read'))]):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    svc.candidate(principal, str(candidate_id))
    job = svc.session.get(SourcingJob, str(job_id))
    if job is None or job.candidate_id != str(candidate_id):
        raise DomainError(404, '货源任务不存在')
    return _view(job, svc.session)


@router.post('/sourcing/worker/claim')
def claim(body: ClaimInput, svc: Service, principal: Annotated[Principal, Depends(require_api_access)]):
    _worker(principal)
    now, slot = int(time.time()), str(body.slot_id)
    # A fresh observation belongs to the specific installation making the
    # claim.  An identity probe made before the failure is not evidence that
    # the account has recovered from it.
    recovered_at = None
    if body.installation_id is not None:
        presence = svc.session.get(SourcingAgentPresence, {
            'worker_token_id': principal.token_id, 'installation_id': str(body.installation_id),
        })
        if presence is not None and now - PRESENCE_SECONDS <= presence.last_seen_at <= now + 300:
            observations = [item.get('sessionCheckedAt') for item in presence.accounts
                if isinstance(item, dict) and item.get('sessionStatus') == 'valid'
                and isinstance(item.get('sessionCheckedAt'), int)
                and not isinstance(item.get('sessionCheckedAt'), bool)
                and item['sessionCheckedAt'] <= now]
            if observations:
                recovered_at = min(max(observations), presence.last_seen_at, now - VERIFICATION_RETRY_DELAY)
    waiting_ready = and_(SourcingJob.state == 'waiting', SourcingJob.updated_at < recovered_at) if recovered_at is not None else False
    query = (select(SourcingJob, Candidate).join(Candidate, Candidate.id == SourcingJob.candidate_id)
        .where(or_(SourcingJob.state == 'queued', waiting_ready, and_(SourcingJob.state == 'running',
            or_(SourcingJob.lease_until < now, and_(SourcingJob.worker_token_id == principal.token_id,
                SourcingJob.worker_slot == slot))))))
    if principal.groups is not None:
        query = query.where(Candidate.group_id.in_(principal.groups))
    # Existing lease for this account must be returned before another job is claimed.
    own_query = select(SourcingJob).join(Candidate, Candidate.id == SourcingJob.candidate_id).where(SourcingJob.state == 'running',
        SourcingJob.worker_token_id == principal.token_id, SourcingJob.worker_slot == slot,
        SourcingJob.lease_until >= now)
    if principal.groups is not None:
        own_query = own_query.where(Candidate.group_id.in_(principal.groups))
    own = svc.session.scalar(own_query.with_for_update(of=SourcingJob))
    if own is not None:
        job = own
    else:
        expired_own = svc.session.scalar(select(SourcingJob).where(SourcingJob.state == 'running',
            SourcingJob.worker_token_id == principal.token_id, SourcingJob.worker_slot == slot,
            SourcingJob.lease_until < now).with_for_update())
        if expired_own is not None:
            expired_own.state = 'failed' if expired_own.attempts >= MAX_ATTEMPTS else 'queued'
            expired_own.error_code = 'WORKER_LEASE_EXPIRED' if expired_own.state == 'failed' else None
            expired_own.worker_token_id = expired_own.worker_slot = expired_own.lease_id = None
            expired_own.lease_until, expired_own.updated_at = None, now
            svc.session.flush()
        row = svc.session.execute(query.order_by(SourcingJob.created_at, SourcingJob.id)
                                  .with_for_update(skip_locked=True, of=SourcingJob).limit(1)).first()
        if row is None:
            if expired_own is not None:
                svc.commit()
            return {'job':None}
        job = row.SourcingJob
        capture = svc.session.get(CapturedProduct, job.candidate_id)
        if capture is None or capture.payload_sha256 != job.capture_sha256 or job.attempts >= MAX_ATTEMPTS:
            job.state, job.error_code, job.updated_at = 'failed', 'CAPTURE_CHANGED' if capture is None or capture.payload_sha256 != job.capture_sha256 else 'WORKER_LEASE_EXPIRED', now
            svc.commit()
            return {'job':None}
        job.state, job.worker_token_id, job.worker_slot = 'running', principal.token_id, slot
        job.error_code = job.result_sha256 = None
        job.lease_id, job.lease_until, job.attempts, job.updated_at = str(uuid4()), now + LEASE_SECONDS, job.attempts + 1, now
        try:
            svc.session.commit()
        except IntegrityError:
            svc.session.rollback()
            raise DomainError(409, '该账号正在领取任务，请重试') from None
    capture = svc.session.get(CapturedProduct, job.candidate_id)
    if capture is None or capture.payload_sha256 != job.capture_sha256:
        job.state, job.error_code, job.updated_at = 'failed', 'CAPTURE_CHANGED', now
        svc.commit()
        return {'job':None}
    image = None
    if job.operation == 'search':
        if job.source_sku_id is None and job.source_image_url is None:
            image = capture.payload['mainImages'][0]
        else:
            candidate = svc.session.get(Candidate, job.candidate_id)
            try:
                image = search_image(svc.session, candidate, job.source_sku_id, job.source_image_url)
            except DomainError:
                job.state, job.error_code, job.updated_at = 'failed', 'SOURCE_IMAGE_UNAVAILABLE', now
                svc.commit()
                return {'job':None}
        image = public_copy(svc.session, image)
    data = _view(job, svc.session)
    data.update({'leaseId':job.lease_id, 'leaseUntil':job.lease_until, 'imageUrl':image})
    return {'job':data}


@router.post('/sourcing/worker/jobs/{job_id}/result')
def report(job_id: UUID, body: ResultInput, request: Request, svc: Service,
           principal: Annotated[Principal, Depends(require_api_access)]):
    _worker(principal)
    job = svc.session.scalar(select(SourcingJob).where(SourcingJob.id == str(job_id)).with_for_update())
    now = int(time.time())
    if (job is None or job.worker_token_id != principal.token_id or job.worker_slot != str(body.slot_id)
            or job.lease_id != str(body.lease_id)):
        raise DomainError(404, '货源任务不存在或不属于该 Worker')
    candidate = svc.candidate(principal, job.candidate_id)
    request.state.log_context = result_context(svc.session, job)
    try:
        result = (_search_result(body.result) if job.operation == 'search' else
                  _detail_result(body.result)) if body.status == 'success' else None
    except (ValidationError, TypeError, ValueError):
        raise DomainError(422, '货源结果格式无效') from None
    if job.operation == 'detail' and result is not None and result.get('offerId') != job.offer_id:
        raise DomainError(409, '货源结果与任务不一致')
    digest = result_digest({'status':body.status, 'result':result, 'errorCode':body.error_code})
    if job.state in ('success', 'failed', 'waiting'):
        if job.result_sha256 != digest:
            raise DomainError(409, '重复回传结果不一致')
        if job.operation == 'detail' and job.state == 'failed' and job.error_code == 'DETAIL_PLATFORM_REJECTED':
            # Only the exact acknowledged receipt may reproject an old missing price result.
            observe_result(svc.session, job)
            svc.commit()
        return {'acknowledged':True}
    capture = svc.session.get(CapturedProduct, candidate.id)
    if capture is None or capture.payload_sha256 != job.capture_sha256:
        raise DomainError(409, '采集资料已变化')
    if job.state != 'running' or job.lease_until is None or job.lease_until < now:
        raise DomainError(409, '货源任务租约已过期')
    no_account = body.status == 'failed' and body.error_code == 'NO_AVAILABLE_ACCOUNT'
    state = ('waiting' if body.status == 'failed' and body.error_code in WAITABLE_ERRORS
             and (no_account or job.attempts < MAX_ATTEMPTS) else body.status)
    if no_account:
        # The worker never reached the platform, so do not consume a platform attempt.
        job.attempts = max(0, job.attempts - 1)
    job.state, job.result, job.error_code, job.result_sha256, job.updated_at = state, result, body.error_code, digest, now
    observe_result(svc.session, job)
    if 'ledger_task_id' not in request.state.log_context and job.error_code == 'DETAIL_PLATFORM_REJECTED':
        request.state.log_context = result_context(svc.session, job)
    log_result(svc.session, request.state.log_context, job)
    svc.commit()
    return {'acknowledged':True}
