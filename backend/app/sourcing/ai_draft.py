"""AI decisions use the same supplier links and matches as the workspace."""
import re
import time
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import Field, StrictStr, field_validator, model_validator
from sqlalchemy import select, update

from app import ledger_actions
from app.reporting.events import digest
from app.selection.models import Candidate, CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.sourcing.models import ProductPricingPlan, SourceMatch, SourceOffer, SkuPricingPlan, SourcingDraft, SourcingJob, SourcingTransfer
from app.sourcing.schemas import OfferInput, SupplyQuantity
from app.sourcing.sku_codes import with_merchant_codes
from app.sourcing.supplier_images import supplier_sku_images


Money = Annotated[Decimal, Field(gt=0, le=9999999999, max_digits=12, decimal_places=2)]
OptionalCost = Annotated[Decimal, Field(ge=0, le=9999999999, max_digits=12, decimal_places=2)]


def canonical_1688(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or parsed.hostname != 'detail.1688.com' or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or re.fullmatch(r'/offer/\d{5,30}\.html', parsed.path) is None):
            raise ValueError('货源链接无效')
    except (ValueError, TypeError):
        raise ValueError('货源链接无效') from None
    return value


class SkuOffer(Input):
    quote_id: UUID | None = Field(default=None, alias='quoteId')
    offer_url: Annotated[StrictStr, Field(min_length=1, max_length=2048, alias='offerUrl')]
    supplier_sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='supplierSkuId')]
    supplier_spec: Annotated[StrictStr, Field(min_length=1, max_length=300, alias='supplierSpec')]
    unit_price: OptionalCost | None = Field(default=None, alias='unitPrice')
    shipping: OptionalCost | None = None
    quantity: SupplyQuantity = 1
    ai_score: Annotated[int | None, Field(default=None, strict=True, ge=0, le=100, alias='aiScore')]
    reason: Annotated[StrictStr, Field(default='', max_length=500)]
    selected: bool = Field(default=False, strict=True)

    @field_validator('offer_url')
    @classmethod
    def safe_url(cls, value):
        return OfferInput.safe_link(value)


class SkuDecision(Input):
    quote_id: UUID | None = Field(default=None, alias='quoteId')
    sku_id: Annotated[StrictStr, Field(min_length=1, max_length=200, alias='skuId')]
    status: Literal['matched', 'uncertain', 'not_found']
    # Legacy callers supply the selected source at the top level.
    quantity: SupplyQuantity = 1
    supplier_sku_id: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=200, alias='supplierSkuId')]
    supplier_spec: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=300, alias='supplierSpec')]
    unit_price: OptionalCost | None = Field(default=None, alias='unitPrice')
    shipping: OptionalCost | None = None
    sale_price: Money | None = Field(default=None, alias='salePrice')
    reason: Annotated[StrictStr, Field(default='', max_length=500)]
    candidates: list[SkuOffer] = Field(default_factory=list)

    @model_validator(mode='after')
    def complete_match(self):
        if self.candidates:
            if ('quantity' in self.model_fields_set or self.quote_id or self.supplier_sku_id or self.supplier_spec
                    or self.unit_price is not None or self.shipping is not None):
                raise ValueError('请使用候选货源填写对应关系')
            selected = sum(choice.selected for choice in self.candidates)
            if selected != (1 if self.status == 'matched' else 0):
                raise ValueError('匹配成功需要且只能选用一个货源')
            keys = [(choice.offer_url, choice.supplier_spec) for choice in self.candidates]
            if len(keys) != len(set(keys)):
                raise ValueError('同一 SKU 的货源规格重复')
        elif self.status == 'matched' and (not self.supplier_sku_id or not self.supplier_spec):
            raise ValueError('匹配成功需要提供对应的货源规格')
        if self.status != 'matched' and (self.quantity != 1 or self.quote_id or self.supplier_sku_id
                                         or self.supplier_spec or self.sale_price is not None):
            raise ValueError('未确认的规格不能填写匹配或销售价格')
        return self


