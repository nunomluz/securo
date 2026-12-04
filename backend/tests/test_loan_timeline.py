from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional

import pytest

from app.services.loan_schedule import (
    RATE_PERIODS,
    ContractTerms,
    EarlyRepayment,
    Installment,
    _cents,
    add_months,
    build_schedule,
    build_timeline,
    interest_start,
    latest_reset,
    monthly_rate,
    reset_on,
    summarize,
)
from app.services.loan_terms_service import next_reset_date

FIRST = date(2025, 1, 15)


def _indexed(
    start: date = FIRST,
    *,
    code: str = "EURIBOR_6M",
    spread: str = "1.000",
    reset_months: Optional[int] = None,
    lookback: int = 1,
    floor: bool = True,
    anchor: Optional[date] = None,
) -> ContractTerms:
    return ContractTerms(
        start_date=start,
        rate_type="indexed",
        fixed_rate=None,
        rate_period=None,
        index_code=code,
        spread=Decimal(spread),
        reset_months=reset_months,
        lookback_months=lookback,
        floor_at_zero=floor,
        reset_anchor_date=anchor,
    )


def _annuity(balance: Decimal, rate: Decimal, months: int) -> Decimal:
    return _cents(balance * rate / (1 - (1 + rate) ** -months))


def _euribor_6m(**values: str) -> dict[tuple[str, date], Decimal]:
    """Index values keyed like the resolver expects, from names such as m2024_12."""
    result = {}
    for name, value in values.items():
        year, month = name[1:].split("_")
        result[("EURIBOR_6M", date(int(year), int(month), 1))] = Decimal(value)
    return result


@pytest.mark.parametrize("method", ["price", "sac"])
@pytest.mark.parametrize("rate_period", RATE_PERIODS)
@pytest.mark.parametrize("rate", ["0", "4.5"])
@pytest.mark.parametrize("term", [1, 12, 360])
def test_without_periods_the_timeline_is_the_contract_schedule(
    method: str, rate_period: str, rate: str, term: int
):
    terms: dict[str, Any] = dict(
        principal=Decimal("150000"),
        rate_percent=Decimal(rate),
        rate_period=rate_period,
        term_months=term,
        first_payment_date=date(2026, 1, 31),
        method=method,
    )

    timeline = build_timeline(**terms)

    assert timeline.installments == build_schedule(**terms)
    assert timeline.missing_rates == []


@pytest.mark.parametrize("method", ["price", "sac"])
@pytest.mark.parametrize("rate_period", RATE_PERIODS)
@pytest.mark.parametrize("term", [1, 12, 360])
def test_a_period_repeating_the_contract_walks_to_the_same_schedule(
    method: str, rate_period: str, term: int
):
    contract: dict[str, Any] = dict(
        principal=Decimal("150000"),
        rate_percent=Decimal("4.5"),
        rate_period=rate_period,
        term_months=term,
        first_payment_date=date(2026, 1, 31),
        method=method,
    )
    same_terms = ContractTerms(
        start_date=date(2026, 1, 31),
        rate_type="fixed",
        fixed_rate=Decimal("4.5"),
        rate_period=rate_period,
        index_code=None,
        spread=None,
        reset_months=None,
    )

    walked = build_timeline(**contract, periods=[same_terms]).installments

    assert [(r.due_date, r.payment, r.interest, r.principal, r.balance) for r in walked] == [
        (r.due_date, r.payment, r.interest, r.principal, r.balance) for r in build_schedule(**contract)
    ]


def test_a_variable_loan_resets_its_rate_every_tenor():
    timeline = build_timeline(
        principal=Decimal("120000"),
        rate_percent=None,
        rate_period=None,
        term_months=360,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed()],
        index_values=_euribor_6m(m2024_11="2.600", m2025_05="2.100"),
    )

    rows = timeline.installments
    assert timeline.missing_rates == []
    assert [row.rate for row in rows[:6]] == [Decimal("3.600")] * 6
    assert [row.rate for row in rows[6:12]] == [Decimal("3.100")] * 6
    assert {row.rate_period for row in rows} == {"yearly_nominal"}
    assert rows[6].payment == _annuity(rows[5].balance, Decimal("3.1") / 100 / 12, 354)
    assert rows[-1].due_date == add_months(FIRST, 359)
    assert rows[-1].balance == Decimal("0.00")


