"""Versioned shadow rules. No dispatch or platform operations."""
from dataclasses import dataclass
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.selection.models import Group

# Only names on installation of the old pilot; no matching on group display text.
LEGACY_WINDOW = 13
SOURCE = 'operations'
SOURCING = 'sourcing'
GROUP_RULES = {
    'off': ('不自动登记', None, None),
    'sourcing': ('找货源 · 图搜至判定', 'intake', 'entry'),
    'sourcing.price': ('找货源 · 继续补价', 'price', 'continue'),
    'sourcing.review': ('找货源 · 待人工', 'judgment', 'review'),
    'sourcing.reject': ('找货源 · 淘汰', 'rejected', 'terminal'),
    'collection': ('采集 · 校验后保存', 'capture', 'external'),
    'attributes': ('完善属性 · 回读确认', 'check', 'external'),
}


@dataclass(frozen=True)
class GroupRule:
    key: str
    window: int | None

    @property
    def mode(self):
        return GROUP_RULES[self.key][2]

    @property
    def step(self):
        return GROUP_RULES[self.key][1]


def category_groups(session):
    # The unified action observer tracks the actual work. Keep the old bindings
    # intact for old installations and rollback, never infer progress from them.
    return bool(session.info.get('shared_ledger') and session.info.get('ledger_candidate_actions'))


def bindings(session):
    if category_groups(session):
        return {}
    legacy = session.info.get('sourcing_ledger_groups', ())
    rules = {gid: GroupRule(SOURCING, LEGACY_WINDOW) for gid in legacy}
    if session.info.get('shared_ledger'):
        for gid, key, window in session.execute(select(Group.id, Group.ledger_rule, Group.ledger_window)
                                               .where(Group.ledger_rule.is_not(None))):
            # Custom templates are externally driven, never sourcing entries.
            rules[gid] = GroupRule(key if key in GROUP_RULES else 'off', window)
    return rules


def entries(session):
    return {gid: r for gid, r in bindings(session).items() if r.mode == 'entry'}


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class Template(Strict):
    label: str | None = Field(default=None, min_length=1, max_length=64)
    version: int = Field(default=1, ge=1)
    objectType: Literal['product','candidate']
    perShop: bool = False
    steps: tuple[str, ...] = Field(min_length=1)
    outcomes: tuple[str, ...] = Field(min_length=1)

    def snapshot(self):
        return {'steps': list(self.steps)}

    @model_validator(mode='after')
    def valid(self):
        if any(not re.fullmatch('[a-z][a-z_]{0,30}', key) for key in (*self.steps, *self.outcomes)):
            raise ValueError('invalid step or outcome')
        if len(set(self.steps)) != len(self.steps):
            raise ValueError('duplicate step')
        return self


TEMPLATES = {
    'listing': Template(objectType='product', perShop=True,
                        steps=('prepare','submit','verify'), outcomes=('warehouse_saved','published','draft_saved')),
    'collection': Template(objectType='candidate', steps=('capture','validate','save'), outcomes=('saved',)),
    'attributes': Template(objectType='candidate', steps=('check','fill','verify'), outcomes=('verified',)),
    'promotion': Template(objectType='product', perShop=True, steps=('prepare','apply','verify'), outcomes=('verified',)),
}

# These choices do not grant access to a product library or change a group's observer.
CANDIDATE_TASKS = {
    'collection': ('采集', TEMPLATES['collection']),
    SOURCING: ('找货源', Template(objectType='candidate', steps=('search', 'price', 'judgment'),
                               outcomes=('approved', 'ready', 'rejected'))),
    'attributes': ('完善属性', TEMPLATES['attributes']),
    'pricing': ('定价', Template(objectType='candidate', steps=('calculate', 'verify'), outcomes=('verified',))),
    'transfer': ('转入商品库', Template(objectType='candidate', steps=('prepare', 'verify'), outcomes=('transferred',))),
}


class Grant(Strict):
    principal: str = Field(min_length=1, max_length=64)
    source: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')
    kind: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    groups: tuple[UUID, ...]
    allGroups: bool = False
    shops: tuple[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,31}$")], ...] = ()
    window: int | None = Field(default=None, ge=1, le=2147483647)
    windowId: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    partnerId: UUID | None = None


PROMOTION_SOURCE = 'douyin-marketing'


