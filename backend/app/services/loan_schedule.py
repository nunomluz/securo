"""Loan payment schedule computed from the contract terms, on read.

Nothing here writes to the ledger. The schedule is what the contract says,
the account's transactions are what actually happened, and the summary
compares the two (ahead or behind, projected payoff from the real balance).
"""

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import NamedTuple, Optional, Union

LOAN_KINDS = ("mortgage", "auto", "personal", "student", "other")
# How the contract quotes its rate. Brazilian contracts usually quote a monthly
# rate or an effective yearly one; US loans quote a nominal yearly rate (APR).
RATE_PERIODS = ("monthly", "yearly_effective", "yearly_nominal")
# price: constant payment (French amortization). sac: constant principal, the
# payment falls every month (Sistema de Amortização Constante).
AMORTIZATION_METHODS = ("price", "sac")
MAX_TERM_MONTHS = 600
# A contract period's rate: a fixed rate, or an index plus a spread.
RATE_TYPES = ("fixed", "indexed")
# Which published value an indexed reset reads: the monthly average of the month
# before (the lookback), or the fixing of the reset's own month (known only
# once published, so the rate is an estimate until then).
INDEX_METHODS = ("monthly_average", "fixing")
# CUSTOM has no published values: its rates come only from overrides.
INDEX_CODES = ("EURIBOR_1M", "EURIBOR_3M", "EURIBOR_6M", "EURIBOR_12M", "CUSTOM")
INDEX_TENOR_MONTHS = {
    "EURIBOR_1M": 1,
    "EURIBOR_3M": 3,
    "EURIBOR_6M": 6,
    "EURIBOR_12M": 12,
}

_CENT = Decimal("0.01")
_INDEX_PRECISION = Decimal("0.001")
# A projection that ends within this much of zero is treated as paid off: the
# contract payment is rounded to cents, so a remainder of a few cents is noise.
_PAYOFF_TOLERANCE = Decimal("1.00")
_MAX_PROJECTION_MONTHS = 1200


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def monthly_rate(rate_percent: Decimal, rate_period: str) -> Decimal:
    rate = Decimal(rate_percent) / 100
    if rate_period == "monthly":
        return rate
    if rate_period == "yearly_nominal":
        return rate / 12
    # Effective yearly rate: the monthly rate that compounds to it over a year.
    return (1 + rate) ** (Decimal(1) / Decimal(12)) - 1


def add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class Installment:
    number: int
    due_date: date
    payment: Decimal
    interest: Decimal
    principal: Decimal
    balance: Decimal
    # The rate as the contract quotes it (percent) and how it is quoted. Left
    # empty by build_schedule; filled by build_timeline across rate periods.
    rate: Optional[Decimal] = None
    rate_period: Optional[str] = None
    # The rate of a reset whose index value is not known yet: the latest known
    # one is carried forward.
    projected_rate: bool = False
    # The rate rests on a fixing that is not an exact figure (a fixing-day
    # index read from the month, not confirmed by an override).
    rate_estimated: bool = False
    # For indexed periods, the date an override for this reset would take.
    rate_reset: Optional[date] = None


def build_schedule(
    *,
    principal: Decimal,
    rate_percent: Decimal,
    rate_period: str,
    term_months: int,
    first_payment_date: date,
    method: str,
) -> list[Installment]:
    rate = monthly_rate(rate_percent, rate_period)
    principal = Decimal(principal)
    if method == "price":
        if rate == 0:
            fixed_payment = _cents(principal / term_months)
        else:
            fixed_payment = _cents(principal * rate / (1 - (1 + rate) ** -term_months))
    else:
        fixed_principal = _cents(principal / term_months)

    schedule: list[Installment] = []
    balance = principal
    for number in range(1, term_months + 1):
        interest = _cents(balance * rate)
        if number == term_months:
            # The last installment absorbs the rounding of the earlier ones.
            principal_part = balance
        elif method == "price":
            principal_part = fixed_payment - interest
        else:
            principal_part = fixed_principal
        balance = balance - principal_part
        schedule.append(
            Installment(
                number=number,
                due_date=add_months(first_payment_date, number - 1),
                payment=interest + principal_part,
                interest=interest,
                principal=principal_part,
                balance=_cents(balance),
            )
        )
    return schedule


# --- Timeline across contract periods, rate resets and early repayments -----

# An indexed period quotes index + spread as a nominal yearly rate.
_INDEXED_RATE_PERIOD = "yearly_nominal"
_EMPTY: Mapping = MappingProxyType({})


