from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.mortgage_payment_allocation import MortgagePaymentAllocation
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from tests.test_mortgage_payments_api import _make_payment_and_loan


async def _setup(session, user, workspace, amount: Decimal):
    payment, loan = await _make_payment_and_loan(
        session, user, workspace, snapshot_date=date(2026, 5, 31)
    )
    payment.amount = amount
    await session.commit()
    return payment, loan


def _body(loan, principal, interest, **extra):
    return {
        "allocations": [
            {
                "loan_account_id": str(loan.id),
                "principal_amount": principal,
                "interest_amount": interest,
                **extra,
            }
        ]
    }


@pytest.mark.asyncio
async def test_an_early_repayment_posts_only_its_principal(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10050.00"))
    response = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(
            loan, 10000, 0, kind="early_repayment", fee_amount=50, early_effect="reduce_term"
        ),
    )
    assert response.status_code == 200, response.text
    part = response.json()["allocations"][0]
    assert part["kind"] == "early_repayment"
    assert part["fee_amount"] == 50
    assert part["early_effect"] == "reduce_term"

    allocation = await session.scalar(
        select(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.payment_transaction_id == payment.id
        )
    )
    entry = await session.get(Transaction, allocation.loan_transaction_id)
    assert entry.type == "credit"
    assert entry.amount == Decimal("10000.00")

    account = (await client.get(f"/api/accounts/{loan.id}", headers=auth_headers)).json()
    # a loan balance is negative: the debt fell from 48 802.47 to 38 802.47
    assert Decimal(str(account["current_balance"])) == Decimal("-38802.47")


@pytest.mark.asyncio
async def test_the_parts_must_add_up_with_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10050.00"))
    bad = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(
            loan, 10000, 50, kind="early_repayment", fee_amount=50, early_effect="reduce_term"
        ),
    )
    assert bad.status_code == 400
    without_fee = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 10000, 0, kind="early_repayment", early_effect="reduce_term"),
    )
    assert without_fee.status_code == 400


@pytest.mark.asyncio
async def test_an_early_repayment_needs_an_effect(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10050.00"))
    response = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 10000, 0, kind="early_repayment", fee_amount=50),
    )
    assert response.status_code in (400, 422)


@pytest.mark.asyncio
async def test_a_regular_part_cannot_carry_a_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("232.83"))
    response = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 167.76, 55.07, fee_amount=10),
    )
    assert response.status_code in (400, 422)
    effect = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 167.76, 65.07, early_effect="reduce_term"),
    )
    assert effect.status_code in (400, 422)


@pytest.mark.asyncio
async def test_old_clients_still_save_regular_breakdowns(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("232.83"))
    response = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 167.76, 65.07),
    )
    assert response.status_code == 200, response.text
    part = response.json()["allocations"][0]
    assert part["kind"] == "regular"
    assert part["fee_amount"] == 0
    assert part["early_effect"] is None
    got = (await client.get(f"/api/mortgage-payments/{payment.id}", headers=auth_headers)).json()
    assert got["allocations"][0]["kind"] == "regular"