def test_a_mixed_loan_turns_variable_after_the_fixed_years():
    # Fixed for the 24 instalments that end on this date, then variable.
    variable_from = add_months(FIRST, 23)
    contract: dict[str, Any] = dict(
        principal=Decimal("200000"),
        rate_percent=Decimal("3"),
        rate_period="yearly_nominal",
        term_months=360,
        first_payment_date=FIRST,
        method="price",
    )
    timeline = build_timeline(
        **contract,
        periods=[_indexed(variable_from, code="EURIBOR_12M")],
        index_values={("EURIBOR_12M", date(2026, 11, 1)): Decimal("2.500")},
    )

    rows = timeline.installments
    fixed = build_schedule(**contract)
    assert [row.rate for row in rows[:24]] == [Decimal("3")] * 24
    assert [(row.payment, row.balance) for row in rows[:24]] == [
        (row.payment, row.balance) for row in fixed[:24]
    ]
    assert rows[23].due_date == variable_from
    assert rows[24].due_date == add_months(variable_from, 1)
    assert rows[24].rate == Decimal("3.500")
    assert len({row.payment for row in rows[:24]}) == 1
    assert len({row.payment for row in rows[24:-1]}) == 1
    assert rows[24].payment != rows[23].payment
    assert rows[-1].balance == Decimal("0.00")


def test_instalment_one_uses_a_period_starting_on_the_first_payment():
    timeline = build_timeline(
        principal=Decimal("10000"),
        rate_percent=None,
        rate_period=None,
        term_months=12,
        first_payment_date=FIRST,
        method="price",
        periods=[
            ContractTerms(
                start_date=FIRST,
                rate_type="fixed",
                fixed_rate=Decimal("1"),
                rate_period="monthly",
                index_code=None,
                spread=None,
                reset_months=None,
            )
        ],
    )

    rows = timeline.installments
    assert rows[0].rate == Decimal("1")
    assert rows[0].rate_period == "monthly"
    # Same terms as a plain 1% a month contract.
    assert [row.payment for row in rows] == [
        row.payment
        for row in build_schedule(
            principal=Decimal("10000"),
            rate_percent=Decimal("1"),
            rate_period="monthly",
            term_months=12,
            first_payment_date=FIRST,
            method="price",
        )
    ]


def test_an_instalment_before_any_period_needs_the_origin_rate():
    with pytest.raises(ValueError, match="no rate for instalment 1"):
        build_timeline(
            principal=Decimal("10000"),
            rate_percent=None,
            rate_period=None,
            term_months=12,
            first_payment_date=FIRST,
            method="price",
            periods=[_indexed(add_months(FIRST, 1))],
            index_values=_euribor_6m(m2025_01="2.000"),
        )


@pytest.mark.parametrize(("floor", "expected"), [(True, Decimal("0")), (False, Decimal("-0.200"))])
def test_a_negative_index_is_floored_at_zero_unless_disabled(floor: bool, expected: Decimal):
    timeline = build_timeline(
        principal=Decimal("12000"),
        rate_percent=None,
        rate_period=None,
        term_months=12,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(spread="0.300", floor=floor)],
        index_values=_euribor_6m(m2024_11="-0.500"),
    )

    assert timeline.installments[0].rate == expected


def test_lookback_picks_the_month_counted_back_from_the_reset():
    timeline = build_timeline(
        principal=Decimal("12000"),
        rate_percent=None,
        rate_period=None,
        term_months=12,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(lookback=2)],
        index_values=_euribor_6m(m2024_10="3.000", m2024_11="2.000"),
    )

    # The first reset, at the loan's start in December, reads October's
    # average with a two-month lookback.
    assert timeline.installments[0].rate == Decimal("4.000")


def test_resets_follow_the_anchor_date():
    timeline = build_timeline(
        principal=Decimal("12000"),
        rate_percent=Decimal("5"),
        rate_period="yearly_nominal",
        term_months=12,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(date(2025, 3, 15), reset_months=6, anchor=date(2024, 11, 15))],
        # Resets on Nov 15 and May 15 read October's and April's averages.
        index_values=_euribor_6m(m2024_10="3.000", m2025_04="2.000"),
    )

    by_due = {row.due_date: row.rate for row in timeline.installments}
    assert timeline.missing_rates == []
    # March's instalment closes February's period, before the contract period.
    assert by_due[date(2025, 3, 15)] == Decimal("5")
    assert by_due[date(2025, 4, 15)] == Decimal("4.000")
    assert by_due[date(2025, 5, 15)] == Decimal("4.000")
    assert by_due[date(2025, 6, 15)] == Decimal("3.000")


