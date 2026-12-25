"""Product-wide promotions and atomic updates to the associated SKU prices."""
from dataclasses import dataclass
from decimal import Decimal
import time
from typing import Annotated

from pydantic import Field, StrictStr, model_validator
from sqlalchemy import select

from app import ledger_actions
from app.selection.models import CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.models import SourceMatch, SkuPricingPlan, SourcingDraft, SourcingTransfer
from app.sourcing.pricing import (PositiveMoney, PromotionInput, _amount, _require_read, corrected_normal, correction_for,
    listing_price, normal_price_for_listing, read_promotion, selected_cost, selected_goods_cost, selected_shipping,
    stage_values, write_promotion)
from app.sourcing.sku_codes import with_merchant_codes


class SkuPriceInput(Input):
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    normal_price: PositiveMoney = Field(alias='normalPrice')


class ProductPricingInput(PromotionInput):
    sku_prices: list[SkuPriceInput] = Field(default_factory=list, max_length=2000, alias='skuPrices')

    @model_validator(mode='after')
    def unique_skus(self):
        if len({item.sku_id for item in self.sku_prices}) != len(self.sku_prices):
            raise ValueError('SKU 重复')
        return self


@dataclass
class PricingContext:
    capture: CapturedProduct
    skus: dict
    draft: SourcingDraft | None
    decisions: dict
    matches: dict
    plans: dict
    transfer: SourcingTransfer | None

    def current_plan(self, sku_id):
        row = self.plans.get(sku_id)
        if row and row.capture_sha256 == self.capture.payload_sha256 and row.merchant_code == self.skus[sku_id].get('merchantCode'):
            return row
        return None

    def matched(self, sku_id):
        if sku_id not in self.skus or sku_id not in self.decisions or not self.skus[sku_id].get('merchantCode'):
            return False
        if self.draft.payload.get('schemaVersion') != 2:
            return self.decisions[sku_id].get('status') == 'matched'
        match = self.matches.get(sku_id)
        return bool(match and (match.ai_info or {}).get('supplierSkuId'))

    def prior_listing(self, sku_id):
        value = self.decisions.get(sku_id, {}).get('salePrice')
        return Decimal(str(value)) if value is not None else None

    def correction(self, sku_id):
        return correction_for(self.matches.get(sku_id), self.transfer, self.capture.payload_sha256,
                              self.skus[sku_id].get('merchantCode'), self.current_plan(sku_id))

    def pricing_listing(self, sku_id):
        correction = self.correction(sku_id)
        return correction['listingAmount'] if correction else self.prior_listing(sku_id)

    def normal_price(self, sku_id, discount):
        correction = self.correction(sku_id)
        if correction and discount:
            return corrected_normal(correction, discount)
        plan = self.current_plan(sku_id)
        if plan:
            return plan.normal_price
        listing = self.prior_listing(sku_id)
        return normal_price_for_listing(listing, discount) if listing is not None and discount else None

    def correction_stale(self, sku_id):
        match = self.matches.get(sku_id)
        return bool(self.transfer and self.transfer.product_id and match and isinstance(match.ai_info, dict)
                    and 'pricingCorrection' in match.ai_info and not self.correction(sku_id))


def _context(session, candidate):
    capture = session.get(CapturedProduct, candidate.id, populate_existing=True)
    if capture is None:
        raise DomainError(404, '没有采集资料')
    skus = with_merchant_codes(candidate, capture.payload, session).get('skus') or []
    skus = {sku['skuId']:sku for sku in skus if isinstance(sku, dict) and sku.get('skuId')}
    draft = session.get(SourcingDraft, candidate.id, populate_existing=True)
    decisions = {item['skuId']:item for item in draft.payload.get('skus', [])} if (
        draft and draft.capture_sha256 == capture.payload_sha256) else {}
    plans = {row.sku_id:row for row in session.scalars(select(SkuPricingPlan).where(
        SkuPricingPlan.candidate_id == candidate.id).order_by(SkuPricingPlan.sku_id)
        .execution_options(populate_existing=True))}
    matches = {row.sku_id:row for row in session.scalars(select(SourceMatch).where(
        SourceMatch.candidate_id == candidate.id, SourceMatch.library_product_id == 'operations:' + candidate.id,
        SourceMatch.selected.is_(True)).execution_options(populate_existing=True))
        if (row.ai_info or {}).get('captureVersion') == capture.payload_sha256}
    transfer = session.get(SourcingTransfer, candidate.id, populate_existing=True)
    return PricingContext(capture, skus, draft, decisions, matches, plans, transfer)


def _promotion(svc, candidate, context):
    plans = [row for sku_id in context.plans if sku_id in context.skus
             and (row := context.current_plan(sku_id)) is not None]
    return read_promotion(svc.session, candidate.id, context.capture.payload_sha256, legacy_plans=plans)