class DraftInput(Input):
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    offer_url: Annotated[StrictStr | None, Field(default=None, min_length=1, max_length=512, alias='offerUrl')]
    offers: list[OfferInput] = Field(default_factory=list)
    skus: list[SkuDecision] = Field(min_length=1, max_length=2000)

    @field_validator('offer_url')
    @classmethod
    def canonical_offer_url(cls, value):
        return canonical_1688(value) if value is not None else None

    @model_validator(mode='after')
    def unique_offers(self):
        urls = [offer.url for offer in self.offers]
        if len(urls) != len(set(urls)):
            raise ValueError('货源链接重复')
        if any(item.status == 'matched' and not item.candidates for item in self.skus) and not self.offer_url:
            raise ValueError('缺少货源链接')
        return self


class SalePriceInput(Input):
    capture_version: Annotated[StrictStr, Field(pattern=r'^[a-f0-9]{64}$', alias='captureVersion')]
    sale_price: Money | None = Field(default=None, alias='salePrice')


def set_sale_price(svc, principal, candidate_id, sku_id, body: SalePriceInput):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    candidate = svc.candidate(principal, candidate_id, lock=True)
    if svc.session.get(SourcingTransfer, candidate_id) is not None:
        raise DomainError(409, '商品正在转入商品库或已转入，不能修改本次售价')
    capture = svc.session.get(CapturedProduct, candidate_id)
    draft = svc.session.get(SourcingDraft, candidate_id)
    if not capture or not draft or capture.payload_sha256 != body.capture_version or draft.capture_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请重新匹配')
    payload = dict(draft.payload)
    rows = [dict(item) for item in payload.get('skus', [])]
    sku = next((item for item in rows if item.get('skuId') == sku_id), None)
    if sku is None:
        raise DomainError(404, '商品 SKU 不存在')
    plan = svc.session.get(SkuPricingPlan, (candidate_id, sku_id))
    if plan is not None and (body.sale_price is None or body.sale_price != plan.listing_price):
        raise DomainError(409, '该 SKU 的上货价已计算，请在商品定价中修改常规售价')
    sku['salePrice'] = str(body.sale_price) if body.sale_price is not None else None
    payload['skus'] = rows
    if payload.get('schemaVersion') != 2:
        payload['ready'] = all(item.get('status') == 'matched' and item.get('unitPrice') is not None
                               and item.get('salePrice') is not None for item in rows)
    draft.payload, draft.updated_at = payload, int(time.time())
    svc.session.flush()
    report_ready(svc, principal, candidate_id)
    ledger_actions.pricing(svc, candidate, draft.updated_at, start=body.sale_price is not None)
    svc.commit()
    return read(svc, principal, candidate_id)


def _choices(body, item):
    if item.candidates:
        return [choice.model_copy() for choice in item.candidates]
    if item.status != 'matched':
        return []
    return [SkuOffer(quoteId=item.quote_id, offerUrl=body.offer_url, supplierSkuId=item.supplier_sku_id,
                     supplierSpec=item.supplier_spec, unitPrice=item.unit_price,
                     shipping=item.shipping, quantity=item.quantity, selected=True)]


def _inferred_offer(url):
    host = (urlsplit(url).hostname or '').lower()
    platform = '1688' if host == 'detail.1688.com' else (
        'pinduoduo' if host.endswith(('pinduoduo.com', 'yangkeduo.com')) else 'other')
    return OfferInput(platform=platform, url=url)


