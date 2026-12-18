"""Status projection for independently installed 1688 sourcing agents."""
import hashlib
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictStr, field_validator, model_validator
from sqlalchemy import select

from app.security.access import require_api_access
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.jobs import _worker
from app.sourcing.ledger_view import attach_summary
from app.sourcing.models import SourcingAgentPresence
from app.sourcing.progress import AGENT_FRESH_SECONDS, sourcing_progress

router = APIRouter(prefix='/api/v1/sourcing/worker', tags=['sourcing-worker'])


class DetailWait(Input):
    reason: Literal['quota', 'cooldown']
    until: int = Field(strict=True, ge=0)


class AccountStatus(Input):
    account_id: UUID = Field(alias='accountId')
    name: Annotated[StrictStr, Field(min_length=1, max_length=80)]
    session_status: Literal['unverified', 'valid', 'expired', 'needs_verification'] = Field(alias='sessionStatus')
    session_checked_at: Annotated[int | None, Field(default=None, ge=0, strict=True, alias='sessionCheckedAt')]
    detail_wait: DetailWait | None = Field(default=None, alias='detailWait')
    work_status: Literal['idle', 'working'] = Field(alias='workStatus')
    latest_scene_id: Annotated[StrictStr | None, Field(default=None, max_length=120, alias='latestSceneId')]
    latest_scene_at: Annotated[int | None, Field(default=None, ge=0, strict=True, alias='latestSceneAt')]

    @field_validator('latest_scene_id')
    @classmethod
    def scene_id_no_control_characters(cls, value):
        if value is not None and any(ord(ch) < 32 for ch in value):
            raise ValueError('现场编号无效')
        return value

    @field_validator('name')
    @classmethod
    def no_control_characters(cls, value):
        if any(ord(ch) < 32 for ch in value):
            raise ValueError('账号名称无效')
        return value


class PresenceInput(Input):
    installation_id: UUID = Field(alias='installationId')
    device_name: Annotated[StrictStr, Field(min_length=1, max_length=100, alias='deviceName')]
    app_version: Annotated[StrictStr, Field(pattern=r'^\d+\.\d+\.\d+$', max_length=32, alias='appVersion')]
    accounts: list[AccountStatus] = Field(max_length=200)

    @field_validator('device_name')
    @classmethod
    def no_control_characters(cls, value):
        if any(ord(ch) < 32 for ch in value):
            raise ValueError('设备名称无效')
        return value

    @model_validator(mode='after')
    def distinct_accounts(self):
        ids = [item.account_id for item in self.accounts]
        if len(ids) != len(set(ids)):
            raise ValueError('账号重复')
        return self


@router.put('/presence', status_code=204)
def report_presence(body: PresenceInput, svc: Service,
                    principal: Annotated[Principal, Depends(require_api_access)]):
    _worker(principal)
    now = int(time.time())
    key = {'worker_token_id': principal.token_id, 'installation_id': str(body.installation_id)}
    row = svc.session.get(SourcingAgentPresence, key)
    if row is None:
        row = SourcingAgentPresence(**key)
        svc.session.add(row)
    row.device_name, row.app_version = body.device_name, body.app_version
    projected = []
    for item in body.accounts:
        account = item.model_dump(mode='json', by_alias=True)
        if item.session_checked_at is None or item.session_checked_at > now + 300:
            account['sessionCheckedAt'] = None
            if item.session_status == 'valid':
                account['sessionStatus'] = 'unverified'
        if not (item.detail_wait and account['sessionStatus'] == 'valid' and item.work_status == 'idle'
                and now < item.detail_wait.until <= now + 3600):
            account.pop('detailWait', None)
        projected.append(account)
    row.accounts = projected
    row.last_seen_at = now
    svc.commit()


@router.get('/overview')
def overview(request: Request, svc: Service, principal: Annotated[Principal, Depends(require_api_access)]):
    # Status contains cross-device data with no central Team mapping.
    if not principal.master:
        raise DomainError(403, '需要运营中心管理员权限')
    now = int(time.time())
    rows = svc.session.scalars(select(SourcingAgentPresence).order_by(SourcingAgentPresence.device_name,
                                                                    SourcingAgentPresence.installation_id)).all()
    progress = sourcing_progress(svc.session, request.app.state.settings.guest_progress_file, rows, now)
    attach_summary(svc.session, progress, request.app.state.ledger_checked_at, now)
    return {'progress': progress, 'items': [{'reporterId': hashlib.sha256((row.worker_token_id + ':' + row.installation_id).encode()).hexdigest()[:32],
                       'installationId': row.installation_id, 'deviceName': row.device_name,
                       'appVersion': row.app_version, 'lastSeenAt': row.last_seen_at,
                       'online': now - row.last_seen_at <= AGENT_FRESH_SECONDS, 'accounts': row.accounts}
                      for row in rows]}
