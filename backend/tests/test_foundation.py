import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from app.config import Settings
from app.main import create_app
from app.selection.models import CollectionSubmission


@pytest.fixture
def context(tmp_path):
    admin = secrets.token_urlsafe(40)
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'operations.db').as_posix()}",
        state_dir=tmp_path,
        admin_token=admin,
        recovery_key=secrets.token_urlsafe(40),
        local_schema=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app, {"Authorization": f"Bearer {admin}"}, settings


def groups(client, headers):
    response = client.get("/api/v1/groups", headers=headers)
    assert response.status_code == 200
    return {item["purpose"]: item["groupId"] for item in response.json()["groups"]}


def test_token_is_recoverable_scoped_and_revocable(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    created = client.post("/api/v1/tokens", headers=admin, json={
        "name": "AI", "permissions": ["group.read", "candidate.read"],
        "groupIds": [ids["sourcing"]], "recoverable": True,
    })
    assert created.status_code == 201
    token, record = created.json()["token"], created.json()["record"]
    assert created.headers["cache-control"] == "no-store"
    assert client.post(f"/api/v1/tokens/{record['id']}/reveal", headers=admin).json()["token"] == token
    scoped = {"Authorization": f"Bearer {token}"}
    assert list(groups(client, scoped)) == ["sourcing"]
    assert client.post("/api/v1/groups", headers=scoped, json={"name": "新分组"}).status_code == 403
    assert client.get("/api/v1/strategies", headers=scoped).status_code == 403
    assert client.delete(f"/api/v1/tokens/{record['id']}", headers=admin).status_code == 204
    assert client.get("/api/v1/groups", headers=scoped).status_code == 401


def test_candidate_requires_source_confirmation_before_ready(context):
    client, _app, headers, _settings = context
    ids = groups(client, headers)
    body = {"productId": "1000000000000000001", "categoryPath": ["家居日用", "厨房工具"],
            "groupId": ids["sourcing"]}
    assert client.post("/api/v1/candidates", headers=headers, json={**body, "productId": 123}).status_code == 422
    response = client.post("/api/v1/candidates", headers=headers, json=body)
    assert response.status_code == 201
    candidate = response.json()
    candidate_id = candidate["candidateId"]
    assert candidate["productId"] == body["productId"]
    assert client.post("/api/v1/candidates", headers=headers, json=body).status_code == 409
    assert client.patch(f"/api/v1/candidates/{candidate_id}/group", headers=headers,
                        json={"groupId": ids["ready"]}).status_code == 409
    assert client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                        json={"status": "approved"}).status_code == 422
    assert client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                        json={"status": "approved", "reference": "supplier-item-1"}).status_code == 200
    moved = client.patch(f"/api/v1/candidates/{candidate_id}/group", headers=headers,
                         json={"groupId": ids["ready"]})
    assert moved.status_code == 200 and moved.json()["groupId"] == ids["ready"]
    assert client.patch(f"/api/v1/candidates/{candidate_id}/source", headers=headers,
                        json={"status": "rejected"}).status_code == 409
    assert client.delete(f"/api/v1/groups/{ids['ready']}", headers=headers).status_code == 409


