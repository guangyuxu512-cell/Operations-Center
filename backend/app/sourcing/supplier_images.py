"""Resolve supplier SKU images from the matching 1688 detail receipts."""
from sqlalchemy import func, select, tuple_
from pydantic import ValidationError

from app.sourcing.jobs import JobInput, _image
from app.sourcing.models import SourcingJob


def supplier_sku_images(session, candidate_id, matches, offers):
    """Return images keyed by match ID without changing existing records.

    A SKU ID is only meaningful within its supplier offer.  Capture version,
    offer ID, SKU ID and specification must all agree before an image is shown.
    """
    offers_by_id = {offer.id: offer for offer in offers}
    references = []
    for match in matches:
        offer = offers_by_id.get(match.offer_id)
        info = match.ai_info if isinstance(match.ai_info, dict) else {}
        if info.get('priceSource') == 'jiancent_preview':
            continue
        version, sku_id = info.get('captureVersion'), info.get('supplierSkuId')
        if not offer or offer.platform != '1688' or not isinstance(version, str) or not isinstance(sku_id, str) or not sku_id:
            continue
        try:
            offer_id = JobInput(operation='detail', offerUrl=offer.url).offer_id
        except ValidationError:
            continue
        if offer_id:
            references.append((match, (offer_id, version), sku_id))

    pairs = list({pair for _, pair, _ in references})
    details = {}
    # Bound parameters for SQLite and PostgreSQL; one query per batch, not per SKU.
    for start in range(0, len(pairs), 200):
        batch = pairs[start:start + 200]
        ranked = (select(SourcingJob.offer_id, SourcingJob.capture_sha256, SourcingJob.result,
            func.row_number().over(partition_by=(SourcingJob.offer_id, SourcingJob.capture_sha256),
                order_by=(SourcingJob.updated_at.desc(), SourcingJob.id.desc())).label('rank'))
            .where(SourcingJob.candidate_id == candidate_id, SourcingJob.operation == 'detail',
                   SourcingJob.state == 'success',
                   tuple_(SourcingJob.offer_id, SourcingJob.capture_sha256).in_(batch)).subquery())
        for offer_id, version, result in session.execute(select(ranked.c.offer_id, ranked.c.capture_sha256,
                                                                ranked.c.result).where(ranked.c.rank == 1)):
            skus = result.get('skus') if isinstance(result, dict) else None
            by_id = {}
            for sku in skus if isinstance(skus, list) else []:
                if not isinstance(sku, dict) or not isinstance(sku.get('skuId'), str):
                    continue
                sku_id = sku['skuId']
                by_id[sku_id] = None if sku_id in by_id else sku
            details[(offer_id, version)] = by_id

    images = {}
    for match, pair, sku_id in references:
        sku = details.get(pair, {}).get(sku_id)
        if not isinstance(sku, dict) or sku.get('spec') != match.source_spec:
            continue
        try:
            url = _image(sku.get('imageUrl'))
        except (TypeError, ValueError):
            continue
        if url:
            images[match.id] = url
    return images
