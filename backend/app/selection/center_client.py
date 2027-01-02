"""Use the existing scoped center APIs; never send shop sessions to center."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import re
from uuid import UUID

import httpx

from app.config import Settings
from app.selection.worker_delivery import _safe_origin


SKILL_ID = 'douyin.compass_selection'


class CenterError(Exception):
    def __init__(self, code: str, retryable: bool):
        self.code, self.retryable = code, retryable
        super().__init__(code)


@dataclass(frozen=True)
class EligibleShop:
    device_id: str
    local_shop_id: str
    platform_shop_id: str
    shop_name: str
    compass_current: bool = field(default=False, kw_only=True, compare=False)


@dataclass(frozen=True)
class MappedShop(EligibleShop):
    available: bool
    reason: str | None
    device_name: str = ''
    worker_version: str = ''
    skill_version: str = ''
    executor_kind: str = 'worker'
    workstation_version: str = ''

    @property
    def full_product_data(self) -> bool:
        if self.executor_kind == 'workstation':
            return _supported_worker(self.skill_version, (1, 1, 0))
        return (_supported_worker(self.worker_version, (0, 5, 21))
                and _supported_worker(self.skill_version, (1, 1, 0)))


def _supported_worker(value: str, minimum=(0, 5, 9)) -> bool:
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:[-+].*)?', value or '')
    return bool(match and tuple(map(int, match.groups())) >= minimum)


class CenterClient:
    def __init__(self, settings: Settings, *, transport=None):
        self.settings = settings
        self.transport = transport

    def _headers(self):
        token = self.settings.center_token
        if not token or len(token) > 4096 or any(char in token for char in '\r\n\0'):
            raise CenterError('CENTER_CREDENTIAL_UNCONFIGURED', False)
        headers = {'Authorization': 'Bearer ' + token}
        if self.settings.center_team_id:
            try:
                headers['X-Team-ID'] = str(UUID(self.settings.center_team_id))
            except ValueError:
                raise CenterError('CENTER_TEAM_INVALID', False) from None
        return headers

    async def _request(self, method: str, path: str, *, body=None, query=None):
        try:
            origin = _safe_origin(self.settings.center_origin)
            async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False,
                                         transport=self.transport) as client:
                response = await client.request(method, origin + path, headers=self._headers(), json=body, params=query)
        except CenterError:
            raise
        except (httpx.HTTPError, OSError):
            raise CenterError('CENTER_UNAVAILABLE', True) from None
        except Exception:
            raise CenterError('CENTER_CONFIGURATION_INVALID', False) from None
        if response.status_code in (401, 403):
            raise CenterError('CENTER_ACCESS_DENIED', False)
        if response.status_code in (408, 429) or response.status_code >= 500:
            raise CenterError('CENTER_UNAVAILABLE', True)
        if not response.is_success:
            raise CenterError('CENTER_REQUEST_REJECTED', False)
        try:
            return response.json()
        except ValueError:
            raise CenterError('CENTER_RESPONSE_INVALID', True) from None

    async def workstation_bindings(self, device_id: str) -> set[tuple[str, str]]:
        inventory = await self._request('GET', f'/api/v1/devices/{device_id}/local-shops',
                                        query={'executor_kind': 'workstation'})
        if (not isinstance(inventory, dict) or inventory.get('available') is not True or
                not isinstance(inventory.get('shops'), list)):
            raise CenterError('INVENTORY_UNAVAILABLE', True)
        return {(s['local_shop_id'], s['platform_shop_id']) for s in inventory['shops']
                if isinstance(s, dict) and s.get('platform') == 'douyin'
                and isinstance(s.get('local_shop_id'), str) and isinstance(s.get('platform_shop_id'), str)}

    async def mapped_shops(self, *, include_unavailable: bool = True, skill_id: str = SKILL_ID,
                           require_compass: bool = True, minimum_worker=(0, 5, 9)) -> list[MappedShop]:
        if self.settings.direct_rpa_enabled:
            # Older execution runtimes cannot claim Operations-owned tasks.
            minimum_worker = max(minimum_worker, (0, 5, 28))
        devices = []
        for page in range(1, 21):
            query = {'page': page, 'page_size': 100}
            if self.settings.native_workstation_operations_enabled:
                query['include_workstation'] = 'true'
            result = await self._request('GET', '/api/v1/devices', query=query)
            if not isinstance(result, dict) or not isinstance(result.get('items'), list):
                raise CenterError('CENTER_RESPONSE_INVALID', True)
            devices.extend(result['items'])
            if page * 100 >= result.get('total', 0):
                break
        else:
            raise CenterError('CENTER_DEVICE_LIMIT_EXCEEDED', False)
        now = datetime.now(UTC)
        shops = {}
        for device in devices:
            if not isinstance(device, dict):
                continue
            try:
                device_id = str(UUID(device['device_id']))
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
            # Retired devices have historical inventories but cannot own marketing work.
            if skill_id == 'douyin.marketing' and device.get('enabled') is False:
                continue
            if skill_id == SKILL_ID and self.settings.compass_device_id:
                if device_id != self.settings.compass_device_id or not self.settings.native_workstation_operations_enabled:
                    continue
                kinds = ('workstation',)
            elif not self.settings.native_workstation_operations_enabled:
                kinds = ('worker',)
            elif device_id in self.settings.native_workstation_only_devices:
                kinds = ('workstation',)
            else:
                kinds = ('workstation', 'worker')
            for kind in kinds:
                runtime = device.get('workstation_runtime' if kind == 'workstation' else 'worker_runtime')
                if kind == 'workstation' and not isinstance(runtime, dict):
                    continue
                try:
                    last_seen = datetime.fromisoformat(runtime['last_seen_at'].replace('Z', '+00:00'))
                    online = (device.get('enabled') is True and isinstance(runtime, dict)
                              and runtime.get('connection_status') == 'online' and last_seen.tzinfo is not None
                              and timedelta(0) <= now - last_seen <= timedelta(seconds=90))
                except (ValueError, TypeError, KeyError, AttributeError):
                    online = False
                version = runtime.get('app_version' if kind == 'workstation' else 'worker_version', '') if isinstance(runtime, dict) else ''
                supported = bool(online and _supported_worker(version, (0, 0, 0) if kind == 'workstation' else minimum_worker))
                capable = False
                skill_version = ''
                query = {'executor_kind': 'workstation'} if kind == 'workstation' else None
                if supported:
                    capabilities = await self._request('GET', f'/api/v1/devices/{device_id}/skill-capabilities', query=query)
                    matches = [item for item in capabilities if isinstance(item, dict)
                        and item.get('skill_id') == skill_id and item.get('runtime') == ('rpa' if kind == 'workstation' else 'python')
                        and item.get('classification') == 'business'] if isinstance(capabilities, list) else []
                    versions = [item.get('version', '') for item in matches if isinstance(item.get('version', ''), str)]
                    skill_version = next((value for value in versions if _supported_worker(value, (1, 1, 0))),
                                         versions[0] if versions else '')
                    capable = bool(matches and (kind == 'worker' or _supported_worker(skill_version, (0, 0, 1))))
                if not include_unavailable and not capable:
                    continue
                inventory = await self._request('GET', f'/api/v1/devices/{device_id}/local-shops', query=query)
                if not isinstance(inventory, dict) or not isinstance(inventory.get('shops'), list):
                    continue
                for shop in inventory['shops']:
                    if (not isinstance(shop, dict) or shop.get('platform') != 'douyin'
                            or not isinstance(shop.get('local_shop_id'), str) or not shop['local_shop_id']
                            or not isinstance(shop.get('platform_shop_id'), str) or not shop['platform_shop_id']):
                        continue
                    if not online:
                        reason = 'WORKER_OFFLINE'
                    elif not supported or not capable:
                        reason = 'SKILL_UNAVAILABLE'
                    elif inventory.get('available') is not True:
                        reason = 'INVENTORY_UNAVAILABLE'
                    elif shop.get('session_status') not in ('valid', 'unknown'):
                        reason = 'SESSION_UNAVAILABLE'
                    elif require_compass and (shop.get('compass_session_verified') is not True or
                                              shop.get('compass_session_status') in ('invalid', 'reauthorization_required')):
                        reason = 'COMPASS_UNVERIFIED'
                    else:
                        reason = None
                    if reason is not None and not include_unavailable:
                        continue
                    mapped = MappedShop(device_id, shop['local_shop_id'], shop['platform_shop_id'],
                        shop.get('shop_name') if isinstance(shop.get('shop_name'), str) else '', reason is None, reason,
                        device.get('display_name') if isinstance(device.get('display_name'), str) else '',
                        version if kind == 'worker' else '', skill_version, kind,
                        version if kind == 'workstation' else '',
                        compass_current=shop.get('compass_session_status') == 'valid')
                    key = (device_id, mapped.local_shop_id, mapped.platform_shop_id)
                    previous = shops.get(key)
                    if previous is None or (mapped.available and not previous.available):
                        shops[key] = mapped
        return list(shops.values())

    async def available_shops(self) -> list[EligibleShop]:
        return [EligibleShop(shop.device_id, shop.local_shop_id, shop.platform_shop_id, shop.shop_name,
                             compass_current=shop.compass_current)
                for shop in await self.mapped_shops(include_unavailable=False)]

    async def submit(self, shop: EligibleShop, params: dict, *, skill_id: str = SKILL_ID) -> dict:
        return await self._request('POST', '/api/v1/tasks', body={
            'target_device_id': shop.device_id, 'local_shop_ids': [shop.local_shop_id],
            'skill_id': skill_id, 'input': params,
        })

    async def task(self, task_id: str) -> dict:
        try:
            value = str(UUID(task_id))
        except ValueError:
            raise CenterError('CENTER_TASK_INVALID', False) from None
        return await self._request('GET', f'/api/v1/tasks/{value}')