@dataclass(frozen=True)
class ContractTerms:
    """Terms for the interest periods that start on or after ``start_date``.

    A period that starts on the first payment date covers the loan from its
    start (``effective_start``).
    """

    start_date: date
    rate_type: str
    fixed_rate: Optional[Decimal]
    rate_period: Optional[str]
    index_code: Optional[str]
    spread: Optional[Decimal]
    reset_months: Optional[int]
    lookback_months: int = 1
    floor_at_zero: bool = True
    reset_anchor_date: Optional[date] = None
    term_end_date: Optional[date] = None
    amortization: Optional[str] = None
    # None behaves as "monthly_average".
    index_method: Optional[str] = None


@dataclass(frozen=True)
class EarlyRepayment:
    date: date
    principal: Decimal
    # "reduce_payment" or "reduce_term".
    effect: str


@dataclass(frozen=True)
class Timeline:
    installments: list[Installment]
    # Resets with no index value, no override and nothing earlier to carry.
    # When any is listed the schedule is not computed (installments is empty).
    missing_rates: list[date]
    # The early repayments that lowered the balance, each by what it took off
    # (never more than was owed). One that cleared the debt ends the schedule,
    # before instalment 1 leaving no instalments at all.
    early_repayments: list[EarlyRepayment] = field(default_factory=list)


class _Rate(NamedTuple):
    quoted: Decimal
    rate_period: str
    projected: bool
    estimated: bool = False
    reset: Optional[date] = None


class _Missing(NamedTuple):
    reset: date
    # True when a value given for an earlier reset would have been carried
    # here: once one such reset is listed, later ones in the period are not.
    carry: bool


def interest_start(first_payment_date: date, number: int) -> date:
    """When instalment ``number``'s interest period starts.

    The previous instalment's due date; for instalment 1, the loan's start, a
    month before its first payment. A rate is set at the start of a period, so
    the instalment due on a reset date closes the period before it, at the
    rate before it.
    """
    return add_months(first_payment_date, number - 2)


def period_start(start_date: date, first_payment_date: Optional[date]) -> date:
    """When a contract period starting on ``start_date`` starts applying.

    Its start date, except that a period starting on the first payment date
    (none may start earlier) covers the loan from its start.
    """
    if first_payment_date is not None and start_date <= first_payment_date:
        return interest_start(first_payment_date, 1)
    return start_date


def effective_start(terms: ContractTerms, first_payment_date: date) -> date:
    """When ``terms`` start applying (``period_start``)."""
    return period_start(terms.start_date, first_payment_date)


def first_due(start_date: date, first_payment_date: date) -> date:
    """The due date of the first instalment a period starting on ``start_date`` charges."""
    begins = period_start(start_date, first_payment_date)
    number = 1
    while interest_start(first_payment_date, number) < begins:
        number += 1
    return add_months(first_payment_date, number - 1)


def reset_every(terms: ContractTerms) -> Optional[int]:
    """How many months apart an indexed period's resets are; None if not set."""
    if terms.reset_months is not None:
        return terms.reset_months
    return INDEX_TENOR_MONTHS.get(terms.index_code or "")


def reset_on(terms: ContractTerms, first_payment_date: date, k: int, every: int) -> date:
    """An indexed period's reset number ``k`` (from 0).

    Counted from its ``reset_anchor_date`` when it has one, else from its start.
    A period from the first payment counts from the first payment date, a month
    back, so the resets keep the due dates' day: Mar 31 then Aug 31, not Aug 28.
    """
    if terms.reset_anchor_date is not None:
        return add_months(terms.reset_anchor_date, k * every)
    if terms.start_date <= first_payment_date:
        return add_months(first_payment_date, k * every - 1)
    return add_months(terms.start_date, k * every)


def latest_reset(terms: ContractTerms, first_payment_date: date, day: date, every: int) -> date:
    """The reset that set the rate in force on ``day``.

    The latest reset on or before ``day``. Before the first one (an anchor later
    than the period's start), the period's own start: its first rate is set then.
    """
    first = reset_on(terms, first_payment_date, 0, every)
    if day < first:
        return effective_start(terms, first_payment_date)
    k = ((day.year - first.year) * 12 + day.month - first.month) // every
    while reset_on(terms, first_payment_date, k, every) > day:
        k -= 1
    return reset_on(terms, first_payment_date, k, every)


def first_reset(terms: ContractTerms, first_payment_date: date, every: int) -> date:
    """The earliest date an indexed period reads an index value for."""
    return min(reset_on(terms, first_payment_date, 0, every), effective_start(terms, first_payment_date))


