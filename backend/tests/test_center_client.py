import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from app.config import Settings, settings_from_environment
from app.selection.center_client import CenterClient


def test_native_only_device_configuration_requires_unique_valid_ids(monkeypatch):
    first, second = str(uuid4()), str(uuid4())
    monkeypatch.setenv('OPS_NATIVE_WORKSTATION_ONLY_DEVICES', f'{first},{second}')
    assert settings_from_environment().native_workstation_only_devices == (first, second)
    for invalid in ('not-a-uuid', first + ',', first + ',' + first):
        monkeypatch.setenv('OPS_NATIVE_WORKSTATION_ONLY_DEVICES', invalid)
        with pytest.raises(ValueError, match='invalid native workstation device list'):
            settings_from_environment()


def test_only_online_capable_workers_with_stored_non_expired_shops_are_selected(tmp_path):
    device_id = str(uuid4())
    seen = []
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
                        center_origin='https://central.test', center_token='synthetic-center-token')

    def central(request):
        seen.append(request.url.path)
        assert request.headers['authorization'] == 'Bearer synthetic-center-token'
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.9', 'connection_status': 'online',
                                   'last_seen_at': datetime.now(UTC).isoformat()}}], 'total': 1})
        if request.url.path.endswith('/skill-capabilities'):
            return httpx.Response(200, json=[{'skill_id': 'douyin.compass_selection', 'runtime': 'python',
                                             'classification': 'business'}])
        return httpx.Response(200, json={'available': True, 'shops': [
            {'local_shop_id': 'a', 'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin', 'session_status': 'valid', 'compass_session_verified': True},
            {'local_shop_id': 'b', 'platform_shop_id': '22', 'shop_name': 'B', 'platform': 'douyin', 'session_status': 'unknown', 'compass_session_verified': True},
            {'local_shop_id': 'c', 'platform_shop_id': '33', 'shop_name': 'C', 'platform': 'douyin', 'session_status': 'invalid', 'compass_session_verified': True},
            {'local_shop_id': 'd', 'platform_shop_id': '44', 'shop_name': 'D', 'platform': 'douyin', 'session_status': 'reauthorization_required', 'compass_session_verified': True},
            {'local_shop_id': 'e', 'platform_shop_id': '55', 'shop_name': 'E', 'platform': 'douyin', 'session_status': 'valid', 'compass_session_verified': False},
            {'local_shop_id': 'f', 'platform_shop_id': '66', 'shop_name': 'F', 'platform': 'douyin', 'session_status': 'valid'},
        ]})
    client = CenterClient(settings, transport=httpx.MockTransport(central))
    shops = asyncio.run(client.available_shops())
    assert [shop.local_shop_id for shop in shops] == ['a', 'b']
    assert len(seen) == 3
    mapped = asyncio.run(client.mapped_shops())
    assert len(mapped) == 6
    assert next(shop for shop in mapped if shop.local_shop_id == 'e').reason == 'COMPASS_UNVERIFIED'
    assert next(shop for shop in mapped if shop.local_shop_id == 'c').reason == 'SESSION_UNAVAILABLE'
    assert len(seen) == 6


def test_mapped_shops_show_unverified_and_deduplicate_available_devices(tmp_path, monkeypatch):
    from app.selection import execution
    from app.selection.center_client import MappedShop
    from app.config import Settings
    class FakeCenter:
        def __init__(self, *_args, **_kwargs): pass
        async def mapped_shops(self):
            return [MappedShop('device-1', 'one', 'same', '同一家店', False, 'WORKER_OFFLINE'),
                    MappedShop('device-2', 'two', 'same', '同一家店', True, None),
                    MappedShop('device-2', 'three', 'other', '另一家店', False, 'COMPASS_UNVERIFIED')]
    monkeypatch.setattr(execution, 'CenterClient', FakeCenter)
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
                        selection_enabled=True)
    result = asyncio.run(execution.selection_shops(settings))['shops']
    assert len(result) == 2
    assert next(row for row in result if row['platformShopId'] == 'same')['available'] is True
    assert next(row for row in result if row['platformShopId'] == 'other')['reason'] == 'COMPASS_UNVERIFIED'
    assert all('device_id' not in row and 'local_shop_id' not in row for row in result)


def test_native_workstation_is_preferred_only_for_an_actually_reported_capability(tmp_path):
    device_id = str(uuid4())
    requests = []
    now = datetime.now(UTC).isoformat()
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
        center_origin='https://central.test', center_token='synthetic-center-token', direct_rpa_enabled=True,
        native_workstation_operations_enabled=True)

    def center(request):
        requests.append((request.url.path, dict(request.url.params)))
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.31', 'connection_status': 'online', 'last_seen_at': now},
                'workstation_runtime': {'app_version': '0.6.0-dev.110', 'connection_status': 'online',
                                        'last_seen_at': now}}], 'total': 1})
        native = request.url.params.get('executor_kind') == 'workstation'
        if request.url.path.endswith('/skill-capabilities'):
            return httpx.Response(200, json=[{'skill_id': 'douyin.merchant_products',
                'runtime': 'rpa' if native else 'python', 'version': '1.1.0', 'classification': 'business'}])
        return httpx.Response(200, json={'available': True, 'shops': [
            {'local_shop_id': 'a', 'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin',
             'session_status': 'valid', 'compass_session_verified': True}]})
    client = CenterClient(settings, transport=httpx.MockTransport(center))
    mapped = asyncio.run(client.mapped_shops(skill_id='douyin.merchant_products', require_compass=False))
    assert len(mapped) == 1
    assert mapped[0].executor_kind == 'workstation' and mapped[0].worker_version == ''
    assert mapped[0].workstation_version == '0.6.0-dev.110' and mapped[0].full_product_data
    assert requests[0][1]['include_workstation'] == 'true'
    assert any(query.get('executor_kind') == 'workstation' for _, query in requests)


