"""Authenticated observation API. No queue or platform client is reachable here."""
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, ValidationError
from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.exc import IntegrityError

from app.ledger_rules import Policy, Strict
from app.reporting.events import digest, event_id
from app.reporting.models import ReportingOutbox
from app.security.access import require_api_access, require_permission
from app.security.scoped_tokens import Principal
from app.selection.api import Service
from app.selection.models import Candidate, Group
from app.selection.service import DomainError
from app.task_ledger import DAY, Task, advance, current, registration

router = APIRouter(prefix='/api/v1/task-ledger', tags=['task-ledger'])
Reporter = Annotated[Principal, Depends(require_permission('ledger.report'))]
Reader = Annotated[Principal, Depends(require_api_access)]
Code = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_-]{0,39}$')]
Reason = Literal['expired','verify','network','missing_data','rule','rejected','unconfirmed','conflict','system']


class Observation(Strict):
    eventId: str = Field(pattern=r'^[a-zA-Z0-9._:-]{1,128}$')
    attemptId: UUID
    observedAt: int = Field(strict=True, gt=0)


class Register(Observation):
    kind: Code
    source: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')
    groupId: UUID
    objectId: str = Field(pattern=r'^[a-zA-Z0-9:_-]{1,160}$')
    shopId: str | None = Field(default=None, pattern=r'^[1-9][0-9]{0,31}$')
    goal: Code


class Change(Observation):
    taskId: UUID
    sequence: int = Field(strict=True, ge=2, le=2147483647)
    state: Literal['running','retry','review','completed','failed']
    step: Code
    reason: Reason | None = None
    resultType: Literal['executed','reused','business'] | None = None
    evidenceSha256: str | None = Field(default=None, pattern='^[0-9a-f]{64}$')
    previousAttemptId: UUID | None = None
    outcome: Code | None = None
    verified: bool = False


def _policy(settings, principal):
    if not settings.shared_ledger or not settings.ledger_policy_file:
        raise DomainError(403, '未开放此来源的账本访问')
    try:
        policy = Policy.model_validate_json(settings.ledger_policy_file.read_bytes())
    except (OSError, ValidationError):
        raise DomainError(503, '账本授权配置不可用') from None
    identity = 'master' if principal.master else principal.token_id
    return policy, [g for g in policy.grants if g.principal == identity]


def visible(settings, principal):
    if principal.master:
        return true()
    if not principal.has('ledger.read'):
        raise DomainError(403, '没有账本读取权限')
    _, grants = _policy(settings, principal)
    scope = or_(false(), *(and_(Task.kind == g.kind, Task.source_scope == g.source,
            Task.group_id.in_([str(i) for i in g.groups]), Task.shop_id.in_(g.shops or ('',))) for g in grants))
    return scope if principal.groups is None else and_(scope, Task.group_id.in_(principal.groups))


def _authority(settings, principal, kind, source, gid, shop):
    policy, grants = _policy(settings, principal)
    matches = [g for g in grants if (g.kind,g.source)==(kind,source) and UUID(gid) in g.groups
               and shop in (g.shops or ('',))]
    if not policy.template(kind) or len(matches)!=1 or principal.groups is not None and gid not in principal.groups:
        raise DomainError(403, '任务范围未授权')
    return policy.template(kind), matches[0].window


def _receipt(session, body):
    # Incoming IDs can be 64-byte hashes. Namespace once, retaining the original in the digest.
    key = event_id('ledger-observation:' + body.eventId)
    sha = digest(body.model_dump(mode='json'))
    prior = session.get(ReportingOutbox, key)
    if prior and (prior.state != 'recorded' or prior.request_sha256 != sha):
        raise DomainError(409, '重复事件内容冲突')
    return key, sha, prior.payload if prior else None


def _save(session, body, task, key, sha):
    # Retain only a compact ACK and hash. The existing sender leases pending rows only.
    reply = dict(taskId=task.id, sequence=task.sequence, state=task.state, step=task.step)
    now = int(time.time())
    session.add(ReportingOutbox(event_id=key, payload=reply, request_sha256=sha, state='recorded',
                                ordering_key='ledger:'+task.id, state_sequence=task.sequence,
                                attempts=0, created_at=now, available_at=now))
    try:
        session.flush()
        session.refresh(task)
        row = session.get(ReportingOutbox, key, populate_existing=True)
        if not row or row.payload != reply or (task.sequence, task.state, task.step) != (
                reply['sequence'], reply['state'], reply['step']):
            raise DomainError(503, '账本写后核对失败')
        session.commit()
    except IntegrityError:
        session.rollback()
        prior = _receipt(session, body)[2]
        if prior:
            return prior
        raise DomainError(409, '当前对象已有任务，请先回读') from None
    return reply