def terms_in_force(
    periods: Sequence[ContractTerms], day: date, first_payment_date: date
) -> Optional[ContractTerms]:
    """The period in force on ``day``; None before the first one."""
    ordered = sorted(periods, key=lambda terms: terms.start_date)
    return next(
        (p for p in reversed(ordered) if effective_start(p, first_payment_date) <= day), None
    )


def _resolve_rate(
    terms: ContractTerms,
    day: date,
    first_payment_date: date,
    index_values: Mapping[tuple[str, date], Decimal],
    known_months: Mapping[str, list[date]],
    overrides: Mapping[date, Decimal],
) -> Union[_Rate, _Missing]:
    """The rate in force on ``day``, the start of an instalment's interest period."""
    if terms.rate_type != "indexed":
        if terms.fixed_rate is None or terms.rate_period is None:
            raise ValueError(f"fixed period from {terms.start_date} has no rate")
        return _Rate(terms.fixed_rate, terms.rate_period, False)

    code = terms.index_code
    if code is None:
        raise ValueError(f"indexed period from {terms.start_date} has no index")
    every = reset_every(terms)
    if every is None:
        raise ValueError(f"{code} period from {terms.start_date} needs reset_months")
    start = effective_start(terms, first_payment_date)
    reset = latest_reset(terms, first_payment_date, day, every)

    # An override applies from its date until the next reset or override.
    in_period = [when for when in overrides if start <= when <= day]
    latest_override = max(in_period) if in_period else None
    # A reset counted from an earlier anchor may fall before the period, but an
    # override for it can only be dated from the period's start: report that.
    enterable = max(reset, start)
    if latest_override is not None and latest_override >= reset:
        return _Rate(overrides[latest_override], _INDEXED_RATE_PERIOD, False, False, enterable)

    fixing = terms.index_method == "fixing"
    lookback = 0 if fixing else terms.lookback_months
    month = add_months(date(reset.year, reset.month, 1), -lookback)
    months = known_months.get(code, [])
    value = index_values.get((code, month))
    projected = False
    if value is None:
        if months and month > months[-1]:
            # Not published yet: carry the latest known value.
            value = index_values[(code, months[-1])]
            projected = True
        elif months:
            return _Missing(enterable, carry=False)  # a gap in the published values
        elif latest_override is not None:
            # No values for this index at all (CUSTOM): carry the last override.
            return _Rate(overrides[latest_override], _INDEXED_RATE_PERIOD, True, False, enterable)
        else:
            return _Missing(enterable, carry=True)

    value = value.quantize(_INDEX_PRECISION, rounding=ROUND_HALF_UP)
    total = value + (terms.spread or Decimal("0"))
    if terms.floor_at_zero and total < 0:
        total = Decimal("0")
    return _Rate(total, _INDEXED_RATE_PERIOD, projected, fixing, enterable)


def _instalments_until(first_payment_date: date, number: int, maturity: date) -> int:
    """How many instalments, from ``number`` on, fall due on or before ``maturity``."""
    due = add_months(first_payment_date, number - 1)
    count = (maturity.year - due.year) * 12 + maturity.month - due.month + 1
    while count > 1 and add_months(first_payment_date, number + count - 2) > maturity:
        count -= 1
    return max(count, 1)


def _level_payment(balance: Decimal, rate: Decimal, months: int) -> Decimal:
    if rate == 0:
        return _cents(balance / months)
    return _cents(balance * rate / (1 - (1 + rate) ** -months))


def _months_to_repay(
    balance: Decimal, rate: Decimal, method: str, payment: Decimal, principal_part: Decimal, limit: int
) -> int:
    """Instalments needed to repay ``balance`` keeping the payment (or principal part)."""
    if method == "sac":
        if principal_part <= 0:
            return limit
        # The cents lost to rounding the principal part go into the last
        # instalment instead of adding one.
        remaining = max(balance - _PAYOFF_TOLERANCE, Decimal("0"))
        needed = int((remaining / principal_part).to_integral_value(rounding=ROUND_CEILING))
        return max(1, min(needed, limit))
    for months in range(1, limit + 1):
        if _level_payment(balance, rate, months) <= payment:
            return months
    return limit


