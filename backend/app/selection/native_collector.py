"""Operations-owned collector jobs, worker identity, and captured product data."""
import hashlib
import json
import re
import time
from uuid import uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from app import ledger_actions
from app.security.scoped_tokens import Principal
from app.selection.capture_links import replacements
from app.selection.candidate_context import source_category_for_candidate
from app.selection.capture_completeness import missing_fields, missing_in, repair_blocker, summary_columns
from app.selection.capture_images import image_slots
from app.selection.collection_ledger import track
from app.selection.models import (Candidate, CapturedProduct, CollectionWorker, Group, NativeAttributeBackfill, NativeCaptureImages,
                                  NativeCollectionJob, NativeCollectionReceipt)
from app.selection.native_schemas import NativeWorkerSync
from app.selection.service import DomainError, SelectionService, accessible

TTL_SECONDS = 90
MAX_CAPTURE_BYTES = 4 * 1024 * 1024


def _message(value: str) -> str:
    return re.sub(r'(?i)https?://\S+|bearer\s+\S+|(?:pdc|ops)_[A-Za-z0-9_-]+', '[已隐藏]', value)[:300]


def read(row: NativeCollectionJob, missing=()):
    incomplete = missing and row.item_status == 'saved'
    return {'id':row.id, 'candidateId':row.candidate_id, 'taskId':row.task_id,
            'state':row.state, 'itemStatus':row.item_status, 'productLibraryId':None,
            'errorCode':'CAPTURE_INCOMPLETE' if incomplete else row.error_code,
            'message':'采集资料不全，可重新采集' if incomplete else row.message, 'relayMode':'native',
            'browserId':row.browser_id, 'browserName':row.browser_name,
            'captureAvailable':bool(missing) or (row.state == 'completed' and row.item_status == 'saved'),
            'missingFields':list(missing),
            'updatedAt':row.updated_at}


def collection_views(session, ids):
    statement = (select(NativeCollectionJob, CapturedProduct.candidate_id, *summary_columns())
                 .outerjoin(CapturedProduct, and_(CapturedProduct.submission_id == NativeCollectionJob.id,
                                                  CapturedProduct.candidate_id == NativeCollectionJob.candidate_id))
                 .where(NativeCollectionJob.candidate_id.in_(ids)))
    rows = session.execute(statement).all()
    links = replacements(session, (image for _, _, _, image in rows))
    return {row.candidate_id: (read(row, missing_fields(title, image) if captured else ()), title, links.get(image, image))
            for row, captured, title, image in rows}


def _worker_allowed(principal: Principal):
    # Existing issued collector tokens already carry both permissions. New
    # dedicated worker tokens can use the narrower collection.worker scope.
    if principal.master or not principal.token_id or not (
            principal.has('collection.worker') or
            (principal.has('collection.submit') and principal.has('collection.read'))):
        raise DomainError(403, '请使用有采集任务权限的独立窗口 Token')