@router.post('/register')
def register(body: Register, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    gid, shop = str(body.groupId), body.shopId or ''
    rule, window = _authority(request.app.state.settings, principal, body.kind, body.source, gid, shop)
    def observed(reply):
        request.state.log_context = dict(ledger_task_id=reply["taskId"], attempt_id=body.attemptId,
                                         shop_id=shop or None, group_id=gid)
        return reply

    key, sha, prior = _receipt(session, body)
    if prior:
        return observed(prior)
    now = int(time.time())
    if body.goal not in rule.outcomes or not now - 90*DAY <= body.observedAt <= now + 60:
        raise DomainError(422, '任务目标或时间无效')
    if rule.objectType == 'candidate':
        candidate = session.get(Candidate, body.objectId)
        group = session.get(Group, gid)
        if not candidate or candidate.group_id != gid or not group or group.ledger_rule != body.kind:
            raise DomainError(409, '候选商品与登记组或规则不一致')
    if session.scalar(select(Task.id).where(Task.kind==body.kind, Task.source_scope==body.source,
            Task.object_type==rule.objectType, Task.object_id==body.objectId, Task.shop_id==shop,
            or_(Task.attempt_id==str(body.attemptId), Task.detail['initialAttempt'].as_string()==str(body.attemptId)))):
        prior = _receipt(session, body)[2]
        if prior:
            return observed(prior)
        raise DomainError(409, '执行尝试已登记，请先回读')
    if current(session, body.kind, rule.objectType, body.objectId, body.source, shop):
        prior = _receipt(session, body)[2]
        if prior:
            return observed(prior)
        raise DomainError(409, '上轮任务未结束，请先核实')
    task = registration(kind=body.kind, window=window, object_type=rule.objectType, object_id=body.objectId,
                        group=gid, origin='external', now=body.observedAt, step=rule.steps[0], event=key)
    task.source_scope, task.shop_id = body.source, shop
    task.attempt_id, task.rule_version = str(body.attemptId), rule.version
    task.detail = {'goal':body.goal, 'steps':list(rule.steps), 'initialAttempt':str(body.attemptId)}
    session.add(task)
    return observed(_save(session, body, task, key, sha))


@router.post('/events')
def change(body: Change, request: Request, svc: Service, principal: Reporter):
    session = svc.session
    task = session.get(Task, str(body.taskId), with_for_update=True)
    if not task or task.origin != 'external':
        raise DomainError(404, '未找到外部登记任务')
    _authority(request.app.state.settings, principal, task.kind, task.source_scope, task.group_id, task.shop_id)
    request.state.log_context = dict(ledger_task_id=task.id, attempt_id=body.attemptId,
                                     shop_id=task.shop_id or None, group_id=task.group_id)
    key, sha, prior = _receipt(session, body)
    if prior:
        return prior
    if task.closed_at is not None or task.sequence+1 != body.sequence:
        raise DomainError(409, '任务已结束或序号不连续，请回读')
    steps = task.detail['steps']
    if (body.step not in steps or not (task.progress_at or task.created_at) <= body.observedAt <= int(time.time())+60
            or body.observedAt < task.created_at):
        raise DomainError(409, '步骤或时间无效')
    terminal = body.state in ('completed','failed')
    attempt = str(body.attemptId)
    retry = attempt != task.attempt_id
    if retry:
        if (str(body.previousAttemptId) != task.attempt_id or task.state != 'retry' or body.state != 'running'
                or attempt in task.detail.get('pastAttempts', [])):
            raise DomainError(409, '执行尝试不匹配')
    elif body.previousAttemptId or steps.index(body.step) < steps.index(task.step) or (
            task.state == 'retry' and body.state == 'running'):
        raise DomainError(409, '过期尝试或步骤倒退')
    if task.state == 'review' and not (terminal and body.verified and body.evidenceSha256):
        raise DomainError(409, '结果待核实，只接受有证据的核实结论')
    if (body.reason in ('unconfirmed','conflict') and body.state!='review'
            or bool(body.reason) != (body.state in ('review','retry','failed'))):
        raise DomainError(422, '异常原因与状态不符')
    if terminal != bool(body.resultType) or terminal and not body.evidenceSha256:
        raise DomainError(422, '终态必须带结果类型和证据摘要')
    if body.state=='completed':
        if body.step != steps[-1] or not body.verified or body.outcome != task.detail['goal']:
            raise DomainError(409, '未核实目标结果')
    elif body.outcome or body.state in ('failed', 'retry') and not (body.verified and body.evidenceSha256):
        raise DomainError(409, '失败或重试前须核实执行结果')
    if retry:
        task.detail = {**task.detail, 'pastAttempts': [*task.detail.get('pastAttempts', []), task.attempt_id]}
        task.attempt_id = attempt
    advance(task, body.observedAt, body.state, body.step, body.reason,
            evidence={'digest':body.evidenceSha256}, retries=task.retries+int(retry), force=True)
    if terminal:
        task.result_type, task.closed_at = body.resultType, int(time.time())
        task.detail = {**task.detail, 'outcome':body.outcome}
    return _save(session, body, task, key, sha)


@router.get('/summary')
def summary(request: Request, svc: Service, principal: Reader, kind: str | None = None,
            groupId: UUID | None = None, shopId: str | None = None, window: int | None = None):
    dims = (Task.kind, Task.state, Task.step, Task.result_type, Task.reason)
    query = select(*dims, func.count()).where(visible(request.app.state.settings, principal))
    for col, val in ((Task.kind, kind),(Task.group_id,str(groupId) if groupId else None),
                     (Task.shop_id,shopId),(Task.owner_window,window)):
        if val is not None:
            query = query.where(col==val)
    return {'items':[dict(kind=k,state=s,step=p,resultType=r,reason=e,count=n)
                     for k,s,p,r,e,n in svc.session.execute(query.group_by(*dims))]}