def build_timeline(
    *,
    principal: Decimal,
    rate_percent: Optional[Decimal],
    rate_period: Optional[str],
    term_months: int,
    first_payment_date: date,
    method: str,
    periods: Sequence[ContractTerms] = (),
    index_values: Mapping[tuple[str, date], Decimal] = _EMPTY,
    overrides: Mapping[date, Decimal] = _EMPTY,
    early_repayments: Sequence[EarlyRepayment] = (),
) -> Timeline:
    """The schedule across contract periods, rate resets and early repayments.

    With no periods and no early repayments this is exactly ``build_schedule``.
    Otherwise it walks instalment by instalment, recomputing the payment (price)
    or the principal part (sac) from the balance still owed over the months
    left whenever the period or the rate changes, or a repayment lowers the
    payment. Interest stays monthly (no pro-rata inside a month).

    Each instalment takes the terms and the rate in force when its interest
    period starts, the month before its due date (``interest_start``): a reset
    on a due date is first charged by the instalment after it, as lenders do.
    """
    if not periods and not early_repayments:
        if rate_percent is None or rate_period is None:
            raise ValueError("no rate for instalment 1")
        return Timeline(
            build_schedule(
                principal=principal,
                rate_percent=rate_percent,
                rate_period=rate_period,
                term_months=term_months,
                first_payment_date=first_payment_date,
                method=method,
            ),
            [],
        )

    ordered = sorted(periods, key=lambda terms: terms.start_date)
    repayments = sorted(early_repayments, key=lambda repayment: repayment.date)
    known_months: dict[str, list[date]] = {}
    for code, month in sorted(index_values):
        known_months.setdefault(code, []).append(month)

    maturity = add_months(first_payment_date, term_months - 1)
    method_now = method
    balance = Decimal(principal)
    rows: list[Installment] = []
    applied: list[EarlyRepayment] = []
    missing: set[date] = set()
    missed_periods: set[ContractTerms] = set()
    period_now: Optional[ContractTerms] = None
    prev_key: Optional[tuple[Optional[ContractTerms], Decimal]] = None
    payment = Decimal("0")
    principal_part = Decimal("0")
    prev_due = date.min
    number = 1
    due = first_payment_date

    while due <= maturity and balance > 0:
        # Early repayments made in this instalment's interest period, from the
        # previous due date up to the day before this one, lower the balance
        # first. One made on a due date is in the next instalment's period.
        balance_before = balance
        lower_payment = False
        shorten = False
        if not missing:
            for repayment in repayments:
                if prev_due <= repayment.date < due and balance > 0:
                    taken = min(repayment.principal, balance)
                    balance -= taken
                    applied.append(EarlyRepayment(repayment.date, taken, repayment.effect))
                    if repayment.effect == "reduce_term":
                        shorten = True
                    else:
                        lower_payment = True
            if balance <= 0:
                break

        # The terms, and the rate, in force when this instalment's interest
        # period starts.
        starts = interest_start(first_payment_date, number)
        period = terms_in_force(ordered, starts, first_payment_date)
        if period is not None and period is not period_now:
            # A renegotiation may set a new maturity or method from here on.
            maturity = period.term_end_date or maturity
            method_now = period.amortization or method_now
        period_now = period
        if due > maturity:
            # A period ending before this instalment (the service refuses one).
            break

        if period is None:
            if rate_percent is None or rate_period is None:
                raise ValueError(f"no rate for instalment {number}")
            resolved: Union[_Rate, _Missing] = _Rate(Decimal(rate_percent), rate_period, False)
        else:
            resolved = _resolve_rate(
                period, starts, first_payment_date, index_values, known_months, overrides
            )
            if isinstance(resolved, _Missing):
                if not (resolved.carry and period in missed_periods):
                    missing.add(resolved.reset)
                missed_periods.add(period)
        if missing or isinstance(resolved, _Missing):
            # The schedule will not be returned: only look for more missing resets.
            prev_due = due
            number += 1
            due = add_months(first_payment_date, number - 1)
            continue

        rate = monthly_rate(resolved.quoted, resolved.rate_period)
        key = (period, resolved.quoted)
        recompute = key != prev_key or lower_payment
        if shorten:
            # Keep the payment (or principal part) in force and end sooner.
            months_left = _instalments_until(first_payment_date, number, maturity)
            if key != prev_key:
                # The loan starts, or the period, rate or method changes, on
                # this instalment: what is kept is what that change sets, from
                # the balance before the repayment.
                payment = _level_payment(balance_before, rate, months_left)
                principal_part = _cents(balance_before / months_left)
                prev_key = key
                recompute = lower_payment
            needed = _months_to_repay(balance, rate, method_now, payment, principal_part, months_left)
            maturity = add_months(first_payment_date, number + needed - 2)
        if recompute:
            months_left = _instalments_until(first_payment_date, number, maturity)
            if method_now == "price":
                payment = _level_payment(balance, rate, months_left)
            else:
                principal_part = _cents(balance / months_left)
            prev_key = key

        interest = _cents(balance * rate)
        if add_months(first_payment_date, number) > maturity:
            part = balance  # the last instalment absorbs the rounding
        elif method_now == "price":
            part = min(payment - interest, balance)
        else:
            part = min(principal_part, balance)
        rows.append(
            Installment(
                number=number,
                due_date=due,
                payment=interest + part,
                interest=interest,
                principal=part,
                balance=_cents(balance - part),
                rate=resolved.quoted,
                rate_period=resolved.rate_period,
                projected_rate=resolved.projected,
                rate_estimated=resolved.estimated,
                rate_reset=resolved.reset,
            )
        )
        balance -= part
        prev_due = due
        number += 1
        due = add_months(first_payment_date, number - 1)

    if missing:
        return Timeline([], sorted(missing))
    return Timeline(rows, [], applied)