def submit(service: SelectionService, principal: Principal, candidate_id: str,
           *, browser_id=None, group_id=None, retry=False, process_images=False):
    candidate = service.candidate(principal, candidate_id, lock=retry or bool(service.session.info.get('shared_ledger')))
    if not re.fullmatch(r'\d{5,30}', candidate.product_id):
        raise DomainError(422, '商品 ID 不符合采集要求')
    if group_id and group_id != candidate.group_id:
        raise DomainError(409, '商品不在指定的运营中心分组')
    session = service.session
    row = session.scalar(select(NativeCollectionJob).where(NativeCollectionJob.candidate_id == candidate.id)
                         .with_for_update())
    if row is not None:
        if retry:
            if row.state != 'completed':
                raise DomainError(409, '采集尚未结束，请勿重复提交')
            capture = session.get(CapturedProduct, candidate.id)
            missing = missing_in(capture.payload) if capture else []
            if capture is not None:
                if not principal.has('collection.read'):
                    raise DomainError(403, '重采已有资料需要采集结果读取权限')
                if capture.submission_id != row.id or capture.payload.get('productId') != candidate.product_id:
                    raise DomainError(409, '采集资料与候选商品不一致')
                if not missing:
                    raise DomainError(409, '标题和主图已齐全，无需重采')
                blocked = repair_blocker(session, candidate.id)
                if blocked:
                    raise DomainError(409, blocked)
            elif row.item_status not in ('failed', 'skipped'):
                raise DomainError(409, '未找到可重试的采集资料')
            images = session.get(NativeCaptureImages, row.task_id)
            if images is not None:
                if not process_images:
                    raise DomainError(503, '采集图片处理暂不可用')
                now = int(time.time())
                images.available_at, images.attempts, images.lease_until, images.lease_id = now, 0, 0, None
                mark_processing_images(row, now)
                track(session, candidate, row, start=True)
                session.commit()
                return read(row, missing)
            if browser_id and session.get(CollectionWorker, browser_id) is None:
                raise DomainError(404, '指定采集窗口不存在')
            row.task_id, row.state, row.item_status = uuid4().hex, 'queued', 'queued'
            row.requested_browser_id, row.requested_group_id = browser_id, group_id
            row.browser_id, row.browser_name, row.message, row.error_code = None, None, None, None
            row.updated_at = int(time.time())
            track(session, candidate, row, start=True)
            session.commit()
            return read(row, missing)
        if ((browser_id and browser_id != row.requested_browser_id) or
                (group_id and group_id != row.requested_group_id)):
            raise DomainError(409, '该商品已有采集任务，不能更改窗口或分组')
        return collection_views(session, [candidate.id])[candidate.id][0] if principal.has('collection.read') else read(row)
    if browser_id and session.get(CollectionWorker, browser_id) is None:
        raise DomainError(404, '指定采集窗口不存在')
    now = int(time.time())
    row = NativeCollectionJob(id=str(uuid4()), candidate_id=candidate.id, task_id=uuid4().hex,
        state='queued', item_status='queued', requested_browser_id=browser_id, requested_group_id=group_id,
        created_at=now, updated_at=now)
    session.add(row)
    try:
        track(session, candidate, row, start=True)
        session.commit()
    except IntegrityError:
        session.rollback()
        row = session.scalar(select(NativeCollectionJob).where(NativeCollectionJob.candidate_id == candidate.id))
        if row is None:
            raise DomainError(409, '采集任务状态冲突') from None
        if ((browser_id and browser_id != row.requested_browser_id) or
                (group_id and group_id != row.requested_group_id)):
            raise DomainError(409, '该商品已有采集任务，不能更改窗口或分组') from None
    return read(row)


def status(service: SelectionService, principal: Principal, candidate_id: str):
    candidate = service.candidate(principal, candidate_id)
    view = collection_views(service.session, [candidate.id]).get(candidate.id)
    return view[0] if view else None


def capture(service: SelectionService, principal: Principal, candidate_id: str):
    candidate = service.candidate(principal, candidate_id)
    row = service.session.get(CapturedProduct, candidate.id)
    if row is None:
        raise DomainError(404, '该商品还没有采集资料')
    from app.sourcing.captured_product import projected_payload
    product = projected_payload(service.session, candidate, row)
    category = source_category_for_candidate(service.session, candidate)
    if category:
        product = {**product, 'sourceCategory': category}
    return {'candidateId':candidate.id, 'capturedAt':row.captured_at,
            'captureVersion':row.payload_sha256, 'product':product}


