from datetime import date
from decimal import Decimal
from typing import Optional

from app.services.loan_schedule import INDEX_METHODS, ContractTerms, add_months, build_timeline


def _period(
    start: date,
    *,
    spread: str = "1.0",
    method: Optional[str] = "monthly_average",
    lookback: int = 1,
    floor: bool = True,
) -> ContractTerms:
    return ContractTerms(
        start_date=start,
        rate_type="indexed",
        fixed_rate=None,
        rate_period=None,
        index_code="EURIBOR_12M",
        spread=Decimal(spread),
        reset_months=12,
        lookback_months=lookback,
        floor_at_zero=floor,
        index_method=method,
    )


def _first_row(
    start: date,
    values: dict[date, str],
    *,
    overrides: Optional[dict[date, Decimal]] = None,
    **period_args,
):
    """The schedule of a Euribor loan that starts, and first resets, on ``start``.

    Its first payment is a month later, and its one period starts there.
    """
    first_payment = add_months(start, 1)
    timeline = build_timeline(
        principal=Decimal("100000"),
        rate_percent=None,
        rate_period=None,
        term_months=24,
        first_payment_date=first_payment,
        method="price",
        periods=[_period(first_payment, **period_args)],
        index_values={("EURIBOR_12M", month): Decimal(v) for month, v in values.items()},
        overrides=overrides or {},
    )
    assert timeline.missing_rates == []
    return timeline.installments


def test_index_methods_constant():
    assert INDEX_METHODS == ("monthly_average", "fixing")


def test_euribor_value_is_rounded_to_three_decimals():
    rows = _first_row(date(2020, 4, 15), {date(2020, 3, 1): "-0.2656364"})
    assert rows[0].rate == Decimal("0.734")


def test_rounding_is_half_up_away_from_zero():
    values = {date(2020, 3, 1): "-0.0005"}
    start = date(2020, 4, 15)
    unfloored = _first_row(start, values, spread="0", floor=False)
    assert unfloored[0].rate == Decimal("-0.001")
    floored = _first_row(start, values, spread="0", floor=True)
    assert floored[0].rate == Decimal("0")


def test_override_is_not_rounded():
    start = date(2020, 4, 15)
    rows = _first_row(
        start,
        {date(2020, 3, 1): "1.5"},
        overrides={start: Decimal("1.23456")},
    )
    assert rows[0].rate == Decimal("1.23456")


def test_fixing_uses_the_reset_month_and_is_estimated():
    start = date(2024, 4, 15)
    rows = _first_row(
        start,
        {date(2024, 3, 1): "3.9", date(2024, 4, 1): "3.7"},
        method="fixing",
        lookback=1,
    )
    assert rows[0].rate == Decimal("3.7") + Decimal("1.0")
    assert rows[0].rate_estimated is True
    assert rows[0].rate_reset == start


def test_fixing_with_override_on_reset_is_exact():
    start = date(2024, 4, 15)
    rows = _first_row(
        start,
        {date(2024, 3, 1): "3.9", date(2024, 4, 1): "3.7"},
        method="fixing",
        overrides={start: Decimal("3.65")},
    )
    assert rows[0].rate == Decimal("3.65")
    assert rows[0].rate_estimated is False


def test_monthly_average_is_never_estimated():
    start = date(2024, 4, 15)
    rows = _first_row(start, {date(2024, 3, 1): "3.9"})
    assert all(row.rate_estimated is False for row in rows)
    assert all(row.rate_reset is not None for row in rows)
    assert rows[0].rate_reset == start


def test_none_method_behaves_as_monthly_average():
    start = date(2024, 4, 15)
    rows = _first_row(start, {date(2024, 3, 1): "3.9", date(2024, 4, 1): "3.7"}, method=None)
    assert rows[0].rate == Decimal("4.9")
    assert rows[0].rate_estimated is False


def test_fixing_month_not_published_carries_and_is_projected():
    start = date(2024, 4, 15)
    rows = _first_row(start, {date(2024, 3, 1): "3.9"}, method="fixing")
    assert rows[0].rate == Decimal("4.9")
    assert rows[0].projected_rate is True
    assert rows[0].rate_estimated is True