def test_an_override_wins_from_its_date_until_the_next_reset():
    timeline = build_timeline(
        principal=Decimal("24000"),
        rate_percent=None,
        rate_period=None,
        term_months=24,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed()],
        index_values=_euribor_6m(m2024_11="2.600", m2025_05="2.100"),
        # Charged from the period that starts on Feb 15: instalment 3 on.
        overrides={date(2025, 2, 1): Decimal("5.000")},
    )

    rates = [row.rate for row in timeline.installments[:8]]
    assert rates == [Decimal("3.600")] * 2 + [Decimal("5.000")] * 4 + [Decimal("3.100")] * 2
    assert not any(row.projected_rate for row in timeline.installments[:12])


def test_a_custom_index_uses_only_overrides_and_carries_the_last_one():
    timeline = build_timeline(
        principal=Decimal("24000"),
        rate_percent=None,
        rate_period=None,
        term_months=24,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(code="CUSTOM", spread="0", reset_months=12)],
        # The first reset is the loan's start, a month before its first payment.
        overrides={add_months(FIRST, -1): Decimal("4.000")},
    )

    rows = timeline.installments
    assert timeline.missing_rates == []
    assert {row.rate for row in rows} == {Decimal("4.000")}
    assert [row.projected_rate for row in rows] == [False] * 12 + [True] * 12
    # Carrying the same rate does not recompute the payment.
    assert len({row.payment for row in rows[:-1]}) == 1


def test_future_resets_carry_the_latest_known_value_and_are_flagged():
    timeline = build_timeline(
        principal=Decimal("24000"),
        rate_percent=None,
        rate_period=None,
        term_months=24,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed()],
        index_values=_euribor_6m(m2024_11="2.600", m2025_05="2.100"),
    )

    rows = timeline.installments
    assert [row.rate for row in rows[12:]] == [Decimal("3.100")] * 12
    assert [row.projected_rate for row in rows] == [False] * 12 + [True] * 12


def test_a_reset_without_any_value_is_listed_as_missing():
    timeline = build_timeline(
        principal=Decimal("24000"),
        rate_percent=None,
        rate_period=None,
        term_months=24,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed()],
        # May 2025 is missing although November 2025 is known.
        index_values=_euribor_6m(m2024_11="2.600", m2025_11="2.100"),
    )

    assert timeline.missing_rates == [date(2025, 6, 15)]
    assert timeline.installments == []


def test_a_custom_index_without_overrides_lists_only_the_reset_that_needs_one():
    # Later resets would carry the value given for the first one, so the
    # person is asked for that one only.
    timeline = build_timeline(
        principal=Decimal("24000"),
        rate_percent=None,
        rate_period=None,
        term_months=36,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(code="CUSTOM", spread="0", reset_months=12)],
    )

    # The first reset is the loan's start, a month before its first payment.
    assert timeline.missing_rates == [add_months(FIRST, -1)]
    assert timeline.installments == []


def test_a_missing_reset_before_its_period_is_listed_at_the_period_start():
    def build(overrides: dict[date, Decimal]):
        return build_timeline(
            principal=Decimal("12000"),
            rate_percent=Decimal("5"),
            rate_period="yearly_nominal",
            term_months=12,
            first_payment_date=FIRST,
            method="price",
            periods=[
                _indexed(
                    date(2025, 3, 15),
                    code="CUSTOM",
                    spread="0",
                    reset_months=6,
                    anchor=date(2024, 11, 15),
                )
            ],
            overrides=overrides,
        )

    # The reset counted from the anchor falls on Nov 15, before the period;
    # the earliest date an override can sit on is the period's start.
    missing = build({})
    assert missing.missing_rates == [date(2025, 3, 15)]
    assert missing.installments == []

    resolved = build({date(2025, 3, 15): Decimal("4.000")})
    assert resolved.missing_rates == []
    # April's instalment is the first whose period starts in the contract period.
    assert resolved.installments[2].rate == Decimal("5")
    assert resolved.installments[3].rate == Decimal("4.000")


