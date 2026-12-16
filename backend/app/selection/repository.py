from sqlalchemy import String, and_, any_, bindparam, func, literal_column, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from app.selection.capture_completeness import incomplete_filter
from app.selection.models import Candidate, CapturedProduct, Group, Strategy


class Repository:
    def __init__(self, session: Session):
        self.session = session

    def group(self, group_id: str) -> Group | None:
        return self.session.get(Group, group_id)

    def groups(self, allowed: frozenset[str] | None):
        statement = select(Group, func.count(Candidate.id)).outerjoin(
            Candidate, Candidate.group_id == Group.id
        ).group_by(Group.id).order_by(Group.created_at, Group.id)
        if allowed is not None:
            statement = statement.where(Group.id.in_(allowed))
        return list(self.session.execute(statement))

    def candidate(self, candidate_id: str) -> Candidate | None:
        return self.session.get(Candidate, candidate_id)

    def candidate_scope(self, allowed: frozenset[str] | None, group_id: str | None,
                        start: int | None, end: int | None):
        statement = select(Candidate)
        if allowed is not None:
            statement = statement.where(Candidate.group_id.in_(allowed))
        if group_id is not None:
            statement = statement.where(Candidate.group_id == group_id)
        if start is not None and end is not None:
            statement = statement.where(Candidate.selected_at >= start, Candidate.selected_at < end)
        return statement

    def candidates(self, allowed: frozenset[str] | None, group_id: str | None, start: int | None,
                   end: int | None, offset: int, limit: int, ranking_date: str | None = None,
                   legacy_ids: list[str] | None = None, capture_incomplete: bool = False):
        statement = self.candidate_scope(allowed, group_id, start, end)
        if capture_incomplete:
            statement = statement.join(CapturedProduct, CapturedProduct.candidate_id == Candidate.id).where(
                Candidate.platform == 'douyin', incomplete_filter())
        if ranking_date is not None:
            if self.session.get_bind().dialect.name == 'postgresql':
                # Literal JSON paths and normalization match the expression indexes,
                # including when PostgreSQL switches to generic prepared plans.
                begin = literal_column("replace(substr((ops_candidates.selection_context -> 'actualDateRange' ->> 'beginDate'), 1, 10), '/', '-')", String())
                end_date = literal_column("replace(substr((ops_candidates.selection_context -> 'actualDateRange' ->> 'endDate'), 1, 10), '/', '-')", String())
            else:
                actual = Candidate.selection_context['actualDateRange']
                begin = func.replace(func.substr(actual['beginDate'].as_string(), 1, 10), '/', '-')
                end_date = func.replace(func.substr(actual['endDate'].as_string(), 1, 10), '/', '-')
            matches = and_(begin <= ranking_date, end_date >= ranking_date)
            if legacy_ids:
                legacy_match = (Candidate.id == any_(bindparam('legacy_ids', legacy_ids, type_=ARRAY(String)))
                                if self.session.get_bind().dialect.name == 'postgresql'
                                else Candidate.id.in_(legacy_ids))
                matches = or_(matches, legacy_match)
            statement = statement.where(matches)
        total = self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        rows = list(self.session.scalars(
            statement.order_by(Candidate.selected_at.desc(), Candidate.id).offset(offset).limit(limit)
        ))
        return rows, total

    def strategy(self, strategy_id: str) -> Strategy | None:
        return self.session.get(Strategy, strategy_id)

    def strategies(self):
        statement = select(Strategy).where(Strategy.deleted_at.is_(None))
        return list(self.session.scalars(statement.order_by(Strategy.created_at.desc(), Strategy.id)))
