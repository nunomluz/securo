"""A mortgage payment's split, suggested from the loan's real balance."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.reference_rate import ReferenceRate
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.loan_terms import LoanContractPeriodsReplace
from app.services import account_service, loan_terms_service, mortgage_service
from app.services.mortgage_service import SuggestedSplit

FIRST = date(2024, 1, 1)
# The fixed period that takes the loan from 2% to 3.5% a year: from the
# interest period that starts on Apr 1, so the instalment of May 1 on.
STEP_UP = date(2024, 4, 1)


async def _loan(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    *,
    debt: Optional[str] = "100000.00",
    rate: Optional[str] = "2",
    rate_period: Optional[str] = "yearly_nominal",
    connection_id: Optional[uuid.UUID] = None,
    balance: str = "0",
) -> Account:
    loan = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Mortgage",
        type="loan",
        balance=Decimal(balance),
        currency="EUR",
        connection_id=connection_id,
        loan_kind="mortgage",
        loan_original_amount=Decimal("100000.00"),
        loan_interest_rate=Decimal(rate) if rate is not None else None,
        loan_rate_period=rate_period,
        loan_term_months=300,
        loan_first_payment_date=FIRST,
        loan_amortization="price",
    )
    session.add(loan)
    await session.flush()
    if debt is not None:
        _entry(session, loan, date(2023, 12, 1), debt, "debit", source="opening_balance")
    await session.commit()
    return loan


def _entry(
    session: AsyncSession,
    loan: Account,
    day: date,
    amount: str,
    kind: str,
    *,
    source: str = "manual",
    status: str = "posted",
    is_ignored: bool = False,
) -> None:
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=loan.user_id,
            workspace_id=loan.workspace_id,
            account_id=loan.id,
            description="Loan entry",
            amount=Decimal(amount),
            currency=loan.currency,
            date=day,
            type=kind,
            source=source,
            status=status,
            is_ignored=is_ignored,
        )
    )


async def _periods(session: AsyncSession, loan: Account, *periods: dict) -> None:
    saved = await loan_terms_service.replace_periods(
        session,
        loan.id,
        loan.workspace_id,
        LoanContractPeriodsReplace.model_validate({"periods": list(periods)}),
    )
    assert saved is not None


async def _step_up(session: AsyncSession, loan: Account) -> None:
    await _periods(
        session,
        loan,
        {"start_date": STEP_UP, "rate_type": "fixed", "fixed_rate": "3.5", "rate_period": "yearly_nominal"},
    )


async def _publish(session: AsyncSession, code: str, values: dict[date, str]) -> None:
    for month, value in values.items():
        session.add(
            ReferenceRate(
                index_code=code,
                period=month,
                value=Decimal(value),
                source="ecb",
                fetched_at=datetime.now(timezone.utc),
            )
        )
    await session.commit()


async def _suggest(session: AsyncSession, loan: Account, day: date, amount: str) -> Optional[SuggestedSplit]:
    return await mortgage_service.suggest_payment_split(session, loan, day, Decimal(amount))


# --- Service -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_split_charges_a_month_of_interest_on_the_ledger_debt(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    await _step_up(session, loan)

    split = await _suggest(session, loan, date(2024, 5, 3), "600.00")

    assert split == SuggestedSplit(
        principal=Decimal("308.33"),
        interest=Decimal("291.67"),
        rate=Decimal("3.5"),
        rate_period="yearly_nominal",
        balance=Decimal("100000.00"),
        due_date=date(2024, 5, 1),
        rate_confirmed=True,
    )


@pytest.mark.asyncio
async def test_the_interest_follows_the_ledger_not_the_schedule(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    await _step_up(session, loan)
    # An extra repayment the contract knows nothing about.
    _entry(session, loan, date(2024, 4, 15), "10000.00", "credit")
    # The payment's own principal entry, dated on the payment day: not counted.
    _entry(session, loan, date(2024, 5, 3), "337.50", "credit")
    await session.commit()

    split = await _suggest(session, loan, date(2024, 5, 3), "600.00")
    installments = await account_service.loan_installments(session, loan)

    assert installments is not None
    scheduled = next(row for row in installments if row.due_date == date(2024, 4, 1)).balance
    assert scheduled != Decimal("90000.00")
    assert split is not None
    assert split.balance == Decimal("90000.00")
    assert split.interest == Decimal("262.50")
    assert split.principal == Decimal("337.50")


@pytest.mark.asyncio
async def test_the_debt_before_a_day_counts_posted_rows_dated_before_it(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    _entry(session, loan, date(2024, 4, 1), "1000.00", "credit")
    _entry(session, loan, date(2024, 4, 2), "250.00", "credit", status="pending")
    _entry(session, loan, date(2024, 4, 3), "500.00", "credit", is_ignored=True)
    _entry(session, loan, date(2024, 5, 3), "300.00", "credit")
    await session.commit()

    assert await account_service.loan_debt_before(session, loan, date(2024, 5, 3)) == Decimal("99000.00")
    assert await account_service.loan_debt_before(session, loan, date(2024, 5, 4)) == Decimal("98700.00")
    assert await account_service.loan_debt_before(session, loan, date(2023, 12, 1)) == Decimal("0.00")


@pytest.mark.asyncio
async def test_a_bank_connected_loan_unwinds_the_banks_balance(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="ext-loan",
        institution_name="Bank",
        credentials={"token": "fake"},
        status="active",
        settings={},
        created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    # The bank reports 95 000 owed today, after a repayment on 2024-05-03.
    loan = await _loan(
        session, test_user, test_workspace, debt=None, connection_id=connection.id, balance="95000.00"
    )
    _entry(session, loan, date(2024, 4, 1), "1000.00", "credit", source="sync")
    _entry(session, loan, date(2024, 5, 3), "300.00", "credit", source="sync")
    await session.commit()

    assert await account_service.loan_debt_before(session, loan, date(2024, 5, 3)) == Decimal("95300.00")


@pytest.mark.asyncio
async def test_a_tie_between_two_instalments_takes_the_earlier(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    await _step_up(session, loan)

    # 15 days after 2024-04-01 and 15 days before 2024-05-01.
    split = await _suggest(session, loan, date(2024, 4, 16), "600.00")

    assert split is not None
    assert split.due_date == date(2024, 4, 1)
    assert split.rate == Decimal("2")
    assert split.interest == Decimal("166.67")


@pytest.mark.asyncio
async def test_no_instalment_within_20_days_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)

    # The first instalment is 30 days later.
    assert await _suggest(session, loan, date(2023, 12, 2), "600.00") is None
    # 20 days before it still matches.
    split = await _suggest(session, loan, date(2023, 12, 12), "600.00")
    assert split is not None
    assert split.due_date == FIRST


@pytest.mark.asyncio
async def test_interest_above_the_amount_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    await _step_up(session, loan)

    assert await _suggest(session, loan, date(2024, 5, 3), "291.66") is None
    split = await _suggest(session, loan, date(2024, 5, 3), "291.67")
    assert split is not None
    assert split.principal == Decimal("0.00")


@pytest.mark.asyncio
async def test_a_payment_beyond_the_debt_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    # 500 € owed at 2% a year: 0.83 € of interest, so 500.83 € pays it off.
    loan = await _loan(session, test_user, test_workspace, debt="500.00")

    payoff = await _suggest(session, loan, date(2024, 5, 3), "500.83")
    assert payoff is not None
    assert (payoff.principal, payoff.interest) == (Decimal("500.00"), Decimal("0.83"))
    # A payoff with a 50 € fee would leave the loan owing the person money.
    assert await _suggest(session, loan, date(2024, 5, 3), "550.83") is None


@pytest.mark.asyncio
async def test_nothing_owed_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace, debt=None)

    assert await _suggest(session, loan, date(2024, 5, 3), "600.00") is None


@pytest.mark.asyncio
async def test_a_loan_with_missing_rates_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace, rate=None, rate_period=None)
    await _periods(
        session,
        loan,
        {"start_date": FIRST, "rate_type": "indexed", "index_code": "EURIBOR_12M", "spread": "1"},
    )

    assert await account_service.loan_installments(session, loan) is None
    assert await _suggest(session, loan, date(2024, 5, 3), "600.00") is None


@pytest.mark.asyncio
async def test_a_loan_without_terms_suggests_nothing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    loan.loan_term_months = None
    await session.commit()

    assert await account_service.loan_installments(session, loan) is None
    assert await _suggest(session, loan, date(2024, 5, 3), "600.00") is None


@pytest.mark.asyncio
async def test_a_projected_rate_is_suggested_but_not_confirmed(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace, rate=None, rate_period=None)
    await _periods(
        session,
        loan,
        {"start_date": FIRST, "rate_type": "indexed", "index_code": "EURIBOR_12M", "spread": "1"},
    )
    # The first reset, at the loan's start on Dec 1, reads November: not out yet.
    await _publish(session, "EURIBOR_12M", {date(2023, 10, 1): "2.5"})

    split = await _suggest(session, loan, date(2024, 1, 3), "600.00")

    assert split is not None
    assert split.rate == Decimal("3.5")
    assert split.interest == Decimal("291.67")
    assert split.rate_confirmed is False


@pytest.mark.asyncio
async def test_an_estimated_fixing_rate_is_suggested_but_not_confirmed(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace, rate=None, rate_period=None)
    await _periods(
        session,
        loan,
        {
            "start_date": FIRST,
            "rate_type": "indexed",
            "index_code": "EURIBOR_12M",
            "spread": "1",
            "index_method": "fixing",
        },
    )
    # A fixing at the loan's start on Dec 1 reads December's average.
    await _publish(session, "EURIBOR_12M", {date(2023, 12, 1): "2.5"})

    split = await _suggest(session, loan, date(2024, 1, 3), "600.00")

    assert split is not None
    assert split.rate == Decimal("3.5")
    assert split.rate_confirmed is False


@pytest.mark.asyncio
async def test_a_single_rate_loan_uses_the_accounts_rate(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace, rate="3.5")

    installments = await account_service.loan_installments(session, loan)
    split = await _suggest(session, loan, date(2024, 5, 3), "600.00")

    assert installments is not None
    assert {(row.rate, row.rate_period) for row in installments} == {(Decimal("3.5"), "yearly_nominal")}
    assert split is not None
    assert (split.rate, split.rate_period) == (Decimal("3.5"), "yearly_nominal")
    assert split.interest == Decimal("291.67")
    assert split.rate_confirmed is True


@pytest.mark.asyncio
async def test_a_late_payment_after_a_reset_pays_the_rate_before_it(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    # 2% a year until Euribor plus 1 from 2024-06-01, reset every 6 months.
    loan = await _loan(session, test_user, test_workspace)
    await _periods(
        session,
        loan,
        {"start_date": date(2024, 6, 1), "rate_type": "indexed", "index_code": "EURIBOR_6M", "spread": "1"},
    )
    await _publish(session, "EURIBOR_6M", {date(2024, 5, 1): "2", date(2024, 11, 1): "3"})

    # The instalments due on 2024-06-01 and 2024-12-01, the resets, pay for the
    # month before them at the rate before them, even paid two days late.
    splits = {
        day: await _suggest(session, loan, day, "600.00")
        for day in (date(2024, 6, 3), date(2024, 7, 1), date(2024, 12, 3), date(2025, 1, 2))
    }

    assert {day: (s.due_date, s.rate, s.interest) for day, s in splits.items() if s is not None} == {
        date(2024, 6, 3): (date(2024, 6, 1), Decimal("2"), Decimal("166.67")),
        date(2024, 7, 1): (date(2024, 7, 1), Decimal("3"), Decimal("250.00")),
        date(2024, 12, 3): (date(2024, 12, 1), Decimal("3"), Decimal("250.00")),
        date(2025, 1, 2): (date(2025, 1, 1), Decimal("4"), Decimal("333.33")),
    }
    assert all(s is not None and s.rate_confirmed for s in splits.values())


# --- Route -------------------------------------------------------------------


def _url(account_id) -> str:
    return f"/api/accounts/{account_id}/suggested-payment-split"


@pytest.mark.asyncio
async def test_the_route_returns_the_split(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)
    await _step_up(session, loan)

    response = await client.get(
        _url(loan.id), headers=auth_headers, params={"date": "2024-05-03", "amount": "600.00"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert {key: Decimal(body[key]) for key in ("principal", "interest", "rate", "balance")} == {
        "principal": Decimal("308.33"),
        "interest": Decimal("291.67"),
        "rate": Decimal("3.5"),
        "balance": Decimal("100000.00"),
    }
    assert body["rate_period"] == "yearly_nominal"
    assert body["due_date"] == "2024-05-01"
    assert body["rate_confirmed"] is True


@pytest.mark.asyncio
async def test_the_route_answers_null_when_there_is_no_suggestion(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)

    response = await client.get(
        _url(loan.id), headers=auth_headers, params={"date": "2023-12-02", "amount": "600.00"}
    )

    assert response.status_code == 200, response.text
    assert response.json() is None


@pytest.mark.asyncio
async def test_the_route_is_only_for_loans_in_the_workspace(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(checking)
    await session.commit()
    params = {"date": "2024-05-03", "amount": "600.00"}

    assert (await client.get(_url(checking.id), headers=auth_headers, params=params)).status_code == 404
    assert (await client.get(_url(uuid.uuid4()), headers=auth_headers, params=params)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["0", "-5"])
async def test_the_route_needs_a_positive_amount(
    amount: str,
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    loan = await _loan(session, test_user, test_workspace)

    response = await client.get(
        _url(loan.id), headers=auth_headers, params={"date": "2024-05-03", "amount": amount}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_viewer_and_a_read_token_can_ask(
    client: AsyncClient,
    auth_headers,
    viewer_auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    loan = await _loan(session, test_user, test_workspace)
    params = {"date": "2024-01-03", "amount": "600.00"}

    viewer = await client.get(_url(loan.id), headers=viewer_auth_headers, params=params)
    assert viewer.status_code == 200, viewer.text
    assert Decimal(viewer.json()["interest"]) == Decimal("166.67")

    created = await client.post(
        "/api/access-tokens", headers=auth_headers, json={"name": "script", "scopes": ["accounts:read"]}
    )
    bearer = {"Authorization": f"Bearer {created.json()['token']}"}
    assert (await client.get(_url(loan.id), headers=bearer, params=params)).status_code == 200
