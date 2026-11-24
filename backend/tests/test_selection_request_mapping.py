from datetime import UTC, date, datetime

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


@pytest.mark.parametrize(('period', 'begin', 'date_type'), [
    ('1d', '2026/11/03 00:00:00', '20'),
    ('7d', '2026/10/28 00:00:00', '21'),
    ('30d', '2026/10/05 00:00:00', '23'),
])
def test_explicit_end_date_calculates_inclusive_window_without_fallback(period, begin, date_type):
    result = prepare_selection(conditions(period=period, brand='unknown', priceMode='custom',
        priceAbove='40', priceBelow='60'), datetime(2026, 11, 4, 17, tzinfo=UTC),
        end_date=date(2026, 11, 3))
    assert (result.primary['begin_date'], result.primary['end_date'], result.primary['date_type']) == (
        begin, '2026/11/03 00:00:00', date_type)
    assert result.primary['brand_type'] == '0' and result.primary['price_bin'] == '40-60'
    assert result.backup is None


def test_explicit_date_rejects_future_and_realtime_windows():
    accepted = datetime(2026, 11, 4, 17, tzinfo=UTC)  # 5 November in Shanghai
    with pytest.raises(SelectionMappingError, match='END_DATE_UNSUPPORTED'):
        prepare_selection(conditions(period='1d'), accepted, end_date=date(2026, 11, 6))
    with pytest.raises(SelectionMappingError, match='END_DATE_UNSUPPORTED'):
        prepare_selection(conditions(period='realtime'), accepted, end_date=date(2026, 11, 3))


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
