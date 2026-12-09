import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.selection.service import DomainError
from app.sourcing.capture_metadata import captured_attributes, resolve_source_category
from app.sourcing.transfer import make_product


SOURCE = {'platform': 'douyin', 'productId': '123456789', 'leafCategoryId': '1000010164',
          'path': ['智能家居', '餐饮厨具', '野炊/烧烤用具', '其他烧烤用具']}
LEVELS = [{'id': '1000009092', 'name': '餐饮厨具'},
          {'id': '1000010100', 'name': '野炊/烧烤用具'},
          {'id': '1000010164', 'name': '其他烧烤用具'}]


def tree_transport(*, leaf_id='1000010164', status=200):
    def respond(request):
        assert request.url.path == '/api/v1/category-lookup/tree'
        if status != 200:
            return httpx.Response(status, json={'detail': 'unavailable'})
        parent = json.loads(request.content)['parentId']
        branches = {
            '0': [{'id': '1000009092', 'name': '餐饮厨具', 'isLeaf': False}],
            '1000009092': [{'id': '1000010100', 'name': '野炊/烧烤用具', 'isLeaf': False}],
            '1000010100': [{'id': leaf_id, 'name': '其他烧烤用具', 'isLeaf': True}],
        }
        return httpx.Response(200, json={'shopId': 'shop-1', 'shops': [{'id': 'shop-1'}],
                                        'items': branches.get(parent, [])})
    return httpx.MockTransport(respond)


def resolve(source, transport):
    async def run():
        async with httpx.AsyncClient(transport=transport) as client:
            return await resolve_source_category(client, 'https://pdc.example.test', source)
    return asyncio.run(run())


def test_resolve_selected_category_by_platform_tree_and_leaf_id():
    assert resolve(SOURCE, tree_transport()) == LEVELS
    # A missing category remains compatible with old captures.
    assert resolve({}, tree_transport()) is None


def test_unmatched_category_or_unavailable_tree_is_not_guessed():
    with pytest.raises(DomainError, match='类目树不一致') as mismatch:
        resolve(SOURCE, tree_transport(leaf_id='1000010165'))
    assert mismatch.value.status == 409
    with pytest.raises(DomainError, match='无法读取') as unavailable:
        resolve(SOURCE, tree_transport(status=403))
    assert unavailable.value.status == 503


def test_transfer_copies_original_attributes_and_category_without_synthetic_values():
    candidate = SimpleNamespace(id='12345678-1234-1234-1234-123456789abc', platform='douyin', product_id='123456789')
    payload = {'productId': '123456789', 'title': '测试商品', 'mainImages': ['https://example.test/main.jpg'],
               'detailImages': [], 'attributes': [{'propertyId': '3127', 'name': '材质', 'values': ['塑料', '硅胶']}],
               'skus': [{'skuId': 'sku-1', 'stock': 10, 'specs': [{'name': '颜色', 'value': '白色'}]}]}
    capture = SimpleNamespace(payload=payload, payload_sha256='a' * 64)
    draft = SimpleNamespace(payload={'skus': [{'skuId': 'sku-1', 'status': 'matched', 'unitPrice': '4.00',
                                                'salePrice': '9.00'}]})
    product = make_product(candidate, capture, draft, None, 'b' * 64, category=LEVELS)
    assert product['edit']['category'] == LEVELS
    assert product['edit']['attributes'] == [
        {'id': '3127', 'name': '材质', 'values': [{'name': '塑料'}, {'name': '硅胶'}]}]
    del payload['attributes']
    old = make_product(candidate, capture, draft, None, 'b' * 64)
    assert 'attributes' not in old['edit'] and 'category' not in old['edit']


@pytest.mark.parametrize('attributes', [
    [{'propertyId': None, 'name': '材质', 'values': ['木']}],
    [{'propertyId': '3', 'name': '材质', 'values': ['木']},
     {'propertyId': '3', 'name': '材料', 'values': ['塑料']}],
])
def test_ambiguous_attribute_ids_are_not_invented_or_discarded(attributes):
    with pytest.raises(DomainError, match='属性 ID'):
        captured_attributes({'attributes': attributes})