def _detail(svc, candidate_id, version, offer, cache):
    if offer.platform != '1688':
        return None
    try:
        canonical_1688(offer.url)
    except ValueError:
        raise DomainError(422, '1688 货源链接无效') from None
    offer_id = re.fullmatch(r'/offer/(\d{5,30})\.html', urlsplit(offer.url).path).group(1)
    if offer_id not in cache:
        job = svc.session.scalar(select(SourcingJob).where(SourcingJob.candidate_id == candidate_id,
            SourcingJob.capture_sha256 == version, SourcingJob.operation == 'detail',
            SourcingJob.offer_id == offer_id, SourcingJob.state == 'success')
            .order_by(SourcingJob.updated_at.desc(), SourcingJob.id.desc()))
        if job is None:
            raise DomainError(409, '未找到匹配的报价，请提供智能店长报价回执 quoteId')
        detail = job.result or {}
        if detail.get('onePiece') is False or detail.get('douyinWaybill') is False:
            raise DomainError(409, '该货源不满足一件代发或抖音面单条件')
        cache[offer_id] = detail
    return cache[offer_id]


def _validate_choice(detail, choice):
    if detail is None:
        # Other platforms can be supplied by an AI or a human. Their prices
        # remain explicitly unverified rather than being attributed to 1688.
        return
    source = next((sku for sku in detail.get('skus', []) if sku.get('skuId') == choice.supplier_sku_id), None)
    if source is None:
        raise DomainError(409, '匹配的货源 SKU 不在已读取的详情中')
    if source.get('spec') != choice.supplier_spec:
        raise DomainError(409, '货源规格名称与已读取的 SKU 不一致')
    if choice.selected:
        if source.get('stock') == 0:
            raise DomainError(409, '匹配的货源 SKU 当前无库存')
    if choice.unit_price is not None and 'shippingRegionCode' not in detail:
        raise DomainError(409, '旧版货源价格可能是多件价，请重新读取一件代发详情')
    if choice.unit_price is not None and (detail.get('priceSource') not in ('dropship_selector','jiancent_preview')
            or source.get('unitPrice') is None or Decimal(str(source['unitPrice'])) != choice.unit_price):
        raise DomainError(409, '货源单价与代发规格结果不一致')
    choice.shipping = _choice_shipping(detail, choice)


def _choice_shipping(detail, choice):
    # The collected quote is for exactly one item. Other quantities need their own quote.
    if detail is not None and choice.quantity == 1:
        sku = next((row for row in detail.get('skus', []) if row.get('skuId') == choice.supplier_sku_id), None)
        if sku is not None and sku.get('shipping') is not None:
            actual = Decimal(str(sku['shipping']))
            if choice.shipping is not None and choice.shipping != actual:
                raise DomainError(409, '货源运费与一件代发报价不一致')
            return actual
    return choice.shipping


def uses_shop_pricing(session, row):
    # Preserve the exact contract of an existing transfer, including interrupted writes.
    if row.payload.get('schemaVersion') == 3:
        return True
    transfer = session.get(SourcingTransfer, row.candidate_id)
    if transfer is not None:
        return transfer.cost_snapshot is not None
    return not session.info.get('legacy_candidate_pricing')


