"""Scoped projections. Business counters still come from their original reports."""
import logging
import time
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, case, func, or_, select, text, union_all
from sqlalchemy.exc import SQLAlchemyError

from app.security.access import require_api_access
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.models import Group
from app.selection.service import DomainError
from app.sourcing.ledger import SCOPE
from app.ledger_rules import SOURCE, entries
from app.marketing import ledger_links as promotions
from app.task_ledger import Task, visible_state

router = APIRouter(prefix='/api/v1', tags=['task-ledger'])
STALE_AFTER = 45
NO_PROGRESS = 1800


def attach_summary(session, progress, checked_at, now):
    try:
        with session.begin_nested():
            groups = entries(session)
    except SQLAlchemyError:
        return
    if not groups:
        return
    # An optional, unavailable ledger must not break the account or guest overview.
    if not checked_at or not 0 <= now - checked_at < STALE_AFTER:
        for group in groups:
            progress['groups'].setdefault(group, {})['ledger'] = {'window': groups[group].window, 'available': False}
        return
    midnight = int(datetime.fromtimestamp(now, ZoneInfo('Asia/Shanghai')).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp())
    stalled = (Task.state == 'running') & (Task.progress_at <= now - NO_PROGRESS)
    query = select(Task.group_id, Task.state, Task.reason, Task.step,
        func.count(), func.max(Task.progress_at),
        func.sum(case((Task.origin == 'baseline', 1), else_=0)),
        func.sum(case(((Task.origin == 'entry') & (Task.created_at >= midnight), 1), else_=0)),
        func.sum(case((stalled, 1), else_=0)),
        func.sum(case((Task.retries > 0, 1), else_=0))
    ).where(*SCOPE, Task.group_id.in_(groups),
            or_(Task.state.not_in(('completed', 'failed')), Task.finished_at >= midnight)
    ).group_by(Task.group_id, Task.state, Task.reason, Task.step)
    try:
        with session.begin_nested():
            rows = session.execute(query).all()
    except SQLAlchemyError as exc:
        logging.getLogger(__name__).warning('Ledger summary unavailable (%s)', type(exc).__name__)
        return attach_summary(session, progress, None, now)
    for group in groups:
        data = dict(window=groups[group].window, available=True, checkedAt=checked_at, lastProgressAt=None,
                    pending=0, running=0, retry=0, review=0, completed=0, failed=0, rejected=0,
                    baseline=0, enteredToday=0, retried=0, reasons={}, steps={})
        for gid, state, reason, step, count, last, baseline, entered, slow, retries in rows:
            if gid != group:
                continue
            data[state] += count
            data['baseline'] += baseline
            data['enteredToday'] += entered
            data['retried'] += retries
            if last:
                data['lastProgressAt'] = max(last, data['lastProgressAt'] or 0)
            if step == 'rejected':
                data['rejected'] += count
            if state not in ('completed', 'failed'):
                data['steps'][step] = data['steps'].get(step, 0) + count
            if reason:
                data['reasons'][reason] = data['reasons'].get(reason, 0) + count
            if slow:
                data['reasons']['stalled'] = data['reasons'].get('stalled', 0) + slow
        progress['groups'].setdefault(group, {})['ledger'] = data


def _library_tasks(query, library_id):
    from app.sourcing.models import SourcingTransfer

    # These kinds are disjoint. Search on each business key before sorting
    # the short combined result. Visibility, all filters and paging stay shared.
    candidates = select(SourcingTransfer.candidate_id).where(SourcingTransfer.product_id == library_id)
    return union_all(
        query.where(Task.kind == 'transfer', Task.source_scope == SOURCE,
                  Task.object_type == 'candidate', Task.object_id.in_(candidates), Task.shop_id == '',
                  Task.detail['productLibraryId'].as_string() == library_id),
        query.where(or_(Task.kind == 'listing', Task.origin == 'product-ai'),
                    Task.object_type == 'product', Task.object_id == library_id),
        query.where(text(promotions.SCOPE), text(promotions.LIBRARY + ' = :library').bindparams(library=library_id)),
    )


