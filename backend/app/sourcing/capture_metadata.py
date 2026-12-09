"""Carry verified source category and captured attribute values to the product library."""

from app.selection.service import DomainError


def captured_attributes(payload):
    attributes = payload.get('attributes')
    if not isinstance(attributes, list):
        return None
    result = []
    seen = set()
    for item in attributes:
        identity = item.get('propertyId') if isinstance(item, dict) else None
        name = item.get('name') if isinstance(item, dict) else None
        values = item.get('values') if isinstance(item, dict) else None
        if (not isinstance(identity, str) or not identity.isascii() or not identity.isdecimal() or identity in seen
                or not isinstance(name, str) or not name.strip() or not isinstance(values, list)
                or any(not isinstance(value, str) or not value.strip() for value in values)):
            raise DomainError(409, '采集属性缺少有效的属性 ID 或属性 ID 重复')
        seen.add(identity)
        result.append({'id': identity, 'name': name, 'values': [{'name': value} for value in values]})
    return result


async def resolve_source_category(client, origin, source):
    """Verify the source leaf and recover every level using the existing category tree."""
    leaf = source.get('leafCategoryId') if isinstance(source, dict) else None
    path = source.get('path') if isinstance(source, dict) else None
    # Older captures need not contain an identified category.
    if not leaf:
        return None
    if not isinstance(path, list) or not path:
        raise DomainError(409, '采集类目路径缺失，无法确认完整类目')
    if not isinstance(leaf, str) or not leaf.isascii() or not leaf.isdecimal() or not leaf.strip('0') or len(leaf) > 20:
        raise DomainError(409, '采集类目 ID 无效')

    async def tree(parent, shop=None):
        body = {'parentId': parent}
        if shop is not None:
            body['shopId'] = shop
        response = await client.post(origin + '/api/v1/category-lookup/tree', json=body)
        if response.status_code != 200:
            raise DomainError(503, '商品库类目树暂时无法读取，请检查类目授权和店铺状态')
        value = response.json()
        if not isinstance(value, dict) or not isinstance(value.get('items'), list):
            raise DomainError(503, '商品库类目树返回格式无效')
        return value

    first = await tree('0')
    shops = [first.get('shopId')]
    shops.extend(item.get('id') for item in first.get('shops', []) if isinstance(item, dict))
    shops = list(dict.fromkeys(shop for shop in shops if isinstance(shop, str) and shop))
    if not shops:
        raise DomainError(503, '商品库没有可用的抖店类目树')
    unavailable = False
    for shop in shops:
        try:
            root = first if shop == first.get('shopId') else await tree('0', shop)
            for start, name in enumerate(path):
                parts = path[start:]
                if not 1 <= len(parts) <= 4:
                    continue
                matches = [item for item in root['items'] if isinstance(item, dict) and item.get('name') == name]
                if len(matches) != 1:
                    continue
                levels, node = [], matches[0]
                for index, expected in enumerate(parts):
                    identity = str(node.get('id', ''))
                    if not identity.isdecimal() or node.get('name') != expected:
                        break
                    levels.append({'id': identity, 'name': expected})
                    if index == len(parts) - 1:
                        if identity == leaf and node.get('isLeaf') is True:
                            return levels
                        break
                    if node.get('isLeaf') is True:
                        break
                    branch = await tree(identity, shop)
                    matches = [item for item in branch['items'] if isinstance(item, dict)
                               and item.get('name') == parts[index + 1]]
                    if len(matches) != 1:
                        break
                    node = matches[0]
        except DomainError:
            unavailable = True
            continue
    if unavailable:
        raise DomainError(503, '商品库类目树暂时无法读取，请检查类目授权和店铺状态')
    raise DomainError(409, '采集类目与抖店类目树不一致，请核对后转入')