def test_a_renegotiation_can_move_the_maturity_and_the_method():
    # From the period instalment 12 starts: instalment 13 is the first on it.
    renegotiated = add_months(FIRST, 11)
    new_maturity = date(2030, 12, 15)
    timeline = build_timeline(
        principal=Decimal("60000"),
        rate_percent=Decimal("3"),
        rate_period="yearly_nominal",
        term_months=120,
        first_payment_date=FIRST,
        method="price",
        periods=[
            ContractTerms(
                start_date=renegotiated,
                rate_type="fixed",
                fixed_rate=Decimal("2.5"),
                rate_period="yearly_nominal",
                index_code=None,
                spread=None,
                reset_months=None,
                term_end_date=new_maturity,
                amortization="sac",
            )
        ],
    )

    rows = timeline.installments
    assert rows[-1].due_date == new_maturity
    assert rows[-1].balance == Decimal("0.00")
    assert len(rows) == 72
    assert len({row.payment for row in rows[:12]}) == 1
    assert len({row.principal for row in rows[12:-1]}) == 1
    # SAC: the payment falls as the interest does.
    assert rows[13].payment < rows[12].payment
    assert rows[12].rate == Decimal("2.5")


def test_summary_uses_the_instalment_in_force():
    timeline = build_timeline(
        principal=Decimal("120000"),
        rate_percent=None,
        rate_period=None,
        term_months=60,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed()],
        index_values=_euribor_6m(m2024_11="4.600", m2025_05="0.100"),
    )
    rows = timeline.installments
    today = date(2025, 7, 1)
    in_force: Installment = rows[6]
    on_schedule = rows[5].balance
    rate = monthly_rate(Decimal("1.1"), "yearly_nominal")

    summary = summarize(
        rows, actual_balance=on_schedule, today=today, method="price", rate=rate, current=in_force
    )
    first_payment = summarize(rows, actual_balance=on_schedule, today=today, method="price", rate=rate)

    # Paying what is due now keeps the loan on its schedule; the first
    # instalment's payment (at the higher first rate) would end it sooner.
    assert summary.projected_payoff_date == summary.payoff_date
    assert first_payment.projected_payoff_date is not None
    assert first_payment.projected_payoff_date < summary.payoff_date


# --- Early repayments ---------------------------------------------------------

# 120 000 over ten years at 4% (nominal yearly): 1 214.94 a month (price), or
# 1 000.00 of principal a month (sac).
_TEN_YEARS: dict[str, Any] = dict(
    principal=Decimal("120000"),
    rate_percent=Decimal("4"),
    rate_period="yearly_nominal",
    term_months=120,
    first_payment_date=FIRST,
)
_TEN_YEARS_RATE = monthly_rate(Decimal("4"), "yearly_nominal")
# Between instalment 12 (2025-12-15) and instalment 13 (2026-01-15).
_REPAID_ON = date(2026, 1, 2)


def _amounts(rows: list[Installment]) -> list[tuple]:
    return [(r.due_date, r.payment, r.interest, r.principal, r.balance) for r in rows]


@pytest.mark.parametrize("method", ["price", "sac"])
def test_reduce_payment_keeps_the_maturity_and_lowers_the_payment(method: str):
    plain = build_schedule(**_TEN_YEARS, method=method)
    repaid = EarlyRepayment(_REPAID_ON, Decimal("20000"), "reduce_payment")

    rows = build_timeline(**_TEN_YEARS, method=method, early_repayments=[repaid]).installments

    owed = plain[11].balance - Decimal("20000")
    assert _amounts(rows[:12]) == _amounts(plain[:12])
    assert len(rows) == 120
    assert rows[-1].due_date == plain[-1].due_date
    assert rows[-1].balance == Decimal("0.00")
    # The repayment lowers the balance before instalment 13's interest.
    assert rows[12].interest == _cents(owed * _TEN_YEARS_RATE)
    assert rows[12].payment < plain[12].payment
    if method == "price":
        lowered = _annuity(owed, _TEN_YEARS_RATE, 108)
        assert {row.payment for row in rows[12:-1]} == {lowered}
    else:
        assert {row.principal for row in rows[12:-1]} == {_cents(owed / 108)}


