"""Idempotent, per-product automatic candidate creation after a ranking run."""
import hashlib
import re
import time
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.selection.candidate_context import contexts_for_items
from app.selection.models import Candidate, CandidateTerminal, Group, SelectionItem, SelectionRun, SelectionWriteback


def lock_identity(session, platform, product_id):
    if session.get_bind().dialect.name == 'postgresql':
        digest = hashlib.sha256(f'ops-candidate:{platform}:{product_id}'.encode()).digest()
        key = int.from_bytes(digest[:8], 'big', signed=True)
        session.execute(select(func.pg_advisory_xact_lock(key)))


def mark_terminal(session, platform, product_id, reason):
    lock_identity(session, platform, product_id)
    row = session.get(CandidateTerminal, (platform, product_id))
    if row is None:
        session.add(CandidateTerminal(platform=platform, product_id=product_id, reason=reason, created_at=int(time.time())))
    elif row.reason != 'transferred':
        row.reason = reason


def clear_reversible_terminal(session, platform, product_id):
    lock_identity(session, platform, product_id)
    row = session.get(CandidateTerminal, (platform, product_id))
    if row is not None and row.reason in ('rejected', 'discarded', 'no_source'):
        session.delete(row)


def process_writeback(session, run_id):
    run = session.scalar(select(SelectionRun).where(SelectionRun.id == run_id).with_for_update())
    if run is None or run.state not in ('succeeded', 'partial') or run.writeback_state not in ('pending', 'running'):
        return False
    run.writeback_state = 'running'
    items = session.scalars(select(SelectionItem).where(SelectionItem.run_id == run_id)
                            .order_by(SelectionItem.product_id)).all()
    from app.sourcing.ledger_logs import link_selection, selection_executions
    contexts = contexts_for_items(session, items, source='selected')
    executions = selection_executions(session, run.id, items)
    existing = {r.product_id:r for r in session.scalars(select(SelectionWriteback).where(
        SelectionWriteback.run_id == run_id)).all()}
    target = session.get(Group, run.target_group_id) if run.target_group_id else None
    for item in items:
        previous = existing.get(item.product_id)
        if previous is not None and previous.outcome != 'failed':
            continue
        outcome, candidate_id, error = 'failed', None, None
        try:
            with session.begin_nested():
                lock_identity(session, 'douyin', item.product_id)
                if session.get(CandidateTerminal, ('douyin', item.product_id)):
                    outcome = 'skipped_terminal'
                elif session.scalar(select(Candidate.id).where(Candidate.platform == 'douyin',
                                                               Candidate.product_id == item.product_id)):
                    outcome = 'dup'
                elif re.fullmatch(r'[0-9]{1,32}', item.product_id) is None:
                    error = 'WRITEBACK_PRODUCT_INVALID'
                elif target is None or item.id not in contexts:
                    error = 'WRITEBACK_CONTEXT_UNAVAILABLE'
                else:
                    now = int(time.time())
                    candidate_id = str(uuid4())
                    candidate = Candidate(id=candidate_id, platform='douyin', product_id=item.product_id,
                        category_path=item.category_path or [], group_id=target.id, source_status='pending',
                        selection_context=contexts[item.id], selected_at=now, updated_at=now)
                    session.add(candidate)
                    session.flush()
                    from app.reporting.events import item_result
                    item_result(session, candidate, 'candidate.created', 'candidate:'+candidate.id,
                                detail={'selectionRunId':run.id})
                    from app.sourcing.ledger import observe
                    link_selection(session, candidate, observe(session, candidate), run.id,
                                   executions.get(item.rank_dispatch_id))
                    outcome = 'written'
        except IntegrityError:
            # A manual candidate insert does not use the advisory lock. Confirm
            # the conflict is actually this product before treating it as dup.
            if session.scalar(select(Candidate.id).where(Candidate.platform == 'douyin',
                                                         Candidate.product_id == item.product_id)):
                outcome, candidate_id = 'dup', None
            else:
                candidate_id = None
                error = 'WRITEBACK_CONFLICT'
        except Exception:
            candidate_id = None
            error = 'WRITEBACK_ITEM_FAILED'
        if previous is None:
            previous = SelectionWriteback(run_id=run_id, product_id=item.product_id, outcome=outcome,
                                          updated_at=int(time.time()))
            session.add(previous)
        previous.outcome, previous.candidate_id, previous.error_code, previous.updated_at = (
            outcome, candidate_id, error, int(time.time()))
    session.flush()
    counts = dict(session.execute(select(SelectionWriteback.outcome, func.count()).where(
        SelectionWriteback.run_id == run_id).group_by(SelectionWriteback.outcome)).all())
    run.writeback_written, run.writeback_dup = counts.get('written', 0), counts.get('dup', 0)
    run.writeback_skipped_terminal, run.writeback_failed = counts.get('skipped_terminal', 0), counts.get('failed', 0)
    run.writeback_state = 'partial' if run.writeback_failed else 'completed'
    run.writeback_error = 'WRITEBACK_ITEM_FAILED' if run.writeback_failed else None
    run.writeback_at = int(time.time())
    session.commit()
    return True


def process_pending(session, limit=10):
    ids = session.scalars(select(SelectionRun.id).where(SelectionRun.state.in_(('succeeded', 'partial')),
        SelectionRun.writeback_state.in_(('pending', 'running'))).order_by(SelectionRun.updated_at, SelectionRun.id)
        .limit(limit)).all()
    session.rollback()
    for run_id in ids:
        process_writeback(session, run_id)
