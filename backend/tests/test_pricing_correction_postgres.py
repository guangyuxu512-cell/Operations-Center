"""The candidate lock serializes real PostgreSQL corrections and replays."""
import secrets
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.selection.models import Group
from test_pricing_correction import library, transferred
from test_sourcing_postgres import sourcing_database_url  # noqa: F401


@pytest.mark.parametrize('same_request', [False, True])
def test_concurrent_corrections_and_idempotent_replay(tmp_path, sourcing_database_url, same_request):
    token = tmp_path / 'pdc-read.token'
    token.write_text('synthetic-pdc-token', encoding='utf-8')
    token.chmod(0o600)
    settings = Settings(legacy_candidate_pricing=True, database_url=sourcing_database_url, state_dir=tmp_path,
        admin_token=secrets.token_urlsafe(40), recovery_key=secrets.token_urlsafe(40),
        product_library_origin='https://pdc.example.test', product_library_token_file=token)
    app = create_app(settings)
    admin = {'Authorization':'Bearer '+settings.admin_token}
    with TestClient(app) as client:
        with app.state.database.sessions.begin() as session:
            session.add(Group(id=str(uuid4()), name='找货源', name_key='找货源', purpose='sourcing', created_at=1))
        _candidate, base, code, body = transferred(client, admin)
        app.state.product_library_transport, _calls = library(code)
        other = deepcopy(body)
        if not same_request:
            other['requestId'] = str(uuid4())
            other['skus'][0]['shipping'] = '4.00'
        barrier = Barrier(2)
        def send(value):
            barrier.wait()
            return client.post(base+'/pricing-correction', headers=admin, json=value)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(send, [body, other]))
        assert sorted(result.status_code for result in responses) == ([200, 200] if same_request else [200, 409])
        if same_request:
            assert sorted(result.json()['replayed'] for result in responses) == [False, True]
        assert client.get(base+'/pricing-plan', headers=admin).json()['version'] == 2
