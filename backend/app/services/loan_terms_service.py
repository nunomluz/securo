"""A loan's contract periods and rate overrides, and what the schedule reads from them.

Periods and overrides are each replaced as a whole set, validated together
before anything is written. The schedule itself stays computed on read by
``loan_schedule.build_timeline``; this module gathers its inputs.
"""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.loan_contract_period import LoanContractPeriod
from app.models.loan_rate_override import LoanRateOverride
from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.reference_rate import ReferenceRate
from app.models.transaction import Transaction
from app.schemas.account import AccountCreate
from app.schemas.loan_terms import (
    LoanContractPeriodInput,
    LoanContractPeriodsReplace,
    LoanRateOverridesReplace,
    LoanRefinance,
)
from app.services.fx_rate_service import rates_in_callers_transaction
from app.services.loan_schedule import (
    INDEX_TENOR_MONTHS,
    MAX_TERM_MONTHS,
    ContractTerms,
    EarlyRepayment,
    add_months,
    first_due,
    first_reset,
    period_start,
    reset_every,
    reset_on,
)

# An indexed period quotes index + spread as a nominal yearly rate.
INDEXED_RATE_PERIOD = "yearly_nominal"


async def _loan(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Optional[Account]:
    query = select(Account).where(
        Account.id == account_id,
        Account.workspace_id == workspace_id,
        Account.type == "loan",
    )
    if for_update:
        # Periods and overrides are checked against each other: a writer of
        # either holds the loan so the other waits for its commit.
        query = query.with_for_update()
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def _periods(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> list[LoanContractPeriod]:
    result = await session.execute(
        select(LoanContractPeriod)
        .where(
            LoanContractPeriod.loan_account_id == account_id,
            LoanContractPeriod.workspace_id == workspace_id,
        )
        .order_by(LoanContractPeriod.start_date)
    )
    return list(result.scalars().all())


async def _overrides(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> list[LoanRateOverride]:
    result = await session.execute(
        select(LoanRateOverride)
        .where(
            LoanRateOverride.loan_account_id == account_id,
            LoanRateOverride.workspace_id == workspace_id,
        )
        .order_by(LoanRateOverride.effective_date)
    )
    return list(result.scalars().all())


def _orphaned(
    days: Sequence[date],
    periods: Sequence[LoanContractPeriod],
    first_payment_date: Optional[date],
) -> list[date]:
    """The dates outside every indexed period (from its start to the next period's).

    A period starts where ``loan_schedule.period_start`` says: one from the
    first payment date covers the loan from its start, its first reset.
    """
    ordered = sorted(periods, key=lambda period: period.start_date)
    orphaned = []
    for day in days:
        covering = next(
            (
                p
                for p in reversed(ordered)
                if period_start(p.start_date, first_payment_date) <= day
            ),
            None,
        )
        if covering is None or covering.rate_type != "indexed":
            orphaned.append(day)
    return orphaned


# What a stored period carries besides its start, as the loan page sends it.
_PERIOD_FIELDS = (
    "rate_type",
    "fixed_rate",
    "rate_period",
    "index_code",
    "spread",
    "reset_months",
    "lookback_months",
    "floor_at_zero",
    "reset_anchor_date",
    "term_end_date",
    "amortization",
    "index_method",
)


def _period_rows(
    account_id: uuid.UUID,
    first_payment: Optional[date],
    workspace_id: uuid.UUID,
    data: LoanContractPeriodsReplace,
) -> list[LoanContractPeriod]:
    """The new periods of a loan whose first payment is ``first_payment``,
    or ValueError naming the first problem found."""
    if not data.periods:
        return []
    if first_payment is None:
        raise ValueError("Set the loan's first payment date before adding contract periods")
    starts = [period.start_date for period in data.periods]
    duplicates = sorted({day for day in starts if starts.count(day) > 1})
    if duplicates:
        listed = ", ".join(day.isoformat() for day in duplicates)
        raise ValueError(f"More than one contract period starts on {listed}")

    rows = []
    for period in data.periods:
        start = period.start_date.isoformat()
        if period.start_date < first_payment:
            raise ValueError(
                f"The period from {start} starts before the first payment ({first_payment.isoformat()})"
            )
        if period.term_end_date is not None:
            # The period first charges the instalment after its interest
            # period starts: it cannot end before that instalment is due.
            charged_from = first_due(period.start_date, first_payment)
            if period.term_end_date < charged_from:
                raise ValueError(
                    f"The period from {start} has a term_end_date before its first instalment, "
                    f"due {charged_from.isoformat()}"
                )
            if period.term_end_date > add_months(first_payment, MAX_TERM_MONTHS - 1):
                raise ValueError(
                    f"The period from {start} has a term_end_date beyond {MAX_TERM_MONTHS} months of payments"
                )

        index_method = None
        if period.rate_type == "fixed":
            if period.fixed_rate is None or period.rate_period is None:
                raise ValueError(f"The fixed period from {start} needs fixed_rate and rate_period")
            for field in ("index_code", "spread", "reset_months", "reset_anchor_date", "index_method"):
                if getattr(period, field) is not None:
                    raise ValueError(f"The fixed period from {start} cannot have {field}")
            rate_period = period.rate_period
        else:
            if period.fixed_rate is not None:
                raise ValueError(f"The indexed period from {start} cannot have fixed_rate")
            if period.index_code is None or period.spread is None:
                raise ValueError(f"The indexed period from {start} needs index_code and spread")
            if period.rate_period not in (None, INDEXED_RATE_PERIOD):
                raise ValueError(
                    f"The indexed period from {start} quotes a {INDEXED_RATE_PERIOD} rate"
                )
            if period.reset_months is None and period.index_code not in INDEX_TENOR_MONTHS:
                raise ValueError(f"The {period.index_code} period from {start} needs reset_months")
            if period.reset_anchor_date is not None and period.reset_anchor_date > period.start_date:
                raise ValueError(
                    f"The period from {start} has a reset_anchor_date after its start"
                )
            rate_period = INDEXED_RATE_PERIOD
            if period.index_code in INDEX_TENOR_MONTHS:
                # Periods saved before the choice existed take the monthly average.
                index_method = period.index_method or "monthly_average"
            elif period.index_method is not None:
                raise ValueError(f"The {period.index_code} period from {start} cannot have index_method")

        rows.append(
            LoanContractPeriod(
                workspace_id=workspace_id,
                loan_account_id=account_id,
                start_date=period.start_date,
                rate_type=period.rate_type,
                fixed_rate=period.fixed_rate,
                rate_period=rate_period,
                index_code=period.index_code,
                spread=period.spread,
                reset_months=period.reset_months,
                lookback_months=period.lookback_months,
                floor_at_zero=period.floor_at_zero,
                reset_anchor_date=period.reset_anchor_date,
                term_end_date=period.term_end_date,
                amortization=period.amortization,
                index_method=index_method,
            )
        )
    return rows


async def list_periods(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[LoanContractPeriod]]:
    """The loan's contract periods by start date; None when it is not a loan here."""
    if await _loan(session, account_id, workspace_id) is None:
        return None
    return await _periods(session, account_id, workspace_id)


async def follow_account_change(
    session: AsyncSession, account: Account, new_type: str, new_first_payment: Optional[date]
) -> None:
    """Keep a loan's contract periods in step with an edit of the account.

    A loan with periods keeps its type. When its first payment date moves, the
    period from the first payment (it covers the loan from its start) moves
    with it. Raises ValueError, changing nothing, when another period or a rate
    override would then fall before the loan starts or outside an indexed
    period: those are changed on the loan page first.
    """
    # Hold the loan as `replace_periods` and `replace_overrides` do, so a
    # period or override saved meanwhile is seen here, not stranded.
    await session.execute(select(Account.id).where(Account.id == account.id).with_for_update())
    periods = await _periods(session, account.id, account.workspace_id)
    if not periods:
        return
    if new_type != "loan":
        raise ValueError("Remove this loan's contract periods before changing its type")
    old_first = account.loan_first_payment_date
    if new_first_payment == old_first:
        return
    if new_first_payment is None:
        raise ValueError("A loan with contract periods needs a first payment date")
    moving = [p for p in periods if old_first is not None and p.start_date <= old_first]
    staying = [p for p in periods if p not in moving]
    before = [p for p in staying if p.start_date < new_first_payment or (moving and p.start_date == new_first_payment)]
    if before:
        raise ValueError(
            f"The contract period from {before[0].start_date.isoformat()} would start before the "
            f"first payment on {new_first_payment.isoformat()}: change the periods first"
        )
    for period in moving:
        if period.term_end_date is not None and period.term_end_date < new_first_payment:
            raise ValueError(
                f"The contract period's new end date ({period.term_end_date.isoformat()}) would be "
                f"before the first payment on {new_first_payment.isoformat()}: change the periods first"
            )
    # Checked on unsaved copies, so a refusal leaves the stored periods as
    # they were: every period must still be one the loan page could save.
    candidates = LoanContractPeriodsReplace(
        periods=[
            LoanContractPeriodInput(
                start_date=new_first_payment if p in moving else p.start_date,
                **{field: getattr(p, field) for field in _PERIOD_FIELDS},
            )
            for p in periods
        ]
    )
    try:
        moved = _period_rows(account.id, new_first_payment, account.workspace_id, candidates)
    except ValueError as exc:
        raise ValueError(
            f"With the first payment on {new_first_payment.isoformat()}: {exc}. Change the periods first"
        ) from exc
    overrides = await _overrides(session, account.id, account.workspace_id)
    orphaned = _orphaned([o.effective_date for o in overrides], moved, new_first_payment)
    if orphaned:
        listed = ", ".join(day.isoformat() for day in orphaned)
        raise ValueError(
            f"Rate overrides on {listed} would no longer sit in an indexed period; remove them first"
        )
    for period in moving:
        period.start_date = new_first_payment


async def replace_periods(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: LoanContractPeriodsReplace,
    *,
    commit: bool = True,
) -> Optional[list[LoanContractPeriod]]:
    """Replace the loan's contract periods with ``data``, validated as a set.

    Raises ValueError, writing nothing, when a period is inconsistent or when
    a rate override would no longer sit in an indexed period. ``commit=False``
    only flushes, for a caller that owns the transaction.
    """
    account = await _loan(session, account_id, workspace_id, for_update=True)
    if account is None:
        return None
    rows = _period_rows(account.id, account.loan_first_payment_date, workspace_id, data)
    overrides = await _overrides(session, account_id, workspace_id)
    orphaned = _orphaned(
        [override.effective_date for override in overrides],
        rows,
        account.loan_first_payment_date,
    )
    if orphaned:
        listed = ", ".join(day.isoformat() for day in orphaned)
        raise ValueError(
            f"Rate overrides on {listed} would no longer sit in an indexed period; remove them first"
        )

    await session.execute(
        delete(LoanContractPeriod).where(
            LoanContractPeriod.loan_account_id == account_id,
            LoanContractPeriod.workspace_id == workspace_id,
        )
    )
    session.add_all(rows)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return sorted(rows, key=lambda row: row.start_date)


async def list_overrides(
    session: AsyncSession, account_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[LoanRateOverride]]:
    """The loan's rate overrides by date; None when it is not a loan here."""
    if await _loan(session, account_id, workspace_id) is None:
        return None
    return await _overrides(session, account_id, workspace_id)


async def replace_overrides(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: LoanRateOverridesReplace,
    *,
    commit: bool = True,
) -> Optional[list[LoanRateOverride]]:
    """Replace the loan's rate overrides with ``data``, validated as a set.

    Each override must fall in an indexed period: on or after its start and
    before the next period's. Raises ValueError, writing nothing, otherwise.
    """
    account = await _loan(session, account_id, workspace_id, for_update=True)
    if account is None:
        return None
    days = [override.effective_date for override in data.overrides]
    duplicates = sorted({day for day in days if days.count(day) > 1})
    if duplicates:
        listed = ", ".join(day.isoformat() for day in duplicates)
        raise ValueError(f"More than one rate override on {listed}")
    orphaned = _orphaned(
        days, await _periods(session, account_id, workspace_id), account.loan_first_payment_date
    )
    if orphaned:
        listed = ", ".join(day.isoformat() for day in orphaned)
        raise ValueError(f"Rate overrides on {listed} do not fall in an indexed contract period")

    await session.execute(
        delete(LoanRateOverride).where(
            LoanRateOverride.loan_account_id == account_id,
            LoanRateOverride.workspace_id == workspace_id,
        )
    )
    rows = [
        LoanRateOverride(
            workspace_id=workspace_id,
            loan_account_id=account_id,
            effective_date=override.effective_date,
            rate=override.rate,
        )
        for override in sorted(data.overrides, key=lambda override: override.effective_date)
    ]
    session.add_all(rows)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return rows


def _terms(period: LoanContractPeriod) -> ContractTerms:
    return ContractTerms(
        start_date=period.start_date,
        rate_type=period.rate_type,
        fixed_rate=period.fixed_rate,
        rate_period=period.rate_period,
        index_code=period.index_code,
        spread=period.spread,
        reset_months=period.reset_months,
        lookback_months=period.lookback_months,
        floor_at_zero=period.floor_at_zero,
        reset_anchor_date=period.reset_anchor_date,
        term_end_date=period.term_end_date,
        amortization=period.amortization,
        index_method=period.index_method,
    )


def _first_index_months(
    terms: Sequence[ContractTerms], first_payment_date: date
) -> dict[str, date]:
    """Per published index, the earliest month any of its resets reads."""
    earliest: dict[str, date] = {}
    for period in terms:
        code = period.index_code
        if period.rate_type != "indexed" or code not in INDEX_TENOR_MONTHS:
            continue
        every = reset_every(period)
        if every is None:
            continue
        # Every reset the period reads is on or after this one.
        first = first_reset(period, first_payment_date, every)
        lookback = 0 if period.index_method == "fixing" else period.lookback_months
        month = add_months(first.replace(day=1), -lookback)
        earliest[code] = min(month, earliest.get(code, month))
    return earliest


def index_months_read(period: LoanContractPeriod, first_payment_date: date) -> dict[str, date]:
    """Per published index, the earliest month ``period`` reads, for the Euribor sync."""
    return _first_index_months([_terms(period)], first_payment_date)


async def schedule_inputs(
    session: AsyncSession, account: Account
) -> tuple[
    list[ContractTerms],
    dict[tuple[str, date], Decimal],
    dict[date, Decimal],
    list[EarlyRepayment],
]:
    """What ``build_timeline`` needs beyond the origin terms on the account.

    Index values are read only for the indices the periods use, from the
    earliest month one of their resets reads (or the latest value published
    before it, which such a reset carries forward).
    """
    periods = [_terms(period) for period in await _periods(session, account.id, account.workspace_id)]
    overrides = {
        override.effective_date: override.rate
        for override in await _overrides(session, account.id, account.workspace_id)
    }

    index_values: dict[tuple[str, date], Decimal] = {}
    earliest = (
        _first_index_months(periods, account.loan_first_payment_date)
        if account.loan_first_payment_date is not None
        else {}
    )
    if earliest:
        # A value published before the earliest month still counts: a reset
        # with no value yet carries the latest one, however old.
        carried = await session.execute(
            select(ReferenceRate.index_code, func.max(ReferenceRate.period))
            .where(
                or_(
                    *(
                        and_(ReferenceRate.index_code == code, ReferenceRate.period < month)
                        for code, month in earliest.items()
                    )
                )
            )
            .group_by(ReferenceRate.index_code)
        )
        for code, month in carried.all():
            earliest[code] = month
        result = await session.execute(
            select(ReferenceRate.index_code, ReferenceRate.period, ReferenceRate.value).where(
                or_(
                    *(
                        and_(ReferenceRate.index_code == code, ReferenceRate.period >= month)
                        for code, month in earliest.items()
                    )
                )
            )
        )
        index_values = {(code, month): value for code, month, value in result.all()}
    return periods, index_values, overrides, await _early_repayments(session, account)


async def _early_repayments(session: AsyncSession, account: Account) -> list[EarlyRepayment]:
    """The loan's early repayments, dated by their bank payment.

    Only a posted payment that is not ignored counts, as only such a payment
    can take a breakdown: a pending one may still change or vanish.
    """
    result = await session.execute(
        select(
            Transaction.date,
            MortgagePaymentAllocation.principal_amount,
            MortgagePaymentAllocation.early_effect,
        )
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(
            MortgagePaymentAllocation.loan_account_id == account.id,
            MortgagePaymentAllocation.workspace_id == account.workspace_id,
            MortgagePaymentAllocation.kind == "early_repayment",
            Transaction.workspace_id == account.workspace_id,
            Transaction.status == "posted",
            Transaction.is_ignored.is_(False),
        )
        .order_by(Transaction.date, MortgagePaymentAllocation.id)
    )
    return [
        EarlyRepayment(day, principal, effect)
        for day, principal, effect in result.all()
        if effect is not None and principal > 0
    ]


def next_reset_date(
    terms: Sequence[ContractTerms], today: date, last_start: date, first_payment_date: date
) -> Optional[date]:
    """The first date on or after ``today`` an indexed rate is set, if a loan pays it.

    That is an indexed period's start, or a reset inside it
    (``loan_schedule.reset_on``). The rate set there is charged from the
    instalment whose interest period starts then, so ``last_start`` is the last
    instalment's interest start: a reset after it sets a rate nobody pays.
    """
    ordered = sorted(terms, key=lambda period: period.start_date)
    for position, period in enumerate(ordered):
        if period.rate_type != "indexed":
            continue
        following = ordered[position + 1] if position + 1 < len(ordered) else None
        end = period_start(following.start_date, first_payment_date) if following else None
        every = reset_every(period)
        if every is None:
            continue
        start = period_start(period.start_date, first_payment_date)
        candidate = start
        k = 0
        while candidate < today:
            # A reset before the period's start sets nothing in it.
            reset = reset_on(period, first_payment_date, k, every)
            k += 1
            if reset > start:
                candidate = reset
        if (end is None or candidate < end) and candidate <= last_start:
            return candidate
    return None


async def _counted_rows_after(session: AsyncSession, account_id: uuid.UUID, day: date) -> bool:
    """Whether the account has a row after ``day`` that its balance counts.

    The same rows ``account_service._account_balance_at`` sums: posted, not
    ignored, and not in an ignored category.
    """
    found = await session.scalar(
        select(Transaction.id)
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.account_id == account_id,
            Transaction.date > day,
            Transaction.status == "posted",
            Transaction.is_ignored.is_(False),
            or_(Transaction.category_id.is_(None), Category.is_ignored.is_(False)),
        )
        .limit(1)
    )
    return found is not None


async def refinance(
    session: AsyncSession,
    account_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: LoanRefinance,
) -> Optional[Account]:
    """Move a loan to another lender, in one database transaction.

    A new loan opens with no balance of its own; a transfer from it to the old
    loan on ``data.date`` is the disbursement that settles the old debt, and
    the old loan is closed. Returns the new loan, or None when the old one is
    not a loan in this workspace. Raises ValueError, writing nothing, when the
    old loan is closed or bank-connected, the date is in the future, the old
    loan has transactions after it, the payoff is not the whole debt on that
    date, or the new terms are invalid.
    """
    # Local imports: account_service and transaction_service import this module.
    from app.schemas.transaction import TransferCreate
    from app.services import account_service, transaction_service

    # The old loan is held until the commit: a second refinance of it waits,
    # then finds it closed.
    old = (
        await session.execute(
            select(Account)
            .where(Account.id == account_id, Account.workspace_id == workspace_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if old is None:
        return None
    if old.type != "loan":
        raise ValueError("Only a loan can be refinanced")
    if old.is_closed:
        raise ValueError("The loan is already closed")
    if old.connection_id is not None:
        raise ValueError("A bank-connected loan cannot be refinanced here")
    if data.date > app_today():
        raise ValueError("The refinance date cannot be in the future")
    if await _counted_rows_after(session, old.id, data.date):
        # The transfer settles the debt on the date; a later row would leave
        # the closed loan owing, or owed, what it moved.
        raise ValueError(
            f"The loan has transactions after {data.date.isoformat()}: refinance on or after"
            " the last of them, or move them to the new loan first."
        )

    debt = -Decimal(str(await account_service._account_balance_at(session, old.id, data.date, old.currency)))
    debt = debt.quantize(Decimal("0.01"))
    if debt <= 0:
        raise ValueError(f"The loan owes nothing on {data.date.isoformat()}")
    payoff = debt if data.payoff_amount is None else data.payoff_amount.quantize(Decimal("0.01"))
    if payoff != debt:
        verb = "exceeds the debt" if payoff > debt else "must settle the loan"
        raise ValueError(
            f"The payoff {verb}: the loan owes {debt} on {data.date.isoformat()}, so first bring"
            " the loan to the lender's figure with \"Update balance\" on the loan's page."
        )

    create = AccountCreate(
        name=data.name,
        type="loan",
        balance=Decimal("0.00"),
        currency=old.currency,
        secured_asset_id=data.secured_asset_id or old.secured_asset_id,
        loan_kind=data.loan_kind or old.loan_kind,  # ty: ignore[invalid-argument-type]
        loan_original_amount=data.loan_original_amount or payoff,
        loan_interest_rate=data.loan_interest_rate,
        loan_rate_period=data.loan_rate_period,
        loan_term_months=data.loan_term_months,
        loan_first_payment_date=data.loan_first_payment_date,
        # A schedule needs an amortization: keep the old loan's unless the
        # request sets one.
        loan_amortization=data.loan_amortization or old.loan_amortization or "price",  # ty: ignore[invalid-argument-type]
    )
    notes = f"Lender: {data.institution_name}" if data.institution_name else None
    try:
        # Stamping the transfer may fetch a missing FX rate; inside this the
        # fetch writes in a savepoint instead of committing, so everything
        # below is one transaction and the lock on the old loan holds.
        with rates_in_callers_transaction():
            new = await account_service.create_account(session, workspace_id, user_id, create, commit=False)
            new.refinanced_from_account_id = old.id
            await replace_periods(
                session, new.id, workspace_id, LoanContractPeriodsReplace(periods=data.periods), commit=False
            )
            await transaction_service.create_transfer(
                session,
                workspace_id,
                user_id,
                TransferCreate(
                    from_account_id=new.id,
                    to_account_id=old.id,
                    amount=payoff,
                    date=data.date,
                    description=f"Refinance: {old.name} -> {new.name}"[:500],
                    notes=notes,
                ),
                commit=False,
            )
            await account_service.close_account(session, old.id, workspace_id, commit=False)
            new_id = new.id
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await account_service.get_account(session, new_id, workspace_id)
