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
    totals = response.json()
    assert (totals["principal_total"], totals["interest_total"], totals["fee_total"]) == (10000, 0, 50)
    assert round(totals["fee_percentage"], 2) == 0.5

    allocation = await session.scalar(
        select(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.payment_transaction_id == payment.id
        )
    )
    assert allocation is not None
    entry = await session.get(Transaction, allocation.loan_transaction_id)
    assert entry is not None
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


async def _with_terms(session, loan, *, first_payment: date, amount: str) -> None:
    """Contract terms on the loan: 3% (nominal yearly) over 20 years, price."""
    loan.loan_kind = "mortgage"
    loan.loan_original_amount = Decimal(amount)
    loan.loan_interest_rate = Decimal("3")
    loan.loan_rate_period = "yearly_nominal"
    loan.loan_term_months = 240
    loan.loan_first_payment_date = first_payment
    loan.loan_amortization = "price"
    await session.commit()


@pytest.mark.asyncio
async def test_the_schedule_reflects_an_early_repayment(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10050.00"))
    # Instalment 18 is due on 2026-06-02, the day of the repayment.
    await _with_terms(session, loan, first_payment=date(2025, 1, 2), amount="60000")
    url = f"/api/accounts/{loan.id}/loan-schedule"
    before = (await client.get(url, headers=auth_headers)).json()
    assert before["early_repayments"] == []
    assert len(before["installments"]) == 240

    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(
            loan, 10000, 0, kind="early_repayment", fee_amount=50, early_effect="reduce_term"
        ),
    )
    assert saved.status_code == 200, saved.text
    response = await client.get(url, headers=auth_headers)

    assert response.status_code == 200, response.text
    after = response.json()
    assert after["early_repayments"] == [
        {"date": "2026-06-02", "principal": 10000.0, "effect": "reduce_term"}
    ]
    rows, plain = after["installments"], before["installments"]
    # Instalment 18, due the day of the repayment, closes the interest period
    # before it; instalment 19 is the first to charge interest on the lower
    # balance. The payment is kept (the fee is not part of the schedule) and
    # the loan ends sooner.
    assert rows[:18] == plain[:18]
    assert rows[18]["interest"] < plain[18]["interest"]
    assert {row["payment"] for row in rows[:-1]} == {plain[0]["payment"]}
    assert len(rows) < 240
    assert rows[-1]["balance"] == 0
    assert after["payoff_date"] == rows[-1]["due_date"]
    assert after["payoff_date"] < before["payoff_date"]
    assert after["monthly_payment"] == before["monthly_payment"]
    assert after["total_paid"] == pytest.approx(60000 + after["total_interest"], abs=0.005)


@pytest.mark.asyncio
async def test_an_early_repayment_on_a_pending_payment_does_not_count(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10050.00"))
    await _with_terms(session, loan, first_payment=date(2025, 1, 2), amount="60000")
    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(
            loan, 10000, 0, kind="early_repayment", fee_amount=50, early_effect="reduce_payment"
        ),
    )
    assert saved.status_code == 200, saved.text
    payment.status = "pending"
    await session.commit()

    body = (
        await client.get(f"/api/accounts/{loan.id}/loan-schedule", headers=auth_headers)
    ).json()

    assert body["early_repayments"] == []
    assert len(body["installments"]) == 240
    assert len({row["payment"] for row in body["installments"][:-1]}) == 1


@pytest.mark.asyncio
async def test_repaying_the_whole_debt_before_the_first_instalment_leaves_no_instalments(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("48852.47"))
    await _with_terms(session, loan, first_payment=date(2026, 7, 2), amount="48802.47")
    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(
            loan, 48802.47, 0, kind="early_repayment", fee_amount=50, early_effect="reduce_payment"
        ),
    )
    assert saved.status_code == 200, saved.text

    response = await client.get(f"/api/accounts/{loan.id}/loan-schedule", headers=auth_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["installments"] == []
    assert body["current_debt"] == 0
    assert body["paid_off"] is True
    assert body["payoff_date"] == "2026-06-02"
    assert body["payments_due"] == 0
    assert body["remaining_payments"] == 0
    assert body["next_payment"] is None
    assert body["monthly_payment"] is None
    assert body["scheduled_balance"] == 0
    assert body["ahead_by"] == 0
    assert body["total_interest"] == 0
    assert body["total_paid"] == 48802.47
    assert body["projected_payoff_date"] is None
    assert body["next_reset_date"] is None
    assert body["early_repayments"] == [
        {"date": "2026-06-02", "principal": 48802.47, "effect": "reduce_payment"}
    ]