@pytest.mark.parametrize("method,instalments_left", [("price", 86), ("sac", 88)])
def test_reduce_term_keeps_the_payment_and_ends_sooner(method: str, instalments_left: int):
    plain = build_schedule(**_TEN_YEARS, method=method)
    repaid = EarlyRepayment(_REPAID_ON, Decimal("20000"), "reduce_term")

    rows = build_timeline(**_TEN_YEARS, method=method, early_repayments=[repaid]).installments

    # 90 039.41 (price) or 88 000.00 (sac) left after the repayment: at the
    # same 1 214.94 a month that takes 86 instalments, at 1 000.00 of
    # principal a month 88.
    assert _amounts(rows[:12]) == _amounts(plain[:12])
    assert len(rows) == 12 + instalments_left
    assert rows[-1].due_date == add_months(FIRST, 12 + instalments_left - 1)
    assert rows[-1].balance == Decimal("0.00")
    if method == "price":
        kept = plain[0].payment
        assert {row.payment for row in rows[12:-1]} == {kept}
        assert Decimal("0") < rows[-1].payment <= kept
    else:
        kept = plain[0].principal
        assert {row.principal for row in rows[12:]} == {kept}


def test_a_shorter_term_survives_later_resets():
    def build(index_values: dict[tuple[str, date], Decimal]) -> list[Installment]:
        return build_timeline(
            principal=Decimal("120000"),
            rate_percent=None,
            rate_period=None,
            term_months=360,
            first_payment_date=FIRST,
            method="price",
            periods=[_indexed()],
            index_values=index_values,
            # Between instalment 3 (2025-03-15) and instalment 4 (2025-04-15).
            early_repayments=[EarlyRepayment(date(2025, 4, 1), Decimal("30000"), "reduce_term")],
        ).installments

    # Without a later change of rate the shorter term is plain to see...
    steady = build(_euribor_6m(m2024_11="3.000"))
    # ...and the resets of June and December must not stretch it back out.
    reset = build(_euribor_6m(m2024_11="3.000", m2025_05="2.000", m2025_11="2.500"))

    assert steady[-1].due_date < add_months(FIRST, 359)
    assert reset[-1].due_date == steady[-1].due_date
    assert reset[-1].balance == Decimal("0.00")
    assert reset[6].rate == Decimal("3.000")
    # The reset recomputes the payment over the months left to the new maturity.
    assert reset[6].payment < reset[5].payment
    assert len({row.payment for row in reset[6:12]}) == 1


def test_an_early_repayment_above_the_debt_ends_the_loan():
    contract: dict[str, Any] = dict(
        principal=Decimal("12000"),
        rate_percent=Decimal("6"),
        rate_period="yearly_nominal",
        term_months=12,
        first_payment_date=FIRST,
        method="price",
    )
    rate = monthly_rate(Decimal("6"), "yearly_nominal")
    plain = build_schedule(**contract)

    # Between instalment 5 (2025-05-15) and instalment 6 (2025-06-15).
    midway = build_timeline(
        **contract,
        early_repayments=[EarlyRepayment(date(2025, 6, 1), Decimal("50000"), "reduce_term")],
    )
    assert _amounts(midway.installments) == _amounts(plain[:5])
    # Only what was still owed is applied.
    assert midway.early_repayments == [
        EarlyRepayment(date(2025, 6, 1), plain[4].balance, "reduce_term")
    ]
    summary = summarize(
        midway.installments,
        actual_balance=Decimal("0"),
        today=date(2025, 7, 1),
        method="price",
        rate=rate,
        current=midway.installments[-1],
        early_repayments=midway.early_repayments,
    )
    assert summary.paid_off is True
    assert summary.payoff_date == date(2025, 6, 1)
    assert summary.scheduled_balance == Decimal("0")
    assert summary.total_paid - summary.total_interest == Decimal("12000")

    # Repaid in full before the first instalment: no instalments at all.
    before = build_timeline(
        **contract,
        early_repayments=[EarlyRepayment(date(2025, 1, 2), Decimal("20000"), "reduce_payment")],
    )
    assert before.installments == []
    assert before.missing_rates == []
    assert before.early_repayments == [
        EarlyRepayment(date(2025, 1, 2), Decimal("12000"), "reduce_payment")
    ]
    summary = summarize(
        before.installments,
        actual_balance=Decimal("0"),
        today=date(2025, 3, 1),
        method="price",
        rate=rate,
        early_repayments=before.early_repayments,
    )
    assert summary.paid_off is True
    assert summary.payoff_date == date(2025, 1, 2)
    assert summary.payments_due == 0
    assert summary.remaining_payments == 0
    assert summary.next_payment is None
    assert summary.scheduled_balance == Decimal("0")
    assert summary.total_interest == Decimal("0")
    assert summary.total_paid == Decimal("12000")
    assert summary.projected_payoff_date is None