def test_group_scope_is_enforced_on_reads_and_moves(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    candidate = client.post("/api/v1/candidates", headers=admin, json={
        "productId": "12345", "categoryPath": ["家居"], "groupId": ids["sourcing"]
    }).json()
    token = client.post("/api/v1/tokens", headers=admin, json={
        "name": "只读待采集", "permissions": ["group.read", "candidate.read", "candidate.move"],
        "groupIds": [ids["ready"]],
    }).json()["token"]
    scoped = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/candidates", headers=scoped).json()["items"] == []
    assert client.get(f"/api/v1/candidates/{candidate['candidateId']}", headers=scoped).status_code == 404
    assert client.patch(f"/api/v1/candidates/{candidate['candidateId']}/group", headers=scoped,
                        json={"groupId": ids["ready"]}).status_code == 404


def test_candidate_deletion_is_scoped_and_updates_group_counts(context):
    client, _app, admin, _settings = context
    ids = groups(client, admin)
    body = {"productId": "111222333", "categoryPath": ["家居"], "groupId": ids["sourcing"]}
    candidate = client.post('/api/v1/candidates', headers=admin, json=body).json()
    candidate_id = candidate['candidateId']
    create_token = lambda permissions, group: client.post('/api/v1/tokens', headers=admin, json={
        'name': '限定', 'permissions': permissions, 'groupIds': [group]}).json()['token']
    no_delete = {'Authorization': 'Bearer ' + create_token(['candidate.read'], ids['sourcing'])}
    wrong_group = {'Authorization': 'Bearer ' + create_token(['candidate.delete'], ids['ready'])}
    allowed = {'Authorization': 'Bearer ' + create_token(['candidate.delete'], ids['sourcing'])}
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=no_delete).status_code == 403
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=wrong_group).status_code == 404
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=allowed).status_code == 204
    assert client.get(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 404
    assert client.get('/api/v1/candidates', headers=admin).json()['total'] == 0
    assert next(g for g in client.get('/api/v1/groups', headers=admin).json()['groups']
                if g['groupId'] == ids['sourcing'])['productCount'] == 0
    assert client.post('/api/v1/candidates', headers=admin, json=body).status_code == 201


def test_deletion_preserves_external_collection_and_blocks_unfinished_handoffs(context):
    client, app, admin, _settings = context
    source = groups(client, admin)['sourcing']
    candidate = client.post('/api/v1/candidates', headers=admin, json={
        'productId': '111222444', 'categoryPath': [], 'groupId': source}).json()
    candidate_id = candidate['candidateId']
    submission_id = str(uuid4())
    with app.state.database.sessions.begin() as session:
        session.add(CollectionSubmission(id=submission_id, candidate_id=candidate_id,
            collector_task_id=uuid4().hex, state='running', item_status='collecting',
            created_at=1, updated_at=1))
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 409
    with app.state.database.sessions.begin() as session:
        submission = session.get(CollectionSubmission, submission_id)
        submission.state, submission.item_status = 'completed', 'uncertain'
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 409
    with app.state.database.sessions.begin() as session:
        submission = session.get(CollectionSubmission, submission_id)
        submission.item_status, submission.product_library_id = 'saved', 'library-product'
    assert client.delete(f'/api/v1/candidates/{candidate_id}', headers=admin).status_code == 204
    with app.state.database.sessions() as session:
        assert session.scalar(select(CollectionSubmission).where(CollectionSubmission.id == submission_id)) is None


def test_strategy_versions_and_unavailable_execution(context):
    client, _app, headers, _settings = context
    conditions = {"industryId": "100", "categoryIds": ["200"], "period": "7d",
                  "rankFrom": 1, "rankTo": 10}
    create = client.post("/api/v1/strategies", headers=headers, json={"name": "选品", "conditions": conditions})
    assert create.status_code == 201
    strategy = create.json()
    bad = {**conditions, "priceMode": "custom", "priceAbove": "100", "priceBelow": "20"}
    assert client.post("/api/v1/strategies", headers=headers, json={"name": "其他", "conditions": bad}).status_code == 422
    update = {"name": "选品", "conditions": conditions, "enabled": True, "expectedVersion": 1}
    assert client.put(f"/api/v1/strategies/{strategy['strategyId']}", headers=headers, json=update).json()["version"] == 2
    assert client.put(f"/api/v1/strategies/{strategy['strategyId']}", headers=headers, json=update).status_code == 409
    assert client.post(f"/api/v1/strategies/{strategy['strategyId']}/runs", headers=headers,
                       json={'submissionKey': str(uuid4()), 'expectedVersion': 2}).status_code == 503
    assert client.get("/api/v1/capabilities", headers=headers).json()["selectionExecution"] is False


def test_candidate_survives_restart(context):
    client, app, headers, settings = context
    source = groups(client, headers)["sourcing"]
    created = client.post("/api/v1/candidates", headers=headers, json={
        "productId": "987654321", "categoryPath": ["餐厨"], "groupId": source
    })
    assert created.status_code == 201
    with TestClient(create_app(settings)) as restarted:
        response = restarted.get("/api/v1/candidates?today=true", headers=headers)
        assert response.status_code == 200
        assert response.json()["items"][0]["productId"] == "987654321"


def test_initial_migration_creates_schema_and_groups(tmp_path):
    backend = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["OPS_STATE_DIR"] = str(tmp_path)
    env["OPS_DATABASE_URL"] = f"sqlite+pysqlite:///{(tmp_path / 'migrated.db').as_posix()}"
    env["PYTHONPATH"] = str(backend)
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=backend,
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, "initial migration failed"
    engine = create_engine(env["OPS_DATABASE_URL"])
    assert {"ops_groups", "ops_candidates", "ops_strategies", "alembic_version"} <= set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        assert set(connection.execute(text("SELECT purpose FROM ops_groups")).scalars()) == {"sourcing", "ready"}
    engine.dispose()
