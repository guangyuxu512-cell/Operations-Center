"""Dispatch bounded merchant pages with durable correlation and limited retry."""
import asyncio
import logging
import time
from uuid import UUID

from sqlalchemy import select

from app.selection.center_client import CenterClient, CenterError, EligibleShop
from app.store_products.models import StoreDispatch, StoreSync
from app.store_products.service import SKILL_ID, fail_dispatch


logger = logging.getLogger(__name__)


async def tick(app):
    center = CenterClient(app.state.settings, transport=getattr(app.state, 'center_transport', None))
    now = int(time.time())
    if app.state.settings.direct_rpa_enabled:
        from app.rpa_queue.service import enqueue
        from app.store_products.service import STATES
        with app.state.database.sessions.begin() as session:
            rows = session.execute(select(StoreDispatch, StoreSync).join(StoreSync, StoreSync.id == StoreDispatch.sync_id)
                .where(StoreDispatch.state == 'creating', StoreDispatch.updated_at <= now,
                       StoreSync.state.in_(('queued', 'running')), StoreSync.execution_owner == 'direct')
                .order_by(StoreDispatch.created_at, StoreDispatch.id).with_for_update(skip_locked=True).limit(20)).all()
            for row, sync in rows:
                params = {'correlation_id': row.id, 'sync_id': sync.id, 'operation': 'list',
                          'state': row.product_state, 'page': row.page, 'page_size': sync.page_size}
                if sync.include_platform_data:
                    params['include_raw'] = True
                task = enqueue(session, kind='store', dispatch_id=row.id, device_id=sync.device_id,
                    local_shop_id=sync.local_shop_id, platform_shop_id=sync.platform_shop_id,
                    request=params, pace_scope=f'store:{sync.id}',
                    page_key=STATES.index(row.product_state) * 100001 + row.page)
                row.center_task_id, row.state, row.updated_at = task.id, 'pending', now
                sync.state, sync.updated_at = 'running', now
    # A sync created before cutover keeps the original route for every page,
    # including an uncertain submission or a retry after cutover.
    with app.state.database.sessions() as session:
        rows = session.execute(select(StoreDispatch, StoreSync).join(StoreSync, StoreSync.id == StoreDispatch.sync_id)
            .where(StoreDispatch.state == 'creating', StoreDispatch.updated_at <= now,
                   StoreSync.state.in_(('queued', 'running')), StoreSync.execution_owner == 'legacy')
            .order_by(StoreDispatch.created_at).limit(20)).all()
        creating = [(row.id, run.id, run.device_id, run.local_shop_id, run.platform_shop_id, row.product_state,
                     row.page, run.page_size, run.include_platform_data)
                    for row, run in rows]
    for dispatch_id, sync_id, device_id, local_id, shop_id, state, page, page_size, include_data in creating:
        try:
            params = {
                'correlation_id': dispatch_id, 'sync_id': sync_id, 'operation': 'list', 'state': state,
                'page': page, 'page_size': page_size}
            if include_data:
                params['include_raw'] = True
            result = await center.submit(EligibleShop(device_id, local_id, shop_id, ''), params, skill_id=SKILL_ID)
            task_id = str(UUID(result['task_id']))
            if result.get('target_device_id') != device_id or result.get('skill_id') != SKILL_ID:
                raise CenterError('CENTER_RESPONSE_INVALID', False)
        except (KeyError, TypeError, ValueError):
            failure = CenterError('CENTER_RESPONSE_INVALID', False)
        except CenterError as error:
            failure = error
        else:
            failure = None
        with app.state.database.sessions.begin() as session:
            row = session.scalar(select(StoreDispatch).where(StoreDispatch.id == dispatch_id).with_for_update())
            if row is None or row.state != 'creating':
                continue
            sync = session.scalar(select(StoreSync).where(StoreSync.id == row.sync_id).with_for_update())
            if sync is None or sync.state not in ('queued', 'running'):
                continue
            if failure is None:
                row.center_task_id, row.state, row.updated_at = task_id, 'pending', int(time.time())
                sync.state, sync.updated_at = 'running', row.updated_at
            elif not failure.retryable:
                fail_dispatch(session, sync, row, failure.code)
            else:
                row.updated_at = int(time.time()) + 5

    with app.state.database.sessions() as session:
        pending = session.execute(select(StoreDispatch.id, StoreDispatch.center_task_id).join(
            StoreSync, StoreSync.id == StoreDispatch.sync_id).where(
            StoreDispatch.state == 'pending', StoreDispatch.updated_at <= now - 15,
            StoreSync.state.in_(('queued', 'running')), StoreSync.execution_owner == 'legacy')
            .order_by(StoreDispatch.updated_at).limit(20)).all()
    for dispatch_id, task_id in pending:
        try:
            task = await center.task(task_id)
        except CenterError:
            continue
        state = task.get('status') if isinstance(task, dict) else None
        result = task.get('result') if isinstance(task, dict) else None
        delivery_pending = isinstance(result, dict) and result.get('delivery_pending') is True
        with app.state.database.sessions.begin() as session:
            row = session.scalar(select(StoreDispatch).where(StoreDispatch.id == dispatch_id).with_for_update())
            if row is None or row.state != 'pending':
                continue
            sync = session.scalar(select(StoreSync).where(StoreSync.id == row.sync_id).with_for_update())
            if sync is None or sync.state not in ('queued', 'running'):
                continue
            if state in ('lost', 'failed', 'cancelled') and not delivery_pending:
                fail_dispatch(session, sync, row, 'WORKER_TASK_LOST')
            else:
                row.updated_at = int(time.time())


async def run_forever(app):
    while True:
        try:
            await tick(app)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Store product dispatcher failed (%s)', type(error).__name__)
        await asyncio.sleep(3)
