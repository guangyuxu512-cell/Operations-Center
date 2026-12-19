"""Deliver persisted events without holding business database locks over HTTP."""
import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.orm import aliased

from app.reporting.models import ReportingOutbox

logger = logging.getLogger(__name__)


def reserve(session, now=None):
    now = int(time.time()) if now is None else now
    prior = aliased(ReportingOutbox)
    prior_unsent = exists(select(prior.event_id).where(prior.ordering_key == ReportingOutbox.ordering_key,
        prior.state_sequence < ReportingOutbox.state_sequence, prior.state != 'sent'))
    query = select(ReportingOutbox).where(ReportingOutbox.state == 'pending', ReportingOutbox.available_at <= now,
        or_(ReportingOutbox.lease_until.is_(None), ReportingOutbox.lease_until <= now),
        or_(ReportingOutbox.ordering_key.is_(None), ~prior_unsent)).order_by(
            ReportingOutbox.created_at, ReportingOutbox.event_id).with_for_update(skip_locked=True).limit(1)
    row = session.scalar(query)
    if row is None:
        session.rollback()
        return None
    row.lease_id, row.lease_until = str(uuid4()), now + 30
    entry = {'eventId':row.event_id, 'payload':row.payload, 'leaseId':row.lease_id}
    session.commit()
    return entry


def finish(session, entry, error=None, now=None):
    now = int(time.time()) if now is None else now
    row = session.scalar(select(ReportingOutbox).where(ReportingOutbox.event_id == entry['eventId']).with_for_update())
    if row is None or row.state != 'pending' or row.lease_id != entry['leaseId']:
        session.rollback()
        return False
    row.lease_id = row.lease_until = None
    if error is None:
        row.state, row.delivered_at, row.last_error = 'sent', now, None
        # Only these derived, transient system snapshots are compacted. Keep
        # the acknowledged newest row as the durable sequence watermark.
        if (row.ordering_key and row.ordering_key.startswith('system-activity:')
                and row.state_sequence is not None and isinstance(row.payload, dict)
                and row.payload.get('action') == 'system.activity'):
            session.flush()
            session.execute(delete(ReportingOutbox).where(
                ReportingOutbox.ordering_key == row.ordering_key,
                ReportingOutbox.state_sequence < row.state_sequence,
                ReportingOutbox.state == 'sent',
                ReportingOutbox.payload['action'].as_string() == 'system.activity'))
    else:
        row.attempts += 1
        row.last_error = error
        if error == 'conflict':
            row.state = 'conflict'
        else:
            row.available_at = now + min(300, 2 ** min(row.attempts, 8))
    session.commit()
    return True


def _credentials(settings):
    try:
        base = settings.reporting_base_url or ''
        parsed = urlsplit(base)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
            raise ValueError()
        path = settings.reporting_token_file
        if path is None or path.is_symlink() or not path.is_file() or (os.name != 'nt' and path.stat().st_mode & 0o077):
            raise ValueError()
        with Path(path).open('r', encoding='utf-8') as stream:
            token = stream.read(2049).strip()
        if not token or len(token) > 2048 or any(c.isspace() or ord(c) < 33 for c in token):
            raise ValueError()
        return base.rstrip('/'), token
    except (OSError, UnicodeError, ValueError):
        raise ValueError('reporting_configuration') from None


async def send(client, settings, entry):
    try:
        base, token = _credentials(settings)
        path = '/api/v1/reporting/ledger-days' if entry['payload'].get('action') == 'ledger.daily' else '/api/v1/reporting/events'
        async with client.stream('POST', base+path, json=entry['payload'],
                                 headers={'Authorization':'Bearer '+token}) as response:
            if response.status_code not in (200, 201):
                return 'conflict' if response.status_code == 409 else 'receiver_unavailable'
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > 4096:
                    return 'invalid_receipt'
            body = json.loads(chunks)
            accepted = body.get('acceptedAt') if isinstance(body, dict) else None
            if (not isinstance(body, dict) or body.get('eventId') != entry['eventId']
                    or type(body.get('duplicate')) is not bool or body['duplicate'] != (response.status_code == 200)
                    or not isinstance(accepted, str)):
                return 'invalid_receipt'
            stamp = datetime.fromisoformat(accepted.replace('Z', '+00:00'))
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                return 'invalid_receipt'
            return None
    except (httpx.HTTPError, OSError, ValueError, TypeError, UnicodeError):
        return 'receiver_unavailable'


async def run_forever(app):
    from app.reporting.group_snapshots import sample
    from app.reporting.system_activity import sample as sample_system_activity
    next_snapshot = 0.0
    next_activity = 0.0
    async with httpx.AsyncClient(timeout=4, verify=True, follow_redirects=False, trust_env=False,
                                 transport=getattr(app.state, 'reporting_transport', None)) as client:
        while True:
            try:
                if time.monotonic() >= next_activity:
                    next_activity = time.monotonic() + 45
                    try:
                        with app.state.database.sessions.begin() as session:
                            sample_system_activity(session)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        logger.warning('System activity snapshot unavailable (%s)', type(error).__name__)
                if time.monotonic() >= next_snapshot:
                    next_snapshot = time.monotonic() + 60
                    try:
                        base, token = _credentials(app.state.settings)
                        await sample(app.state.database, client, base, token)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        logger.warning('Group snapshot unavailable (%s)', type(error).__name__)
                with app.state.database.sessions() as session:
                    entry = reserve(session)
                if entry:
                    error = await send(client, app.state.settings, entry)
                    with app.state.database.sessions() as session:
                        finish(session, entry, error)
                    if error is None and entry['payload'].get('action') == 'system.activity':
                        # If a delayed snapshot just cleared, promptly sample
                        # current work rather than waiting a full interval.
                        next_activity = min(next_activity, time.monotonic() + 2)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('Reporting dispatch failed (%s)', type(error).__name__)
            await asyncio.sleep(3)