@router.get('/task-ledger')
def tasks(request: Request, svc: Service, principal: Annotated[Principal, Depends(require_api_access)],
          window: int | None = Query(None, gt=0), state: Literal['pending', 'running', 'retry', 'review', 'completed', 'failed'] | None = None,
          shopId: str | None = Query(None, max_length=40), source: str | None = Query(None, max_length=48),
          openOnly: bool = False, taskId: UUID | None = None, batchId: UUID | None = None,
          groupId: UUID | None = None, objectId: str | None = Query(None, max_length=160),
          productLibraryId: str | None = Query(None, pattern=r'^manual:[0-9]{1,153}$'),
          platformProductId: str | None = Query(None, pattern=r'^[1-9][0-9]{0,31}$'),
          platformShopId: str | None = Query(None, pattern=r'^[1-9][0-9]{0,31}$'),
          kind: str | None = Query(None, max_length=40), offset: int = Query(0, ge=0),
          limit: int = Query(50, ge=1, le=100)):
    from app.ledger_api import visible
    status = visible_state(int(time.time()), request.app.state.settings.ledger_batches)
    query = select(Task, Group.name, status).outerjoin(Group, and_(Group.id == Task.group_id, Task.source_scope == SOURCE,
        principal.has('group.read'))).where(Task.object_type != 'batch', visible(request.app.state.settings, principal, task_id=taskId))
    if batchId:
        query = query.where(Task.batch_id == str(batchId))
    if platformProductId or platformShopId:
        from app.ledger_listing import PRODUCT_KEY
        if not (platformProductId and platformShopId):
            raise DomainError(422, '请同时提供抖店店号和自家商品编号')
        query = query.where(or_(
            and_(text("ops_task_ledger.kind='listing'"), text(PRODUCT_KEY + ' = :pid').bindparams(pid=platformProductId),
                 Task.detail['platformShopId'].as_string() == platformShopId),
            and_(text(promotions.SCOPE), Task.shop_id == platformShopId, Task.object_id == platformProductId)))
    if shopId:
        # Also bind the predicate when PostgreSQL reuses a generic prepared plan.
        query = query.where(text("ops_task_ledger.shop_id <> ''"))
    if openOnly:
        query = query.where(Task.closed_at.is_(None))
    if window is not None:
        query = query.where(Task.owner_window == window)
    if state is not None:
        if state in ('pending', 'running'):
            query = query.where(Task.state.in_(('pending', 'running')), status == state)
        else:
            query = query.where(Task.state == state)
    for column, value in ((Task.id, taskId), (Task.shop_id, shopId), (Task.source_scope, source), (Task.group_id, groupId),
                          (Task.object_id, objectId), (Task.kind, kind)):
        if value is not None:
            query = query.where(column == str(value))
    combined = _library_tasks(query, productLibraryId).subquery() if productLibraryId else None
    cols = combined.c if combined is not None else Task
    order = (cols.object_id,) if batchId else (cols.created_at.desc(), cols.id.desc())
    page = select(combined) if combined is not None else query
    page = page.order_by(*order).offset(offset).limit(limit + 1)
    rows = svc.session.execute(query.from_statement(page) if combined is not None else page).all()
    return {'hasMore': len(rows) > limit, 'items': [
        dict(taskId=t.id, eventId=t.event_id, source=t.source_scope, shopId=t.shop_id or None,
             ruleVersion=t.rule_version, attemptId=t.attempt_id, resultType=t.result_type, closedAt=t.closed_at,
             **({'batchId': t.batch_id, 'leaseUntil': t.lease_until} if t.batch_id else {}),
             **({'leaseUntil': t.lease_until, 'actorRef': t.detail.get('actorRef'),
                 'outcomes': t.detail['outcomes']} if t.origin == 'product-ai' else {}),
             **{k: t.detail[k] for k in ('typeName', 'completion', 'windowId', 'partnerId', 'previousTaskId', 'productLibraryId',
                'linkState', 'platformProductId', 'platformShopId', 'confirmedAt', 'skuLinks', 'receiptId')
                if k in t.detail},
             **(dict(steps=t.detail['steps'], goal=t.detail.get('goal')) if 'completion' in t.detail else {}),
             **({'sourceJobIds': sorted(t.detail['sourceJobs'])} if t.detail.get('sourceJobs') else {}),
             **({'errorCode': t.detail['evidence']['errorCode']} if t.detail.get('evidence', {}).get('errorCode') else {}),
             **promotions.fields(t.detail),
             outcome=t.detail.get('outcome'), sequence=t.sequence, window=t.owner_window, kind=t.kind,
             groupId=t.group_id or None, groupName=name, objectType=t.object_type, objectId=t.object_id, origin=t.origin, step=t.step,
             state=current_state, reason=t.reason, retries=t.retries, createdAt=t.created_at,
             lastProgressAt=t.progress_at, finishedAt=t.finished_at, leftAt=t.left_at,
             history=t.detail.get('trail', []))
        for t, name, current_state in rows[:limit]]}
