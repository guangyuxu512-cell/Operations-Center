"""Compact, immutable daily increments. Export closed tasks once, never an activity signal."""
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.reporting.events import SOURCE, digest, enqueue, event_id
from app.task_ledger import Task

ZONE = ZoneInfo('Asia/Shanghai')
REASONS = {
    'platform_rejected':'rejected', 'offer_unavailable':'missing_data',
    'expired':'expired', 'verify':'verify', 'network':'network', 'account':'expired',
    'missing_data':'missing_data', 'rule':'rule', 'rejected':'rejected',
    'unconfirmed':'unconfirmed', 'conflict':'conflict', 'system':'system',
}


def rollup(session, now):
    midnight = int(datetime.fromtimestamp(now, ZONE).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    batch = select(Task).where(Task.object_type != 'batch', Task.closed_at < midnight, Task.summary_event_id.is_(None),
        Task.state.in_(('completed','failed'))).order_by(Task.closed_at, Task.id).limit(500).with_for_update(skip_locked=True)
    partitions = defaultdict(list)
    for task in session.scalars(batch):
        day = datetime.fromtimestamp(task.finished_at, ZONE).date().isoformat()
        reason = REASONS.get(task.reason, 'system') if task.reason else None
        outcome = task.detail.get('outcome') or task.step
        partitions[day,task.kind,task.state,task.result_type,reason,outcome].append(task)
    for (day, kind, state, result, reason, outcome), tasks in partitions.items():
        key = event_id('ledger-day:' + digest(sorted(t.id for t in tasks)))
        payload = dict(schemaVersion='1.0', eventId=key, source=SOURCE, action='ledger.daily',
                       date=day, kind=kind, state=state, resultType=result, reason=reason, outcome=outcome,
                       count=len(tasks))
        if not enqueue(session, payload, request_sha256=digest(payload)):
            raise ValueError('ledger day event already exists without a task link')
        for task in tasks:
            task.summary_event_id = key
    return sum(map(len, partitions.values()))
