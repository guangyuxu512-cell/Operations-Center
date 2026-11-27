"""PostgreSQL concurrency checks run only in the isolated CI/test database."""
from concurrent.futures import ThreadPoolExecutor
import os
import re
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.selection.center_client import EligibleShop
from app.selection.models import Base
from app.store_products.models import StoreProduct, StoreProductAssignment, StoreSync
from app.store_products.service import create_group, move_product, move_products, product_page, start_sync


def test_postgres_concurrent_group_writes_and_one_active_sync():
    database_url = os.environ.get('OPS_TEST_POSTGRES_URL')
    if not database_url:
        pytest.skip('需要显式的隔离 PostgreSQL 测试库')
    parsed = make_url(database_url)
    assert parsed.get_backend_name() == 'postgresql' and parsed.host in {'127.0.0.1', 'localhost'}
    assert parsed.database in {'operations_sourcing_test', 'ops_ci_selection'}
    schema = 'store_products_test_' + uuid4().hex
    assert re.fullmatch(r'store_products_test_[0-9a-f]{32}', schema)
    admin_engine = create_engine(database_url)
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(parsed.update_query_dict({'options': '-csearch_path=' + schema}))
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        Base.metadata.create_all(engine)
        with sessions.begin() as session:
            session.add(StoreProduct(platform_shop_id='shop-a', product_id='123', state='on_sale',
                                     name='模拟商品', visible=True, fetched_at=1,
                                     platform_data={'quality_score': 92, 'publish_time': 1784101098}))
        with sessions() as session:
            compact = product_page(session, 'shop-a', None, None, 0, 20, include_data=False)['items'][0]
            assert compact['qualityScore'] == 92 and compact['publishTime'] == 1784101098
            assert 'platformData' not in compact
        with sessions() as session:
            group_a = create_group(session, '测试 A')['groupId']
            group_b = create_group(session, '测试 B')['groupId']
        barrier = Barrier(2)

        def move(group_id):
            with sessions() as session:
                barrier.wait(timeout=10)
                move_product(session, 'shop-a', '123', group_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(move, group) for group in (group_a, group_b)]
            for future in futures:
                future.result(timeout=20)
        with sessions() as session:
            assignments = session.scalars(select(StoreProductAssignment)).all()
            assert len(assignments) == 1 and assignments[0].group_id in {group_a, group_b}

        with sessions.begin() as session:
            session.add_all([StoreProduct(platform_shop_id='shop-a', product_id=str(i), state='on_sale',
                name='模拟', visible=True, fetched_at=1) for i in range(200, 1200)])
        barrier = Barrier(2)
        def move_batch(group, ids):
            with sessions() as session:
                barrier.wait(timeout=10)
                move_products(session, 'shop-a', ids, group)
        ids = [str(i) for i in range(200, 1200)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(move_batch, group_a, ids), pool.submit(move_batch, group_b, list(reversed(ids)))]
            for future in futures:
                future.result(timeout=30)
        with sessions() as session:
            batches = session.scalars(select(StoreProductAssignment).where(StoreProductAssignment.product_id.in_(ids))).all()
            assert len(batches) == 1000 and len({row.group_id for row in batches}) == 1

        barrier = Barrier(2)
        shop = EligibleShop(str(uuid4()), 'local-a', 'shop-a', '')

        def sync():
            with sessions() as session:
                barrier.wait(timeout=10)
                return start_sync(session, shop, str(uuid4())).id
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(sync), pool.submit(sync)]
            ids = [future.result(timeout=20) for future in futures]
        assert ids[0] == ids[1]
        with sessions() as session:
            assert len(session.scalars(select(StoreSync)).all()) == 1
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()