def windows(service: SelectionService, principal: Principal):
    if principal.groups is not None:
        raise DomainError(403, '查看采集窗口需要全部分组范围')
    now = int(time.time())
    rows = service.session.scalars(select(CollectionWorker).order_by(CollectionWorker.name, CollectionWorker.browser_id)).all()
    groups = {group.id:group.name for group in service.session.scalars(select(Group)).all()}
    active = set(service.session.scalars(
        select(NativeCollectionJob.browser_id).where(NativeCollectionJob.state == 'running').union(
            select(NativeAttributeBackfill.browser_id).where(NativeAttributeBackfill.state == 'running'))
    ).all())
    return {'items':[{'browserId':row.browser_id, 'name':row.name,
        'online':0 <= now-row.last_seen < TTL_SECONDS,
        'hasActiveTask':row.browser_id in active,
        **_extension_view(row, now, row.browser_id in active),
        'state':('busy' if row.state == 'ready' and row.browser_id in active else row.state)
                if 0 <= now-row.last_seen < TTL_SECONDS else 'offline',
        'groupId':row.group_id or '', 'groupName':groups.get(row.group_id, ''),
        'reason':row.reason if 0 <= now-row.last_seen < TTL_SECONDS else '', 'lastSeen':row.last_seen}
        for row in rows]}


def _capture_payload(report, candidate):
    product = report.capture.model_dump(by_alias=True)
    # Older clients never sent attributes. Keep their serialized receipt identical.
    if 'attributes' not in report.capture.model_fields_set:
        product.pop('attributes')
    if product['productId'] != candidate.product_id:
        raise DomainError(409, '采集商品 ID 与任务不一致')
    # Presets are deliberately labelled; they are not platform price or stock.
    for sku in product['skus']:
        sku.update({'price':'10.00', 'stock':999, 'priceSource':'preset'})
    return product, capture_digest(product)


