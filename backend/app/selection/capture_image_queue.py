"""Resume durable image preparation and finalize a collector receipt once."""

import asyncio
import logging
from time import time
from uuid import uuid4

from sqlalchemy import select, update

from app.selection.capture_images import STORAGE_ERRORS, ImageProcessingError, download_image, image_slots, prepare_image
from app.selection.collection_ledger import track
from app.selection.models import Candidate, NativeCaptureImages, NativeCollectionJob, NativeCollectionReceipt
from app.selection.native_collector import capture_digest, save_capture, set_report_result
from app.selection.service import DomainError


BATCH_SIZE = 4
LEASE_SECONDS = 120
RETRY_SECONDS = (5, 20)
logger = logging.getLogger(__name__)


def _claim(database, now):
    active = (select(NativeCollectionJob.id).where(
        NativeCollectionJob.id == NativeCaptureImages.job_id,
        NativeCollectionJob.task_id == NativeCaptureImages.task_id,
        NativeCollectionJob.state == 'processing_images').correlate(NativeCaptureImages).exists())
    eligible = (NativeCaptureImages.available_at <= now, NativeCaptureImages.lease_until <= now, active)
    target = (select(NativeCaptureImages.task_id).where(*eligible)
              .order_by(NativeCaptureImages.available_at, NativeCaptureImages.task_id).limit(1).scalar_subquery())
    lease_id = uuid4().hex
    with database.sessions.begin() as session:
        claimed = session.execute(update(NativeCaptureImages).where(NativeCaptureImages.task_id == target, *eligible)
                                  .values(lease_id=lease_id, lease_until=now + LEASE_SECONDS)
                                  .returning(NativeCaptureImages.task_id, NativeCaptureImages.payload,
                                             NativeCaptureImages.resolved)).one_or_none()
        if claimed is not None:
            return claimed.task_id, lease_id, claimed.payload, claimed.resolved
    return None


def process_capture_images(database, storage, *, fetch=download_image, clock=time):
    claim = _claim(database, int(clock()))
    if claim is None:
        return False
    task_id, lease_id, product, resolved = claim
    urls = list(dict.fromkeys(container[key] for container, key in image_slots(product)))
    previous_count = len(resolved)
    pending = [(index, url) for index, url in enumerate(urls, start=1) if url not in resolved][:BATCH_SIZE]
    failed = None
    try:
        storage.require_ready(writable=True)
    except ImageProcessingError as error:
        failed = 0, error
    else:
        for index, url in pending:
            try:
                resolved[url] = storage.put(*prepare_image(fetch(url)))
            except ImageProcessingError as error:
                failed = index, error
                break

    now = int(clock())
    with database.sessions.begin() as session:
        task = session.scalar(select(NativeCaptureImages).where(
            NativeCaptureImages.task_id == task_id, NativeCaptureImages.lease_id == lease_id).with_for_update())
        if task is None:
            return True
        candidate = session.scalar(select(Candidate).join(NativeCollectionJob,
            NativeCollectionJob.candidate_id == Candidate.id).where(NativeCollectionJob.id == task.job_id)
            .with_for_update(of=Candidate))
        job = session.scalar(select(NativeCollectionJob).where(NativeCollectionJob.id == task.job_id).with_for_update())
        if job is None or job.task_id != task_id or job.state != 'processing_images':
            task.lease_id, task.lease_until = None, 0
            return True
        task.resolved, task.lease_id, task.lease_until = resolved, None, 0
        if len(resolved) > previous_count:
            task.attempts = 0
        job.updated_at = now
        if failed is not None:
            index, error = failed
            if error.code in STORAGE_ERRORS:
                task.available_at = now + 15
                job.message = '图片存储暂不可用，等待恢复'
                job.error_code = error.code
            elif error.retryable and task.attempts < len(RETRY_SECONDS):
                task.available_at = now + RETRY_SECONDS[task.attempts]
                task.attempts += 1
                job.message = f'第 {index} 张图片等待重试'
            else:
                set_report_result(session, candidate, job, 'failed', now,
                                  message=f'第 {index} 张图片处理失败', error_code=error.code)
        elif len(resolved) < len(urls):
            task.available_at, task.attempts = now, 0
            job.message = f'图片已处理 {len(resolved)} / {len(urls)}'
            job.error_code = None
        else:
            receipt = session.get(NativeCollectionReceipt, task_id)
            try:
                for container, key in image_slots(product):
                    container[key] = resolved[container[key]]
                digest = capture_digest(product)
            except DomainError:
                set_report_result(session, candidate, job, 'failed', now,
                                  message='图片处理后的采集资料过大', error_code='COLLECTION_IMAGE_PAYLOAD_TOO_LARGE')
            else:
                save_capture(session, candidate, job, product, digest, now, original_digest=receipt.payload_sha256)
                session.delete(task)
        if job.state == 'completed':
            track(session, candidate, job)
    return True


async def run_forever(database, storage):
    async def slot():
        while True:
            try:
                if await asyncio.to_thread(process_capture_images, database, storage):
                    await asyncio.sleep(0.1)
                    continue
            except Exception as error:
                logger.warning('采集图片队列暂未完成，错误类型 %s', type(error).__name__)
            await asyncio.sleep(2)

    await asyncio.gather(slot(), slot())