def test_sac_reduce_term_leaves_the_rounding_cents_to_the_last_instalment():
    # 10 000 over a year: 833.33 of principal a month, 7 500.01 left after
    # three instalments and 5 000.01 after a repayment of 2 500.00.
    rows = build_timeline(
        principal=Decimal("10000"),
        rate_percent=Decimal("6"),
        rate_period="yearly_nominal",
        term_months=12,
        first_payment_date=FIRST,
        method="sac",
        early_repayments=[EarlyRepayment(date(2025, 4, 1), Decimal("2500"), "reduce_term")],
    ).installments

    # Six more instalments, not a seventh of 0.03: 5 x 833.33 and 833.36.
    assert len(rows) == 3 + 6
    assert [row.principal for row in rows[3:]] == [Decimal("833.33")] * 5 + [Decimal("833.36")]
    assert rows[-1].due_date == date(2025, 9, 15)
    assert rows[-1].balance == Decimal("0.00")


def test_reduce_term_on_a_switch_to_sac_keeps_the_new_principal_part():
    # From the period instalment 12 starts: instalment 13 is the first in sac.
    switch = add_months(FIRST, 11)
    contract: dict[str, Any] = dict(
        principal=Decimal("60000"),
        rate_percent=Decimal("3"),
        rate_period="yearly_nominal",
        term_months=120,
        first_payment_date=FIRST,
        method="price",
    )
    sac_from_year_two = ContractTerms(
        start_date=switch,
        rate_type="fixed",
        fixed_rate=Decimal("3"),
        rate_period="yearly_nominal",
        index_code=None,
        spread=None,
        reset_months=None,
        amortization="sac",
    )
    owed_then = build_schedule(**contract)[11].balance

    rows = build_timeline(
        **contract,
        periods=[sac_from_year_two],
        # Between instalment 12 (2025-12-15) and instalment 13, the first in sac.
        early_repayments=[EarlyRepayment(date(2026, 1, 2), Decimal("10000"), "reduce_term")],
    ).installments

    # The switch sets the principal part over the 108 months left; the
    # repayment keeps it and ends the loan sooner.
    part = _cents(owed_then / 108)
    left = owed_then - Decimal("10000")
    expected = int(((left - 1) / part).to_integral_value(rounding="ROUND_CEILING"))
    assert expected < 108
    assert len(rows) == 12 + expected
    assert {row.principal for row in rows[12:-1]} == {part}
    assert rows[-1].balance == Decimal("0.00")


def test_the_summary_counts_an_early_repayment_since_the_last_instalment():
    contract: dict[str, Any] = dict(
        principal=Decimal("12000"),
        rate_percent=Decimal("6"),
        rate_period="yearly_nominal",
        term_months=12,
        first_payment_date=FIRST,
        method="price",
    )
    rate = monthly_rate(Decimal("6"), "yearly_nominal")
    # Between instalment 3 (2025-03-15) and instalment 4 (2025-04-15).
    timeline = build_timeline(
        **contract,
        early_repayments=[EarlyRepayment(date(2025, 4, 1), Decimal("3000"), "reduce_payment")],
    )
    rows = timeline.installments
    owed = rows[2].balance - Decimal("3000")

    def summary(today: date, actual: Decimal):
        return summarize(
            rows,
            actual_balance=actual,
            today=today,
            method="price",
            rate=rate,
            current=rows[3],
            early_repayments=timeline.early_repayments,
        )

    # Repaid on 1 April, instalment 4 not yet due on 10 April: the contract
    # now expects what is owed after the repayment, so paying it is on schedule.
    after = summary(date(2025, 4, 10), owed)
    assert after.payments_due == 3
    assert after.scheduled_balance == owed
    assert after.ahead_by == Decimal("0")
    # Everything paid to the lender: the instalments and the repayment.
    assert after.total_paid == sum((row.payment for row in rows), Decimal("0")) + Decimal("3000")
    assert after.total_paid - after.total_interest == Decimal("12000")
    assert after.payoff_date == rows[-1].due_date

    # Before the repayment and before any instalment the whole loan is expected.
    start = summary(date(2025, 1, 10), Decimal("12000"))
    assert start.scheduled_balance == Decimal("12000")
    assert start.ahead_by == Decimal("0")