def read(svc, principal, candidate_id):
    candidate = svc.candidate(principal, candidate_id, snapshot=True)
    # This read is also used immediately after a write commits.  Another
    # request may have changed the selected matches in the meantime, so the
    # session's identity map must not reuse pre-commit objects.
    row = svc.session.get(SourcingDraft, candidate_id, populate_existing=True)
    if row is None:
        return None
    capture = svc.session.get(CapturedProduct, candidate_id, populate_existing=True)
    stale = capture is None or capture.payload_sha256 != row.capture_sha256
    original = with_merchant_codes(candidate, capture.payload, svc.session) if capture is not None else {}
    codes = {sku.get('skuId'):sku.get('merchantCode') for sku in original.get('skus', []) if isinstance(sku, dict)}
    by_shop = uses_shop_pricing(svc.session, row)
    if row.payload.get('schemaVersion') not in (2, 3):
        # Existing single-source drafts remain readable and transferable.
        payload = dict(row.payload)
        payload.pop('acceptedProductId', None)
        payload['skus'] = [{**sku, 'merchantCode':codes.get(sku.get('skuId'))} for sku in payload.get('skus', [])]
        if by_shop:
            for item in payload['skus']:
                item.pop('salePrice', None)
            payload['ready'] = not stale and bool(payload['skus']) and all(
                sku.get('status') == 'matched' and sku.get('merchantCode') and sku.get('unitPrice') is not None
                and sku.get('quantity') and sku.get('shipping') is not None for sku in payload['skus'])
        return {'captureVersion':row.capture_sha256, 'stale':stale, 'updatedAt':row.updated_at, **payload}
    from app.sourcing.service import match_read, offer_read
    offers = svc.session.scalars(select(SourceOffer).where(SourceOffer.candidate_id == candidate_id)
                                 .order_by(SourceOffer.created_at, SourceOffer.id)
                                 .execution_options(populate_existing=True)).all()
    matches = svc.session.scalars(select(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
        SourceMatch.library_product_id == 'operations:' + candidate_id)
        .order_by(SourceMatch.created_at, SourceMatch.id).execution_options(populate_existing=True)).all()
    offers_by_id = {offer.id:offer for offer in offers}
    images = supplier_sku_images(svc.session, candidate_id, matches, offers)
    results = []
    for sku in row.payload.get('skus', []):
        available = [match for match in matches if match.sku_id == sku['skuId']
                     and (match.ai_info or {}).get('captureVersion') == row.capture_sha256]
        chosen = next((match for match in available if match.selected), None)
        info = (chosen.ai_info or {}) if chosen else {}
        status = 'matched' if chosen and info.get('supplierSkuId') else (
            sku.get('status') if sku.get('status') != 'matched' else 'uncertain')
        options = [{**match_read(match, images.get(match.id)), 'offerUrl':offers_by_id[match.offer_id].url}
                   for match in available if match.offer_id in offers_by_id]
        results.append({'skuId':sku['skuId'], 'merchantCode':codes.get(sku['skuId']), 'status':status,
            'supplierSkuId':info.get('supplierSkuId'), 'supplierSpec':chosen.source_spec if chosen else None,
            'supplierSkuImageUrl':images.get(chosen.id) if chosen else None,
            'offerUrl':offers_by_id[chosen.offer_id].url if chosen and chosen.offer_id in offers_by_id else None,
            'unitPrice':str(chosen.unit_price) if chosen and chosen.unit_price is not None else None,
            'shipping':str(chosen.shipping) if chosen and chosen.shipping is not None else None,
            **({'quantity':chosen.quantity if chosen else None} if by_shop else {'salePrice':sku.get('salePrice')}),
            'reason':sku.get('reason', ''), 'candidates':options})
    ready = not stale and bool(results) and all(item['status'] == 'matched' and item['merchantCode']
            and item['unitPrice'] is not None and item['shipping' if by_shop else 'salePrice'] is not None
            for item in results)
    selected_urls = {item['offerUrl'] for item in results if item['offerUrl']}
    return {'captureVersion':row.capture_sha256, 'stale':stale, 'updatedAt':row.updated_at,
            'offerUrl':next(iter(selected_urls)) if len(selected_urls) == 1 else None,
            'offers':[offer_read(offer) for offer in offers], 'ready':ready, 'skus':results}


def report_ready(svc, principal, candidate_id):
    value = read(svc, principal, candidate_id)
    if value:
        from app.sourcing.ledger import observe
        observe(svc.session, svc.session.get(Candidate, candidate_id),
                decision='ready' if value.get('ready') and not value.get('stale') else 'partial')
    if value and value.get('ready') and not value.get('stale'):
        from app.reporting.events import item_result
        item_result(svc.session, svc.candidate(principal, candidate_id), 'sourcing.ready', 'sourcing:'+candidate_id)

    return value


