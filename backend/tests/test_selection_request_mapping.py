from datetime import UTC, datetime

import pytest

from app.selection.request_mapping import (
    CategoryNode, SelectionMappingError, ShopCategories, prepare_selection, validate_category_path,
)
from app.selection.schemas import StrategyConditions


def conditions(**overrides):
    return StrategyConditions.model_validate({
        'industryId': '7', 'categoryIds': ['101', '102'], 'period': '7d',
        'rankFrom': 11, 'rankTo': 20, **overrides,
    })


@pytest.mark.parametrize(('period', 'begin', 'end', 'date_type', 'backup'), [
    ('realtime', '2026/10/11 00:00:00', '2026/10/11 00:00:00', '1', None),
    ('1d', '2026/10/10 00:00:00', '2026/10/10 00:00:00', '20', None),
    ('7d', '2026/10/04 00:00:00', '2026/10/10 00:00:00', '21', '2026/10/03 00:00:00'),
    ('30d', '2026/09/11 00:00:00', '2026/10/10 00:00:00', '23', None),
])
def test_prepares_confirmed_shanghai_dates_and_only_requested_pages(period, begin, end, date_type, backup):
    result = prepare_selection(conditions(period=period), datetime(2026, 10, 10, 16, tzinfo=UTC))
    assert (result.primary['begin_date'], result.primary['end_date'], result.primary['date_type']) == (begin, end, date_type)
    assert result.page_numbers == (1, 2)
    assert (result.backup['begin_date'] if result.backup else None) == backup


def test_preserves_brand_price_and_first_listed_filter_without_inventing_wire_fields():
    result = prepare_selection(conditions(brand='known', priceMode='custom', priceAbove='20.00',
                                          priceBelow='100.00', firstListedOnly=True), datetime.now(UTC))
    assert result.primary['brand_type'] == '1'
    assert result.primary['price_bin'] == '20-100'
    assert result.first_listed_only is True
    assert 'first_listed_only' not in result.primary


def test_only_actual_shop_tree_accepts_industry_and_parent_category():
    tree = ShopCategories('shop-a', '7', (
        CategoryNode('7', (CategoryNode('101', (CategoryNode('102'),)),)),
        CategoryNode('8', (CategoryNode('201'),)),
    ))
    validate_category_path(conditions(), 'shop-a', tree)
    validate_category_path(conditions(categoryIds=['101']), 'shop-a', tree)
    validate_category_path(conditions(industryId='8', categoryIds=['201']), 'shop-a', tree)
    with pytest.raises(SelectionMappingError, match='CATEGORY_SHOP_MISMATCH'):
        validate_category_path(conditions(), 'shop-b', tree)
    with pytest.raises(SelectionMappingError, match='CATEGORY_PATH_UNCONFIRMED'):
        validate_category_path(conditions(categoryIds=['102', '101']), 'shop-a', tree)


def test_unsupported_channel_and_unzoned_time_do_not_create_wire_requests():
    with pytest.raises(SelectionMappingError, match='CHANNEL_UNCONFIRMED'):
        prepare_selection(conditions(channel='baiying'), datetime.now(UTC))
    with pytest.raises(SelectionMappingError, match='TIMEZONE_REQUIRED'):
        prepare_selection(conditions(), datetime(2026, 10, 10))
