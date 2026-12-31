"""Candidate work definitions, independent of the groups where work is found."""
import re
import time
import unicodedata
from typing import Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator
from sqlalchemy import select

from app.ledger_batches import Reservation, holder
from app.ledger_rules import CANDIDATE_TASKS, TEMPLATES, Template
from app.selection.service import DomainError, accessible
from app.task_ledger import Task, TaskType


class Definition(Template):
    label: str = Field(min_length=1, max_length=64)
    completion: str = Field(min_length=1, max_length=500)
    objectType: Literal['candidate'] = 'candidate'
    perShop: Literal[False] = False

    def snapshot(self):
        return dict(super().snapshot(), typeName=self.label, completion=self.completion)


class ProductDefinition(Definition):
    objectType: Literal['product'] = 'product'


class Define(Reservation):
    label: str = Field(min_length=1, max_length=64)
    completion: str = Field(min_length=1, max_length=500)
    steps: tuple[str, ...] = Field(default=('work', 'verify'), min_length=1, max_length=32)
    outcomes: tuple[str, ...] = Field(default=('verified',), min_length=1, max_length=16)

    @field_validator('label', 'completion')
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError('名称和完成标准不能为空')
        return value.strip()

    @model_validator(mode='after')
    def validate_definition(self):
        self.rule(1)
        if len(set(self.outcomes)) != len(self.outcomes):
            raise ValueError('终局重复')
        return self

    def rule(self, version, product=False):
        model = ProductDefinition if product else Definition
        return model(label=self.label, completion=self.completion, version=version,
                          steps=self.steps, outcomes=self.outcomes)


class Edit(Define):
    expectedVersion: int = Field(strict=True, ge=1)


def custom(kind):
    return bool(re.fullmatch('ai_[0-9a-f]{32}', kind))


def check_rework(session, principal, body):
    # The caller already holds the candidate lock. Require the actual, last closed
    # execution so that a late report or a renamed definition cannot start work.
    history = select(Task).where(
        Task.kind == body.kind, Task.source_scope == body.source,
        Task.object_type == 'candidate', Task.object_id == body.objectId, Task.shop_id == '')
    if not body.previousTaskId:
        if session.scalar(history.limit(1)):
            raise DomainError(409, '此商品已有执行，请指定原任务号返工')
        return
    prior = session.scalar(history.where(Task.id == str(body.previousTaskId)))
    if (not prior or not accessible(principal, prior.group_id)
            or not prior.closed_at or body.observedAt < prior.closed_at
            or session.scalar(history.where((Task.created_at > prior.created_at)
                              | (Task.detail['previousTaskId'].as_string() == prior.id)).limit(1))):
        raise DomainError(409, '返工需要已结束的上一轮任务号和新的执行编号')


def resolve(session, kind):
    row = session.get(TaskType, kind)
    if row is None:
        raise DomainError(404, '未找到此任务类型')
    return Definition.model_validate(row.definition)


def name_key(name):
    return ' '.join(unicodedata.normalize('NFKC', name).casefold().split())


# Software owns these events. A catalog entry is descriptive, never an AI claim grant.
AUTOMATIC_TYPES = {'listing': ('上架', '自动上架', '商品上架', '聚水潭上架'),
                   'promotion': ('优惠', '自动优惠', '新人礼金', '单品折扣', '商品优惠券', '优惠券', '店铺优惠')}


def automatic_types():
    return [dict(kind=kind, label=labels[0], perShop=TEMPLATES[kind].perShop, mode='automatic')
            for kind, labels in AUTOMATIC_TYPES.items()]


def define(session, principal, policy, body, kind=None, *, library=None, actor=None):
    key = name_key(body.label)
    reserved = {*TEMPLATES, *CANDIDATE_TASKS, *policy.templates, '上架', '优惠',
                *(name for name, _ in CANDIDATE_TASKS.values()),
                *(t.label for t in policy.templates.values() if t.label)}
    if library:
        # The same label (e.g. 完善属性) may apply to a different object after transfer.
        reserved = {*TEMPLATES, *CANDIDATE_TASKS, *policy.templates, '转入商品库', '采集', '找货源'}
    reserved.update(alias for names in AUTOMATIC_TYPES.values() for alias in names)
    if (not key or len(key) > 256 or key in {name_key(s) for s in reserved}
            or key.startswith(('pl_', 'product:')) or custom(key)):
        raise DomainError(409, '请使用与现有业务不同的名称')
    owner = actor if library else holder(principal)
    model = ProductDefinition if library else Definition
    if library:
        key = f'product:{library}:{key}'
        if len(key) > 256:
            raise DomainError(422, '类型名称过长')
    if kind:
        row = session.get(TaskType, kind, with_for_update=True)
        if not row or (library and (not row.name_key.startswith(f'product:{library}:') or row.owner != owner)
                       or not library and (not custom(row.kind) or not (principal.master or row.owner == owner))):
            raise DomainError(403, '仅创建者或管理员可以修改任务类型')
        old = model.model_validate(row.definition)
        if old.version != body.expectedVersion:
            raise DomainError(409, '任务标准已变化，请先回读')
        rule = body.rule(old.version, library)
        if rule != old:
            rule = body.rule(old.version + 1, library)
    else:
        row = session.scalar(select(TaskType).where(TaskType.name_key == key).with_for_update())
        rule = body.rule(1, library)
        if row:
            existing = model.model_validate(row.definition)
            if existing.model_copy(update={'label': body.label}) != body.rule(existing.version, library):
                raise DomainError(409, '同名任务已有其他标准，请选用原类型或另取名称')
            return row
        row = TaskType(kind=('pl_' if library else 'ai_') + uuid4().hex, owner=owner)
        session.add(row)
    row.name_key, row.definition = key, rule.model_dump(mode='json')
    row.updated_at = int(time.time())
    session.flush()
    session.refresh(row)
    if row.name_key != key or row.definition != rule.model_dump(mode='json'):
        raise DomainError(503, '任务类型回读不一致')
    return row
