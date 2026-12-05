from dataclasses import replace
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.selection.candidate_context import source_category_for_candidate
from app.selection.execution import create_run, run_result
from app.selection.models import (Candidate, CandidateTerminal, READY_GROUP_ID, SelectionDispatch,
                                  SelectionItem, SelectionRun, SelectionWriteback, Strategy)
from app.selection.writeback import process_pending, process_writeback
from test_selection_execution import state
from test_sourcing import setup_app


def _rank_rows(session, run_id, ids):
    now = int(time.time())
    records = [{'product_info':{'id':pid,'rank':index+1,'leaf_category_id':'101'}} for index,pid in enumerate(ids)]
    session.add(SelectionDispatch(id=str(uuid4()), run_id=run_id, device_id=str(uuid4()), local_shop_id='local',
        platform_shop_id='123', operation='rank', request={'page_no':1,'begin_date':'2026-11-26','end_date':'2026-12-02'},
        state='processed', result={'data':{'data_result':records}}, created_at=now, updated_at=now))
    for index,pid in enumerate(ids):
        session.add(SelectionItem(id=str(uuid4()), run_id=run_id, product_id=pid, rank=index+1,
            rank_data=records[index], category_path=['行业','类目'], basic_state='not_requested', created_at=now))


def test_writeback_snapshots_counts_duplicates_and_terminal(state):
    database, settings, _, existing_id = state
    now = int(time.time())
    with database.sessions.begin() as session:
        old = session.get(SelectionRun, existing_id)
        strategy = session.get(Strategy, old.strategy_id)
        strategy.auto_writeback, strategy.target_group_id = True, READY_GROUP_ID
    settings = replace(settings, selection_auto_writeback_enabled=True)
    with database.sessions() as session:
        original = session.get(SelectionRun, existing_id)
        run_id = create_run(session, settings, original.strategy_id, str(uuid4()), 1)['runId']
    ids = ['1001','1002','1003']
    with database.sessions.begin() as session:
        run = session.get(SelectionRun,run_id)
        assert run.writeback_state == 'pending' and run.target_group_id == READY_GROUP_ID
        run.state = 'partial'
        _rank_rows(session,run_id,ids)
        session.add(Candidate(id=str(uuid4()), platform='douyin', product_id='1002', category_path=[],
            group_id=READY_GROUP_ID, source_status='pending', selected_at=now, updated_at=now))
        session.add(CandidateTerminal(platform='douyin',product_id='1003',reason='rejected',created_at=now))
    with database.sessions() as session:
        assert process_writeback(session,run_id)
        result = run_result(session,run_id)
        assert (result['writebackState'],result['written'],result['dup'],result['skippedTerminal'],result['failed']) == ('completed',1,1,1,0)
        row = session.scalar(select(Candidate).where(Candidate.product_id == '1001'))
        assert row.group_id == READY_GROUP_ID and row.selection_context['selectionRunId'] == run_id
        assert row.selection_context['actualDateRange'] == {'beginDate':'2026-11-26','endDate':'2026-12-02'}
        category = {'platform':'douyin', 'productId':'1001', 'leafCategoryId':'101',
                    'path':['行业','类目'], 'source':'douyin-selection'}
        assert row.selection_context['sourceCategory'] == category
        # A candidate stored before this change can recover provenance only from its exact selection link.
        row.selection_context = {'selectionRunId': run_id}
        assert source_category_for_candidate(session, row) == category
        item = session.scalar(select(SelectionItem).where(SelectionItem.run_id == run_id, SelectionItem.product_id == '1001'))
        item.rank_data = {'product_info':{'id':'1002', 'leaf_category_id':'999'}}
        assert source_category_for_candidate(session, row) is None
        assert session.scalar(select(Candidate).where(Candidate.product_id == '1003')) is None
        assert not process_writeback(session,run_id)
        assert len(session.scalars(select(SelectionWriteback).where(SelectionWriteback.run_id == run_id)).all()) == 3


def test_strategy_auto_writeback_defaults_off_and_group_scope(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        groups = client.get('/api/v1/groups',headers=admin).json()['groups']
        ready = next(x['groupId'] for x in groups if x['purpose']=='ready')
        source = next(x['groupId'] for x in groups if x['purpose']=='sourcing')
        token = client.post('/api/v1/tokens',headers=admin,json={'name':'组策略',
            'permissions':['group.read','strategy.read','strategy.write'], 'groupIds':[ready]}).json()['token']
        scoped = {'Authorization':'Bearer '+token}
        condition = {'platformShopId':'123','industryId':'7','categoryIds':['101']}
        body = {'name':'策略一','conditions':condition}
        created = client.post('/api/v1/strategies',headers=scoped,json=body)
        assert created.status_code == 201 and created.json()['autoWriteback'] is False
        assert created.json()['targetGroupId'] == ready
        assert client.post('/api/v1/strategies',headers=scoped,json={**body,'name':'越权','targetGroupId':source}).status_code == 404
        invalid = {**body,'name':'自然语言','autoWriteback':True,'conditions':{**condition,'aiCriteria':'看看是否优质'}}
        assert client.post('/api/v1/strategies',headers=scoped,json=invalid).status_code == 422
        assert len(client.get('/api/v1/strategies',headers=scoped).json()['items']) == 1
        assert client.get('/api/v1/strategies',headers=scoped,params={'targetGroupId':source}).status_code == 404


def test_group_deletion_protects_active_strategy_and_run_but_keeps_finished_history(tmp_path):
    app, admin, _ = setup_app(tmp_path)
    with TestClient(app) as client:
        groups = client.get('/api/v1/groups',headers=admin).json()['groups']
        ready = next(x['groupId'] for x in groups if x['purpose']=='ready')
        group = client.post('/api/v1/groups',headers=admin,json={'name':'临时分组','purpose':'custom'}).json()['groupId']
        conditions = {'platformShopId':'123','industryId':'7','categoryIds':['101']}
        strategy = client.post('/api/v1/strategies',headers=admin,json={
            'name':'临时策略','conditions':conditions,'targetGroupId':group,'autoWriteback':True}).json()
        blocked = client.delete('/api/v1/groups/'+group,headers=admin)
        assert blocked.status_code == 409 and '策略' in blocked.text
        updated = client.put('/api/v1/strategies/'+strategy['strategyId'],headers=admin,json={
            'name':'临时策略','conditions':conditions,'targetGroupId':ready,'autoWriteback':True,
            'expectedVersion':strategy['version']})
        assert updated.status_code == 200
        run_id = str(uuid4())
        with app.state.database.sessions.begin() as session:
            session.add(SelectionRun(id=run_id,submission_key=str(uuid4()),strategy_id=strategy['strategyId'],
                strategy_version=1,conditions=conditions,target_group_id=group,writeback_state='pending',
                state='queued',created_at=1,updated_at=1))
        blocked = client.delete('/api/v1/groups/'+group,headers=admin)
        assert blocked.status_code == 409 and '任务' in blocked.text
        with app.state.database.sessions.begin() as session:
            run = session.get(SelectionRun,run_id)
            run.state,run.writeback_state = 'succeeded','completed'
        assert client.delete('/api/v1/groups/'+group,headers=admin).status_code == 204
        with app.state.database.sessions() as session:
            assert session.get(SelectionRun,run_id).target_group_id == group
