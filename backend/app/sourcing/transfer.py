"""Transfer a matched operations capture through ProductDataCenter's API."""
import hashlib
import json
import os
import time
from decimal import Decimal
from uuid import UUID
from types import SimpleNamespace

import httpx
from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from app import ledger_actions
from app.selection.candidate_context import source_category_for_candidate
from app.selection.models import CapturedProduct
from app.selection.schemas import Input
from app.selection.service import DomainError
from app.selection.worker_delivery import _safe_origin
from app.sourcing.models import SkuPricingPlan, SourcingDraft, SourcingTransfer
from app.sourcing.capture_metadata import captured_attributes, resolve_source_category
from app.sourcing.captured_product import projected_payload
from app.sourcing.sku_codes import merchant_code


class TransferInput(Input):
    group_id: UUID | None = Field(default=None, alias='groupId')


def _token(settings):
    path = settings.product_library_write_token_file
    try:
        if path is None or path.is_symlink() or not path.is_file() or (os.name != 'nt' and path.stat().st_mode & 0o077):
            raise ValueError('unavailable')
        token = path.read_text(encoding='utf-8').strip()
        if not token or len(token) > 4096 or any(c in token for c in '\r\n\0'):
            raise ValueError('unavailable')
        return token
    except (OSError, UnicodeError, ValueError):
        raise DomainError(503, '商品库写入授权未配置') from None


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def freeze_costs(view):
    result = {}
    for item in view['skus']:
        code = item.get('merchantCode')
        qty = item.get('quantity')
        if (not code or code in result or item.get('unitPrice') is None or item.get('shipping') is None
                or not isinstance(qty, int) or qty < 1):
            raise DomainError(409, '请核对商家编码、供货价、采购数量及实际运费')
        cost = Decimal(item['unitPrice']) * qty
        result[code] = dict(goodsCost=format(cost, '.2f'), quantity=qty,
                            shipping=format(Decimal(item['shipping']), '.2f'))
    return result


