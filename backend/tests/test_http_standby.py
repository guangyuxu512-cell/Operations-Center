"""Exercise the short-lived HTTP replica with normal business settings."""
import asyncio
from dataclasses import replace

from fastapi.testclient import TestClient

from app import main
from app.config import Settings
from test_jiancent_auto_pool import POOL, SHOPS, report, setup
from test_jiancent import site  # noqa: F401


def test_standby_shares_api_without_starting_another_dispatcher(tmp_path, monkeypatch):
    calls = []
    cancelled = []

    async def background(app):
        calls.append(asyncio.current_task().get_name())
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(asyncio.current_task().get_name())

    for job in ('run_forever', 'run_selection_schedules', 'store_product_dispatcher',
                'reconcile_direct_workers', 'sync_collection_forever', 'report_forever', 'monitor_ledger'):
        monkeypatch.setattr(main, job, background)
    config = Settings(database_url=f"sqlite:///{tmp_path / 'standby.sqlite'}", state_dir=tmp_path,
                      admin_token=None, recovery_key=None, local_schema=True,
                      selection_enabled=True, local_schedule_enabled=True,
                      center_origin='https://example.invalid', public_origin='https://example.invalid',
                      center_token='synthetic', reporting_enabled=True, shared_ledger=True,
                      collector_enabled=True, collector_submit_token='synthetic', direct_rpa_enabled=True)
    monkeypatch.delenv('OPS_HTTP_ONLY', raising=False)
    with TestClient(main.create_app(config)) as primary:
        assert primary.get('/health').status_code == 200
        assert len(set(calls)) == len(calls) == 7
        monkeypatch.setenv('OPS_HTTP_ONLY', '1')
        standby = main.create_app(replace(config, local_schema=False))
        with TestClient(standby) as replica:
            assert replica.get('/health').status_code == 200
            assert standby.state.settings.shared_ledger and standby.state.settings.selection_enabled
            assert standby.state.settings.direct_rpa_enabled
            assert len(calls) == 7
        assert cancelled == []
    assert sorted(cancelled) == sorted(calls)
    monkeypatch.delenv('OPS_HTTP_ONLY')
    with TestClient(main.create_app(config)) as promoted:
        assert promoted.get('/health').status_code == 200
        assert len(calls) == 14
    assert sorted(cancelled) == sorted(calls)


def test_http_only_preserves_authenticated_pool_and_rejects_old_reports(monkeypatch, request):
    monkeypatch.setenv('OPS_HTTP_ONLY', '1')
    client, _, admin, worker, _, _ = setup(request.getfixturevalue('site'))
    for seq in (1, 2):
        assert report(client, worker, seq, SHOPS).status_code == 200
        assert client.get(POOL, headers=admin).json()['readyCount'] == len(SHOPS)
    assert report(client, worker, 1, []).status_code == 409
    assert client.get(POOL, headers=admin).json()['readyCount'] == len(SHOPS)
