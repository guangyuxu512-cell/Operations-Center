"""Exercise 100,000 synthetic products without contacting a real store."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from app.config import Settings
from app.database import Database
from app.selection.center_client import EligibleShop
from app.selection.service import DomainError
from app.store_products.models import StoreObservation, StoreProduct, StoreProductAssignment
from app.store_products.service import _publish_snapshot, create_group, delete_group, move_product, move_products, product_page, start_sync


def test_100000_products_snapshot_concurrent_groups_and_delete(tmp_path: Path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{(tmp_path / 'stress.db').as_posix()}",
        state_dir=tmp_path, admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40))
    db = Database(settings)
    db.initialize_local_schema()
    shop_id, other_shop = 'shop-stress', 'shop-other'
    count = 100_000
    with db.sessions.begin() as session:
        for start in range(0, count, 5000):
            session.execute(insert(StoreProduct), [dict(platform_shop_id=shop_id, product_id=f'{i:019}',
                state='on_sale', name='旧商品', visible=True, fetched_at=1) for i in range(start, start + 5000)])
        session.add(StoreProduct(platform_shop_id=other_shop, product_id=f'{0:019}',
                                 state='on_sale', name='另一家', visible=True, fetched_at=1))
    with db.sessions() as session:
        group_a = create_group(session, '模拟分组 A')['groupId']
        group_b = create_group(session, '模拟分组 B')['groupId']
        run = start_sync(session, EligibleShop(str(uuid4()), 'local', shop_id, ''), str(uuid4()))
        run_id = run.id
    with db.sessions.begin() as session:
        for start in range(0, count, 5000):
            session.execute(insert(StoreObservation), [dict(sync_id=run_id, state='on_sale',
                product_id=f'{i:019}', name='新商品', platform_data={
                    'product_id': f'{i:019}', 'stock_num': i % 100,
                    'skus': [{'sku_id': f'{i:019}', 'price': 29.5}], 'description': 'x' * 200,
                }) for i in range(start, start + 5000)])

    def publish():
        from app.store_products.models import StoreSync
        with db.sessions.begin() as session:
            _publish_snapshot(session, session.get(StoreSync, run_id))

    def assign(i):
        with db.sessions() as session:
            move_product(session, shop_id, f'{i:019}', group_a if i % 2 == 0 else group_b)

    with ThreadPoolExecutor(max_workers=5) as executor:
        jobs = [executor.submit(publish), *(executor.submit(assign, i) for i in range(120))]
        for job in jobs:
            job.result()

    with db.sessions() as session:
        batch_ids = [f'{i:019}' for i in range(1000, 2000)]
        assert move_products(session, shop_id, batch_ids, group_b) == 1000
        assert product_page(session, shop_id, None, group_b, 0, 20)['total'] == 1060
        assert move_products(session, shop_id, batch_ids, None) == 1000
        page = product_page(session, shop_id, 'on_sale', None, 99_980, 20)
        assert page['total'] == count and len(page['items']) == 20
        assert page['items'][-1]['productId'] == f'{count - 1:019}'
        assert all(row['name'] == '新商品' for row in page['items'])
        assert all(row['platformData']['product_id'] == row['productId'] for row in page['items'])
        assert all(row['platformData']['skus'][0]['sku_id'] == row['productId'] for row in page['items'])
        assignments = session.scalars(select(StoreProductAssignment).where(
            StoreProductAssignment.platform_shop_id == shop_id)).all()
        assert len(assignments) == 120
        assert all(row.group_id == (group_a if int(row.product_id) % 2 == 0 else group_b) for row in assignments)
        assert product_page(session, shop_id, None, group_a, 0, 100)['total'] == 60
        assert product_page(session, other_shop, None, None, 0, 20)['items'][0]['name'] == '另一家'
        with pytest.raises(DomainError) as error:
            delete_group(session, group_a)
        assert error.value.status == 409
        for i in range(0, 120, 2):
            move_product(session, shop_id, f'{i:019}', None)
        delete_group(session, group_a)
        assert product_page(session, shop_id, None, group_b, 0, 100)['total'] == 60
    db.engine.dispose()
