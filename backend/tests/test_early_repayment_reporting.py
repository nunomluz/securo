"""An early repayment's principal is not an expense: only its fee (and any
interest) counts in the dashboard, reports, budgets and report plugins.

A regular breakdown keeps counting in full, as before.
"""
import copy
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.budget import Budget
from app.models.category import Category
from app.models.user import User
from app.models.workspace import Workspace
from app.plugins.manifest import parse_manifest
from app.services import plugin_report_service
from tests.test_data_plugins import MANIFEST
from tests.test_mortgage_early_repayment import _body, _setup, _with_terms

JUNE = "2026-06-01"


def _manifest(report: dict[str, Any]) -> dict[str, Any]:
    manifest: dict[str, Any] = copy.deepcopy(MANIFEST)
    manifest["contributes"]["reports"] = [report]
    return manifest


async def _group(session: AsyncSession, user: User, workspace: Workspace):
    """A group of the viewer's: the viewer and a friend."""
    from app.models.group import Group, GroupMember

    group = Group(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Flat")
    session.add(group)
    await session.flush()
    me, friend = (
        GroupMember(
            id=uuid.uuid4(),
            group_id=group.id,
            workspace_id=workspace.id,
            name=name,
            is_self=name == "Me",
        )
        for name in ("Me", "Friend")
    )
    session.add_all([me, friend])
    await session.flush()
    return me, friend


async def _housing(session: AsyncSession, user: User, workspace: Workspace) -> Category:
    category = Category(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Housing",
        icon="home",
        color="#3B82F6",
    )
    session.add(category)
    await session.commit()
    return category


async def _early_repayment(client, headers, session, user, workspace, *, status="posted"):
    """A 10 050 € debit in June: 10 000 € principal and a 50 € fee."""
    payment, loan = await _setup(session, user, workspace, Decimal("10050.00"))
    housing = await _housing(session, user, workspace)
    payment.category_id = housing.id
    await session.commit()
    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=headers,
        json=_body(
            loan, 10000, 0, kind="early_repayment", fee_amount=50, early_effect="reduce_term"
        ),
    )
    assert saved.status_code == 200, saved.text
    if status != "posted":
        payment.status = status
        await session.commit()
    return payment, loan, housing


async def _june_expenses(client, headers) -> tuple[float, float]:
    summary = await client.get(
        "/api/dashboard/summary", headers=headers, params={"month": JUNE}
    )
    assert summary.status_code == 200, summary.text
    body = summary.json()
    return body["monthly_expenses"], body["monthly_expenses_primary"]


@pytest.mark.asyncio
async def test_dashboard_counts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    await _early_repayment(client, auth_headers, session, test_user, test_workspace)

    assert await _june_expenses(client, auth_headers) == (50.0, 50.0)


@pytest.mark.asyncio
async def test_spending_by_category_counts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    _, _, housing = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )

    response = await client.get(
        "/api/dashboard/spending-by-category", headers=auth_headers, params={"month": JUNE}
    )

    assert response.status_code == 200, response.text
    totals = {row["category_id"]: row["total"] for row in response.json()}
    assert totals == {str(housing.id): 50.0}


@pytest.mark.asyncio
async def test_budget_actual_counts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    _, _, housing = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    session.add(
        Budget(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            category_id=housing.id,
            amount=Decimal("500.00"),
            month=date(2026, 6, 1),
            currency="EUR",
        )
    )
    await session.commit()

    response = await client.get(
        "/api/budgets/comparison", headers=auth_headers, params={"month": JUNE}
    )

    assert response.status_code == 200, response.text
    row = next(r for r in response.json() if r["category_id"] == str(housing.id))
    assert Decimal(str(row["actual_amount"])) == Decimal("50")


@pytest.mark.asyncio
async def test_a_plugin_query_report_counts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    _, _, housing = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    manifest = parse_manifest(
        _manifest(
            {
                "key": "spending",
                "name": {"en": "Spending"},
                "measure": "expenses",
                "group_by": "category",
                "chart": "table",
            }
        )
    )

    result = await plugin_report_service.run_report(
        session,
        test_workspace.id,
        test_user.id,
        manifest,
        manifest.contributes.reports[0],
        date(2026, 6, 1),
        date(2026, 6, 30),
    )

    assert [(r.label, float(r.value)) for r in result.rows] == [("Housing", 50.0)]
    assert result.total == Decimal("50")


@pytest.mark.asyncio
async def test_the_income_and_expense_reports_count_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    await _early_repayment(client, auth_headers, session, test_user, test_workspace)

    report = await client.get(
        "/api/reports/income-expenses",
        headers=auth_headers,
        params={"start_date": JUNE, "end_date": "2026-06-30", "interval": "monthly"},
    )
    assert report.status_code == 200, report.text
    totals = {b["key"]: b["value"] for b in report.json()["summary"]["breakdowns"]}
    assert totals["expenses"] == 50.0

    statement = await client.get(
        "/api/reports/category-statement",
        headers=auth_headers,
        params={"month": "2026-06", "months": 1},
    )
    assert statement.status_code == 200, statement.text
    assert statement.json()["expenses"]["totals"] == [-50.0]