# A rate is set at the start of an interest period: the instalment due on a
# reset date closes the period before it, at the rate before it.
_SWITCH = add_months(FIRST, 23)  # the due date of instalment 24


def _fixed_then_euribor(overrides: Optional[dict[date, Decimal]] = None) -> list[Installment]:
    return build_timeline(
        principal=Decimal("150000"),
        rate_percent=Decimal("3.75"),
        rate_period="yearly_nominal",
        term_months=360,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(_SWITCH)],
        index_values=_euribor_6m(m2026_11="2.000", m2027_05="2.500"),
        overrides=overrides or {},
    ).installments


def test_the_instalment_due_when_a_period_starts_keeps_the_rate_before_it():
    rows = _fixed_then_euribor()

    assert rows[23].due_date == _SWITCH
    assert rows[23].rate == Decimal("3.75")
    assert rows[24].rate == Decimal("3.000000")
    assert rows[24].rate_reset == _SWITCH
    # The payment changes with the rate, not an instalment before it.
    assert rows[23].payment == rows[22].payment
    assert rows[24].payment != rows[23].payment


def test_the_instalment_due_on_a_reset_date_keeps_the_rate_before_it():
    rows = _fixed_then_euribor()
    reset = add_months(_SWITCH, 6)

    assert rows[29].due_date == reset
    assert rows[29].rate == Decimal("3.000000")
    assert rows[30].rate == Decimal("3.500000")
    assert rows[30].rate_reset == reset


def test_a_lender_rate_on_a_reset_date_applies_from_the_next_instalment():
    reset = add_months(_SWITCH, 6)
    rows = _fixed_then_euribor({reset: Decimal("2.9")})

    assert rows[29].rate == Decimal("3.000000")
    assert rows[30].rate == Decimal("2.9")


def test_a_period_from_the_first_payment_covers_the_loan_from_its_start():
    # The loan starts a month before its first payment: that is the first
    # reset, read from the month before it, and six instalments follow at
    # that rate before the next one.
    rows = build_timeline(
        principal=Decimal("150000"),
        rate_percent=None,
        rate_period=None,
        term_months=360,
        first_payment_date=FIRST,
        method="price",
        periods=[_indexed(FIRST)],
        index_values=_euribor_6m(m2024_11="3.000", m2025_05="2.000"),
    ).installments

    start = add_months(FIRST, -1)
    assert [row.rate for row in rows[:6]] == [Decimal("4.000000")] * 6
    assert rows[0].rate_reset == start
    assert rows[6].rate == Decimal("3.000000")
    assert rows[6].rate_reset == add_months(start, 6)


def test_an_anchor_after_the_loan_starts_sets_the_first_rate_at_the_start():
    # The loan starts on Dec 15, a month before its first payment; the anchor
    # puts the first reset on Jan 15. The rate until then is set at the start.
    terms = _indexed(code="CUSTOM", spread="0", reset_months=6, anchor=FIRST)

    def timeline(overrides: dict[date, Decimal]):
        return build_timeline(
            principal=Decimal("6000"),
            rate_percent=None,
            rate_period=None,
            term_months=6,
            first_payment_date=FIRST,
            method="price",
            periods=[terms],
            overrides=overrides,
        )

    assert timeline({FIRST: Decimal("4")}).missing_rates == [date(2024, 12, 15)]
    rows = timeline({date(2024, 12, 15): Decimal("3"), FIRST: Decimal("4")}).installments
    assert [row.rate for row in rows] == [Decimal("3")] + [Decimal("4")] * 5
    assert latest_reset(terms, FIRST, date(2024, 12, 20), 6) == date(2024, 12, 15)
    assert latest_reset(terms, FIRST, date(2025, 7, 15), 6) == date(2025, 7, 15)


