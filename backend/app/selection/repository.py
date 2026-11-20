from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.selection.models import Candidate, Group, Strategy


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

    def candidates(self, allowed: frozenset[str] | None, group_id: str | None, start: int | None,
                   end: int | None, offset: int, limit: int):
        statement = select(Candidate)
        if allowed is not None:
            statement = statement.where(Candidate.group_id.in_(allowed))
        if group_id is not None:
            statement = statement.where(Candidate.group_id == group_id)
        if start is not None and end is not None:
            statement = statement.where(Candidate.selected_at >= start, Candidate.selected_at < end)
        total = self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        rows = list(self.session.scalars(
            statement.order_by(Candidate.selected_at.desc(), Candidate.id).offset(offset).limit(limit)
        ))
        return rows, total

    def strategy(self, strategy_id: str) -> Strategy | None:
        return self.session.get(Strategy, strategy_id)

    def strategies(self):
        return list(self.session.scalars(select(Strategy).order_by(Strategy.created_at.desc(), Strategy.id)))