def test_native_workstation_without_capability_or_valid_inventory_falls_back_to_existing_worker(tmp_path):
    device_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
        center_origin='https://central.test', center_token='synthetic-center-token', direct_rpa_enabled=True,
        native_workstation_operations_enabled=True)

    def center(request):
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.31', 'connection_status': 'online', 'last_seen_at': now},
                'workstation_runtime': {'app_version': '0.6.0-dev.110', 'connection_status': 'online',
                                        'last_seen_at': now}}], 'total': 1})
        native = request.url.params.get('executor_kind') == 'workstation'
        if request.url.path.endswith('/skill-capabilities'):
            return httpx.Response(200, json=[] if native else [{'skill_id': 'douyin.compass_selection',
                'runtime': 'python', 'version': '1.1.0', 'classification': 'business'}])
        return httpx.Response(200, json={'available': True, 'shops': [
            {'local_shop_id': 'a', 'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin',
             'session_status': 'valid', 'compass_session_verified': True}]})
    mapped = asyncio.run(CenterClient(settings, transport=httpx.MockTransport(center)).mapped_shops())
    assert len(mapped) == 1 and mapped[0].available
    assert mapped[0].executor_kind == 'worker' and mapped[0].worker_version == '0.5.31'


def test_cut_over_device_does_not_fall_back_to_old_worker_when_workstation_offline(tmp_path):
    device_id = str(uuid4())
    now = datetime.now(UTC).isoformat()
    requests = []
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
        center_origin='https://central.test', center_token='synthetic-center-token', direct_rpa_enabled=True,
        native_workstation_operations_enabled=True, native_workstation_only_devices=(device_id,))
    def center(request):
        requests.append(request)
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': {'worker_version': '0.5.31', 'connection_status': 'online', 'last_seen_at': now},
                'workstation_runtime': {'app_version': '0.6.0-dev.111', 'connection_status': 'offline',
                                        'last_seen_at': now}}], 'total': 1})
        assert request.url.params.get('executor_kind') == 'workstation'
        return httpx.Response(200, json={'available': False, 'shops': [{'local_shop_id': 'a',
            'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin', 'session_status': 'unknown'}]})
    shops = asyncio.run(CenterClient(settings, transport=httpx.MockTransport(center)).mapped_shops())
    assert len(shops) == 1 and shops[0].executor_kind == 'workstation' and not shops[0].available
    assert shops[0].reason == 'WORKER_OFFLINE'
    assert len(requests) == 2


@pytest.mark.parametrize('age', [91, -30])
def test_stale_or_future_workstation_heartbeat_cannot_be_used_for_scheduling(tmp_path, age):
    device_id = str(uuid4())
    when = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
        center_origin='https://central.test', center_token='synthetic-center-token', direct_rpa_enabled=True,
        native_workstation_operations_enabled=True)
    def center(request):
        if request.url.path == '/api/v1/devices':
            return httpx.Response(200, json={'items': [{'device_id': device_id, 'enabled': True,
                'worker_runtime': None, 'workstation_runtime': {'app_version': '0.6.0-dev.111',
                    'connection_status': 'online', 'last_seen_at': when}}], 'total': 1})
        assert request.url.path.endswith('/local-shops')
        return httpx.Response(200, json={'available': False, 'shops': [{'local_shop_id': 'a',
            'platform_shop_id': '11', 'shop_name': 'A', 'platform': 'douyin', 'session_status': 'unknown'}]})
    shops = asyncio.run(CenterClient(settings, transport=httpx.MockTransport(center)).mapped_shops())
    assert len(shops) == 1 and not shops[0].available and shops[0].reason == 'WORKER_OFFLINE'


def test_marketing_does_not_query_retired_workstation_inventory(tmp_path):
    settings = Settings(database_url='sqlite://', state_dir=tmp_path, admin_token=None, recovery_key=None,
        center_origin='https://central.test', center_token='synthetic-center-token', direct_rpa_enabled=True,
        native_workstation_operations_enabled=True)
    def center(request):
        assert request.url.path == '/api/v1/devices'
        return httpx.Response(200, json={'items': [{'device_id': str(uuid4()), 'enabled': False,
            'workstation_runtime': {'app_version': '0.6.0-dev.130', 'connection_status': 'offline'}}]})
    client = CenterClient(settings, transport=httpx.MockTransport(center))
    assert asyncio.run(client.mapped_shops(skill_id='douyin.marketing', require_compass=False)) == []
