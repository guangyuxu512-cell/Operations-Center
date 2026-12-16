"""Missing Douyin fields are determined by the capture, never by a ranking thumbnail."""
from sqlalchemy import func, or_, select

from app.selection.models import CapturedProduct


def summary_columns():
    payload = CapturedProduct.payload
    return payload['title'].as_string(), payload['mainImages'][0].as_string()


def incomplete_filter():
    return or_(*(func.coalesce(func.trim(field), '') == '' for field in summary_columns()))


def missing_fields(title, first_image):
    missing = []
    if not (title or '').strip():
        missing.append('title')
    if not (first_image or '').strip():
        missing.append('mainImages')
    return missing


def missing_in(payload):
    images = payload.get('mainImages')
    return missing_fields(payload.get('title'), images[0] if images else None)


def repair_blocker(session, candidate_id):
    # A new capture digest must not invalidate existing matches, prices or transfers.
    from app.sourcing.models import SkuPricingPlan, SourceMatch, SourcingDraft, SourcingJob, SourcingTransfer
    if session.get(SourcingTransfer, candidate_id) is not None:
        return '商品正在转入商品库或已转入，不能重采'
    in_use = [select(model.candidate_id).where(model.candidate_id == candidate_id).exists()
              for model in (SourceMatch, SourcingDraft, SkuPricingPlan)]
    in_use.append(select(SourcingJob.id).where(SourcingJob.candidate_id == candidate_id,
                  SourcingJob.state.in_(('queued', 'running', 'waiting'))).exists())
    if session.scalar(select(or_(*in_use))):
        return '已有货源匹配、定价或进行中的找货源任务，不能直接重采'
    return None
