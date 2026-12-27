"""Read-only attribution of observations. No task, lease, receipt or ledger writes."""
from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import select

from app.selection.models import CollectionWorker, NativeAttributeBackfill, NativeCollectionJob, NativeCollectionReceipt
from app.selection.native_collector import _worker_allowed
from app.selection.native_schemas import Input
from app.selection.service import DomainError


class Observation(Input):
    event_id: UUID = Field(alias='eventId')
    occurred_at: AwareDatetime = Field(alias='occurredAt')
    browser_id: str = Field(alias='browserId', pattern=r'^[0-9a-f]{32}$')
    version: str = Field(pattern=r'^[0-9]{1,4}\.[0-9]{1,5}\.[0-9]{1,5}$')
    step: Literal['session', 'capture', 'receipt', 'update']
    result: Literal['start', 'ok', 'failed', 'pending', 'retry', 'ack', 'verify']
    reason: Literal['network', 'missing_data', 'rejected', 'verify', 'throttled', 'unconfirmed', 'system', 'expired'] | None = None
    task_id: str | None = Field(default=None, alias='taskId', pattern=r'^[0-9a-f]{32}$')
    candidate_id: UUID | None = Field(default=None, alias='candidateId')

    @model_validator(mode='after')
    def consistent(self):
        work = self.step in ('capture', 'receipt')
        if work != bool(self.task_id) or work != bool(self.candidate_id):
            raise ValueError('请同时提供本次采集编号和候选商品编号')
        if self.result == 'ack' and self.step != 'receipt':
            raise ValueError('回执步骤无效')
        return self


def submit(session, principal, body, log):
    _worker_allowed(principal)
    worker = session.scalar(select(CollectionWorker).where(CollectionWorker.token_id == principal.token_id))
    if worker is None or worker.browser_id != body.browser_id:
        raise DomainError(403, '没有当前采集窗口的权限')
    context = {}
    if body.task_id:
        job = session.get(NativeCollectionReceipt, body.task_id)
        if job is None and body.result != 'ack':
            for model in (NativeCollectionJob, NativeAttributeBackfill):
                job = session.scalar(select(model).where(model.task_id == body.task_id))
                if job is not None:
                    break
        if not job or job.browser_id != worker.browser_id or job.candidate_id != str(body.candidate_id):
            raise DomainError(409, '采集任务与窗口或回执不一致')
        context.update(task_id=UUID(body.task_id), object_type='candidate', object_id=job.candidate_id)
    # Namespace the client's id by the verified window. A retry reuses both timestamp and id.
    level = 'error' if body.result == 'failed' else 'warning' if body.reason else 'info'
    if not log or not log.collector(event_id=uuid5(UUID(worker.browser_id), body.event_id.hex),
                                    occurred_at=body.occurred_at, window_id=worker.browser_id,
                                    software_version=body.version, step=body.step, level=level,
                                    reason=body.reason, event_type='execution.' + body.result, **context):
        raise DomainError(503, '采集日志待补传')
    return {'eventId': str(body.event_id)}