async def _code_report_rows(session, user, workspace) -> dict[str, dict]:
    from app.services._query_filters import reporting_date_col

    data = await plugin_report_service._transactions_input(
        session,
        workspace.id,
        user.id,
        "EUR",
        date(2026, 6, 1),
        date(2026, 6, 30),
        None,
        reporting_date_col("cash"),
    )
    return {row["id"]: row for row in data["rows"]}


@pytest.mark.asyncio
async def test_a_code_report_input_gives_only_the_fee_as_the_viewers_share(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """ADR 0028: a code report adding up `my_share_amount` arrives at the
    native figures, so the principal stays out there too (ADR 0068)."""
    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    payment.amount_primary = Decimal("10050.00")
    await session.commit()

    row = (await _code_report_rows(session, test_user, test_workspace))[str(payment.id)]

    assert row["amount"] == "10050.00"
    assert (row["my_share_amount"], row["my_share_amount_primary"]) == ("50.00", "50.00")


@pytest.mark.asyncio
async def test_a_code_report_input_shares_only_the_fee_of_a_split_early_repayment(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    from app.models.transaction_split import TransactionSplit

    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    me, friend = await _group(session, test_user, test_workspace)
    session.add_all(
        [
            TransactionSplit(
                id=uuid.uuid4(),
                transaction_id=payment.id,
                workspace_id=test_workspace.id,
                group_member_id=member.id,
                share_amount=Decimal("5025.00"),
            )
            for member in (me, friend)
        ]
    )
    await session.commit()

    row = (await _code_report_rows(session, test_user, test_workspace))[str(payment.id)]

    assert row["my_share_amount"] == "25.00"


@pytest.mark.asyncio
async def test_a_regular_breakdown_still_counts_in_full(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("232.83"))
    housing = await _housing(session, test_user, test_workspace)
    payment.category_id = housing.id
    await session.commit()
    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 167.76, 65.07),
    )
    assert saved.status_code == 200, saved.text

    assert await _june_expenses(client, auth_headers) == (232.83, 232.83)
    spending = await client.get(
        "/api/dashboard/spending-by-category", headers=auth_headers, params={"month": JUNE}
    )
    assert {row["category_id"]: row["total"] for row in spending.json()} == {
        str(housing.id): 232.83
    }
    row = (await _code_report_rows(session, test_user, test_workspace))[str(payment.id)]
    assert row["my_share_amount"] == "232.83"