def make_product(candidate, capture, draft, group_id, draft_hash, session=None, category=None, costs=None):
    payload = projected_payload(session, candidate, capture)
    if candidate.platform != 'douyin' or not isinstance(payload, dict) or payload.get('productId') != candidate.product_id:
        raise DomainError(409, '采集商品身份不一致')
    title = payload.get('title')
    if not isinstance(title, str) or not title.strip():
        raise DomainError(409, '采集商品缺少标题')
    def title_units(value):
        return sum(2 if (0x3400 <= ord(char) <= 0x4DBF or 0x4E00 <= ord(char) <= 0x9FFF
                         or 0xF900 <= ord(char) <= 0xFAFF or 0x20000 <= ord(char) <= 0x2FA1F
                         or 0x30000 <= ord(char) <= 0x323AF) else 1 for char in value)
    if title_units(title.strip()) > 60:
        raise DomainError(409, '商品标题超过商品库长度限制')
    title = title.strip()
    main, detail = payload.get('mainImages') or [], payload.get('detailImages') or []
    if not isinstance(main, list) or not main or len(main) > 100 or not isinstance(detail, list) or len(detail) > 100:
        raise DomainError(409, '商品图片不符合商品库要求')
    skus = payload.get('skus')
    decisions = {item['skuId']: item for item in draft.payload['skus']}
    if not isinstance(skus, list) or not skus or len(skus) != len(decisions):
        raise DomainError(409, '商品规格与货源结果不一致')
    groups, structure = [], []
    seen_combinations, seen_skus = set(), set()
    for sku in skus:
        if not isinstance(sku, dict):
            raise DomainError(409, '采集规格无效')
        sku_id, specs = sku.get('skuId'), sku.get('specs')
        decision = decisions.get(sku_id)
        if (not isinstance(sku_id, str) or not sku_id or sku_id in seen_skus or not decision
                or decision.get('status') != 'matched' or (costs is None and not decision.get('salePrice'))
                or decision.get('unitPrice') is None or not isinstance(specs, list) or not 1 <= len(specs) <= 3):
            raise DomainError(409, '商品规格尚未全部匹配和填价')
        seen_skus.add(sku_id)
        if groups and len(specs) != len(groups):
            raise DomainError(409, '商品规格维度不一致')
        ids = []
        for index, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise DomainError(409, '商品规格无效')
            name, value = spec.get('name'), spec.get('value')
            if not isinstance(name, str) or not name.strip() or not isinstance(value, str) or not value.strip():
                raise DomainError(409, '商品规格名称不完整')
            name, value = name.strip(), value.strip()
            if len(name) > 200 or len(value) > 200:
                raise DomainError(409, '商品规格名称过长')
            if len(groups) <= index:
                groups.append({'name':name, 'values':{}})
            if groups[index]['name'] != name:
                raise DomainError(409, '商品规格维度不一致')
            value_id = 'local-' + hashlib.sha256(f'{index}\0{name}\0{value}'.encode('utf-8')).hexdigest()[:32]
            image = spec.get('image') or (sku.get('image') if index == 0 else None) or ''
            existing = groups[index]['values'].get(value_id)
            if existing and existing['url'] and image and existing['url'] != image:
                raise DomainError(409, '同一规格的图片不一致，请先确认')
            if not existing:
                groups[index]['values'][value_id] = {'id':value_id, 'name':value, 'url':image}
            elif image and not existing['url']:
                existing['url'] = image
            ids.append(value_id)
        combination = tuple(ids)
        if combination in seen_combinations:
            raise DomainError(409, '商品存在重复的规格组合')
        seen_combinations.add(combination)
        stock = sku.get('stock')
        if type(stock) is not int or not 0 <= stock <= 2147483647:
            raise DomainError(409, '商品库存未设置')
        code = merchant_code(candidate, sku)
        if not code:
            raise DomainError(409, '商品 SKU 编码无效')
        structure.append({'sourceSpecIds':None, 'specIds':ids, 'price':'' if costs is not None else str(decision['salePrice']),
                          'stock':str(stock), 'merchantCode':code, 'enabled':True})
    if len({group['name'] for group in groups}) != len(groups):
        raise DomainError(409, '商品规格维度名称重复')
    structure_groups = [{'sourceIndex':None, 'name':group['name'], 'values':list(group['values'].values())} for group in groups]
    edit = {'expectedVersion':'0'*64, 'title':title, 'mainImages':main, 'detailImages':detail,
            'specStructure':{'groups':structure_groups, 'skus':structure}}
    if category:
        edit['category'] = category
    attributes = captured_attributes(payload)
    if attributes is not None:
        edit['attributes'] = attributes
    return {'title':title, 'draftSeed':candidate.id.replace('-', ''), 'sourcePlatform':'douyin',
        'sourceProductId':candidate.product_id, 'groupId':group_id, 'edit':edit,
        'transferRef':{'candidateId':candidate.id, 'captureVersion':capture.payload_sha256, 'draftHash':draft_hash,
                       **({'costVersion':1, 'goodsCosts':{code:row['goodsCost'] for code,row in costs.items()}}
                          if costs is not None else {})}}


async def _find_existing(client, origin, candidate, draft_hash, expected_ref=None):
    response = await client.get(origin + '/api/v1/products', params={'sourceProductId':candidate.product_id,
        'platform':'douyin', 'limit':2, 'includeTotal':'false'})
    if response.status_code != 200:
        raise DomainError(503, '无法核对商品库现有商品')
    result = response.json()
    if not isinstance(result, dict):
        raise DomainError(503, '商品库返回格式无效')
    items = result.get('items')
    if not isinstance(items, list) or len(items) > 1:
        raise DomainError(409, '商品库中存在多个同源商品')
    if not items:
        return None
    item = items[0]
    if not isinstance(item, dict) or item.get('source_platform') != 'douyin' or item.get('source_product_id') != candidate.product_id:
        raise DomainError(409, '商品库中的同源商品无法确认')
    product_id = item.get('product_id')
    if not isinstance(product_id, str) or not product_id.startswith('manual:') or not product_id[7:].isdigit():
        raise DomainError(409, '商品库中已存在不同的同源商品')
    detail = await client.get(origin + '/api/v1/products/' + product_id)
    if detail.status_code != 200:
        raise DomainError(503, '无法核对商品库现有商品')
    result = detail.json()
    if not isinstance(result, dict):
        raise DomainError(503, '商品库返回格式无效')
    # New products contain only the transfer identity. Legacy imports may
    # still have the old sourcing marker; both permit a safe interrupted retry.
    source = result.get('transferRef') or result.get('sourcing')
    if not isinstance(source, dict) or source.get('candidateId') != candidate.id or source.get('draftHash') != draft_hash:
        raise DomainError(409, '商品库中已存在其他同源商品，请先核对')
    if expected_ref:
        # A response can be lost before another editor appends a library SKU.
        # Verify every original code, cost and identity field, excluding only additions.
        original = dict(source)
        added = original.pop('addedShipping', {})
        costs = original.get('goodsCosts')
        if (not isinstance(added, dict) or not isinstance(costs, dict) or not added.keys() <= costs.keys()
                or added.keys() & expected_ref['goodsCosts'].keys()):
            raise DomainError(409, '商品库货款或来源回读不一致')
        original['goodsCosts'] = {code: cost for code, cost in costs.items() if code not in added}
        if original != expected_ref:
            raise DomainError(409, '商品库货款或来源回读不一致')
    return product_id


