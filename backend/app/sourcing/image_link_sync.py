"""Copy verified image links from the library. Never edit a product or receipt."""

import asyncio
from functools import lru_cache
from hashlib import sha256
import logging
import re
import time
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.selection.capture_images import ASSET_NAME, ImageProcessingError, download_image, image_slots
from app.selection.models import Candidate, CapturedProduct, CaptureImageLink
from app.selection.worker_delivery import _safe_origin
from app.sourcing.models import SourcingTransfer
from app.sourcing.product_library import _PRODUCT_ID, _token


log = logging.getLogger(__name__)
CDN_COPY = re.compile(r'https://p[0-9]+-aio\.ecombdimg\.com/obj/[a-zA-Z0-9_./~-]+')
INTERVAL = 600


def _pending(database, base):
    # Read immutable capture identities locally. Never keep a connection open during I/O.
    query = (select(Candidate.product_id, SourcingTransfer.product_id, CapturedProduct.payload)
             .join_from(Candidate, SourcingTransfer, SourcingTransfer.candidate_id == Candidate.id)
             .join(CapturedProduct, CapturedProduct.candidate_id == Candidate.id)
             .where(Candidate.platform == 'douyin', SourcingTransfer.product_id.is_not(None),
                    SourcingTransfer.capture_sha256 == CapturedProduct.payload_sha256))
    prefix = base + '/'
    pending = []
    with database.session() as session:
        saved = set(session.scalars(select(CaptureImageLink.source_url)))
        for source, product, payload in session.execute(query.execution_options(yield_per=50)):
            if not _PRODUCT_ID.fullmatch(product) or payload.get('productId') != source:
                continue
            urls = {obj[key] for obj, key in image_slots(payload)}
            missing = {url for url in urls - saved if url.startswith(prefix)
                       and ASSET_NAME.fullmatch(url[len(prefix):])}
            if missing:
                pending.append((source, product, missing))
    return pending


def _save(database, links):
    insert = pg_insert if database.backend == 'postgresql' else sqlite_insert
    now = int(time.time())
    with database.sessions.begin() as session:
        session.execute(insert(CaptureImageLink).on_conflict_do_nothing(index_elements=['source_url']),
                        [dict(source_url=old, cdn_url=new, verified_at=now) for old, new in links.items()])
    with database.session() as session:
        rows = session.execute(select(CaptureImageLink.source_url, CaptureImageLink.cdn_url)
                               .where(CaptureImageLink.source_url.in_(links.keys())))
        if dict(rows.all()) != links:
            raise RuntimeError('image link readback mismatch')


@lru_cache(maxsize=2048)
def _digest(url):
    # Only immutable public CDN objects. This request carries no library credentials.
    return sha256(download_image(url)).hexdigest()


async def _copies(client, origin, source, product, missing):
    response = await client.get(origin + '/api/v1/products/' + quote(product, safe=''))
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError('invalid library detail')
    row, images = data.get('product'), data.get('images')
    if (not isinstance(row, dict) or row.get('product_id') != product or row.get('source_platform') != 'douyin'
            or row.get('source_product_id') != source or not isinstance(images, list)):
        raise ValueError('library identity mismatch')
    urls = {item['source_url'] for item in images if isinstance(item, dict)
            and isinstance(item.get('source_url'), str)}
    # A new order, a different cover or a different SKU must never imply an image match.
    expected = {u.rsplit('/', 1)[1].split('.')[0]: u for u in missing - urls}
    found = {}
    for url in sorted(urls):
        if not expected:
            break
        if len(url) > 4096 or not CDN_COPY.fullmatch(url):
            continue
        try:
            digest = await asyncio.to_thread(_digest, url)
        except ImageProcessingError:
            log.warning('Library image unavailable, retry next cycle')
            continue
        if digest in expected:
            found[expected.pop(digest)] = url
    return found


async def sync_once(database, settings, *, transport=None):
    pending = await asyncio.to_thread(_pending, database, settings.capture_image_base)
    if not pending:
        return 0
    origin = _safe_origin(settings.product_library_origin)
    headers = {'Authorization': 'Bearer ' + _token(settings), 'User-Agent': 'Operations-Center/1.0'}
    added = set()
    async with httpx.AsyncClient(headers=headers, transport=transport, timeout=12, trust_env=False,
                                 follow_redirects=False) as client:
        for source, product, missing in pending:
            if missing <= added:
                continue
            try:
                links = await _copies(client, origin, source, product, missing - added)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning('Library image check deferred (%s)', type(exc).__name__)
                continue
            if links:
                await asyncio.to_thread(_save, database, links)
                added.update(links)
    log.info('Library image sync checked=%d verified=%d', len(pending), len(added))
    return len(added)


async def run_forever(database, settings):
    await asyncio.sleep(20)
    while True:
        try:
            await sync_once(database, settings)
        except Exception as exc:
            log.warning('Library image sync deferred (%s)', type(exc).__name__)
        await asyncio.sleep(INTERVAL)
