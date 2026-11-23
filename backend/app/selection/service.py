from datetime import UTC, datetime, time, timedelta
import time as clock
import unicodedata
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.security.scoped_tokens import Principal
from app.selection.models import Candidate, CollectionSubmission, Group, Strategy
from app.selection.repository import Repository
from app.selection.schemas import CandidateCreate, SourceDecision, StrategyCreate, StrategyUpdate


class DomainError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def name_key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def accessible(principal: Principal, group_id: str) -> bool:
    return principal.groups is None or group_id in principal.groups


def candidate_read(row: Candidate) -> dict:
    return {
        "candidateId": row.id, "platform": row.platform, "productId": row.product_id,
        "categoryPath": row.category_path, "groupId": row.group_id,
        "sourceStatus": row.source_status, "sourceReference": row.source_reference,
        "sourceNote": row.source_note, "selectedAt": row.selected_at, "updatedAt": row.updated_at,
    }


def strategy_read(row: Strategy) -> dict:
    return {"strategyId": row.id, "name": row.name, "conditions": row.conditions,
            "enabled": row.enabled, "version": row.version, "createdAt": row.created_at,
            "updatedAt": row.updated_at}


class SelectionService:
    def __init__(self, session: Session):
        self.session = session
        self.repo = Repository(session)

    def commit(self):
        try:
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            raise DomainError(409, "名称或商品已存在") from None

    def group(self, principal: Principal, group_id: str) -> Group:
        row = self.repo.group(group_id)
        if row is None or not accessible(principal, group_id):
            raise DomainError(404, "分组不存在")
        return row

    def candidate(self, principal: Principal, candidate_id: str, *, lock: bool = False) -> Candidate:
        statement = select(Candidate).where(Candidate.id == candidate_id)
        if lock:
            statement = statement.with_for_update()
        row = self.session.scalar(statement)
        if row is None or not accessible(principal, row.group_id):
            raise DomainError(404, "候选商品不存在")
        return row

    def groups(self, principal: Principal):
        return [{"groupId": row.id, "name": row.name, "purpose": row.purpose, "productCount": count}
                for row, count in self.repo.groups(principal.groups)]

    def create_group(self, principal: Principal, name: str, purpose: str):
        if principal.groups is not None:
            raise DomainError(403, "限定分组的 Token 不能创建分组")
        row = Group(id=str(uuid4()), name=name, name_key=name_key(name), purpose=purpose,
                    created_at=int(clock.time()))
        self.session.add(row)
        self.commit()
        return {"groupId": row.id, "name": row.name, "purpose": row.purpose, "productCount": 0}

    def rename_group(self, principal: Principal, group_id: str, name: str):
        row = self.group(principal, group_id)
        row.name, row.name_key = name, name_key(name)
        self.commit()
        count = self.session.scalar(select(func.count()).select_from(Candidate).where(Candidate.group_id == row.id)) or 0
        return {"groupId": row.id, "name": row.name, "purpose": row.purpose, "productCount": count}

    def delete_group(self, principal: Principal, group_id: str):
        row = self.group(principal, group_id)
        count = self.session.scalar(select(func.count()).select_from(Candidate).where(Candidate.group_id == row.id))
        if count:
            raise DomainError(409, "分组内还有商品，请先移动商品")
        self.session.delete(row)
        self.commit()

    def candidates(self, principal: Principal, group_id: str | None, today: bool, offset: int, limit: int):
        if group_id is not None:
            self.group(principal, group_id)
        start = end = None
        if today:
            zone = ZoneInfo("Asia/Shanghai")
            local_today = datetime.now(zone).date()
            start = int(datetime.combine(local_today, time.min, zone).astimezone(UTC).timestamp())
            end = int(datetime.combine(local_today + timedelta(days=1), time.min, zone).astimezone(UTC).timestamp())
        rows, total = self.repo.candidates(principal.groups, group_id, start, end, offset, limit)
        return {"items": [candidate_read(row) for row in rows], "total": total, "offset": offset, "limit": limit}

    def create_candidate(self, principal: Principal, body: CandidateCreate):
        group = self.group(principal, str(body.group_id))
        if group.purpose == "ready":
            raise DomainError(409, "请先确认货源，再移入待采集分组")
        now = int(clock.time())
        row = Candidate(id=str(uuid4()), platform=body.platform, product_id=body.product_id,
                        category_path=body.category_path, group_id=group.id, source_status="pending",
                        selected_at=now, updated_at=now)
        self.session.add(row)
        self.commit()
        return candidate_read(row)

    def delete_candidate(self, principal: Principal, candidate_id: str):
        row = self.candidate(principal, candidate_id, lock=True)
        submission = self.session.scalar(select(CollectionSubmission).where(
            CollectionSubmission.candidate_id == row.id).with_for_update())
        if submission is not None:
            if submission.state != 'completed' or submission.item_status not in {'saved', 'exists', 'skipped', 'failed'}:
                raise DomainError(409, '采集尚未结束或结果待确认，暂不能删除')
            # The collector and product library keep their own records. Remove
            # only this candidate's completed local handoff association.
            self.session.delete(submission)
            self.session.flush()
        self.session.delete(row)
        self.commit()

    def decide_source(self, principal: Principal, candidate_id: str, body: SourceDecision):
        row = self.candidate(principal, candidate_id, lock=True)
        group = self.group(principal, row.group_id)
        if body.status != "approved" and group.purpose == "ready":
            raise DomainError(409, "请先将商品移出待采集分组")
        row.source_status = body.status
        row.source_reference = body.reference
        row.source_note = body.note
        row.updated_at = int(clock.time())
        self.commit()
        return candidate_read(row)

    def move_candidate(self, principal: Principal, candidate_id: str, group_id: str):
        row = self.candidate(principal, candidate_id, lock=True)
        target = self.group(principal, group_id)
        if target.purpose == "ready" and row.source_status != "approved":
            raise DomainError(409, "请先确认货源，再移入待采集分组")
        row.group_id = target.id
        row.updated_at = int(clock.time())
        self.commit()
        return candidate_read(row)

    @staticmethod
    def allow_strategies(principal: Principal):
        if principal.groups is not None:
            raise DomainError(403, "限定分组的 Token 暂不能管理策略")

    def strategies(self, principal: Principal):
        self.allow_strategies(principal)
        return [strategy_read(row) for row in self.repo.strategies()]

    def create_strategy(self, principal: Principal, body: StrategyCreate):
        self.allow_strategies(principal)
        now = int(clock.time())
        row = Strategy(id=str(uuid4()), name=body.name, name_key=name_key(body.name),
                       conditions=body.conditions.model_dump(mode="json", by_alias=True),
                       enabled=body.enabled, version=1, created_at=now, updated_at=now)
        self.session.add(row)
        self.commit()
        return strategy_read(row)

    def update_strategy(self, principal: Principal, strategy_id: str, body: StrategyUpdate):
        self.allow_strategies(principal)
        row = self.session.scalar(select(Strategy).where(Strategy.id == strategy_id).with_for_update())
        if row is None:
            raise DomainError(404, "选品策略不存在")
        if row.version != body.expected_version:
            raise DomainError(409, "策略已更新，请刷新后重试")
        row.name, row.name_key = body.name, name_key(body.name)
        row.conditions = body.conditions.model_dump(mode="json", by_alias=True)
        row.enabled = body.enabled
        row.version += 1
        row.updated_at = int(clock.time())
        self.commit()
        return strategy_read(row)
