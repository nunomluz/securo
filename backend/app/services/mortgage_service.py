import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.category import Category
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import Transaction
from app.schemas.mortgage_payment import AllocationInput
from app.services import loan_schedule
from app.services.credit_card_service import apply_effective_date
from app.services.fx_rate_service import stamp_primary_amount

# A payment is an instalment's when it falls this close to the due date.
INSTALMENT_MATCH_DAYS = 20
_CENT = Decimal("0.01")


class MortgageSplitError(ValueError):
    """A mortgage breakdown that cannot be saved; the message is user-facing."""


async def opening_balance_date(session: AsyncSession, loan: Account) -> Optional[date]:
    return await session.scalar(
        select(Transaction.date)
        .where(
            Transaction.account_id == loan.id,
            Transaction.workspace_id == loan.workspace_id,
            Transaction.source == "opening_balance",
        )
        .order_by(Transaction.date.desc())
        .limit(1)
    )


def posts_principal(
    loan: Account, principal: object, payment_date: date, opening_date: Optional[date]
) -> bool:
    """Whether a breakdown's principal belongs in the loan's own ledger.

    A bank-connected loan's balance comes from the bank, which also books the
    repayment itself; posting principal here would count it twice. An opening
    balance is a snapshot of the loan at the end of that date, so a payment on
    or before it is already reflected in the balance.
    """
    if not principal or loan.connection_id is not None:
        return False
    return opening_date is None or payment_date > opening_date


def principal_entry(
    loan: Account, user_id: uuid.UUID, payment: Transaction, principal
) -> Transaction:
    entry = Transaction(
        user_id=user_id,
        workspace_id=loan.workspace_id,
        account_id=loan.id,
        description=f"Principal repayment: {payment.description}",
        amount=principal,
        currency=loan.currency,
        date=payment.date,
        type="credit",
        status="posted",
        source=MORTGAGE_PRINCIPAL_SOURCE,
        exclude_from_pnl=True,
    )
    apply_effective_date(entry, loan)
    return entry


async def create_principal_entry(
    session: AsyncSession,
    loan: Account,
    user_id: uuid.UUID,
    payment: Transaction,
    principal,
    *,
    allow_fetch: bool = True,
) -> Transaction:
    entry = principal_entry(loan, user_id, payment, principal)
    await stamp_primary_amount(session, user_id, entry, allow_fetch=allow_fetch)
    session.add(entry)
    await session.flush()
    return entry


async def resync_principal_entries(session: AsyncSession, loan: Account) -> None:
    """Re-apply the posting rule to every breakdown on this loan.

    Called when the loan's opening balance moves: a later snapshot already
    includes repayments made before it, and an earlier one no longer does.
    Does not commit; the caller owns the transaction boundary.
    """
    opening_date = await opening_balance_date(session, loan)
    rows = await session.execute(
        select(MortgagePaymentAllocation, Transaction)
        .join(Transaction, Transaction.id == MortgagePaymentAllocation.payment_transaction_id)
        .where(MortgagePaymentAllocation.loan_account_id == loan.id)
    )
    for allocation, payment in rows.all():
        wanted = posts_principal(loan, allocation.principal_amount, payment.date, opening_date)
        if wanted and allocation.loan_transaction_id is None:
            entry = await create_principal_entry(
                session,
                loan,
                payment.user_id,
                payment,
                allocation.principal_amount,
                allow_fetch=False,
            )
            allocation.loan_transaction_id = entry.id
        elif not wanted and allocation.loan_transaction_id is not None:
            entry_id = allocation.loan_transaction_id
            # Detach first: the principal entry's foreign key cascades to the
            # breakdown row, which has to survive.
            await session.execute(
                update(MortgagePaymentAllocation)
                .where(MortgagePaymentAllocation.id == allocation.id)
                .values(loan_transaction_id=None)
            )
            allocation.loan_transaction_id = None
            entry = await session.get(Transaction, entry_id)
            if entry is not None:
                await session.delete(entry)
    await session.flush()


