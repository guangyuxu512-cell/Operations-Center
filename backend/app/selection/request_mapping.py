"""Prepare the existing verified Compass selection query without performing I/O.

The wire values and Shanghai date windows come from the former central
``product_selection.request_mapping`` contract. A prepared query is not proof
that a particular Worker session or the platform will accept the request.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.selection.schemas import StrategyConditions


class SelectionMappingError(ValueError):
    pass


@dataclass(frozen=True)
class CategoryNode:
    category_id: str
    children: tuple['CategoryNode', ...] = ()


@dataclass(frozen=True)
class ShopCategories:
    platform_shop_id: str
    industry_id: str
    nodes: tuple[CategoryNode, ...]


@dataclass(frozen=True)
class PreparedSelection:
    primary: dict[str, str]
    backup: dict[str, str] | None
    page_numbers: tuple[int, ...]
    rank_from: int
    rank_to: int
    first_listed_only: bool


_BRAND_TYPES = {'all': '-1', 'known': '1', 'unknown': '0'}
_PERIODS = {'realtime': (0, '1'), '1d': (1, '20'), '7d': (7, '21'), '30d': (30, '23')}


def validate_category_path(conditions: StrategyConditions, platform_shop_id: str, tree: ShopCategories) -> None:
    """Validate against the chosen Worker's actual shop tree, including parent prefixes."""
    if not platform_shop_id or tree.platform_shop_id != platform_shop_id:
        raise SelectionMappingError('CATEGORY_SHOP_MISMATCH')
    if (not conditions.industry_id.strip('0') or conditions.industry_id in conditions.category_ids
            or any(not value.strip('0') for value in conditions.category_ids)
            or len(set(conditions.category_ids)) != len(conditions.category_ids)):
        raise SelectionMappingError('CATEGORY_PATH_UNCONFIRMED')
    wrapped = any(node.category_id == tree.industry_id for node in tree.nodes)
    if wrapped:
        industry = next((node for node in tree.nodes if node.category_id == conditions.industry_id), None)
        if industry is None:
            raise SelectionMappingError('CATEGORY_PATH_UNCONFIRMED')
        nodes = industry.children
    else:
        if tree.industry_id != conditions.industry_id:
            raise SelectionMappingError('CATEGORY_SHOP_MISMATCH')
        nodes = tree.nodes
    for category_id in conditions.category_ids:
        match = next((node for node in nodes if node.category_id == category_id), None)
        if match is None:
            raise SelectionMappingError('CATEGORY_PATH_UNCONFIRMED')
        nodes = match.children


def _plain(value: str) -> str:
    number = format(Decimal(value), 'f')
    return number.rstrip('0').rstrip('.') if '.' in number else number


def _scope(conditions: StrategyConditions, begin: date, end: date, date_type: str) -> dict[str, str]:
    price = '不限'
    if conditions.price_mode == 'custom':
        if conditions.price_above is None or conditions.price_below is None:
            raise SelectionMappingError('PRICE_RANGE_INVALID')
        price = f'{_plain(conditions.price_above)}-{_plain(conditions.price_below)}'
    return {
        'industry_id': conditions.industry_id,
        'category_id': ','.join(conditions.category_ids),
        'brand_type': _BRAND_TYPES[conditions.brand],
        'price_bin': price,
        'search_info': '',
        'rank_data_type': '1',
        'begin_date': begin.strftime('%Y/%m/%d 00:00:00'),
        'end_date': end.strftime('%Y/%m/%d 00:00:00'),
        'date_type': date_type,
        'activity_id': '',
    }


def prepare_selection(conditions: StrategyConditions, accepted_at: datetime, *,
                      end_date: date | None = None) -> PreparedSelection:
    """Freeze the confirmed query; the current shop tree must also be validated."""
    if conditions.channel != 'short-video':
        raise SelectionMappingError('CHANNEL_UNCONFIRMED')
    if accepted_at.tzinfo is None or accepted_at.utcoffset() is None:
        raise SelectionMappingError('TIMEZONE_REQUIRED')
    if (not conditions.industry_id.strip('0') or conditions.industry_id in conditions.category_ids
            or any(not value.strip('0') for value in conditions.category_ids)
            or len(set(conditions.category_ids)) != len(conditions.category_ids)):
        raise SelectionMappingError('CATEGORY_PATH_UNCONFIRMED')
    day = accepted_at.astimezone(ZoneInfo('Asia/Shanghai')).date()
    days, date_type = _PERIODS[conditions.period]
    if end_date is not None:
        if days == 0 or end_date > day:
            raise SelectionMappingError('END_DATE_UNSUPPORTED')
        try:
            begin, end = end_date - timedelta(days=days - 1), end_date
        except OverflowError:
            raise SelectionMappingError('END_DATE_UNSUPPORTED') from None
    else:
        begin, end = ((day, day) if days == 0 else (day - timedelta(days=days), day - timedelta(days=1)))
    primary = _scope(conditions, begin, end, date_type)
    # An explicit date is an exact request: never silently substitute another
    # window. Keep the existing automatic fallback for undated seven-day runs.
    backup = (_scope(conditions, begin - timedelta(days=1), end - timedelta(days=1), date_type)
              if days == 7 and end_date is None else None)
    first = (conditions.rank_from - 1) // 10 + 1
    last = (conditions.rank_to - 1) // 10 + 1
    pages = tuple(dict.fromkeys((1, *range(first, last + 1))))
    return PreparedSelection(primary, backup, pages, conditions.rank_from, conditions.rank_to,
                             conditions.first_listed_only)
