"""Account-independent pricing plans, shared by listing and promotion readers."""
import ast
import operator
import time
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
from typing import Annotated

from pydantic import Field, StrictStr, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError

from app.marketing.models import ShopPricing
from app.selection.schemas import Input
from app.selection.service import DomainError

ShopId = Annotated[StrictStr, Field(pattern=r'^[1-9][0-9]{0,31}$')]
Money = Annotated[Decimal, Field(max_digits=12, decimal_places=2, allow_inf_nan=False)]


class Offer(Input):
    type: StrictStr = Field(min_length=1, max_length=80)
    content: StrictStr = Field(min_length=1, max_length=500)


# Expressions are data. Only decimal arithmetic over the displayed fields is supported.
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
NAMES = {'货款', '固定加价', '定价系数', '实际运费', '预留运费', '折扣'}


def expression(text, names):
    normalized = text.strip().translate(str.maketrans('×÷（）＋－', '*/()+-'))
    try:
        tree = ast.parse(normalized, mode='eval')
    except (SyntaxError, ValueError):
        raise ValueError('请检查公式的括号和运算符') from None

    def parse(node):
        if isinstance(node, ast.Name) and node.id in names:
            return lambda values: values[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            raw = ast.get_source_segment(normalized, node)
            if raw.replace('.', '', 1).isdecimal():
                number = Decimal(raw)
                return lambda values: number
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            arg = parse(node.operand)
            return lambda values: -arg(values)
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            left, right, op = parse(node.left), parse(node.right), OPS[type(node.op)]
            return lambda values: op(left(values), right(values))
        raise ValueError('公式只支持所列字段、数字、括号和加减乘除')

    return parse(tree.body)


class Terms(Input):
    markup: Money
    reserve: Money = Field(ge=0)
    coefficient: Decimal = Field(gt=0, allow_inf_nan=False, max_digits=12, decimal_places=6)
    discountZhe: Decimal | None = Field(default=None, gt=0, le=10, decimal_places=2)
    targetFormula: StrictStr = Field(min_length=1, max_length=240)
    listingFormula: StrictStr = Field(min_length=1, max_length=240)
    offers: list[Offer] = Field(default_factory=list)

    @model_validator(mode='after')
    def validate_formulas(self):
        if any(item.type == '商品折扣' for item in self.offers):
            raise ValueError('商品折扣在定价区填写一次即可')
        calculator(self)
        return self


def calculator(terms):
    target = expression(terms.targetFormula, NAMES)
    listing = expression(terms.listingFormula, NAMES | {'成交价'})
    constants = {'固定加价': terms.markup, '定价系数': terms.coefficient, '预留运费': terms.reserve,
                 '折扣': (terms.discountZhe or Decimal(10)) / 10}

    def calculate(cost, shipping):
        values = {**constants, '货款': cost, '实际运费': shipping}
        with localcontext() as ctx:
            ctx.prec, ctx.rounding = 40, ROUND_HALF_UP
            try:
                values['成交价'] = target(values).quantize(Decimal('0.01'))
                price = listing(values).quantize(Decimal('0.01'))
            except DecimalException:
                raise DomainError(422, '公式无法计算，请核对除数和金额') from None
        if price <= 0:
            raise DomainError(422, '上架标价必须为正数，请核对公式结果')
        return {'targetPrice': format(values['成交价'], '.2f'), 'price': format(price, '.2f')}
    return calculate


class Preview(Input):
    terms: Terms
    goodsCost: Money = Field(ge=0)
    shipping: Money = Field(ge=0)


def offers(terms):
    if not terms:
        return []
    discount = terms.get('discountZhe')
    return ([{'type': '商品折扣', 'content': str(discount) + '折'}] if discount else []) + terms['offers']


class Target(Input):
    platformShopId: ShopId
    expectedVersion: int = Field(ge=0, strict=True)


class SavePricing(Input):
    shops: list[Target] = Field(min_length=1)
    terms: Terms | None

    @model_validator(mode='after')
    def unique_shops(self):
        if len({x.platformShopId for x in self.shops}) != len(self.shops):
            raise ValueError('同一家店铺只能选择一次')
        return self


def inventory(rows):
    """Prefer a working connection, never join by display name or device ID."""
    result = {}
    for row in rows:
        sid = row.get("platformShopId") or ""
        if not (sid.isascii() and sid.isdigit() and len(sid) <= 32 and not sid.startswith('0')):
            continue
        prev = result.get(sid)
        if not prev or (row['available'], bool(row['shopName'])) > (prev['available'], bool(prev['shopName'])):
            result[sid] = {'shopName': row['shopName'], 'available': row['available']}
    return result


def latest(session, ids=None):
    # Fetch only the latest revision bodies.
    if ids is not None and not ids:
        return {}
    key = ShopPricing.platform_shop_id
    if ids is not None and len(ids) == 1:
        sid = next(iter(ids))
        current = session.scalar(select(ShopPricing).where(key == sid).order_by(ShopPricing.version.desc()).limit(1))
        return {sid: current} if current else {}
    maxima = select(key, func.max(ShopPricing.version).label('v')).group_by(key)
    if ids is not None:
        maxima = maxima.where(key.in_(ids))
    m = maxima.subquery()
    stmt = select(ShopPricing).join(m, and_(key == m.c.platform_shop_id, ShopPricing.version == m.c.v))
    return {row.platform_shop_id: row for row in session.scalars(stmt)}


def view(sid, live, saved):
    terms = saved.terms if saved else None
    return {'platformShopId': sid, 'shopName': live.get('shopName') or (saved.shop_name if saved else ''),
            'available': live.get('available', False), 'configured': terms is not None, 'terms': terms,
            'offers': offers(terms), 'version': saved.version if saved else 0, 'updatedAt': saved.updated_at if saved else None}


def read(session, rows, principal, sid=None):
    live = inventory(rows)
    # An ordinary reader can only see shops in the current authorised inventory.
    ids = None if principal.master else set(live)
    if sid is not None:
        if not principal.master and sid not in live:
            raise DomainError(404, '未找到授权店铺')
        ids = {sid}
    saved = latest(session, ids)
    keys = set(live) | set(saved)
    if sid:
        if sid not in keys:
            raise DomainError(404, '未找到授权店铺')
        keys = {sid}
    return {'canEdit': principal.master,
            'shops': [view(key, live.get(key, {}), saved.get(key)) for key in sorted(keys)]}


def save(session, rows, principal, body):
    live = inventory(rows)
    targets = {t.platformShopId: t.expectedVersion for t in body.shops}
    saved = latest(session, set(targets))
    now = int(time.time())
    changed = []
    for sid, expected in sorted(targets.items()):
        old = saved.get(sid)
        if not old and sid not in live:
            raise DomainError(404, '店铺尚未由工作站同步')
        current = Terms.model_validate(old.terms) if old and old.terms is not None else None
        if current == body.terms:
            continue
        if (old.version if old else 0) != expected:
            raise DomainError(409, '店铺配置已更新，请刷新后核对')
        changed.append(ShopPricing(platform_shop_id=sid, version=expected + 1,
            shop_name=live.get(sid, {}).get('shopName') or (old.shop_name if old else ''),
            updated_at=now, updated_by=principal.token_id or 'master',
            terms=body.terms.model_dump(mode='json') if body.terms else None))
    session.add_all(changed)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise DomainError(409, '店铺配置已更新，请刷新后核对') from None
    after = latest(session, set(targets))
    return {'changed': len(changed), 'shops': [view(sid, live.get(sid, {}), after.get(sid)) for sid in targets]}


class AddedSku(Input):
    goodsCost: Decimal = Field(ge=0, max_digits=17, decimal_places=2, allow_inf_nan=False)
    shipping: Decimal = Field(ge=0, max_digits=17, decimal_places=2, allow_inf_nan=False)


class QuoteInput(Input):
    source: StrictStr = Field(min_length=1, max_length=48)
    productId: StrictStr = Field(pattern=r'^manual:[0-9]+$')
    candidateId: StrictStr = Field(min_length=36, max_length=36)
    draftHash: StrictStr = Field(pattern=r'^[0-9a-f]{64}$')
    captureVersion: StrictStr = Field(pattern=r'^[0-9a-f]{64}$')
    platformShopId: ShopId
    jstShopId: ShopId
    addedSkus: dict[Annotated[StrictStr, Field(min_length=1, max_length=200)], AddedSku] = Field(default_factory=dict)


def quote(session, body):
    """A quote is a read. Only the existing per-shop receipt path creates a ledger entry."""
    from app.sourcing.models import SourcingTransfer
    transfer = session.get(SourcingTransfer, body.candidateId)
    if (not transfer or not transfer.cost_snapshot or transfer.product_id != body.productId
            or transfer.capture_sha256 != body.captureVersion or transfer.draft_sha256 != body.draftHash):
        raise DomainError(409, '请核对商品与转入的货源版本')
    plan = latest(session, [body.platformShopId]).get(body.platformShopId)
    if not plan or not plan.terms:
        raise DomainError(409, '该店铺尚未设置定价')
    calculate = calculator(Terms.model_validate(plan.terms))
    costs = transfer.cost_snapshot.copy()
    for code, item in body.addedSkus.items():
        if code in costs:
            raise DomainError(409, '新增规格的商家编码已在原转入记录中')
        costs[code] = dict(goodsCost=format(item.goodsCost, 'z.2f'), quantity=1,
                           shipping=format(item.shipping, 'z.2f'))
    skus = []
    for code, row in costs.items():
        if row.get('shipping') is None:
            raise DomainError(409, '该规格的实际运费尚未确认')
        amounts = calculate(Decimal(row['goodsCost']), Decimal(row['shipping']))
        skus.append({'merchantCode': code, **row, **amounts})
    return {**body.model_dump(exclude={'addedSkus'}), 'version': plan.version, 'terms': plan.terms, 'skus': skus}