def capture_digest(product):
    encoded = json.dumps(product, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if len(encoded) > MAX_CAPTURE_BYTES:
        raise DomainError(413, '商品资料过大，请检查图片和规格数量')
    return hashlib.sha256(encoded).hexdigest()


def fill_capture_fields(existing, added):
    merged = {**existing.payload, **added}
    version = capture_digest(merged)
    existing.original_payload_sha256 = existing.original_payload_sha256 or existing.payload_sha256
    existing.payload, existing.payload_sha256 = merged, version


def save_capture(session, candidate, job, payload, digest, now, *, original_digest=None, message=None):
    from app.sourcing.sku_codes import assign_new_capture_codes
    existing = session.get(CapturedProduct, candidate.id, with_for_update=True)
    if existing is not None:
        if existing.submission_id != job.id or existing.payload.get('productId') != candidate.product_id:
            raise DomainError(409, '该商品已有不同的采集资料')
        # Only fill holes. Even a valid new capture can contain different SKUs, prices or photos.
        blocked = repair_blocker(session, candidate.id)
        if blocked:
            return set_report_result(session, candidate, job, 'failed', now, message=blocked,
                                     error_code='CAPTURE_IN_USE')
        missing = missing_in(existing.payload)
        added = {key: payload[key] for key in set(missing) - set(missing_in(payload))}
        if added:
            try:
                fill_capture_fields(existing, added)
            except DomainError as error:
                return set_report_result(session, candidate, job, 'failed', now, message=error.message,
                                         error_code='CAPTURE_TOO_LARGE')
            existing.captured_at = now
        # A repair is not another product collected. Its own unmodified receipt is kept separately.
        if missing_in(existing.payload):
            return set_report_result(session, candidate, job, 'failed', now,
                                     message='重采仍缺资料，已保留原数据', error_code='CAPTURE_INCOMPLETE')
        return set_report_result(session, candidate, job, 'saved', now, message='已补齐标题和主图', repair=True)
    assign_new_capture_codes(session, candidate, payload, now)
    session.add(CapturedProduct(candidate_id=candidate.id, submission_id=job.id,
                                payload=payload, payload_sha256=digest, original_payload_sha256=original_digest,
                                captured_at=now))
    set_report_result(session, candidate, job, 'saved', now, message=message)


def set_report_result(session, candidate, row, status, now, *, message=None, error_code=None, repair=False):
    row.item_status = status
    row.state = 'running' if status == 'collecting' else 'completed'
    row.message = message or ('已采集到运营中心' if status == 'saved' else None)
    row.error_code = error_code or ('COLLECTION_FAILED' if status == 'failed' else None)
    row.updated_at = now
    if status in ('saved', 'failed') and not repair:
        from app.reporting.events import item_result
        item_result(session, candidate, 'collection.'+status, 'collection:'+row.task_id+':'+status,
                    status='completed' if status == 'saved' else 'failed')


def mark_processing_images(row, now):
    row.state, row.item_status, row.updated_at = 'processing_images', 'processing_images', now
    row.message, row.error_code = '图片等待处理', None


def _apply_attribute_report(service, principal, worker, report, now):
    session = service.session
    job = session.scalar(select(NativeAttributeBackfill).where(
        NativeAttributeBackfill.task_id == report.task_id).with_for_update())
    if job is None:
        return False
    if job.browser_id != worker.browser_id:
        raise DomainError(404, '采集任务不存在或不属于此窗口')
    if job.state != 'running':
        raise DomainError(409, '属性补齐任务尚未领取')
    candidate = session.get(Candidate, job.candidate_id)
    captured = session.get(CapturedProduct, candidate.id)
    if captured is None or captured.payload.get('productId') != candidate.product_id:
        raise DomainError(409, '采集资料与候选商品不一致')
    job.updated_at = now
    if report.status == 'collecting':
        return True
    payload, digest = _capture_payload(report, candidate) if report.status == 'saved' else ({}, None)
    if not accessible(principal, candidate.group_id):
        job.state, job.error_code = 'failed', 'CANDIDATE_SCOPE_CHANGED'
    elif 'attributes' in payload:
        job.state, job.attributes = 'saved', payload['attributes']
    else:
        job.state = 'failed'
        job.error_code = {'saved': 'ATTRIBUTES_UNAVAILABLE', 'skipped': 'COLLECTION_SKIPPED',
                          'failed': 'COLLECTION_FAILED'}[report.status]
    session.add(NativeCollectionReceipt(task_id=job.task_id, candidate_id=candidate.id,
        job_id=captured.submission_id, browser_id=worker.browser_id, item_status='attribute:' + report.status,
        payload_sha256=digest, received_at=now))
    ledger_actions.attributes(session, candidate, job)
    return True


def _apply_report(service, principal, worker, report, now, *, process_images):
    session = service.session
    receipt = session.get(NativeCollectionReceipt, report.task_id)
    if receipt is not None:
        if receipt.browser_id != worker.browser_id or receipt.item_status.removeprefix('attribute:') != report.status:
            raise DomainError(409, '重复回传的任务状态不一致')
        # The assigned window can replay a receipt for a moved supplement.
        # This only checks its digest and never returns or changes candidate data.
        candidate = (session.get(Candidate, receipt.candidate_id) if receipt.item_status.startswith('attribute:')
                     else service.candidate(principal, receipt.candidate_id))
        if candidate is None:
            raise DomainError(404, '候选商品不存在')
        if report.capture is not None and _capture_payload(report, candidate)[1] != receipt.payload_sha256:
            raise DomainError(409, '重复回传的商品资料不一致')
        return
    candidate_id = session.scalar(select(NativeCollectionJob.candidate_id).where(NativeCollectionJob.task_id == report.task_id))
    if candidate_id is None and _apply_attribute_report(service, principal, worker, report, now):
        return
    if candidate_id is None:
        raise DomainError(404, '采集任务不存在或不属于此窗口')
    # Take the candidate lock before its job, as in retry, deletion and sourcing.
    candidate = service.candidate(principal, candidate_id, lock=True)
    row = session.scalar(select(NativeCollectionJob).where(NativeCollectionJob.task_id == report.task_id).with_for_update())
    if row is None or row.browser_id != worker.browser_id:
        raise DomainError(404, '采集任务不存在或不属于此窗口')
    payload, digest = (None, None)
    if report.capture is not None:
        payload, digest = _capture_payload(report, candidate)
    if row.state == 'completed':
        if row.item_status != report.status:
            raise DomainError(409, '采集任务已结束')
        if report.status == 'saved':
            existing = session.get(CapturedProduct, candidate.id)
            if not existing or (existing.original_payload_sha256 or existing.payload_sha256) != digest or existing.submission_id != row.id:
                raise DomainError(409, '重复回传的商品资料不一致')
        return
    if row.state != 'running':
        raise DomainError(409, '采集任务尚未领取')
    if report.status == 'saved':
        if process_images and next(image_slots(payload), None) is not None:
            session.add(NativeCaptureImages(task_id=row.task_id, job_id=row.id, payload=payload, resolved={},
                                           available_at=now, attempts=0, lease_until=0))
            mark_processing_images(row, now)
        else:
            save_capture(session, candidate, row, payload, digest, now, message=_message(report.message))
    else:
        set_report_result(session, candidate, row, report.status, now, message=_message(report.message))
    if report.status != 'collecting':
        session.add(NativeCollectionReceipt(task_id=row.task_id, candidate_id=candidate.id, job_id=row.id,
            browser_id=worker.browser_id, item_status=report.status, payload_sha256=digest, received_at=now))
    track(session, candidate, row)


def _running(session, model, browser_id, *, lock=False):
    statement = (select(model, Candidate).join(Candidate, Candidate.id == model.candidate_id)
                 .where(model.browser_id == browser_id, model.state == 'running')
                 .order_by(model.created_at).limit(1))
    if lock:
        statement = statement.with_for_update(of=model)
    return session.execute(statement).first()


def _claim(session, model, worker, principal, group_id, now):
    statement = (select(model, Candidate).join(Candidate, Candidate.id == model.candidate_id)
        .where(model.state == 'queued',
               or_(model.requested_browser_id.is_(None), model.requested_browser_id == worker.browser_id)))
    if model is NativeCollectionJob:
        statement = statement.where(or_(model.requested_group_id.is_(None), model.requested_group_id == Candidate.group_id))
    if principal.groups is not None:
        statement = statement.where(Candidate.group_id.in_(principal.groups))
    if group_id:
        statement = statement.where(Candidate.group_id == group_id)
    tie_breaker = model.id if model is NativeCollectionJob else model.candidate_id
    row = session.execute(statement.order_by(model.created_at, tie_breaker)
                          .with_for_update(skip_locked=True, of=model).limit(1)).first()
    if row:
        job, candidate = row
        job.state, job.browser_id, job.updated_at = 'running', worker.browser_id, now
        if model is NativeCollectionJob:
            job.item_status, job.browser_name = 'collecting', worker.name
            track(session, candidate, job)
        else:
            job.claimed_group_id = candidate.group_id
            ledger_actions.attributes(session, candidate, job)
    return row


def _bound_worker(session, principal: Principal, body: NativeWorkerSync, now: int):
    """Use the per-window token to recover a changed local extension identity."""
    matches = session.scalars(select(CollectionWorker).where(or_(
        CollectionWorker.browser_id == body.browser_id, CollectionWorker.token_id == principal.token_id))
        .order_by(CollectionWorker.browser_id).with_for_update()).all()
    if len(matches) > 1 or (matches and matches[0].token_id != principal.token_id):
        raise DomainError(409, '此 Token 或浏览器标识已绑定到其他窗口')
    worker = matches[0] if matches else None
    if worker is None:
        return None
    new_instance = worker.instance_id != body.instance_id
    if new_instance and now-worker.last_seen < TTL_SECONDS:
        raise DomainError(409, '此浏览器标识正在另一个窗口使用')
    if worker.browser_id != body.browser_id and new_instance:
        active = (_running(session, NativeCollectionJob, worker.browser_id, lock=True)
                  or _running(session, NativeAttributeBackfill, worker.browser_id, lock=True))
        if active:
            matching_report = len(body.reports) == 1 and body.reports[0].task_id == active[0].task_id
            if not matching_report:
                raise DomainError(409, '原窗口有未确认的采集任务，请等待任务结果确认')
    return worker


def _extension_view(row: CollectionWorker, now: int, active: bool) -> dict:
    observation = row.extension_status
    if (not observation or not 0 <= now-row.last_seen < TTL_SECONDS
            or observation.get('at') != row.last_seen or observation.get('instance') != row.instance_id):
        return {}
    view = {'extensionVersion': observation['version']}
    if row.state == 'paused' and not active and observation.get('ticket'):
        view['updateTicket'] = observation['ticket']
    return view


def sync(service: SelectionService, principal: Principal, body: NativeWorkerSync, *, process_images=False,
         extension_version=None, update_ticket=None):
    _worker_allowed(principal)
    session, now = service.session, int(time.time())
    group_id = str(body.group_id) if body.group_id else None
    if group_id:
        service.group(principal, group_id)
    worker = _bound_worker(session, principal, body, now)
    if worker is None:
        worker = CollectionWorker(browser_id=body.browser_id, token_id=principal.token_id,
            instance_id=body.instance_id, name=body.name or ('浏览器 ' + body.browser_id[-4:]),
            state=body.state, reason='', group_id=group_id, last_seen=now)
        session.add(worker)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            raise DomainError(409, '窗口绑定发生冲突，请重试') from None
    else:
        worker.instance_id, worker.name = body.instance_id, body.name or worker.name
        worker.state, worker.group_id, worker.last_seen = body.state, group_id, now
    worker.reason = _message(body.reason)[:200]
    # Optional headers keep the strict old report body intact. Never reject a task
    # result because of invalid or missing software-management metadata.
    worker.extension_status = None
    if re.fullmatch(r'[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}', extension_version or ''):
        observation = {'version': extension_version, 'at': now, 'instance': worker.instance_id}
        if body.state == 'paused' and not body.reports and re.fullmatch('[a-f0-9]{32}', update_ticket or ''):
            observation['ticket'] = update_ticket
        worker.extension_status = observation
    for report in body.reports:
        _apply_report(service, principal, worker, report, now, process_images=process_images)
    session.flush()
    row = (_running(session, NativeCollectionJob, worker.browser_id)
           or _running(session, NativeAttributeBackfill, worker.browser_id))
    has_active = row is not None
    if row and isinstance(row[0], NativeCollectionJob) and (
            not accessible(principal, row[1].group_id) or (group_id and row[1].group_id != group_id)):
        row = None
    if row and isinstance(row[0], NativeAttributeBackfill) and not accessible(principal, row[0].claimed_group_id):
        row = None
    if not has_active and body.state == 'ready':
        row = (_claim(session, NativeCollectionJob, worker, principal, group_id, now)
               or _claim(session, NativeAttributeBackfill, worker, principal, group_id, now))
    if row and body.state in ('ready', 'busy'):
        job, candidate = row
        normal = isinstance(job, NativeCollectionJob)
        task = {'taskId':job.task_id, 'candidateId':candidate.id, 'productId':candidate.product_id,
                'groupId':candidate.group_id if normal else job.claimed_group_id,
                'status':job.item_status if normal else 'collecting'}
    else:
        task = None
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '采集任务同步冲突，请重试') from None
    # The client checks its local ID; tasks and history keep the canonical server ID.
    result = {'browserId':body.browser_id, 'task':task, 'acknowledged':[report.task_id for report in body.reports]}
    if extension_version and worker.browser_id != body.browser_id:
        result['canonicalBrowserId'] = worker.browser_id
    return result
