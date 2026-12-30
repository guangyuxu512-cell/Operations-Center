"""Separate, opt-in cleanup after backup and restore verification. No startup data changes."""
import argparse
import json

from sqlalchemy import create_engine, delete, select, union
from sqlalchemy.orm import Session

from app.config import settings_from_environment
from app.selection.models import Candidate
from app.sourcing.models import ProductPricingPlan, SkuPricingPlan, SourcingDraft, SourcingJob, SourcingTransfer
from app.task_ledger import Task


def retire(session, *, apply=False):
    counts = dict(changed=0, retained=0, drafts=0, productPlans=0, skuPlans=0)
    # Keyset batches. Lock only a specific candidate for an actual rewrite, as in transfer().
    ids = union(select(SourcingDraft.candidate_id), select(ProductPricingPlan.candidate_id),
                select(SkuPricingPlan.candidate_id)).subquery().c.candidate_id
    last = ""
    while batch := session.scalars(select(ids).where(ids > last).order_by(ids).limit(250)).all():
        for cid in batch:
            if apply:
                session.scalar(select(Candidate.id).where(Candidate.id == cid).with_for_update())
            if (session.get(SourcingTransfer, cid) or
                    session.scalar(select(SourcingJob.id).where(SourcingJob.candidate_id == cid,
                        SourcingJob.state.in_(("queued","waiting","running"))).limit(1)) or
                    session.scalar(select(Task.id).where(Task.object_id == cid, Task.closed_at.is_(None)).limit(1))):
                counts["retained"] += 1
                continue
            row = session.get(SourcingDraft, cid)
            changed = False
            if row and row.payload.get("schemaVersion") in (None, 1, 2):
                payload = dict(row.payload)
                if payload.get("schemaVersion") == 2:
                    payload["schemaVersion"] = 3
                payload["skus"] = [{k:v for k,v in item.items() if k != "salePrice"}
                                   for item in payload.get("skus", [])]
                if payload != row.payload:
                    counts["drafts"] += 1
                    changed = True
                    if apply:
                        row.payload = payload
            for model, name in ((ProductPricingPlan, "productPlans"), (SkuPricingPlan, "skuPlans")):
                where = model.candidate_id == cid
                n = len(session.scalars(select(model.candidate_id).where(where)).all())
                if n:
                    changed = True
                    counts[name] += n
                    if apply:
                        session.execute(delete(model).where(where))
            counts["changed"] += int(changed)
        last = batch[-1]
        if apply:
            session.commit()
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="核对候选品旧定价，默认只读")
    parser.add_argument("--apply", action="store_true", help="仅在备份验证后执行")
    args = parser.parse_args()
    with Session(create_engine(settings_from_environment().database_url)) as session:
        print(json.dumps(retire(session, apply=args.apply)))
