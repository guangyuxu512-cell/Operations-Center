import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from app.config import Settings
from app.selection.center_client import CenterClient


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