async def has_allocations(
    session: AsyncSession, payment_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    return (
        await session.scalar(
            select(MortgagePaymentAllocation.id)
            .where(
                MortgagePaymentAllocation.payment_transaction_id == payment_id,
                MortgagePaymentAllocation.workspace_id == workspace_id,
            )
            .limit(1)
        )
    ) is not None


async def delete_allocations(
    session: AsyncSession, payment_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    existing = await session.execute(
        select(MortgagePaymentAllocation.loan_transaction_id).where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
        )
    )
    loan_transaction_ids = [row[0] for row in existing.all() if row[0] is not None]
    await session.execute(
        delete(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id,
            MortgagePaymentAllocation.workspace_id == workspace_id,
        )
    )
    if loan_transaction_ids:
        await session.execute(
            delete(Transaction).where(
                Transaction.id.in_(loan_transaction_ids),
                Transaction.source == MORTGAGE_PRINCIPAL_SOURCE,
            )
        )
    await session.flush()


async def validate_allocations(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    payment: Transaction,
    payment_account: Account,
    allocations: Sequence[AllocationInput],
) -> dict[uuid.UUID, Account]:
    """Check a payment's breakdown; return its loans by id.

    Raises MortgageSplitError with the text to show the user. Writes nothing.
    """
    if payment.type != "debit" or payment_account.type == "loan" or payment.amount <= 0:
        raise MortgageSplitError("Mortgage allocations require a debit from a non-loan account")
    if payment.status != "posted":
        raise MortgageSplitError("Mortgage allocations require a posted payment")
    if payment.is_ignored:
        raise MortgageSplitError("An ignored payment cannot have a mortgage breakdown")
    if payment.category_id is not None and await session.scalar(
        select(Category.is_ignored).where(Category.id == payment.category_id)
    ):
        raise MortgageSplitError(
            "A payment in an ignored category cannot have a mortgage breakdown"
        )
    if payment.transfer_pair_id is not None:
        raise MortgageSplitError("A transfer to another account cannot be a mortgage payment")
    if payment.has_category_lines:
        raise MortgageSplitError(
            "Undo the split across categories before adding a mortgage breakdown"
        )
    for row in allocations:
        if row.fee_amount > 0 and row.kind != "early_repayment":
            raise MortgageSplitError("Only an early repayment can carry a fee")
        if row.kind == "early_repayment" and row.early_effect is None:
            raise MortgageSplitError(
                "An early repayment needs to reduce the payment or the term"
            )
        if row.kind != "early_repayment" and row.early_effect is not None:
            raise MortgageSplitError("Only an early repayment can have an effect on the loan")
    total = sum(
        (row.principal_amount + row.interest_amount + row.fee_amount for row in allocations),
        Decimal("0.00"),
    )
    if total != payment.amount:
        raise MortgageSplitError(
            "Principal, interest and fee must add up to the payment amount"
        )

    ids = [row.loan_account_id for row in allocations]
    result = await session.execute(
        select(Account).where(
            Account.id.in_(ids),
            Account.workspace_id == workspace_id,
            Account.type == "loan",
        )
    )
    loans = {account.id: account for account in result.scalars().all()}
    if len(loans) != len(ids):
        raise MortgageSplitError("Every linked account must be a loan in this workspace")
    if any(account.currency != payment.currency for account in loans.values()):
        raise MortgageSplitError("Payment and loan parts must use the same currency")
    return loans


async def replace_allocations(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    payment: Transaction,
    payment_account: Account,
    allocations: Sequence[AllocationInput],
    commit: bool = True,
) -> list[tuple[MortgagePaymentAllocation, Account]]:
    """Check a payment's breakdown and replace whatever it had before.

    The caller loads (and locks) the payment. Raises MortgageSplitError with the
    text to show the user. With commit=False the caller owns the transaction.
    The principal entries are stamped without fetching FX rates: a fetch
    commits its session, which must not happen inside the caller's lock.
    """
    loans = await validate_allocations(
        session,
        workspace_id=workspace_id,
        payment=payment,
        payment_account=payment_account,
        allocations=allocations,
    )

    await delete_allocations(session, payment.id, workspace_id)

    allocation_rows: list[tuple[MortgagePaymentAllocation, Account]] = []
    for item in allocations:
        loan = loans[item.loan_account_id]
        loan_tx_id = None
        opening_date = await opening_balance_date(session, loan)
        if posts_principal(loan, item.principal_amount, payment.date, opening_date):
            loan_tx = await create_principal_entry(
                session, loan, user_id, payment, item.principal_amount, allow_fetch=False
            )
            loan_tx_id = loan_tx.id
        allocation = MortgagePaymentAllocation(
            workspace_id=workspace_id,
            payment_transaction_id=payment.id,
            loan_account_id=loan.id,
            principal_amount=item.principal_amount,
            interest_amount=item.interest_amount,
            kind=item.kind,
            fee_amount=item.fee_amount,
            early_effect=item.early_effect,
            loan_transaction_id=loan_tx_id,
        )
        session.add(allocation)
        allocation_rows.append((allocation, loan))

    if commit:
        await session.commit()
    else:
        await session.flush()
    return allocation_rows


@dataclass(frozen=True)
class SuggestedSplit:
    """A month of interest on what the ledger says is owed; the rest is principal."""

    principal: Decimal
    interest: Decimal
    # The rate of the matched instalment, as the contract quotes it.
    rate: Decimal
    rate_period: str
    # What was owed before the payment's date: the base of the interest.
    balance: Decimal
    # The instalment the payment was matched to.
    due_date: date
    # False while the rate is carried forward or estimated from the month.
    rate_confirmed: bool


def nearest_installment(
    installments: Sequence[loan_schedule.Installment], day: date
) -> Optional[loan_schedule.Installment]:
    """The instalment due closest to ``day``, within the window; ties go to the earlier."""
    near = [
        row for row in installments if abs((row.due_date - day).days) <= INSTALMENT_MATCH_DAYS
    ]
    return min(near, key=lambda row: (abs((row.due_date - day).days), row.due_date), default=None)


async def instalment_split_elsewhere(
    session: AsyncSession, loan: Account, due_date: date, payment_id: uuid.UUID
) -> bool:
    """Whether another payment already holds this loan's regular part for the
    instalment due on ``due_date``.

    A second debit near the same instalment (an extra payment a few days
    after it) is not a second month's instalment. Only a payment within the
    match window of ``due_date`` can be matched to it, so the schedule is
    computed only when such a payment exists.
    """
    window = timedelta(days=INSTALMENT_MATCH_DAYS)
    days = (
        await session.execute(
            select(Transaction.date)
            .join(
                MortgagePaymentAllocation,
                MortgagePaymentAllocation.payment_transaction_id == Transaction.id,
            )
            .where(
                MortgagePaymentAllocation.workspace_id == loan.workspace_id,
                MortgagePaymentAllocation.loan_account_id == loan.id,
                MortgagePaymentAllocation.kind == "regular",
                MortgagePaymentAllocation.payment_transaction_id != payment_id,
                Transaction.workspace_id == loan.workspace_id,
                Transaction.status == "posted",
                Transaction.is_ignored.is_(False),
                Transaction.date.between(due_date - window, due_date + window),
            )
        )
    ).scalars().all()
    if not days:
        return False
    # Local import: account_service imports this module.
    from app.services import account_service

    installments = await account_service.loan_installments(session, loan)
    if not installments:
        return False
    for day in days:
        match = nearest_installment(installments, day)
        if match is not None and match.due_date == due_date:
            return True
    return False


async def suggest_payment_split(
    session: AsyncSession,
    loan: Account,
    payment_date: date,
    amount: Decimal,
    *,
    repaid_before: Decimal = Decimal("0.00"),
) -> Optional[SuggestedSplit]:
    """Split a payment to the loan into interest and principal.

    The rate is the one the schedule shows for the instalment nearest the
    payment, so the split and the schedule agree; the balance is the ledger's
    before the payment's date, so the payment's own principal entry never
    counts, less ``repaid_before``: principal earlier payments are about to
    post and the ledger does not have yet (a preview of a batch). None when no instalment falls within the window, the schedule is
    not computed, nothing is owed, a month's interest exceeds the amount, or
    the principal left over would pay off more than is owed (a payoff with a
    fee, say: split by hand).
    """
    # Local import: account_service imports this module.
    from app.services import account_service

    installments = await account_service.loan_installments(session, loan)
    if not installments:
        return None
    match = nearest_installment(installments, payment_date)
    if match is None or match.rate is None or match.rate_period is None:
        return None
    balance = await account_service.loan_debt_before(session, loan, payment_date) - repaid_before
    if balance <= 0:
        return None
    interest = (balance * loan_schedule.monthly_rate(match.rate, match.rate_period)).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    if interest > amount:
        return None
    principal = (amount - interest).quantize(_CENT, rounding=ROUND_HALF_UP)
    if principal > balance:
        return None
    return SuggestedSplit(
        principal=principal,
        interest=interest,
        rate=match.rate,
        rate_period=match.rate_period,
        balance=balance,
        due_date=match.due_date,
        rate_confirmed=not (match.projected_rate or match.rate_estimated),
    )
