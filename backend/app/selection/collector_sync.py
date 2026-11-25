"""Keep accepted collector results in the operations database without UI polling."""
import asyncio
import time

from sqlalchemy import and_, or_, select

from app.security.scoped_tokens import MASTER
from app.selection.collector import status, submit
from app.selection.models import CollectionSubmission
from app.selection.service import SelectionService


async def sync_once(app, *, limit=50, stale_seconds=15):
    now = int(time.time())
    with app.state.database.session() as session:
        rows = session.scalars(select(CollectionSubmission).where(or_(
            and_(CollectionSubmission.collector_task_id.is_not(None),
                 CollectionSubmission.state.not_in(('completed', 'attention')),
                 CollectionSubmission.updated_at <= now - stale_seconds),
            and_(CollectionSubmission.collector_task_id.is_not(None), CollectionSubmission.state == 'attention',
                 CollectionSubmission.updated_at <= now - max(stale_seconds, 300)),
            and_(CollectionSubmission.collector_task_id.is_(None), CollectionSubmission.relay_mode == 'dispatch',
                 CollectionSubmission.state == 'submitting', CollectionSubmission.updated_at <= now - stale_seconds)))
            .order_by(CollectionSubmission.updated_at, CollectionSubmission.id).limit(limit)).all()
        candidates = [(row.candidate_id, row.collector_task_id, row.requested_browser_id, row.requested_group_id)
                      for row in rows]
    semaphore = asyncio.Semaphore(5)

    async def one(candidate_id, task_id, browser_id, group_id):
        async with semaphore:
            try:
                with app.state.database.session() as session:
                    service = SelectionService(session)
                    transport = getattr(app.state, 'collector_transport', None)
                    if task_id:
                        await status(service, MASTER, candidate_id, app.state.settings, transport=transport)
                    else:
                        await submit(service, MASTER, candidate_id, app.state.settings,
                                     browser_id=browser_id, group_id=group_id, transport=transport)
            except Exception:
                # Back off without changing an already-confirmed result or
                # exposing upstream credentials/error bodies to the frontend.
                with app.state.database.session() as session:
                    row = session.scalar(select(CollectionSubmission).where(
                        CollectionSubmission.candidate_id == candidate_id).with_for_update())
                    if row and row.state not in ('completed', 'attention') and row.collector_task_id == task_id:
                        row.error_code = 'SYNC_UNAVAILABLE'
                        row.updated_at = int(time.time())
                        session.commit()

    await asyncio.gather(*(one(*candidate) for candidate in candidates))


async def run_forever(app):
    while True:
        await asyncio.sleep(15)
        try:
            await sync_once(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The next pass retries; health and unrelated operations stay up.
            continue