@dataclass(frozen=True)
class LoanSummary:
    payments_due: int
    remaining_payments: int
    next_payment: Optional[Installment]
    scheduled_balance: Decimal
    # Positive when the real balance is below the contract's: ahead of schedule.
    ahead_by: Decimal
    total_interest: Decimal
    total_paid: Decimal
    payoff_date: date
    projected_payoff_date: Optional[date]
    paid_off: bool


def _projected_payoff(
    basis: Installment,
    actual_balance: Decimal,
    start: date,
    method: str,
    rate: Decimal,
) -> Optional[date]:
    """When the real balance reaches zero paying what the contract asks."""
    if method == "sac":
        amortization = basis.principal
        if amortization <= 0:
            return None
        remaining = max(actual_balance - _PAYOFF_TOLERANCE, Decimal("0"))
        months = int((remaining / amortization).to_integral_value(rounding="ROUND_CEILING"))
        return add_months(start, max(months, 1) - 1)

    payment = basis.payment
    balance = actual_balance
    for month in range(_MAX_PROJECTION_MONTHS):
        interest = balance * rate
        if payment <= interest:
            return None  # the payment does not even cover the interest
        balance = balance + interest - payment
        if balance <= _PAYOFF_TOLERANCE:
            return add_months(start, month)
    return None


def summarize(
    schedule: list[Installment],
    *,
    actual_balance: Decimal,
    today: date,
    method: str,
    rate: Decimal,
    current: Optional[Installment] = None,
    early_repayments: Sequence[EarlyRepayment] = (),
) -> LoanSummary:
    """Compare the schedule with the real balance.

    The projected payoff keeps paying ``current``'s payment (price) or
    principal part (sac) at ``rate``; ``current`` defaults to the first
    instalment, which is the contract's for a loan with a single fixed rate.

    ``early_repayments`` are those the timeline applied (``Timeline``'s): the
    contract expects their principal gone from their date, they count in
    what is paid in total, and one that clears the debt is the payoff. The
    schedule may then be empty (repaid before instalment 1).
    """
    repaid = sorted(early_repayments, key=lambda repayment: repayment.date)
    if not schedule and not repaid:
        raise ValueError("an empty schedule")
    due = [row for row in schedule if row.due_date < today]
    upcoming = [row for row in schedule if row.due_date >= today]
    if due:
        scheduled_balance = due[-1].balance
        since = due[-1].due_date
    else:
        # The loan's principal: instalment 1's opening balance plus what the
        # repayments applied at instalment 1 took off it.
        first_due = schedule[0].due_date if schedule else date.max
        scheduled_balance = sum(
            (r.principal for r in repaid if r.date < first_due),
            schedule[0].balance + schedule[0].principal if schedule else Decimal("0"),
        )
        since = date.min
    # Repaid on or since the last instalment due: applied at the next one,
    # but already off the debt.
    scheduled_balance -= sum(
        (r.principal for r in repaid if since <= r.date <= today), Decimal("0")
    )
    paid_off = actual_balance <= 0

    projected = None
    if not paid_off and schedule:
        start = upcoming[0].due_date if upcoming else add_months(schedule[-1].due_date, 1)
        basis = current if current is not None else schedule[0]
        projected = _projected_payoff(basis, actual_balance, start, method, rate)

    ends = ([schedule[-1].due_date] if schedule else []) + [r.date for r in repaid]
    return LoanSummary(
        payments_due=len(due),
        remaining_payments=len(upcoming),
        next_payment=upcoming[0] if upcoming and not paid_off else None,
        scheduled_balance=scheduled_balance,
        ahead_by=scheduled_balance - actual_balance,
        total_interest=sum((row.interest for row in schedule), Decimal("0")),
        total_paid=sum((row.payment for row in schedule), Decimal("0"))
        + sum((r.principal for r in repaid), Decimal("0")),
        # A repayment that clears the debt comes after the last instalment.
        payoff_date=max(ends),
        projected_payoff_date=projected,
        paid_off=paid_off,
    )
