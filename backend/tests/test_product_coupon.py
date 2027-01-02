from uuid import uuid4

import pytest
from sqlalchemy import select

from app.marketing.ledger import reconcile
from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.task_ledger import Task
from test_foundation import context
from test_marketing_gift_create import auth, prepared
from test_marketing_ledger import enable

BASE = '/api/v1/marketing'
DIRECT = '/internal/worker/v1/direct/'
TERMS = dict(name='测试商品券', kind='discount', discountTenths=95, claimStart=100, claimEnd=200,
             useStart=110, useEnd=230, totalAmount=10, maxApplyTimes=1)
IDS = ['10000001', '10000002']


def setup(context, monkeypatch, version='0.6.0-mac.14', skill='3.3.0'):
    client, app, admin, device, body = prepared(context, monkeypatch, skill=skill, version=version)
    body.pop('giftProducts')
    body.pop('title')
    body.update(promotionType='product_coupon', coupon=TERMS, productIds=IDS)
    return client, app, admin, device, body


@pytest.mark.parametrize('version,skill', [('0.6.0-dev.130', '3.3.0'), ('0.6.0-mac.13', '3.3.0'),
                                            ('0.6.0-mac.14', '3.2.0')])
def test_old_host_or_skill_is_not_advertised(context, monkeypatch, version, skill):
    client, app, admin, device, body = setup(context, monkeypatch, version, skill)
    assert not client.get(BASE+'/shops', headers=admin).json()['shops'][0]['productCouponAvailable']
    assert client.post(BASE+'/runs', headers=admin, json=body).status_code == 409
    with app.state.database.sessions() as db:
        assert db.scalar(select(RpaTask)) is None


@pytest.mark.parametrize('kind,change', [('discount', {}), ('threshold', dict(thresholdFen=3000, creditFen=300)),
                                          ('instant', dict(creditFen=100))])
def test_creation_round_trip_replay_and_ledger(context, monkeypatch, tmp_path, kind, change):
    client, app, admin, device, body = setup(context, monkeypatch)
    enable(app, tmp_path)
    if change:
        body['coupon'] = dict(TERMS, kind=kind, discountTenths=None, **change)
    assert client.get(BASE+'/shops', headers=admin).json()['shops'][0]['productCouponAvailable']
    run = client.post(BASE+'/runs', headers=admin, json=body)
    assert run.status_code == 202, run.text
    assert client.post(BASE+'/runs', headers=admin, json=body).json()['runId'] == run.json()['runId']
    headers = auth(device)
    assert client.post(DIRECT+'claim', headers=headers).status_code == 204
    headers['X-Operations-Product-Coupon'] = '1'
    claim = client.post(DIRECT+'claim', headers=headers)
    assert claim.status_code == 200 and claim.headers['X-Operations-Product-Coupon'] == '1'
    task = claim.json()
    assert task['input']['coupon']['kind'] == kind
    receipt = dict(status='success', result=dict(kind='douyin.marketing', operation='create', platform_shop_id='123',
        data=dict(activity_id='777', requested_product_ids=IDS, added_product_ids=IDS, already_product_ids=[],
                  preserved_originals=True, before_count=0, after_count=2, coupon=task['input']['coupon'])))
    delivery = {'Authorization': headers['Authorization'], 'X-Device-ID': device, 'X-Operations-Attempt': '1'}
    for _ in range(2):
        reply = client.post(DIRECT + task['task_id'] + '/result', headers=delivery, json=receipt)
        assert reply.status_code == 200, reply.text
        reconcile(app.state.database, app.state.settings, {})
    with app.state.database.sessions() as db:
        assert db.scalars(select(MarketingRun)).one().state == 'succeeded'
        assert db.scalars(select(RpaTask)).one().state == 'done'
        assert sorted((t.object_id, t.state) for t in db.scalars(select(Task))) == [(p,'completed') for p in IDS]


def test_coupon_add_and_list_do_not_allow_cross_type_rules(context, monkeypatch):
    client, _, admin, _, body = setup(context, monkeypatch)
    for change in (dict(operation='add', activityId='12'), dict(operation='list'), dict(operation='remove'),
                   dict(coupon=dict(TERMS, creditFen=100)), dict(productIds=IDS * 2)):
        assert client.post(BASE+'/runs', headers=admin, json=dict(body, **change)).status_code == 422
    body.pop('coupon')
    body.update(operation='add', activityId='12', requestKey=str(uuid4()))
    assert client.post(BASE+'/runs', headers=admin, json=body).status_code == 202
