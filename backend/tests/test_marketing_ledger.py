from dataclasses import replace
import json
import time
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.ledger_rules import Policy, PROMOTION_SOURCE
from app.marketing.delivery import apply_marketing_result
from app.marketing.ledger import reconcile
from app.marketing.models import MarketingRun
from app.rpa_queue.models import RpaTask
from app.selection.worker_delivery import Terminal
from app.sourcing.ledger_logs import install
from app.task_ledger import Task
from test_foundation import context
from test_marketing_api import prepared
from test_marketing_queue import add_run


def enable(app, root, since=1):
    path = root/'observer.json'
    group = str(uuid4())
    path.write_text(json.dumps({
        'marketing':[dict(shopId=s,groupId=group,since=since) for s in ['123','124']],
        'grants':[dict(principal='master',kind='promotion',source=PROMOTION_SOURCE,
                       groups=[group],shops=['123','124','125'])]
    }))
    app.state.settings = replace(app.state.settings, shared_ledger=True, ledger_policy_file=path)
    return group


def test_original_api_receipt_restart_loss_and_no_manual_duplicates(context, tmp_path, monkeypatch):
    client, app, admin, device, body = prepared(context, monkeypatch)
    db = app.state.database
    group = enable(app, tmp_path)
    logs = []
    class Agent:
        def record(self, category, action, **data):
            logs.append((category,action,data))
    install(db.sessions, Agent())
    body['productIds'] = ['10000001', '10000002']
    for _ in range(2):
        assert client.post('/api/v1/marketing/runs', headers=admin, json=body).is_success
    with db.sessions.begin() as session:
        run = session.scalars(select(MarketingRun)).one()
        execution = session.scalars(select(RpaTask)).one()
        assert run.state == 'queued'
        session.execute(text("CREATE TRIGGER denied BEFORE INSERT ON ops_task_ledger BEGIN SELECT RAISE(ABORT,'down'); END"))
    def poll():
        reconcile(db, app.state.settings, {})
    poll()
    poll()
    assert not logs
    with db.sessions.begin() as session:
        assert session.scalar(select(Task)) is None
        session.execute(text("DROP TRIGGER denied"))
    poll()
    poll()
    assert len(logs) == 2
    assert all(row[2]['task_id'] == execution.id for row in logs)
    with db.sessions.begin() as session:
        old = {t.object_id: t.id for t in session.scalars(select(Task)) if t.state == 'pending'}
        assert len(old) == 2
        assert session.get(RpaTask, execution.id).attempt == 0
        terminal = Terminal(status='success',result=dict(kind='douyin.marketing',
            operation='add',platform_shop_id='123',data=dict(activity_id='456',
                requested_product_ids=body['productIds'], added_product_ids=['10000001'],
                already_product_ids=['10000002'],before_count=2, after_count=3, preserved_originals=True)))
        apply_marketing_result(session,UUID(device),dict(correlation_id=run.id,local_shop_id='local-a',
            platform_shop_id='123',operation='add'),terminal)
    poll()
    poll()
    with db.sessions() as session:
        rows = session.scalars(select(Task)).all()
        assert len(rows) == 2 and len(logs) == 6
        assert {m['ledger_task_id'] for _, action, m in logs if action == 'task.change'
                and m['area'] == 'ledger' and m['operation'] == 'ledger.observe'} == {t.id for t in rows}
        assert all(t.id == old[t.object_id] and t.state == 'completed' and t.closed_at for t in rows)
        assert {t.object_id:t.result_type for t in rows} == {'10000001':'executed','10000002':'reused'}
    assert client.post('/api/v1/task-ledger/register', headers=admin, json=dict(
        kind='promotion',source=PROMOTION_SOURCE, shopId='123', objectId='10000001', goal='verified',
        eventId=uuid4().hex,attemptId=str(uuid4()),groupId=group,observedAt=int(time.time()))).status_code == 409
    read = client.get('/api/v1/task-ledger', headers=admin, params={'kind':'promotion'})
    assert read.status_code == 200 and len(read.json()['items']) == 2


def test_shop_and_time_fence_unknown_then_verified_ignores_lists(context, tmp_path):
    _, app, _, _ = context
    db = app.state.database
    def poll():
        reconcile(db, app.state.settings, {})
    with db.sessions.begin() as s:
        for shop,operation,stamp in [('123','add',2),('124','add',2),('125','add',2),
                                     ('123','list',2),('124','add',1)]:
            rid, _ = add_run(s,device=str(uuid4()),shop=shop,activity=str(uuid4().int),operation=operation)
            r=s.get(MarketingRun,rid)
            r.request={'giftProducts':[{'productId':'90000001','amountYuan':6}], 'promotionType':'newcomer_gift'}
            r.state,r.created_at,r.updated_at = 'unknown' if shop=='123' else 'running',stamp,stamp
    poll()
    with db.sessions() as s:
        assert not s.scalar(select(Task))
    enable(app,tmp_path,since=2)
    poll()
    with db.sessions.begin() as s:
        assert {t.shop_id:t.state for t in s.scalars(select(Task))} == {'123':'review','124':'running'}
        for run in s.scalars(select(MarketingRun).where(MarketingRun.created_at==2, MarketingRun.operation=='add')):
            run.state,run.updated_at='resolved',3
            run.result={'acknowledged':True,'observedState':'applied' if run.platform_shop_id=='123' else 'other'}
    poll()
    with db.sessions() as s:
        assert {t.shop_id:(t.state,t.result_type) for t in s.scalars(select(Task))} == {
            '123':('completed','business'),'124':('review',None)}
        assert not s.scalar(select(RpaTask).where(RpaTask.attempt>0))


def test_duplicate_shop_policy_is_rejected():
    scope=dict(shopId='123',groupId=str(uuid4()),since=1)
    with pytest.raises(ValueError):
        Policy(marketing=[scope,scope])