def _reject(svc, candidate, pending, status, message):
    ledger_actions.transfer(svc.session, candidate, pending, rejected=True)
    svc.session.delete(pending)
    svc.commit()
    raise DomainError(status, message)


async def transfer(svc, principal, candidate_id, body, settings, transport=None):
    if not principal.has('collection.read'):
        raise DomainError(403, '需要采集结果读取权限')
    candidate = svc.candidate(principal, candidate_id, lock=True)
    capture = svc.session.get(CapturedProduct, candidate.id)
    draft = svc.session.get(SourcingDraft, candidate.id)
    from app.sourcing.ai_draft import read as read_ai_draft, uses_shop_pricing
    view = read_ai_draft(svc, principal, candidate_id) if draft is not None else None
    by_shop = bool(draft and uses_shop_pricing(svc.session, draft))
    if by_shop and view and not view.get('ready'):
        raise DomainError(409, '请先核对全部规格、供货价和报价运费')
    if not capture or not draft or not view or not view.get('ready') or capture.payload_sha256 != draft.capture_sha256:
        raise DomainError(409, '请先完成当前采集商品的全部规格匹配和填价')
    # Legacy pending transfers retain their original digest. New drafts use
    # the current selected matches, so manual changes cannot silently diverge.
    digest_input = draft.payload if not by_shop and draft.payload.get('schemaVersion') != 2 else {
        key:value for key, value in view.items() if key not in ('updatedAt', 'stale')}
    draft_hash = _digest(digest_input)
    group_id = str(body.group_id) if body.group_id else None
    pending = svc.session.get(SourcingTransfer, candidate.id)
    if pending and (pending.capture_sha256 != capture.payload_sha256 or pending.draft_sha256 != draft_hash or pending.group_id != group_id):
        raise DomainError(409, '该商品已有不同的转入记录')
    if pending and pending.product_id:
        return {'status':'completed', 'productId':pending.product_id}
    try:
        origin = _safe_origin(settings.product_library_origin)
    except HTTPException:
        raise DomainError(503, '商品库地址未配置') from None
    token = _token(settings)
    costs = freeze_costs(view) if by_shop else None
    plans = [] if by_shop else svc.session.scalars(select(SkuPricingPlan).where(SkuPricingPlan.candidate_id == candidate_id)).all()
    decisions = {item['skuId']: item for item in view.get('skus', [])}
    for plan in plans:
        decision = decisions.get(plan.sku_id)
        if (plan.capture_sha256 != capture.payload_sha256 or decision is None or
                decision.get('merchantCode') != plan.merchant_code or decision.get('salePrice') is None or
                Decimal(str(decision['salePrice'])) != plan.listing_price):
            raise DomainError(409, 'SKU 定价方案与本次上货价不一致，请先核对')
    category = None
    source_category = source_category_for_candidate(svc.session, candidate)
    if source_category and source_category.get('leafCategoryId'):
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False, transport=transport,
                    headers={'Authorization':'Bearer '+token, 'User-Agent':'Operations-Center/1.0'}) as client:
                category = await resolve_source_category(client, origin, source_category)
        except (httpx.HTTPError, OSError, ValueError, TypeError):
            raise DomainError(503, '商品库类目树暂时无法读取，请稍后重试') from None
    product = make_product(candidate, capture, SimpleNamespace(payload=view), group_id, draft_hash, svc.session, category, costs)
    if pending is None:
        pending = SourcingTransfer(candidate_id=candidate.id, capture_sha256=capture.payload_sha256,
            draft_sha256=draft_hash, group_id=group_id, updated_at=int(time.time()), cost_snapshot=costs)
        svc.session.add(pending)
        ledger_actions.transfer(svc.session, candidate, pending, start=True)
        svc.commit()
    # Serialize concurrent transfers for this candidate. A confirmed validation
    # rejection can then release the draft without racing a successful request.
    pending = svc.session.scalar(select(SourcingTransfer).where(
        SourcingTransfer.candidate_id == candidate.id).with_for_update().execution_options(populate_existing=True))
    if pending is None:
        raise DomainError(409, '转入记录已变化，请重试')
    if pending.capture_sha256 != capture.payload_sha256 or pending.draft_sha256 != draft_hash or pending.group_id != group_id:
        raise DomainError(409, '该商品已有不同的转入记录')
    if pending.product_id:
        return {'status':'completed', 'productId':pending.product_id}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False, transport=transport,
                headers={'Authorization':'Bearer '+token, 'User-Agent':'Operations-Center/1.0'}) as client:
            if by_shop:
                svc.session.refresh(draft)
            product_id = await _find_existing(client, origin, candidate, draft_hash, product['transferRef'] if by_shop else None)
            reused = product_id is not None
            if product_id is None:
                if by_shop and draft.payload.get('acceptedProductId'):
                    raise DomainError(503, '商品库已接收，等待回读确认，未重复提交')
                response = await client.post(origin + '/api/v1/products', json=product)
                if response.status_code == 409:
                    product_id = await _find_existing(client, origin, candidate, draft_hash, product['transferRef'] if by_shop else None)
                    reused = True
                elif response.status_code in (401, 403):
                    _reject(svc, candidate, pending, 503, '商品库写入授权不可用')
                elif response.status_code in (400, 422):
                    _reject(svc, candidate, pending, 409, '商品资料不符合商品库要求，请检查标题、规格和图片')
                elif response.status_code == 404 and response.json().get('code') == 'PRODUCT_GROUP_NOT_FOUND':
                    _reject(svc, candidate, pending, 409, '商品库目标分组不存在，请重新选择')
                elif not response.is_success:
                    raise DomainError(503, '商品库暂时无法写入')
                else:
                    result = response.json()
                    product_id = result.get('productId') if isinstance(result, dict) else None
            if not isinstance(product_id, str) or not product_id.startswith('manual:') or not product_id[7:].isdigit():
                raise DomainError(503, '商品库返回的商品标识无效')
            if by_shop and not reused:
                try:
                    if await _find_existing(client, origin, candidate, draft_hash, product['transferRef']) != product_id:
                        raise DomainError(503, '商品库尚未确认本次转入，请回读原记录')
                except (DomainError, httpx.HTTPError, OSError, ValueError, TypeError):
                    draft.payload = {**draft.payload, 'acceptedProductId': product_id}
                    svc.commit()
                    raise
    except (httpx.HTTPError, OSError, ValueError, TypeError):
        raise DomainError(503, '商品库连接中断，可安全重试') from None
    pending = svc.session.scalar(select(SourcingTransfer).where(SourcingTransfer.candidate_id == candidate.id).with_for_update())
    pending.product_id, pending.updated_at = product_id, int(time.time())
    from app.selection.writeback import mark_terminal
    mark_terminal(svc.session, candidate.platform, candidate.product_id, 'transferred')
    from app.reporting.events import item_result
    item_result(svc.session, candidate, 'product.transferred', 'transfer:'+candidate.id,
                detail={'productLibraryId':product_id})
    ledger_actions.transfer(svc.session, candidate, pending, reused=reused)
    svc.commit()
    return {'status':'completed', 'productId':product_id}