def test_resets_from_the_first_payment_keep_a_month_end_day():
    first = date(2025, 3, 31)
    terms = _indexed(first)

    assert [reset_on(terms, first, k, 6) for k in range(4)] == [
        date(2025, 2, 28),
        date(2025, 8, 31),
        date(2026, 2, 28),
        date(2026, 8, 31),
    ]
    # Instalment 7 (Sep 30) is the first whose interest period starts on Aug 31.
    assert interest_start(first, 7) == date(2025, 8, 31)
    assert latest_reset(terms, first, date(2025, 8, 30), 6) == date(2025, 2, 28)
    assert latest_reset(terms, first, date(2025, 8, 31), 6) == date(2025, 8, 31)
    assert next_reset_date([terms], date(2025, 8, 29), date(2054, 2, 28), first) == date(2025, 8, 31)


def test_no_reset_is_reported_after_the_last_interest_period_starts():
    # 360 months of 12M Euribor: the last reset (Dec 15, 2054) is the payoff date.
    terms = _indexed(code="EURIBOR_12M")
    last_start = interest_start(FIRST, 360)

    assert last_start == date(2054, 11, 15)
    assert next_reset_date([terms], date(2053, 12, 1), last_start, FIRST) == date(2053, 12, 15)
    assert next_reset_date([terms], date(2053, 12, 16), last_start, FIRST) is None


def test_a_period_ending_before_its_first_instalment_ends_the_schedule_there():
    renegotiated = ContractTerms(
        start_date=date(2025, 12, 15),
        rate_type="fixed",
        fixed_rate=Decimal("2"),
        rate_period="yearly_nominal",
        index_code=None,
        spread=None,
        reset_months=None,
        lookback_months=1,
        floor_at_zero=True,
        reset_anchor_date=None,
        term_end_date=date(2025, 12, 15),
    )

    timeline = build_timeline(
        principal=Decimal("12000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=120,
        first_payment_date=FIRST,
        method="price",
        periods=[renegotiated],
    )

    assert timeline.installments[-1].due_date <= date(2025, 12, 15)


_PLAIN: dict[str, Any] = dict(
    principal=Decimal("12000"),
    rate_percent=Decimal("1"),
    rate_period="monthly",
    term_months=12,
    first_payment_date=FIRST,
    method="price",
)


def _money(rows) -> list[tuple]:
    return [(row.due_date, row.payment, row.interest, row.principal, row.balance) for row in rows]


def test_an_early_repayment_on_a_due_date_lowers_the_next_instalment():
    third_due = add_months(FIRST, 2)
    plain = build_timeline(**_PLAIN).installments

    def rows(day: date):
        return build_timeline(
            **_PLAIN, early_repayments=[EarlyRepayment(day, Decimal("3000"), "reduce_payment")]
        ).installments

    on_the_day = rows(third_due)
    the_day_before = rows(third_due - timedelta(days=1))

    # Instalment 3 closes the interest period before its due date.
    assert _money(on_the_day[:3]) == _money(plain[:3])
    assert on_the_day[3].interest < plain[3].interest
    assert _money(the_day_before[:2]) == _money(plain[:2])
    assert the_day_before[2].interest < plain[2].interest


def test_a_payoff_on_a_due_date_keeps_that_instalment():
    third_due = add_months(FIRST, 2)
    plain = build_timeline(**_PLAIN).installments

    timeline = build_timeline(
        **_PLAIN, early_repayments=[EarlyRepayment(third_due, Decimal("100000"), "reduce_term")]
    )

    assert _money(timeline.installments) == _money(plain[:3])
    assert timeline.early_repayments == [EarlyRepayment(third_due, plain[2].balance, "reduce_term")]


def test_a_repayment_on_the_last_due_date_is_already_off_the_scheduled_balance():
    third_due = add_months(FIRST, 2)
    repaid = [EarlyRepayment(third_due, Decimal("1000"), "reduce_payment")]
    timeline = build_timeline(**_PLAIN, early_repayments=repaid)

    summary = summarize(
        timeline.installments,
        actual_balance=Decimal("5000"),
        today=third_due + timedelta(days=5),
        method="price",
        rate=monthly_rate(Decimal("1"), "monthly"),
        early_repayments=timeline.early_repayments,
    )

    assert summary.payments_due == 3
    assert summary.scheduled_balance == timeline.installments[2].balance - Decimal("1000")