class MarketingScope(Strict):
    shopId: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    groupId: UUID
    since: int = Field(strict=True, gt=0)
    window: int | None = Field(default=None, ge=1, le=2147483647)


class Policy(Strict):
    # Dedicated library service principal per source. No candidate, shop or platform grants.
    productReporters: dict[Annotated[str, Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')],
                           Annotated[str, Field(min_length=1, max_length=64)]] = Field(default_factory=dict)
    listingReporter: str | None = Field(default=None, min_length=1, max_length=64)
    listingSince: int | None = Field(default=None, strict=True, gt=0)
    promotionSince: int | None = Field(default=None, strict=True, gt=0)
    marketing: tuple[MarketingScope, ...] = ()
    grants: tuple[Grant, ...] = ()
    templates: dict[str, Template] = Field(default_factory=dict)

    @model_validator(mode='after')
    def validate_templates(self):
        if ({SOURCE, PROMOTION_SOURCE} & self.productReporters.keys()
                or len(set(self.productReporters.values())) != len(self.productReporters)):
            raise ValueError('invalid product reporter binding')
        if bool(self.listingReporter) != bool(self.listingSince):
            raise ValueError('listing receiver requires an explicit start time')
        if (self.templates.keys() & (TEMPLATES.keys() | GROUP_RULES.keys())
                or any(re.fullmatch('pl_[0-9a-f]{32}', k) or not re.fullmatch('[a-z][a-z0-9_-]{0,39}', k)
                       for k in self.templates)):
            raise ValueError('reserved template')
        if len({s.shopId for s in self.marketing}) != len(self.marketing):
            raise ValueError('duplicate marketing scope')
        for grant in self.grants:
            if (not grant.groups and not grant.allGroups or
                    grant.allGroups and (grant.groups or not (grant.kind == 'listing' or
                        grant.kind == 'promotion' and grant.source == PROMOTION_SOURCE))):
                raise ValueError('only shop work may follow all authorized groups')
            if grant.windowId and grant.kind != 'listing':
                raise ValueError('only listing has a worker window')
            if grant.kind == SOURCING and grant.source == SOURCE and not grant.shops:
                # Sourcing belongs to the internal observer. Other actors may only read it.
                continue
            rule = self.template(grant.kind)
            if (not rule or rule.perShop != bool(grant.shops)
                    or (rule.objectType == 'candidate') != (grant.source == SOURCE)):
                raise ValueError('invalid grant')
        return self

    def promotion_windows(self):
        """Use existing shop grants. A shared shop has no inferred owner."""
        windows = {}
        if self.promotionSince:
            for grant in self.grants:
                if grant.kind == 'promotion' and grant.source == PROMOTION_SOURCE:
                    for shop in grant.shops:
                        values = windows.setdefault(shop, set())
                        if grant.window is not None:
                            values.add(grant.window)
        return {shop: next(iter(values)) if len(values) == 1 else None for shop, values in windows.items()}

    def observes(self, kind, source, shop):
        return (kind == 'promotion' and source == PROMOTION_SOURCE and
                (shop in self.promotion_windows() or any(s.shopId == shop for s in self.marketing)))

    def template(self, kind):
        return TEMPLATES.get(kind) or self.templates.get(kind)


def load_policy(settings):
    path = settings.ledger_policy_file
    return Policy.model_validate_json(path.read_bytes()) if path else Policy()


def promotion_shops(policy, principal):
    """A grant never gives marketing permissions. Parent scopes can only narrow a child's."""
    def allowed(identity):
        return {shop for g in policy.grants if g.principal == identity and g.kind == 'promotion'
                and g.source == PROMOTION_SOURCE for shop in g.shops}
    shops = allowed(principal.token_id)
    for parent in principal.ancestors:
        shops.intersection_update(allowed(parent))
    return shops


def group_rules(session):
    path = session.info.get('ledger_policy_file')
    if not path:
        return GROUP_RULES
    try:
        policy = Policy.model_validate_json(path.read_bytes())
    except (ValueError, OSError):
        # A broken optional grant file cannot block the existing group list.
        return GROUP_RULES
    return {**GROUP_RULES, **{name: (rule.label or name, rule.steps[0], 'external')
            for name, rule in policy.templates.items() if rule.objectType == 'candidate'}}
