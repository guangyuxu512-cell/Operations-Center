"""Project a candidate's real ranking filters and actual result dates."""
from collections import defaultdict

from sqlalchemy import and_, exists, func, select
from sqlalchemy.orm import Session

from app.selection.models import Candidate, SelectionDispatch, SelectionItem, SelectionRun
from app.selection.schemas import StrategyConditions


def contexts_for_items(session: Session, items: list[SelectionItem], *, source: str) -> dict[str, dict]:
    if not items:
        return {}
    runs = {row.id: row for row in session.scalars(
        select(SelectionRun).where(SelectionRun.id.in_({item.run_id for item in items}))).all()}
    if not runs:
        return {}
    dates = defaultdict(set)
    for row in session.scalars(select(SelectionDispatch).where(
            SelectionDispatch.run_id.in_(list(runs)), SelectionDispatch.operation == 'rank',
            SelectionDispatch.state == 'processed')).all():
        request = row.request if isinstance(row.request, dict) else {}
        begin, end = request.get('begin_date'), request.get('end_date')
        if not isinstance(begin, str) or not isinstance(end, str):
            continue
        result = row.result if isinstance(row.result, dict) else {}
        data = result.get('data') if isinstance(result.get('data'), dict) else {}
        products = data.get('data_result') if isinstance(data.get('data_result'), list) else []
        for product in products:
            info = product.get('product_info') if isinstance(product, dict) else None
            product_id = info.get('id') if isinstance(info, dict) else None
            if isinstance(product_id, str):
                dates[(row.run_id, product_id)].add((begin, end))

    valid_conditions = {}
    for run in runs.values():
        if not isinstance(run.conditions, dict):
            continue
        raw = dict(run.conditions)
        raw.pop('endDate', None)
        try:
            valid_conditions[run.id] = StrategyConditions.model_validate(raw)
        except ValueError:
            continue

    contexts = {}
    for item in items:
        conditions = valid_conditions.get(item.run_id)
        if conditions is None:
            continue
        scopes = dates.get((item.run_id, item.product_id), set())
        actual = next(iter(scopes)) if len(scopes) == 1 else None
        contexts[item.id] = {
            'selectionRunId': item.run_id,
            'period': conditions.period,
            'brand': conditions.brand,
            'priceMode': conditions.price_mode,
            'priceAbove': conditions.price_above,
            'priceBelow': conditions.price_below,
            'actualDateRange': {'beginDate': actual[0], 'endDate': actual[1]} if actual else None,
            'source': source,
        }
    return contexts


def legacy_contexts(session: Session, candidates: list[Candidate]) -> dict[str, dict]:
    """Only show a historical match when exactly one earlier result exists."""
    ids = [row.id for row in candidates if row.platform == 'douyin' and row.selection_context is None]
    if not ids:
        return {}
    matches = (select(Candidate.id.label('candidate_id'), SelectionItem.id.label('item_id'),
                      func.count(SelectionItem.id).over(partition_by=Candidate.id).label('match_count'))
        .join(SelectionItem, and_(SelectionItem.product_id == Candidate.product_id,
                                  SelectionItem.created_at <= Candidate.selected_at))
        .where(Candidate.id.in_(ids)).subquery())
    unique = session.execute(select(matches.c.candidate_id, matches.c.item_id)
                             .where(matches.c.match_count == 1)).all()
    if not unique:
        return {}
    items = session.scalars(select(SelectionItem).where(SelectionItem.id.in_([item_id for _, item_id in unique]))).all()
    projected = contexts_for_items(session, items, source='historical_match')
    return {candidate_id: projected[item_id] for candidate_id, item_id in unique if item_id in projected}


def possible_legacy_date_match(ranking_date: str):
    """Cheap superset; legacy_contexts still decides whether the match is unique.

    A date can only be projected if a processed rank dispatch in an earlier
    matching run covers it. Checking this first avoids loading unrelated old
    candidates while retaining the exact historical ambiguity rules.
    """
    request = SelectionDispatch.request
    begin = func.replace(func.substr(request['begin_date'].as_string(), 1, 10), '/', '-')
    end = func.replace(func.substr(request['end_date'].as_string(), 1, 10), '/', '-')
    # One run can contain thousands of rank pages. Collapse those pages before
    # joining products, otherwise a large run creates a huge intermediate join.
    eligible_runs = select(SelectionDispatch.run_id.label('run_id')).where(
        SelectionDispatch.operation == 'rank', SelectionDispatch.state == 'processed',
        begin <= ranking_date, end >= ranking_date).distinct().subquery()
    return exists(select(1).select_from(SelectionItem).join(
        eligible_runs, eligible_runs.c.run_id == SelectionItem.run_id
    ).where(SelectionItem.product_id == Candidate.product_id,
            SelectionItem.created_at <= Candidate.selected_at).correlate(Candidate))
