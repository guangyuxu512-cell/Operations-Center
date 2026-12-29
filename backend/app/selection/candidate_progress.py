"""Project the candidate's current stage from its business records."""
from collections import defaultdict

from sqlalchemy import case, func, select

from app.selection.models import CapturedProduct
from app.sourcing.models import SourceMatch, SourcingDraft, SourcingJob, SourcingTransfer


def _ready(draft, selected, legacy):
    items = draft.get('skus') if draft else None
    if not items:
        return False
    if draft.get('schemaVersion') == 3 or not legacy:
        if draft.get('schemaVersion') not in (2, 3):
            return all(row.get('status') == 'matched' and row.get('unitPrice') is not None and
                       row.get('shipping') is not None and row.get('quantity') for row in items)
        return all(selected.get(item.get('skuId')) for item in items)
    if draft.get('schemaVersion') == 2:
        return all(item.get('salePrice') is not None and item.get('skuId') in selected for item in items)
    return bool(draft.get('ready'))


def candidate_progress(session, candidates, collections):
    ids = [candidate.id for candidate in candidates]
    captures = dict(session.execute(select(CapturedProduct.candidate_id, CapturedProduct.payload_sha256)
        .where(CapturedProduct.candidate_id.in_(ids))).all())
    transfers = dict(session.execute(select(SourcingTransfer.candidate_id, SourcingTransfer.product_id)
        .where(SourcingTransfer.candidate_id.in_(ids))).all())
    drafts, selected, jobs = {}, defaultdict(dict), {}
    if captures:
        drafts = dict(session.execute(select(SourcingDraft.candidate_id, SourcingDraft.payload)
            .join(CapturedProduct, CapturedProduct.candidate_id == SourcingDraft.candidate_id)
            .where(SourcingDraft.candidate_id.in_(captures),
                SourcingDraft.capture_sha256 == CapturedProduct.payload_sha256)).all())
        if drafts:
            for candidate_id, sku_id, version, supplier_sku, library_id, has_freight in session.execute(
                    select(SourceMatch.candidate_id, SourceMatch.sku_id,
                        SourceMatch.ai_info['captureVersion'].as_string(), SourceMatch.ai_info['supplierSkuId'].as_string(),
                        SourceMatch.library_product_id, SourceMatch.shipping.is_not(None))
                    .where(SourceMatch.candidate_id.in_(drafts), SourceMatch.selected.is_(True),
                        SourceMatch.unit_price.is_not(None))):
                if supplier_sku and version == captures[candidate_id] and library_id == 'operations:' + candidate_id:
                    selected[candidate_id][sku_id] = has_freight
        latest = select(SourcingJob.candidate_id, SourcingJob.state, SourcingJob.error_code,
            func.max(case((SourcingJob.state == 'running', 2),
                (SourcingJob.state.in_(('queued', 'waiting')), 1), else_=0)).over(
                partition_by=SourcingJob.candidate_id).label('active'),
            func.row_number().over(partition_by=SourcingJob.candidate_id,
                order_by=(SourcingJob.updated_at.desc(), SourcingJob.created_at.desc(), SourcingJob.id.desc())).label('position')
            ).join(CapturedProduct, CapturedProduct.candidate_id == SourcingJob.candidate_id).where(
                SourcingJob.candidate_id.in_(captures), SourcingJob.capture_sha256 == CapturedProduct.payload_sha256
            ).subquery()
        jobs = {row.candidate_id:row for row in session.execute(select(latest).where(latest.c.position == 1))}

    result = {}
    for candidate in candidates:
        key = candidate.id
        collection = collections.get(key) or {}
        state, item = collection.get('state'), collection.get('itemStatus')
        error = None
        if key in transfers:
            status = 'transferred' if transfers[key] else 'transfer_pending'
        elif candidate.source_status == 'rejected':
            status = 'rejected'
        elif state in ('submitting', 'queued'):
            status = 'collection_queued'
        elif state in ('running', 'processing_images') or item in (
                'collecting', 'pending_save', 'checking', 'creating', 'pending_verify', 'verifying'):
            status, error = 'collecting', collection.get('errorCode')
        elif collection.get('missingFields') or item in ('failed', 'skipped') or state in ('failed', 'attention', 'uncertain'):
            status, error = 'collection_failed', collection.get('errorCode')
        elif key in captures:
            job = jobs.get(key)
            if _ready(drafts.get(key), selected[key], session.info.get('legacy_candidate_pricing')):
                status = 'ready_to_transfer'
            elif job and job.active:
                status = 'sourcing' if job.active == 2 else 'sourcing_queued'
            elif job and job.state == 'failed':
                status, error = 'sourcing_failed', job.error_code
            else:
                status = 'waiting_sourcing'
        elif item in ('saved', 'exists') and collection.get('productLibraryId'):
            status = 'collected'
        else:
            status = 'waiting_collection'
        result[key] = {'processingStatus':status, 'processingErrorCode':error}
    return result