def read(svc, principal, candidate_id):
    _require_read(principal)
    candidate = svc.candidate(principal, candidate_id, snapshot=True)
    context = _context(svc.session, candidate)
    promo = _promotion(svc, candidate, context)
    skus = []
    for sku_id, sku in context.skus.items():
        plan = context.current_plan(sku_id)
        correction = context.correction(sku_id)
        correction_stale = context.correction_stale(sku_id)
        listing = None if correction_stale else context.pricing_listing(sku_id)
        if listing is None and plan is not None and not correction_stale:
            listing = plan.listing_price
        normal = None if correction_stale else context.normal_price(sku_id, promo.discount)
        selected = context.matches.get(sku_id)
        matched = context.matched(sku_id) and not correction_stale
        shipping = selected_shipping(selected, correction) if not correction_stale else None
        cost = selected_cost(selected, shipping) if not correction_stale else None
        goods_cost = selected_goods_cost(selected) if matched else None
        skus.append({'skuId':sku_id, 'name':sku.get('name') or sku_id, 'merchantCode':sku.get('merchantCode'),
            'matched':matched, 'normalPrice':_amount(normal) if normal is not None else None,
            'listingPrice':_amount(listing) if listing is not None else None, 'supplierCost':_amount(cost) if cost is not None else None,
            'supplierGoodsCost':_amount(goods_cost) if goods_cost is not None else None,
            'shipping':_amount(shipping) if shipping is not None else None, 'shippingEstimated':bool(correction),
            'pricingCorrectionStale':correction_stale,
            'priceBasis':'listing' if context.transfer or plan is None else 'normal'})
    return {'candidateId':candidate.id, 'captureVersion':context.capture.payload_sha256, 'status':promo.status,
        'version':promo.version, 'updatedAt':promo.updated_at, 'discountZhe':_amount(promo.discount) if promo.discount else None,
        'stages':promo.stages, 'transferred':bool(context.transfer and context.transfer.product_id),
        'transferPending':bool(context.transfer and not context.transfer.product_id), 'skus':skus}


def save(svc, principal, candidate_id, body):
    _require_read(principal)
    candidate = svc.candidate(principal, candidate_id, lock=True)
    context = _context(svc.session, candidate)
    if context.capture.payload_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请刷新')
    promo = _promotion(svc, candidate, context)
    if promo.version != body.expected_version:
        raise DomainError(409, '商品定价方案已更新，请刷新后重试')
    if context.transfer and not context.transfer.product_id:
        raise DomainError(409, '商品正在转入商品库，请稍后再试')
    if any(context.correction_stale(sku_id) for sku_id in context.skus):
        raise DomainError(409, '已修正的定价资料发生变化，请重新核对')
    requested = {item.sku_id:item.normal_price for item in body.sku_prices}
    if any(not context.matched(sku_id) for sku_id in requested):
        raise DomainError(409, '请先匹配需要定价的 SKU')
    if context.transfer and requested:
        # Clients may echo the prices from GET while correcting the shared gift stages.
        if body.discount_zhe != promo.discount or any(
                price != context.normal_price(sku_id, promo.discount) for sku_id, price in requested.items()):
            raise DomainError(409, '商品已转入商品库，请按现有上货价测算优惠')
        requested.clear()
    largest_gift = max((stage.gift for stage in body.stages), default=Decimal(0))
    prices = {}
    for sku_id in context.skus:
        if not context.matched(sku_id):
            continue
        current = context.current_plan(sku_id)
        previous = context.pricing_listing(sku_id)
        if sku_id in requested:
            normal = requested[sku_id]
            listing = listing_price(normal, body.discount_zhe)
        elif context.transfer and current and body.discount_zhe == promo.discount:
            normal = context.normal_price(sku_id, promo.discount)
            listing = current.listing_price
        elif current is not None and not context.transfer:
            normal = current.normal_price
            listing = listing_price(normal, body.discount_zhe)
        elif previous is not None and previous > 0:
            # Keep an existing legacy or transferred listing price. Derive
            # the effective regular price at the newly selected discount.
            listing = previous
            normal = normal_price_for_listing(listing, body.discount_zhe)
        else:
            continue
        if normal <= 0 or largest_gift > normal:
            sku = context.skus[sku_id]
            raise DomainError(422, f"新人礼金超过该 SKU 的常规售价或折后价过低（{sku.get('merchantCode') or sku_id}）")
        prices[sku_id] = normal, listing

    now = int(time.time())
    for sku_id, (normal, listing) in prices.items():
        row = context.plans.get(sku_id)
        correction = context.correction(sku_id)
        if row is None:
            row = SkuPricingPlan(candidate_id=candidate_id, sku_id=sku_id, stages=[], version=0)
            svc.session.add(row)
        row.capture_sha256 = body.capture_version
        row.merchant_code = context.skus[sku_id]['merchantCode']
        if not correction:
            row.normal_price, row.listing_price, row.discount_zhe = normal, listing, body.discount_zhe
        row.version += 1
        row.updated_at = now
        if correction:
            match = context.matches[sku_id]
            info = dict(match.ai_info)
            info['pricingCorrection'] = {**info['pricingCorrection'], 'normalPrice':_amount(normal),
                'discountZhe':_amount(body.discount_zhe), 'planVersion':row.version}
            match.ai_info = info
    if prices and not context.transfer:
        payload = dict(context.draft.payload)
        payload['skus'] = [{**item, 'salePrice':_amount(prices[item['skuId']][1])}
                           if item['skuId'] in prices else item for item in payload.get('skus', [])]
        if payload.get('schemaVersion') != 2:
            payload['ready'] = bool(payload['skus']) and all(item.get('status') == 'matched'
                and item.get('unitPrice') is not None and item.get('salePrice') is not None for item in payload['skus'])
        context.draft.payload, context.draft.updated_at = payload, now
    write_promotion(svc.session, candidate_id, body.discount_zhe, stage_values(body.stages), now)
    svc.session.flush()
    if prices and not context.transfer:
        from app.sourcing.ai_draft import report_ready
        report_ready(svc, principal, candidate_id)
    if prices:
        ledger_actions.pricing(svc, candidate, now)
    svc.commit()
    return read(svc, principal, candidate_id)
