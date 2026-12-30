"""Resolve the AI's explicit SKU mapping against local Jiancent receipts, never the browser."""
from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select

from app.ledger_actions import latest
from app.ledger_rules import SOURCING
from app.rpa_queue.models import RpaTask
from app.selection.service import DomainError
from app.sourcing.jiancent import REGION, checked_quote
from app.sourcing.jiancent_pool import PROTOCOL


def bind_quotes(session, cid, version, choices):
    """One indexed read per draft. A search image is not the destination SKU."""
    sources = [c for group in choices.values() for c in group]
    explicit = {str(c.quote_id) for c in sources if c.quote_id}
    if not explicit and not any(urlsplit(c.offer_url).hostname == 'detail.1688.com' for c in sources):
        return
    task = latest(session, SOURCING, cid)
    jobs = {job for job, kind in task.detail.get('sourceJobs', {}).items() if kind == 'jiancent'} if task else set()
    if not jobs and not explicit:
        return  # Older drafts may already have a local detail receipt.
    # Exclude superseded reads even if a late result eventually arrived.
    superseded = task.detail.get('readRetries', {}) if task else {}
    rows = session.execute(select(RpaTask.id, RpaTask.request, RpaTask.shadow_result, RpaTask.platform_shop_id)
        .where(RpaTask.id.in_((jobs | explicit) - superseded.keys()), RpaTask.kind == 'jiancent',
               RpaTask.state == 'done', RpaTask.request['operation'].as_string() == 'preview')
        .order_by(RpaTask.finished_at.desc(), RpaTask.id.desc()))
    quotes = defaultdict(list)
    for job, data, result, shop in rows:
        if (data.get('protocol') != PROTOCOL or data.get('candidateId') != cid
                or data.get('captureVersion') != version or data.get('candidateSkuId') not in choices
                or not shop or shop != data.get('quotedBy') or not data.get('supplierSpec')
                or (task and data.get('ledgerTaskId') != task.id)):
            continue
        try:
            q = checked_quote(data, result)
        except (ValueError, KeyError, TypeError):
            continue
        if q.region != REGION['code']:
            continue
        url = f'https://detail.1688.com/offer/{q.offerId}.html'
        quotes[url, q.skuId, data['supplierSpec']].append((job, q, data))
    for sku, group in choices.items():
        for choice in group:
            if not choice.quote_id and not (jobs and urlsplit(choice.offer_url).hostname == 'detail.1688.com'):
                continue
            key = choice.offer_url, choice.supplier_sku_id, choice.supplier_spec
            matches = [(job, q) for job, q, data in quotes[key]
                       if (not choice.quote_id or job == str(choice.quote_id))
                       and (data.get('dataOnly') is True or data['candidateSkuId'] == sku)
                       and (not q.priceChanged or choice.quote_id)
                       and choice.unit_price == Decimal(q.unitFen) / 100
                       and choice.shipping in (None, Decimal(q.shippingFen) / 100)]
            if not matches:
                raise DomainError(409, '未找到与本轮商品、供方规格、代发价和运费一致的智能店长报价')
            # Procurement quantity scales goods only. Use the recorded freight once.
            if len(matches) > 1:
                matches = [pair for pair in matches if pair[1].quantity == choice.quantity] or matches
            if len({(q.specId, q.shippingFen) for _, q in matches}) > 1:
                raise DomainError(409, '智能店长有不同报价，请指定对应的 quoteId')
            job, quote = matches[0]
            choice.quote_id = UUID(job)
            choice.shipping = Decimal(quote.shippingFen) / 100
