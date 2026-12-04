"""Move only unclaimed work when the assigned device is no longer eligible."""
import asyncio
import logging
import time

from sqlalchemy import select

from app.rpa_queue.models import RpaTask
from app.rpa_queue.service import expire_marketing_leases
from app.selection.center_client import CenterClient, CenterError
from app.selection.models import SelectionDispatch
from app.store_products.models import StoreDispatch, StoreSync
from app.store_products.service import SKILL_ID as STORE_SKILL


logger = logging.getLogger(__name__)


async def tick(app, *, now: int | None = None) -> int:
    if not app.state.settings.direct_rpa_enabled:
        return 0
    now = int(time.time()) if now is None else now
    with app.state.database.sessions.begin() as session:
        expired = expire_marketing_leases(session, now=now)
    with app.state.database.sessions() as session:
        kinds = set(session.scalars(select(RpaTask.kind).where(RpaTask.state == 'pending',
            RpaTask.kind.in_(('selection', 'store')),
            RpaTask.updated_at <= now - 30).distinct()).all())
    if not kinds:
        return expired
    center = CenterClient(app.state.settings, transport=getattr(app.state, 'center_transport', None))
    eligible = {}
    try:
        if 'selection' in kinds:
            eligible['selection'] = await center.available_shops()
        if 'store' in kinds:
            eligible['store'] = await center.mapped_shops(include_unavailable=False, skill_id=STORE_SKILL,
                                                           require_compass=False)
    except CenterError:
        return expired  # An unknown network state is not evidence a device is offline.
    moved = expired
    with app.state.database.sessions.begin() as session:
        rows = session.scalars(select(RpaTask).where(RpaTask.state == 'pending',
            RpaTask.kind.in_(('selection', 'store')),
            RpaTask.updated_at <= now - 30).order_by(RpaTask.created_at, RpaTask.id)
            .with_for_update(skip_locked=True).limit(100)).all()
        for task in rows:
            choices = [shop for shop in eligible.get(task.kind, []) if shop.platform_shop_id == task.platform_shop_id]
            if any((shop.device_id, shop.local_shop_id) == (task.device_id, task.local_shop_id) for shop in choices):
                continue
            if task.kind == 'selection':
                owner = session.scalar(select(SelectionDispatch).where(
                    SelectionDispatch.id == task.dispatch_id).with_for_update())
                if owner is None or owner.state != 'pending' or owner.center_task_id != task.id:
                    continue
            else:
                dispatch = session.scalar(select(StoreDispatch).where(StoreDispatch.id == task.dispatch_id).with_for_update())
                owner = session.scalar(select(StoreSync).where(StoreSync.id == dispatch.sync_id).with_for_update()) if dispatch else None
                if (dispatch is None or owner is None or dispatch.state != 'pending'
                        or dispatch.center_task_id != task.id or owner.state not in ('queued', 'running')):
                    continue
                if owner.include_platform_data:
                    choices = [shop for shop in choices if shop.full_product_data]
            if not choices:
                continue
            chosen = min(choices, key=lambda shop: (shop.device_id, shop.local_shop_id))
            task.device_id, task.local_shop_id, task.updated_at = chosen.device_id, chosen.local_shop_id, now
            owner.device_id, owner.local_shop_id, owner.updated_at = chosen.device_id, chosen.local_shop_id, now
            moved += 1
    return moved


async def run_forever(app) -> None:
    while True:
        try:
            await tick(app)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Direct execution reconciliation failed (%s)', type(error).__name__)
        await asyncio.sleep(10)