@pytest.mark.asyncio
async def test_a_pending_early_repayment_forecasts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Pending rows reach the forecast through Python loops, not SQL sums."""
    _, _, housing = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace, status="pending"
    )

    summary = (
        await client.get("/api/dashboard/summary", headers=auth_headers, params={"month": JUNE})
    ).json()
    assert summary["monthly_expenses"] == 0
    assert summary["projected_expenses"] == 50.0
    assert summary["projected_expenses_primary"] == 50.0
    spending = (
        await client.get(
            "/api/dashboard/spending-by-category", headers=auth_headers, params={"month": JUNE}
        )
    ).json()
    assert {row["category_id"]: row["projected_total"] for row in spending} == {
        str(housing.id): 50.0
    }


@pytest.mark.asyncio
async def test_the_transaction_list_footer_keeps_the_principal_out_of_expenses(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )

    response = await client.get(
        "/api/transactions",
        headers=auth_headers,
        params={
            "account_id": str(payment.account_id),
            "include_summary": "true",
        },
    )

    assert response.status_code == 200, response.text
    summary = response.json()["summary"]
    assert Decimal(str(summary["expense"])) == Decimal("50")
    # The principal moved to the loan: it is out of P/L, like a transfer.
    assert Decimal(str(summary["excluded"])) == Decimal("10000")


@pytest.mark.asyncio
async def test_a_group_split_early_repayment_shares_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    from app.models.transaction_split import TransactionSplit

    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    me, friend = await _group(session, test_user, test_workspace)
    session.add_all(
        [
            TransactionSplit(
                id=uuid.uuid4(),
                transaction_id=payment.id,
                workspace_id=test_workspace.id,
                group_member_id=member.id,
                share_amount=Decimal("5025.00"),
            )
            for member in (me, friend)
        ]
    )
    await session.commit()

    assert await _june_expenses(client, auth_headers) == (25.0, 25.0)


@pytest.mark.asyncio
async def test_a_workspace_member_sharing_an_early_repayment_takes_off_only_their_fee_share(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Another member's view of the payer's row: the workspace total counts its
    50 € fee, and the 25 € of it that is not theirs comes off, not 5 025 €."""
    from app.models.transaction import Transaction
    from app.models.transaction_split import TransactionSplit
    from app.services._query_filters import member_split_rows

    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    member = User(
        id=uuid.uuid4(),
        email="member@example.com",
        hashed_password="x",
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(member)
    me, friend = await _group(session, test_user, test_workspace)
    friend.linked_user_id = member.id
    session.add_all(
        [
            TransactionSplit(
                id=uuid.uuid4(),
                transaction_id=payment.id,
                workspace_id=test_workspace.id,
                group_member_id=group_member.id,
                share_amount=Decimal("5025.00"),
            )
            for group_member in (me, friend)
        ]
    )
    await session.commit()

    rows = await member_split_rows(session, member.id, (Transaction.workspace_id == test_workspace.id,))

    assert [round(Decimal(str(row.others)), 2) for row in rows] == [Decimal("25.00")]


@pytest.mark.asyncio
async def test_deleting_the_payment_leaves_nothing(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    await _with_terms(session, loan, first_payment=date(2025, 1, 2), amount="60000")
    url = f"/api/accounts/{loan.id}/loan-schedule"
    assert (await client.get(url, headers=auth_headers)).json()["early_repayments"]

    deleted = await client.delete(f"/api/transactions/{payment.id}", headers=auth_headers)
    assert deleted.status_code in (200, 204), deleted.text

    assert await _june_expenses(client, auth_headers) == (0, 0)
    schedule = (await client.get(url, headers=auth_headers)).json()
    assert schedule["early_repayments"] == []
    assert len(schedule["installments"]) == 240


@pytest.mark.asyncio
async def test_an_ignored_early_repayment_leaves_the_schedule_alone(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    await _with_terms(session, loan, first_payment=date(2025, 1, 2), amount="60000")
    payment.is_ignored = True
    await session.commit()

    schedule = (
        await client.get(f"/api/accounts/{loan.id}/loan-schedule", headers=auth_headers)
    ).json()

    assert schedule["early_repayments"] == []
    assert len(schedule["installments"]) == 240


@pytest.mark.asyncio
async def test_an_amount_synced_below_the_principal_counts_nothing_not_less_than_nothing(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    # The bank later reports less than the 10 000 of principal stored on it.
    payment.amount = Decimal("9000.00")
    await session.commit()

    assert await _june_expenses(client, auth_headers) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_a_code_report_share_synced_below_the_principal_is_nothing_not_less(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, _, _ = await _early_repayment(
        client, auth_headers, session, test_user, test_workspace
    )
    payment.amount = Decimal("9000.00")
    payment.amount_primary = Decimal("9000.00")
    await session.commit()

    row = (await _code_report_rows(session, test_user, test_workspace))[str(payment.id)]

    assert (row["my_share_amount"], row["my_share_amount_primary"]) == ("0.00", "0.00")


def test_a_group_share_synced_below_the_principal_is_nothing_not_less():
    from app.services._query_filters import _pnl_part

    assert _pnl_part(Decimal("5025"), Decimal("10000"), Decimal("10050")) == Decimal("25")
    assert _pnl_part(Decimal("4500"), Decimal("10000"), Decimal("9000")) == Decimal("0")
    assert _pnl_part(Decimal("4500"), None, Decimal("9000")) == Decimal("4500")


def test_pnl_fraction_never_goes_below_zero():
    from types import SimpleNamespace

    from app.services._query_filters import pnl_fraction

    def row(amount, early):
        return SimpleNamespace(amount=Decimal(amount), early_repayment_principal=early)

    assert pnl_fraction(row("10050.00", Decimal("10000"))) == Decimal("50") / Decimal("10050")
    assert pnl_fraction(row("9000.00", Decimal("10000"))) == Decimal("0")
    assert pnl_fraction(row("9000.00", None)) == Decimal("1")


@pytest.mark.asyncio
async def test_the_transaction_calendar_day_counts_only_the_fee(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """The calendar sums in Python (floats), a separate path from the SQL ones."""
    await _early_repayment(client, auth_headers, session, test_user, test_workspace)

    response = await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": JUNE}
    )

    assert response.status_code == 200, response.text
    (day,) = [d for d in response.json()["days"] if d["date"] == "2026-06-02"]
    assert day["expense"] == 50.0
    assert day["actual_expense"] == 50.0


@pytest.mark.asyncio
async def test_a_calendar_day_with_only_principal_has_no_expense_mark(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    payment, loan = await _setup(session, test_user, test_workspace, Decimal("10000.00"))
    saved = await client.put(
        f"/api/mortgage-payments/{payment.id}",
        headers=auth_headers,
        json=_body(loan, 10000, 0, kind="early_repayment", early_effect="reduce_term"),
    )
    assert saved.status_code == 200, saved.text

    response = await client.get(
        "/api/transactions/calendar", headers=auth_headers, params={"month": JUNE}
    )

    assert response.status_code == 200, response.text
    (day,) = [d for d in response.json()["days"] if d["date"] == "2026-06-02"]
    assert (day["expense"], day["has_expense"]) == (0.0, False)
    assert str(payment.id) in {item["id"] for item in day["items"]}
