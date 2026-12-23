from datetime import datetime, timezone
from decimal import Decimal

from apps.gateway.pricing import amount_inr, amount_inr_categories, monthly_period, reservation_rates


def test_price_uses_decimal_and_rounds_up_to_nanoinr():
    assert amount_inr(1000, 100, Decimal("0.1"), Decimal("0.5"), Decimal("84")) == Decimal("0.012600000")
    assert amount_inr(1, 0, Decimal("0.000001"), Decimal("0"), Decimal("1")) == Decimal("0.000000001")


def test_monthly_period_in_utc_handles_december():
    start, end = monthly_period(datetime(2026, 12, 21, tzinfo=timezone.utc))
    assert (start.year, start.month, start.day) == (2026, 12, 1)
    assert (end.year, end.month, end.day) == (2027, 1, 1)


def test_categories_round_only_after_total():
    assert amount_inr_categories([(1, Decimal("0.000001")), (1, Decimal("0.000001"))],
                                 Decimal("1")) == Decimal("0.000000001")


def test_reservation_covers_highest_input_category_and_output_rate_across_tiers():
    def tier(input_rate, output_rate, cache_write):
        return {'input_usd_per_million':Decimal(input_rate),
                'output_usd_per_million':Decimal(output_rate),
                'cache_read_usd_per_million':None,
                'cache_write_5m_usd_per_million':Decimal(cache_write),
                'cache_write_1h_usd_per_million':None}
    assert reservation_rates([tier('1','9','2'),tier('4','3','6')]) == (Decimal('6'),Decimal('9'))
