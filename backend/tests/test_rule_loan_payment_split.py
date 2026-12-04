"""A rule that splits a mortgage payment from the loan's rate (ADR 0069)."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.mortgage_payment_allocation import (
    MORTGAGE_PRINCIPAL_SOURCE,
    MortgagePaymentAllocation,
)
from app.models.reference_rate import ReferenceRate
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.loan_terms import LoanContractPeriodsReplace
from app.schemas.mortgage_payment import AllocationInput
from app.schemas.recurring_transaction import RecurringTransactionCreate
from app.schemas.transaction import ImportCategoryLine, TransactionImport
from app.services import loan_terms_service, mortgage_service, rule_service
from app.services.connection_service import sync_connection
from app.services.import_service import import_transactions
from app.services.recurring_transaction_service import (
    create_recurring_transaction,
    generate_pending,
)

FIRST = date(2024, 1, 1)
PAID = date(2024, 5, 3)
BANK_TEXT = "HOUSING BANK LOAN 123"
MESSAGE = "Choose a mortgage linked to a property that isn't connected to a bank"


async def _connection(session: AsyncSession, user: User, workspace: Workspace) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        provider="test",
        external_id=f"ext-{uuid.uuid4()}",
        institution_name="Bank",
        credentials={"token": "fake"},
        status="active",
        settings={},
        created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    return connection


async def _checking(
    session: AsyncSession, user: User, workspace: Workspace, currency: str = "EUR"
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=f"Current {currency}",
        type="checking",
        balance=Decimal("0"),
        currency=currency,
    )
    session.add(account)
    await session.commit()
    return account


async def _loan(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    *,
    secured: bool = True,
    connected: bool = False,
    rate: Optional[str] = "3.5",
    rate_period: Optional[str] = "yearly_nominal",
    name: str = "Mortgage",
) -> Account:
    asset_id = None
    if secured:
        home = Asset(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name=f"Home for {name}",
            type="real_estate",
            currency="EUR",
            valuation_method="manual",
        )
        session.add(home)
        await session.flush()
        asset_id = home.id
    connection_id = (await _connection(session, user, workspace)).id if connected else None
    loan = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type="loan",
        balance=Decimal("0"),
        currency="EUR",
        secured_asset_id=asset_id,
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
    _opening(session, loan, date(2023, 12, 1), "100000.00")
    await session.commit()
    return loan


def _opening(session: AsyncSession, loan: Account, day: date, amount: str) -> None:
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=loan.user_id,
            workspace_id=loan.workspace_id,
            account_id=loan.id,
            description="Opening balance",
            amount=Decimal(amount),
            currency=loan.currency,
            date=day,
            type="debit",
            source="opening_balance",
            status="posted",
        )
    )


async def _payment(
    session: AsyncSession,
    account: Account,
    *,
    day: date = PAID,
    amount: str = "600.00",
    status: str = "posted",
    kind: str = "debit",
    **fields,
) -> Transaction:
    payment = Transaction(
        id=uuid.uuid4(),
        user_id=account.user_id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        description=BANK_TEXT,
        amount=Decimal(amount),
        currency=account.currency,
        date=day,
        effective_date=day,
        type=kind,
        source="manual",
        status=status,
        **fields,
    )
    session.add(payment)
    await session.commit()
    return payment


async def _rule(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    loan_id,
    *,
    priority: int = 0,
    extra_actions: tuple = (),
    name: str = "Mortgage payment",
) -> Rule:
    rule = Rule(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        conditions_op="and",
        conditions=[{"field": "description", "op": "contains", "value": "HOUSING BANK"}],
        actions=[{"op": "split_loan_payment", "value": str(loan_id)}, *extra_actions],
        priority=priority,
        is_active=True,
    )
    session.add(rule)
    await session.commit()
    return rule


async def _allocations(session: AsyncSession, payment_id) -> list[MortgagePaymentAllocation]:
    result = await session.execute(
        select(MortgagePaymentAllocation).where(
            MortgagePaymentAllocation.payment_transaction_id == payment_id
        )
    )
    return list(result.scalars().all())


async def _principal_entries(session: AsyncSession, loan: Account) -> list[Transaction]:
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == loan.id,
            Transaction.source == MORTGAGE_PRINCIPAL_SOURCE,
        )
    )
    return list(result.scalars().all())


async def _apply(session: AsyncSession, user: User, payment: Transaction) -> None:
    await rule_service.apply_rules_to_transaction(session, user.id, payment)


def _figures(allocation: MortgagePaymentAllocation) -> tuple:
    return (
        allocation.kind,
        allocation.principal_amount,
        allocation.interest_amount,
        allocation.fee_amount,
    )


SUGGESTED = ("regular", Decimal("308.33"), Decimal("291.67"), Decimal("0.00"))


async def _periods(session: AsyncSession, loan: Account, *periods: dict) -> None:
    saved = await loan_terms_service.replace_periods(
        session,
        loan.id,
        loan.workspace_id,
        LoanContractPeriodsReplace.model_validate({"periods": list(periods)}),
    )
    assert saved is not None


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


# --- Saving a rule -------------------------------------------------------------


def _actions(value) -> list[dict]:
    return [{"op": "split_loan_payment", "value": value}]


@pytest.mark.asyncio
async def test_a_rule_can_name_a_mortgage(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    loan = await _loan(session, test_user, test_workspace)

    await rule_service.validate_rule_definition(
        session, test_workspace.id, [], _actions(str(loan.id))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["checking", "unsecured", "connected", "unknown", "garbage"])
async def test_a_rule_rejects_anything_but_a_mortgage_kept_by_hand(
    target: str, session: AsyncSession, test_user: User, test_workspace: Workspace
):
    if target == "checking":
        value = str((await _checking(session, test_user, test_workspace)).id)
    elif target == "unsecured":
        value = str((await _loan(session, test_user, test_workspace, secured=False)).id)
    elif target == "connected":
        value = str((await _loan(session, test_user, test_workspace, connected=True)).id)
    elif target == "unknown":
        value = str(uuid.uuid4())
    else:
        value = "not-an-id"

    with pytest.raises(ValueError) as exc:
        await rule_service.validate_rule_definition(session, test_workspace.id, [], _actions(value))
    assert str(exc.value) == MESSAGE


@pytest.mark.asyncio
async def test_a_rule_cannot_name_another_workspaces_mortgage(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    other = Workspace(id=uuid.uuid4(), name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    loan = await _loan(session, test_user, other)

    with pytest.raises(ValueError) as exc:
        await rule_service.validate_rule_definition(
            session, test_workspace.id, [], _actions(str(loan.id))
        )
    assert str(exc.value) == MESSAGE


@pytest.mark.asyncio
async def test_the_rules_route_saves_and_rejects_the_action(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    loan = await _loan(session, test_user, test_workspace)
    unsecured = await _loan(session, test_user, test_workspace, secured=False, name="Car")
    body = {
        "name": "Mortgage",
        "conditions": [{"field": "description", "op": "contains", "value": "HOUSING"}],
        "apply_to_existing": False,
    }

    saved = await client.post(
        "/api/rules", headers=auth_headers, json={**body, "actions": _actions(str(loan.id))}
    )
    rejected = await client.post(
        "/api/rules",
        headers=auth_headers,
        json={**body, "name": "Car", "actions": _actions(str(unsecured.id))},
    )

    assert saved.status_code == 201, saved.text
    assert saved.json()["actions"] == _actions(str(loan.id))
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == MESSAGE


# --- Where rules run -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_matching_payment_is_split_without_the_rule_committing(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking)
    payment_id, loan_id = payment.id, loan.id

    await _apply(session, test_user, payment)

    allocations = await _allocations(session, payment_id)
    assert [(_figures(row), row.loan_account_id) for row in allocations] == [(SUGGESTED, loan_id)]
    entries = await _principal_entries(session, loan)
    assert [(entry.amount, entry.date, entry.type) for entry in entries] == [
        (Decimal("308.33"), PAID, "credit")
    ]
    assert allocations[0].loan_transaction_id == entries[0].id

    # The caller owns the transaction: nothing was committed.
    await session.rollback()
    assert await _allocations(session, payment_id) == []
    remaining = await session.execute(
        select(Transaction.id).where(
            Transaction.account_id == loan_id,
            Transaction.source == MORTGAGE_PRINCIPAL_SOURCE,
        )
    )
    assert remaining.all() == []


@pytest.mark.asyncio
async def test_an_imported_payment_is_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)

    imported, _, _, _ = await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        checking.id,
        [
            TransactionImport(
                description=BANK_TEXT,
                amount=Decimal("600.00"),
                date=PAID,
                type="debit",
                currency="EUR",
            )
        ],
        "csv",
    )

    assert imported == 1
    payment = (
        await session.execute(select(Transaction).where(Transaction.account_id == checking.id))
    ).scalar_one()
    allocations = await _allocations(session, payment.id)
    assert [_figures(row) for row in allocations] == [SUGGESTED]
    assert len(await _principal_entries(session, loan)) == 1


@pytest.mark.asyncio
async def test_an_imported_split_across_categories_keeps_its_categories(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    for name in ("Housing", "Insurance"):
        session.add(
            Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name=name)
        )
    await session.commit()
    await _rule(session, test_user, test_workspace, loan.id)

    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        checking.id,
        [
            TransactionImport(
                description=BANK_TEXT,
                amount=Decimal("600.00"),
                date=PAID,
                type="debit",
                currency="EUR",
                category_lines=[
                    ImportCategoryLine(category_name="Housing", amount=Decimal("550.00")),
                    ImportCategoryLine(category_name="Insurance", amount=Decimal("50.00")),
                ],
            )
        ],
        "csv",
    )

    payment = (
        await session.execute(select(Transaction).where(Transaction.account_id == checking.id))
    ).scalar_one()
    assert payment.has_category_lines is True
    assert await _allocations(session, payment.id) == []


@pytest.mark.asyncio
async def test_a_payment_created_by_hand_is_split(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)

    response = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(checking.id),
            "description": BANK_TEXT,
            "amount": "600.00",
            "date": PAID.isoformat(),
            "type": "debit",
            "currency": "EUR",
        },
    )

    assert response.status_code == 201, response.text
    allocations = await _allocations(session, uuid.UUID(response.json()["id"]))
    assert [_figures(row) for row in allocations] == [SUGGESTED]


@pytest.mark.asyncio
async def test_a_transfer_leg_created_by_hand_is_not_split(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    checking = await _checking(session, test_user, test_workspace)
    savings = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    # The money arrived in another account of the person's on the same day.
    await _payment(session, savings, kind="credit")

    response = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": str(checking.id),
            "description": BANK_TEXT,
            "amount": "600.00",
            "date": PAID.isoformat(),
            "type": "debit",
            "currency": "EUR",
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["transfer_pair_id"] is not None
    assert await _allocations(session, uuid.UUID(response.json()["id"])) == []
    assert await _principal_entries(session, loan) == []


@pytest.mark.asyncio
async def test_a_pending_payment_is_split_once_it_posts(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking, status="pending")

    await _apply(session, test_user, payment)
    await session.commit()
    assert await _allocations(session, payment.id) == []

    payment.status = "posted"
    await rule_service.apply_rules_to_settled_transaction(
        session, test_user.id, payment, manual_description=False
    )

    assert [_figures(row) for row in await _allocations(session, payment.id)] == [SUGGESTED]
    assert len(await _principal_entries(session, loan)) == 1


async def _split_by_hand(
    session: AsyncSession, user: User, payment: Transaction, checking: Account, loan: Account
) -> MortgagePaymentAllocation:
    await mortgage_service.replace_allocations(
        session,
        workspace_id=payment.workspace_id,
        user_id=user.id,
        payment=payment,
        payment_account=checking,
        allocations=[
            AllocationInput(
                loan_account_id=loan.id,
                principal_amount=Decimal("350.00"),
                interest_amount=Decimal("250.00"),
            )
        ],
    )
    (allocation,) = await _allocations(session, payment.id)
    return allocation


@pytest.mark.asyncio
async def test_a_payment_split_by_hand_is_left_alone(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    rule = await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking)
    manual = await _split_by_hand(session, test_user, payment, checking, loan)
    before = (manual.id, _figures(manual), manual.loan_transaction_id)

    await _apply(session, test_user, payment)
    await session.commit()
    single = await rule_service.apply_single_rule(session, test_workspace.id, rule)
    await rule_service.apply_all_rules(session, test_workspace.id)

    assert single == 0
    rows = await _allocations(session, payment.id)
    assert [(row.id, _figures(row), row.loan_transaction_id) for row in rows] == [before]
    entries = await _principal_entries(session, loan)
    assert [entry.amount for entry in entries] == [Decimal("350.00")]


@pytest.mark.asyncio
async def test_applying_to_existing_splits_history_in_date_order(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    # The later payment is stored first, so a pass in storage order would
    # charge it interest on a balance its predecessor had not reduced yet.
    may = await _payment(session, checking)
    april = await _payment(session, checking, day=date(2024, 4, 3))
    rule = await _rule(session, test_user, test_workspace, loan.id)

    count = await rule_service.apply_single_rule(session, test_workspace.id, rule)

    assert count == 2
    assert [_figures(row) for row in await _allocations(session, april.id)] == [SUGGESTED]
    # 100 000 - 308.33 owed, at 3.5% a year.
    assert [_figures(row) for row in await _allocations(session, may.id)] == [
        ("regular", Decimal("309.23"), Decimal("290.77"), Decimal("0.00"))
    ]


@pytest.mark.asyncio
async def test_reapplying_every_rule_splits_unsplit_payments(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    payment = await _payment(session, checking)
    await _rule(session, test_user, test_workspace, loan.id)

    count = await rule_service.apply_all_rules(session, test_workspace.id)

    assert count == 1
    assert [_figures(row) for row in await _allocations(session, payment.id)] == [SUGGESTED]


# --- When it does nothing ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_projected_rate_is_not_used(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace, rate=None, rate_period=None)
    await _periods(
        session,
        loan,
        {"start_date": FIRST, "rate_type": "indexed", "index_code": "EURIBOR_12M", "spread": "1"},
    )
    # The loan starts on 2023-12-01, a month before its first payment: that
    # reset reads November 2023, not published yet.
    await _publish(session, "EURIBOR_12M", {date(2023, 10, 1): "2.5"})
    await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking, day=date(2024, 1, 3))
    suggestion = await mortgage_service.suggest_payment_split(
        session, loan, payment.date, payment.amount
    )
    assert suggestion is not None and suggestion.rate_confirmed is False

    await _apply(session, test_user, payment)

    assert await _allocations(session, payment.id) == []


@pytest.mark.asyncio
async def test_an_estimated_fixing_rate_is_not_used(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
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
    # The reset on 2023-12-01, when the loan starts, reads that month's value.
    await _publish(session, "EURIBOR_12M", {date(2023, 12, 1): "2.5"})
    await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking, day=date(2024, 1, 3))
    suggestion = await mortgage_service.suggest_payment_split(
        session, loan, payment.date, payment.amount
    )
    assert suggestion is not None and suggestion.rate_confirmed is False

    await _apply(session, test_user, payment)

    assert await _allocations(session, payment.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "far_from_any_instalment",
        "other_currency",
        "transfer_leg",
        "already_ignored",
        "category_lines",
        "credit",
        "paid_from_a_loan",
        "on_the_opening_balance_date",
        "interest_above_the_amount",
    ],
)
async def test_a_payment_that_does_not_fit_is_not_split(
    case: str, session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    if case == "far_from_any_instalment":
        # 30 days before the first instalment, after the opening balance.
        payment = await _payment(session, checking, day=date(2023, 12, 2))
    elif case == "other_currency":
        dollars = await _checking(session, test_user, test_workspace, currency="USD")
        payment = await _payment(session, dollars)
    elif case == "transfer_leg":
        payment = await _payment(session, checking, transfer_pair_id=uuid.uuid4())
    elif case == "already_ignored":
        payment = await _payment(session, checking, is_ignored=True)
    elif case == "category_lines":
        payment = await _payment(session, checking, has_category_lines=True)
    elif case == "credit":
        payment = await _payment(session, checking, kind="credit")
    elif case == "paid_from_a_loan":
        other_loan = await _loan(session, test_user, test_workspace, name="Other loan")
        payment = await _payment(session, other_loan)
    elif case == "on_the_opening_balance_date":
        # A later snapshot already reflects the payment: no principal to post.
        _opening(session, loan, PAID, "99691.67")
        await session.commit()
        payment = await _payment(session, checking)
    else:
        payment = await _payment(session, checking, amount="291.66")

    await _apply(session, test_user, payment)

    assert await _allocations(session, payment.id) == []
    assert await _principal_entries(session, loan) == []


@pytest.mark.asyncio
async def test_a_payment_the_rules_ignore_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id, extra_actions=({"op": "ignore"},))
    payment = await _payment(session, checking)

    await _apply(session, test_user, payment)

    assert payment.is_ignored is True
    assert await _allocations(session, payment.id) == []


@pytest.mark.asyncio
async def test_a_connected_or_unsecured_loan_saved_before_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    connected = await _loan(session, test_user, test_workspace, connected=True, name="Bank")
    unsecured = await _loan(session, test_user, test_workspace, secured=False, name="Car")
    # Rules saved before the loan changed: the rule checks again when it runs.
    await _rule(session, test_user, test_workspace, connected.id, priority=1, name="A")
    first = await _payment(session, checking)
    await _apply(session, test_user, first)
    assert await _allocations(session, first.id) == []

    await session.execute(delete(Rule))
    await _rule(session, test_user, test_workspace, unsecured.id, name="B")
    second = await _payment(session, checking)
    await _apply(session, test_user, second)
    assert await _allocations(session, second.id) == []


@pytest.mark.asyncio
async def test_the_first_matching_rule_names_the_loan(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    first_loan = await _loan(session, test_user, test_workspace, name="First")
    second_loan = await _loan(session, test_user, test_workspace, name="Second")
    await _rule(session, test_user, test_workspace, second_loan.id, priority=5, name="Later")
    await _rule(session, test_user, test_workspace, first_loan.id, priority=1, name="Earlier")
    payment = await _payment(session, checking)

    await _apply(session, test_user, payment)

    allocations = await _allocations(session, payment.id)
    assert [row.loan_account_id for row in allocations] == [first_loan.id]
    assert len(await _principal_entries(session, first_loan)) == 1
    assert await _principal_entries(session, second_loan) == []


@pytest.mark.asyncio
async def test_previews_never_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    rule = await _rule(session, test_user, test_workspace, loan.id)
    payment = await _payment(session, checking)

    preview = await rule_service.preview_rules_for_transaction(session, test_user.id, payment)
    response = await rule_service.preview_rule(
        session,
        test_workspace.id,
        rule.conditions_op,
        rule.conditions,
        rule.actions,
    )

    assert preview is not payment
    assert response.matched == 1
    assert await _allocations(session, payment.id) == []
    assert await _principal_entries(session, loan) == []


@pytest.mark.asyncio
async def test_a_split_the_service_refuses_is_skipped(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(
        session,
        test_user,
        test_workspace,
        loan.id,
        extra_actions=({"op": "append_notes", "value": "#mortgage"},),
    )
    payment = await _payment(session, checking)

    async def refuse(*args, **kwargs):
        raise mortgage_service.MortgageSplitError("Nope")

    monkeypatch.setattr(mortgage_service, "replace_allocations", refuse)

    await _apply(session, test_user, payment)

    assert payment.notes == "#mortgage"
    assert await _allocations(session, payment.id) == []


# --- Recurring bills: placeholders and split bills --------------------------------


async def _synced_checking(
    session: AsyncSession, user: User, workspace: Workspace
) -> tuple[uuid.UUID, uuid.UUID]:
    connection = await _connection(session, user, workspace)
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        connection_id=connection.id,
        name="Synced current",
        type="checking",
        external_id="acc-ext-mortgage",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(account)
    await session.commit()
    return connection.id, account.id


async def _sync(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    connection_id: uuid.UUID,
    *,
    day: date = PAID,
    charges: Optional[list[tuple[str, date, str]]] = None,
) -> None:
    """Sync one 600.00 charge on `day`, or `charges` (id, date, amount) in that order."""
    from app.providers.base import AccountData, TransactionData

    charges = charges or [("charge-1", day, "600.00")]

    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="acc-ext-mortgage",
                name="Synced current",
                type="checking",
                balance=Decimal("0"),
                currency="EUR",
            )
        ]
    )
    provider.get_transactions = AsyncMock(
        return_value=[
            TransactionData(
                external_id=external_id,
                description=BANK_TEXT,
                amount=Decimal(amount),
                date=charged_on,
                type="debit",
                status="posted",
                currency="EUR",
            )
            for external_id, charged_on, amount in charges
        ]
    )
    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new=AsyncMock()),
    ):
        await sync_connection(session, connection_id, workspace.id, user.id)


async def _import_charge(
    session: AsyncSession, user: User, workspace: Workspace, account_id: uuid.UUID
) -> None:
    await import_transactions(
        session,
        workspace.id,
        user.id,
        account_id,
        [
            TransactionImport(
                description=BANK_TEXT,
                amount=Decimal("600.00"),
                date=PAID,
                type="debit",
                currency="EUR",
            )
        ],
        "csv",
    )


async def _bill(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    account_id: uuid.UUID,
    *,
    split: bool = False,
) -> uuid.UUID:
    lines = None
    if split:
        parts = []
        for name, share in (("Housing", 70), ("Interest", 30)):
            category = Category(
                id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name
            )
            session.add(category)
            parts.append({"category_id": str(category.id), "share_pct": share})
        await session.commit()
        lines = {"share_type": "percent", "lines": parts}
    bill = await create_recurring_transaction(
        session,
        workspace.id,
        user.id,
        RecurringTransactionCreate.model_validate(
            {
                "description": "HOUSING BANK LOAN",
                "amount": "600.00",
                "currency": "EUR",
                "type": "debit",
                "frequency": "monthly",
                "start_date": PAID,
                "account_id": account_id,
                "category_lines": lines,
            }
        ),
    )
    return bill.id


async def _placeholder(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    account_id: uuid.UUID,
    bill_id: uuid.UUID,
) -> uuid.UUID:
    # Inserted by hand, so no rule has run on it: only the fold can split it.
    placeholder = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=account_id,
        description="HOUSING BANK LOAN",
        amount=Decimal("600.00"),
        currency="EUR",
        date=PAID,
        type="debit",
        source="recurring",
        status="pending",
        recurring_transaction_id=bill_id,
    )
    session.add(placeholder)
    await session.commit()
    return placeholder.id


async def _rows(session: AsyncSession, account_id: uuid.UUID) -> list[Transaction]:
    result = await session.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source != "opening_balance",
        )
    )
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_a_synced_charge_folded_into_a_placeholder_is_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    connection_id, account_id = await _synced_checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    bill_id = await _bill(session, test_user, test_workspace, account_id)
    placeholder_id = await _placeholder(session, test_user, test_workspace, account_id, bill_id)

    await _sync(session, test_user, test_workspace, connection_id, day=date(2024, 5, 4))

    (row,) = await _rows(session, account_id)
    assert row.id == placeholder_id
    assert (row.status, row.external_id) == ("posted", "charge-1")
    assert [_figures(a) for a in await _allocations(session, placeholder_id)] == [SUGGESTED]


@pytest.mark.asyncio
async def test_an_imported_charge_folded_into_a_placeholder_is_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    account_id = checking.id
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    bill_id = await _bill(session, test_user, test_workspace, account_id)
    placeholder_id = await _placeholder(session, test_user, test_workspace, account_id, bill_id)

    await _import_charge(session, test_user, test_workspace, account_id)

    (row,) = await _rows(session, account_id)
    assert row.id == placeholder_id
    assert row.status == "posted"
    assert [_figures(a) for a in await _allocations(session, placeholder_id)] == [SUGGESTED]


@pytest.mark.asyncio
async def test_a_synced_charge_a_split_bill_claims_keeps_the_bills_parts(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    connection_id, account_id = await _synced_checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    bill_id = await _bill(session, test_user, test_workspace, account_id, split=True)

    await _sync(session, test_user, test_workspace, connection_id, day=date(2024, 5, 4))

    (row,) = await _rows(session, account_id)
    assert row.recurring_transaction_id == bill_id
    assert row.has_category_lines is True
    assert await _allocations(session, row.id) == []


@pytest.mark.asyncio
async def test_an_imported_charge_a_split_bill_claims_keeps_the_bills_parts(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    account_id = checking.id
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    bill_id = await _bill(session, test_user, test_workspace, account_id, split=True)

    await _import_charge(session, test_user, test_workspace, account_id)

    (row,) = await _rows(session, account_id)
    assert row.recurring_transaction_id == bill_id
    assert row.has_category_lines is True
    assert await _allocations(session, row.id) == []


@pytest.mark.asyncio
async def test_a_split_placeholder_keeps_its_parts_when_the_charge_is_folded_in(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    connection_id, account_id = await _synced_checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    await _bill(session, test_user, test_workspace, account_id, split=True)
    # Generated pending on a synced account, with the bill's parts.
    assert await generate_pending(session, test_user.id, up_to=PAID) == 1
    (placeholder,) = await _rows(session, account_id)
    placeholder_id = placeholder.id
    assert (placeholder.status, placeholder.has_category_lines) == ("pending", True)

    await _sync(session, test_user, test_workspace, connection_id, day=date(2024, 5, 4))

    (row,) = await _rows(session, account_id)
    assert row.id == placeholder_id
    assert (row.status, row.has_category_lines) == ("posted", True)
    assert await _allocations(session, placeholder_id) == []


# --- Batches, extra payments, generated bills, the rule preview ------------------

APRIL = date(2024, 4, 3)
# The May payment, after April's split posted 308.33 of principal.
MAY_AFTER_APRIL = ("regular", Decimal("309.23"), Decimal("290.77"), Decimal("0.00"))


async def _by_date(session: AsyncSession, account_id: uuid.UUID) -> dict[date, list[tuple]]:
    return {
        row.date: [_figures(a) for a in await _allocations(session, row.id)]
        for row in await _rows(session, account_id)
    }


@pytest.mark.asyncio
async def test_an_import_listing_the_newest_payment_first_splits_in_date_order(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)

    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        checking.id,
        [
            TransactionImport(
                description=BANK_TEXT,
                amount=Decimal("600.00"),
                date=day,
                type="debit",
                currency="EUR",
            )
            for day in (PAID, APRIL)
        ],
        "csv",
    )

    assert await _by_date(session, checking.id) == {
        APRIL: [SUGGESTED],
        PAID: [MAY_AFTER_APRIL],
    }


@pytest.mark.asyncio
async def test_a_sync_listing_the_newest_payment_first_splits_in_date_order(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    connection_id, account_id = await _synced_checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)

    await _sync(
        session,
        test_user,
        test_workspace,
        connection_id,
        charges=[("may", PAID, "600.00"), ("april", APRIL, "600.00")],
    )

    assert await _by_date(session, account_id) == {
        APRIL: [SUGGESTED],
        PAID: [MAY_AFTER_APRIL],
    }


@pytest.mark.asyncio
async def test_an_extra_payment_near_a_split_instalment_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    instalment = await _payment(session, checking)
    await _apply(session, test_user, instalment)
    await session.commit()
    extra = await _payment(session, checking, day=date(2024, 5, 8), amount="10000.00")

    await _apply(session, test_user, extra)

    assert [_figures(a) for a in await _allocations(session, instalment.id)] == [SUGGESTED]
    assert await _allocations(session, extra.id) == []
    # The dialog still offers to fill it in, with the person looking.
    assert (
        await mortgage_service.suggest_payment_split(
            session, loan, extra.date, extra.amount
        )
    ) is not None


@pytest.mark.asyncio
async def test_an_ignored_payment_split_near_the_instalment_does_not_hold_it(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    ignored = await _payment(session, checking)
    await _split_by_hand(session, test_user, ignored, checking, loan)
    ignored.is_ignored = True
    await session.commit()
    real = await _payment(session, checking, day=date(2024, 5, 4))

    await _apply(session, test_user, real)

    assert [allocation.kind for allocation in await _allocations(session, real.id)] == ["regular"]


@pytest.mark.asyncio
async def test_an_imported_extra_payment_listed_first_leaves_the_instalment_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)

    await import_transactions(
        session,
        test_workspace.id,
        test_user.id,
        checking.id,
        [
            TransactionImport(
                description=BANK_TEXT,
                amount=Decimal(amount),
                date=day,
                type="debit",
                currency="EUR",
            )
            for day, amount in ((date(2024, 5, 8), "10000.00"), (PAID, "600.00"))
        ],
        "csv",
    )

    assert await _by_date(session, checking.id) == {
        PAID: [SUGGESTED],
        date(2024, 5, 8): [],
    }


@pytest.mark.asyncio
async def test_a_generated_occurrence_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    account_id = checking.id
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    await _bill(session, test_user, test_workspace, account_id)

    # A manual account: the occurrence is generated posted.
    assert await generate_pending(session, test_user.id, up_to=PAID) == 1

    (row,) = await _rows(session, account_id)
    assert row.status == "posted"
    assert await _allocations(session, row.id) == []
    assert await _principal_entries(session, loan) == []


@pytest.mark.asyncio
async def test_the_rule_preview_counts_the_payments_saving_splits(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    may = await _payment(session, checking)
    april = await _payment(session, checking, day=APRIL)
    extra = await _payment(session, checking, day=date(2024, 5, 8), amount="10000.00")
    rule = await _rule(session, test_user, test_workspace, loan.id)

    preview = await rule_service.preview_rule(
        session,
        test_workspace.id,
        rule.conditions_op,
        rule.conditions,
        rule.actions,
    )
    assert await _allocations(session, may.id) == []
    saved = await rule_service.apply_single_rule(session, test_workspace.id, rule)

    assert (preview.matched, preview.will_change, saved) == (3, 2, 2)
    assert {item.id: item.will_change for item in preview.sample} == {
        april.id: True,
        may.id: True,
        extra.id: False,
    }
    assert await _allocations(session, extra.id) == []


@pytest.mark.asyncio
async def test_the_preview_and_the_save_pick_the_same_of_two_payments_on_one_day(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    first, second = sorted(
        [await _payment(session, checking), await _payment(session, checking)], key=lambda tx: tx.id
    )
    rule = await _rule(session, test_user, test_workspace, loan.id)

    preview = await rule_service.preview_rule(
        session, test_workspace.id, rule.conditions_op, rule.conditions, rule.actions
    )
    saved = await rule_service.apply_single_rule(session, test_workspace.id, rule)

    assert {item.id: item.will_change for item in preview.sample} == {first.id: True, second.id: False}
    assert saved == 1
    assert [a.kind for a in await _allocations(session, first.id)] == ["regular"]
    assert await _allocations(session, second.id) == []


@pytest.mark.asyncio
async def test_the_preview_counts_what_an_earlier_payment_leaves_owed(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    # 1,000.00 left: April's principal leaves less than May's would repay.
    await _payment(session, loan, day=date(2024, 1, 15), amount="99000.00", kind="credit")
    april = await _payment(session, checking, day=APRIL)
    may = await _payment(session, checking)
    rule = await _rule(session, test_user, test_workspace, loan.id)

    preview = await rule_service.preview_rule(
        session, test_workspace.id, rule.conditions_op, rule.conditions, rule.actions
    )
    saved = await rule_service.apply_single_rule(session, test_workspace.id, rule)

    changes = {item.id: item.will_change for item in preview.sample}
    assert (changes[april.id], changes[may.id]) == (True, False)
    assert (preview.will_change, saved) == (1, 1)
    assert await _allocations(session, may.id) == []


@pytest.mark.asyncio
async def test_an_imported_transfer_leg_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    savings = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    await _rule(session, test_user, test_workspace, loan.id)
    # The money arrived in another account of the person's on the same day.
    await _payment(session, savings, kind="credit")

    await _import_charge(session, test_user, test_workspace, checking.id)

    (row,) = await _rows(session, checking.id)
    assert row.transfer_pair_id is not None
    assert await _allocations(session, row.id) == []
    assert await _principal_entries(session, loan) == []


@pytest.mark.asyncio
async def test_a_row_settled_after_it_matched_is_not_split(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    checking = await _checking(session, test_user, test_workspace)
    loan = await _loan(session, test_user, test_workspace)
    gone, paired, mirrored = [await _payment(session, checking) for _ in range(3)]
    # Written past the loaded rows, as transfer pairing and phantom cleanup do.
    await session.execute(delete(Transaction).where(Transaction.id == gone.id))
    for row, values in ((paired, {"transfer_pair_id": uuid.uuid4()}), (mirrored, {"is_ignored": True})):
        await session.execute(
            update(Transaction)
            .where(Transaction.id == row.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )

    split = await rule_service.split_loan_payments_in_date_order(
        session, [(gone, loan.id), (paired, loan.id), (mirrored, loan.id)], test_user.id
    )

    assert split == set()
    assert await _principal_entries(session, loan) == []

