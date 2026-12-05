"""Create and read durable, explicitly requested product-basic batches."""
import time
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.selection.candidate_context import category_from_rank_data
from app.selection.models import SelectionBasicItem, SelectionBasicRequest, SelectionItem, SelectionRun
from app.selection.schemas import BasicSubmission
from app.selection.service import DomainError


def read_basic_request(session: Session, request_id: str) -> dict:
    request = session.get(SelectionBasicRequest, request_id)
    if request is None:
        raise DomainError(404, '基础信息请求不存在')
    items = session.scalars(select(SelectionBasicItem).where(SelectionBasicItem.request_id == request_id)
                            .order_by(SelectionBasicItem.created_at, SelectionBasicItem.id)).all()
    return {'basicRequestId': request.id, 'runId': request.run_id, 'platformShopId': request.platform_shop_id,
            'state': request.state, 'errorCode': request.error_code,
            'createdAt': request.created_at, 'updatedAt': request.updated_at,
            'items': [{'productId': item.product_id, 'basicState': item.state, 'basicData': item.data,
                       'errorCode': item.error_code, 'cached': item.from_cache} for item in items]}


def _same_request(session: Session, row: SelectionBasicRequest, body: BasicSubmission) -> bool:
    ids = set(session.scalars(select(SelectionBasicItem.product_id).where(SelectionBasicItem.request_id == row.id)))
    return (row.run_id == (str(body.run_id) if body.run_id else None)
            and row.platform_shop_id == body.platform_shop_id and ids == set(body.product_ids))


def create_basic_request(session: Session, settings: Settings, body: BasicSubmission) -> dict:
    if not settings.selection_enabled:
        raise DomainError(503, 'Worker 选品尚未启用')
    key = str(body.request_key or uuid4())
    existing = session.scalar(select(SelectionBasicRequest).where(SelectionBasicRequest.request_key == key))
    if existing:
        if not _same_request(session, existing, body):
            raise DomainError(409, '请求标识已用于其他商品')
        return read_basic_request(session, existing.id)

    run_id = str(body.run_id) if body.run_id else None
    source = {}
    if run_id:
        if session.get(SelectionRun, run_id) is None:
            raise DomainError(404, '选品任务不存在')
        rows = session.scalars(select(SelectionItem).where(SelectionItem.run_id == run_id,
                              SelectionItem.product_id.in_(body.product_ids))).all()
        source = {row.product_id: row for row in rows}
        if len(source) != len(body.product_ids):
            raise DomainError(422, '商品不属于该选品任务')
    else:
        # A caller can use product IDs alone. Reuse the latest known rank
        # category if available; an unknown category never blocks the request.
        rows = session.scalars(select(SelectionItem).where(SelectionItem.product_id.in_(body.product_ids))
                               .order_by(SelectionItem.created_at.desc(), SelectionItem.id.desc()).limit(4000)).all()
        for row in rows:
            source.setdefault(row.product_id, row)

    now = int(time.time())
    cached = {}
    if settings.compass_basic_cache_seconds > 0:
        query = select(SelectionBasicItem).where(SelectionBasicItem.product_id.in_(body.product_ids),
            SelectionBasicItem.state == 'success', SelectionBasicItem.updated_at >= now - settings.compass_basic_cache_seconds)
        if body.platform_shop_id:
            query = query.where(SelectionBasicItem.source_shop_id == body.platform_shop_id)
        for item in session.scalars(query.order_by(SelectionBasicItem.updated_at.desc())).all():
            if isinstance(item.data, dict):
                cached.setdefault(item.product_id, item)

    request = SelectionBasicRequest(id=str(uuid4()), request_key=key, run_id=run_id,
        platform_shop_id=body.platform_shop_id, state='queued', created_at=now, updated_at=now)
    session.add(request)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(SelectionBasicRequest).where(SelectionBasicRequest.request_key == key))
        if existing and _same_request(session, existing, body):
            return read_basic_request(session, existing.id)
        raise DomainError(409, '请求标识已用于其他商品') from None
    for product_id in body.product_ids:
        prior, rank = cached.get(product_id), source.get(product_id)
        item = SelectionBasicItem(id=str(uuid4()), request_id=request.id, product_id=product_id,
            category_id=category_from_rank_data(rank.rank_data) if rank else None,
            state='success' if prior else 'pending', data=prior.data if prior else None,
            source_shop_id=prior.source_shop_id if prior else None, from_cache=prior is not None,
            created_at=now, updated_at=prior.updated_at if prior else now)
        session.add(item)
        if run_id and rank:
            rank.basic_state, rank.basic_data = item.state, item.data
    if len(cached) == len(body.product_ids):
        request.state = 'succeeded'
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(select(SelectionBasicRequest).where(SelectionBasicRequest.request_key == key))
        if existing and _same_request(session, existing, body):
            return read_basic_request(session, existing.id)
        raise DomainError(409, '部分商品正在获取基础信息，请查看已有请求') from None
    return read_basic_request(session, request.id)
