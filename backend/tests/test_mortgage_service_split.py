from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.mortgage_payment import AllocationInput
from app.services import mortgage_service
from tests.test_mortgage_payments_api import _make_payment_and_loan


async def _setup(session, user, workspace):
    payment, loan = await _make_payment_and_loan(
        session, user, workspace, snapshot_date=date(2026, 1, 1)
    )
    account = await session.get(Account, payment.account_id)
    return payment, account, loan


def _row(loan, principal, interest):
    return AllocationInput(
        loan_account_id=loan.id,
        principal_amount=Decimal(principal),
        interest_amount=Decimal(interest),
    )


@pytest.mark.asyncio
async def test_valid_split_posts_principal_and_returns_row(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    payment, account, loan = await _setup(session, test_user, test_workspace)

    rows = await mortgage_service.replace_allocations(
        session,
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        payment=payment,
        payment_account=account,
        allocations=[_row(loan, "167.76", "65.07")],
    )

    assert len(rows) == 1
    allocation, returned_loan = rows[0]
    assert returned_loan.id == loan.id
    assert allocation.principal_amount == Decimal("167.76")
    assert allocation.loan_transaction_id is not None
    entry = await session.get(Transaction, allocation.loan_transaction_id)
    assert entry is not None
    assert entry.source == MORTGAGE_PRINCIPAL_SOURCE
    assert await mortgage_service.has_allocations(
        session, payment.id, test_workspace.id
    )


@pytest.mark.asyncio
async def test_parts_not_adding_up_raise(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    payment, account, loan = await _setup(session, test_user, test_workspace)

    with pytest.raises(mortgage_service.MortgageSplitError) as exc:
        await mortgage_service.replace_allocations(
            session,
            workspace_id=test_workspace.id,
            user_id=test_user.id,
            payment=payment,
            payment_account=account,
            allocations=[_row(loan, "100.00", "65.07")],
        )
    assert str(exc.value) == "Principal, interest and fee must add up to the payment amount"
    assert not await mortgage_service.has_allocations(
        session, payment.id, test_workspace.id
    )


@pytest.mark.asyncio
async def test_commit_false_leaves_transaction_open(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    payment, account, loan = await _setup(session, test_user, test_workspace)
    payment_id = payment.id

    await mortgage_service.replace_allocations(
        session,
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        payment=payment,
        payment_account=account,
        allocations=[_row(loan, "167.76", "65.07")],
        commit=False,
    )
    await session.rollback()

    assert (
        await session.scalar(
            select(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.payment_transaction_id == payment_id
            )
        )
        is None
    )
