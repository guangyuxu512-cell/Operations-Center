"""Resolve verified library copies without mutating a capture or its version."""

from sqlalchemy import select

from app.selection.capture_images import MEDIA_ROUTE
from app.selection.models import CaptureImageLink


def replacements(session, urls):
    originals = {url for url in urls if isinstance(url, str) and MEDIA_ROUTE + '/' in url}
    if not originals:
        return {}
    return dict(session.execute(select(CaptureImageLink.source_url, CaptureImageLink.cdn_url)
                                .where(CaptureImageLink.source_url.in_(originals))).all())


def public_copy(session, url):
    return replacements(session, [url]).get(url, url)