def save(svc, principal, candidate_id, body: DraftInput):
    legacy = svc.session.info.get('legacy_candidate_pricing', False)
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    candidate = svc.candidate(principal, candidate_id, lock=True)
    capture = svc.session.scalar(select(CapturedProduct).where(CapturedProduct.candidate_id == candidate_id).with_for_update())
    if capture is None:
        raise DomainError(409, '请先采集商品到运营中心')
    if capture.payload_sha256 != body.capture_version:
        raise DomainError(409, '采集资料已变化，请重新匹配')
    row = svc.session.get(SourcingDraft, candidate_id)
    receipt = (row.payload.get('jiancentWrite') or {}) if row else {}
    fingerprint = digest(body.model_dump(mode='json', by_alias=True, exclude_unset=True,
        exclude={} if legacy else {'skus': {'__all__': {'sale_price'}}}))
    if receipt.get('request') == fingerprint and row.capture_sha256 == body.capture_version:
        saved = read(svc, principal, candidate_id)
        if digest(saved) == receipt.get('result'):
            return saved
        raise DomainError(409, '原写回已成功，之后匹配或定价已变化，请回读当前结果')
    if svc.session.get(SourcingTransfer, candidate_id) is not None:
        raise DomainError(409, '商品正在转入商品库或已转入，不能修改本次匹配结果')
    original = with_merchant_codes(candidate, capture.payload, svc.session).get('skus')
    if not isinstance(original, list):
        raise DomainError(409, '采集规格无效')
    ids = [item.get('skuId') for item in original if isinstance(item, dict)]
    submitted = [item.sku_id for item in body.skus]
    if (len(ids) != len(original) or any(not isinstance(value, str) or not value for value in ids)
            or len(set(ids)) != len(ids) or len(set(submitted)) != len(submitted) or set(ids) != set(submitted)):
        raise DomainError(409, '结果必须对应采集商品的全部 SKU')
    original_by_id = {item['skuId']:item for item in original}
    prices = {}
    if legacy and svc.session.get(ProductPricingPlan, candidate_id) is not None:
        prices = {row.sku_id:row.listing_price for row in svc.session.scalars(select(SkuPricingPlan).where(
            SkuPricingPlan.candidate_id == candidate_id, SkuPricingPlan.capture_sha256 == body.capture_version))
            if row.sku_id in original_by_id and row.merchant_code == original_by_id[row.sku_id].get('merchantCode')}
        if any(item.status == 'matched' and item.sku_id in prices and item.sale_price not in (None, prices[item.sku_id])
               for item in body.skus):
            raise DomainError(409, '该 SKU 的上货价已计算，请在商品定价中修改常规售价')
    declared = {offer.url:offer for offer in body.offers}
    if body.offer_url and body.offer_url not in declared:
        declared[body.offer_url] = OfferInput(platform='1688', url=body.offer_url)
    choices = {item.sku_id:_choices(body, item) for item in body.skus}
    for group in choices.values():
        for choice in group:
            if choice.offer_url not in declared:
                declared[choice.offer_url] = _inferred_offer(choice.offer_url)
    for offer in declared.values():
        if (urlsplit(offer.url).hostname or '').lower() == 'detail.1688.com' and offer.platform != '1688':
            raise DomainError(422, '1688 货源平台不一致')
        if offer.platform == '1688':
            try:
                canonical_1688(offer.url)
            except ValueError:
                raise DomainError(422, '1688 货源链接无效') from None
    from app.sourcing.jiancent_quotes import bind_quotes
    bind_quotes(svc.session, candidate_id, body.capture_version, choices)
    cache = {}
    for group in choices.values():
        for choice in group:
            offer = declared[choice.offer_url]
            if choice.quote_id:
                if offer.platform != '1688':
                    raise DomainError(409, '智能店长报价与货源平台不一致')
                continue
            _validate_choice(_detail(svc, candidate_id, body.capture_version, offer, cache), choice)
    now = int(time.time())
    existing_offers = {offer.url:offer for offer in svc.session.scalars(
        select(SourceOffer).where(SourceOffer.candidate_id == candidate_id)).all()}
    for url, item in declared.items():
        offer = existing_offers.get(url)
        if offer is None:
            offer = SourceOffer(id=str(uuid4()), candidate_id=candidate_id, platform=item.platform, url=url,
                url_hash=sha256(url.encode('utf-8')).hexdigest(), title=item.title,
                created_at=now, updated_at=now)
            svc.session.add(offer)
            existing_offers[url] = offer
        elif offer.platform != item.platform:
            raise DomainError(409, '已有货源链接的平台不一致')
        info = dict(offer.ai_info or {})
        if 'ai_score' in item.model_fields_set: info['aiScore'] = item.ai_score
        if 'image_url' in item.model_fields_set: info['imageUrl'] = item.image_url
        if 'title' in item.model_fields_set and item.title: offer.title = item.title
        offer.ai_info = info or None
        offer.updated_at = now
    svc.session.flush()
    record_id = 'operations:' + candidate_id
    svc.session.execute(update(SourceMatch).where(SourceMatch.candidate_id == candidate_id,
        SourceMatch.library_product_id == record_id, SourceMatch.sku_id.in_(ids),
        SourceMatch.selected.is_(True)).values(selected=False, updated_at=now))
    svc.session.flush()
    for item in body.skus:
        original_sku = original_by_id[item.sku_id]
        sku_name = ' / '.join(str(spec.get('value') or '').strip() for spec in original_sku.get('specs', [])
                              if isinstance(spec, dict) and str(spec.get('value') or '').strip()) or item.sku_id
        for choice in choices[item.sku_id]:
            offer = existing_offers[choice.offer_url]
            match = svc.session.scalar(select(SourceMatch).where(SourceMatch.offer_id == offer.id,
                SourceMatch.library_product_id == record_id, SourceMatch.sku_id == item.sku_id,
                SourceMatch.source_spec == choice.supplier_spec))
            if match is None:
                match = SourceMatch(id=str(uuid4()), candidate_id=candidate_id, offer_id=offer.id,
                    library_product_id=record_id, sku_id=item.sku_id, source_spec=choice.supplier_spec,
                    sku_name=sku_name, quantity=choice.quantity, selected=False, created_at=now, updated_at=now)
                svc.session.add(match)
            match.sku_name = sku_name[:500]
            match.merchant_code = original_sku.get('merchantCode')
            match.unit_price, match.shipping, match.quantity = choice.unit_price, choice.shipping, choice.quantity
            match.price_recorded_at = now if match.unit_price is not None or match.shipping is not None else None
            match.ai_info = {'supplierSkuId':choice.supplier_sku_id, 'aiScore':choice.ai_score,
                'reason':choice.reason, 'captureVersion':body.capture_version,
                **({'priceSource':'jiancent_preview','quoteId':str(choice.quote_id)} if choice.quote_id else
                   {'priceSource':'dropship_selector' if offer.platform == '1688' else 'ai_supplied'})}
            match.selected, match.updated_at = choice.selected, now
    skus = []
    for item in body.skus:
        entry = {'skuId':item.sku_id, 'status':item.status, 'reason':item.reason}
        if legacy:
            price = prices.get(item.sku_id, item.sale_price) if item.status == 'matched' else item.sale_price
            entry['salePrice'] = str(price) if price is not None else None
        skus.append(entry)
    payload = {'schemaVersion':2 if legacy else 3, 'skus':skus}
    if row is None:
        row = SourcingDraft(candidate_id=candidate_id, capture_sha256=body.capture_version, payload=payload, updated_at=now)
        svc.session.add(row)
    else:
        row.capture_sha256, row.payload, row.updated_at = body.capture_version, payload, now
    svc.session.flush()
    saved = report_ready(svc, principal, candidate_id)
    quoted = any(c.quote_id for group in choices.values() for c in group)
    if quoted:
        receipt = {'request':fingerprint, 'result':digest(saved)}
        row.payload = {**payload, 'jiancentWrite':receipt}
    if legacy:
        ledger_actions.pricing(svc, candidate, now, start=any(item.sale_price is not None for item in body.skus))
    svc.commit()
    confirmed = read(svc, principal, candidate_id)
    if quoted and digest(confirmed) != receipt['result']:
        raise DomainError(409, '写后回读的匹配结果已变化，请核对当前结果')
    return confirmed
