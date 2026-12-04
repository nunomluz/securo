import inspect
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import account_service, transaction_service

TERMS = {
    "loan_kind": "mortgage",
    "loan_original_amount": 10000,
    "loan_interest_rate": 1,
    "loan_rate_period": "monthly",
    "loan_term_months": 12,
    "loan_amortization": "price",
    "loan_first_payment_date": "2025-01-15",
}


async def _home(session: AsyncSession, user: User, workspace: Workspace) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Home",
        type="real_estate",
        currency="EUR",
        valuation_method="manual",
    )
    session.add(asset)
    await session.commit()
    return asset


async def _old_loan(client: AsyncClient, headers: dict, **extra) -> dict:
    body = {
        "name": "Old mortgage",
        "type": "loan",
        "balance": 10000,
        "currency": "EUR",
        "balance_date": (app_today() - timedelta(days=60)).isoformat(),
        **TERMS,
        **extra,
    }
    response = await client.post("/api/accounts", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _refinance_body(**extra) -> dict:
    return {
        "name": "New mortgage",
        "date": app_today().isoformat(),
        "loan_interest_rate": 2,
        "loan_rate_period": "yearly_nominal",
        "loan_term_months": 240,
        "loan_first_payment_date": (app_today() + timedelta(days=30)).isoformat(),
        "loan_amortization": "price",
        **extra,
    }


async def _debt(client: AsyncClient, headers: dict, account_id: str) -> float:
    accounts = (await client.get("/api/accounts?include_closed=true", headers=headers)).json()
    return -next(a for a in accounts if a["id"] == account_id)["current_balance"]


async def _counts(session: AsyncSession) -> tuple[int, int]:
    accounts = await session.scalar(select(func.count()).select_from(Account))
    transactions = await session.scalar(select(func.count()).select_from(Transaction))
    return accounts or 0, transactions or 0


@pytest.mark.asyncio
async def test_refinance_settles_the_old_loan_and_opens_the_new(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    home = await _home(session, test_user, test_workspace)
    old = await _old_loan(client, auth_headers, secured_asset_id=str(home.id))

    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(
            periods=[
                {
                    "start_date": (app_today() + timedelta(days=30)).isoformat(),
                    "rate_type": "indexed",
                    "index_code": "EURIBOR_12M",
                    "spread": 1,
                }
            ]
        ),
    )
    assert response.status_code == 201, response.text
    new = response.json()
    assert new["name"] == "New mortgage"
    assert new["type"] == "loan"
    assert new["currency"] == "EUR"
    assert new["loan_kind"] == "mortgage"
    assert new["secured_asset_id"] == str(home.id)
    assert new["loan_original_amount"] == 10000
    assert new["refinanced_from_account_id"] == old["id"]
    assert new["loan_term_months"] == 240

    assert await _debt(client, auth_headers, new["id"]) == 10000
    assert await _debt(client, auth_headers, old["id"]) == 0

    old_row = await session.get(Account, uuid.UUID(old["id"]))
    assert old_row is not None
    await session.refresh(old_row)
    assert old_row.is_closed is True

    rows = (
        await session.execute(
            select(Transaction).where(Transaction.source == "transfer", Transaction.date == app_today())
        )
    ).scalars().all()
    assert len(rows) == 2
    assert rows[0].transfer_pair_id == rows[1].transfer_pair_id
    by_account = {str(row.account_id): row for row in rows}
    assert by_account[new["id"]].type == "debit"
    assert by_account[old["id"]].type == "credit"
    assert all(row.amount == Decimal("10000.00") for row in rows)

    periods = await client.get(f"/api/accounts/{new['id']}/loan-periods", headers=auth_headers)
    assert [p["index_code"] for p in periods.json()] == ["EURIBOR_12M"]


@pytest.mark.asyncio
async def test_refinance_can_override_the_copied_fields_and_the_original_amount(
    client: AsyncClient, auth_headers
):
    old = await _old_loan(client, auth_headers)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(
            payoff_amount="10000.00", loan_original_amount=10500, loan_kind="personal"
        ),
    )
    assert response.status_code == 201, response.text
    assert response.json()["loan_kind"] == "personal"
    assert response.json()["loan_original_amount"] == 10500


@pytest.mark.parametrize(
    "case",
    ["closed", "not_a_loan", "bank_connected", "payoff_above_debt", "payoff_below_debt", "future_date", "bad_periods", "bad_asset"],
)
@pytest.mark.asyncio
async def test_refinance_refusals_write_nothing(
    case: str,
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_connection: BankConnection,
):
    old = await _old_loan(client, auth_headers)
    target = old["id"]
    extra: dict = {}
    if case == "closed":
        assert (await client.post(f"/api/accounts/{target}/close", headers=auth_headers)).status_code == 200
    elif case == "not_a_loan":
        checking = await client.post(
            "/api/accounts", headers=auth_headers, json={"name": "Checking", "type": "checking"}
        )
        target = checking.json()["id"]
    elif case == "bank_connected":
        row = await session.get(Account, uuid.UUID(target))
        assert row is not None
        row.connection_id = test_connection.id
        await session.commit()
    elif case == "payoff_above_debt":
        extra["payoff_amount"] = "10000.01"
    elif case == "payoff_below_debt":
        extra["payoff_amount"] = "9999.99"
    elif case == "future_date":
        extra["date"] = (app_today() + timedelta(days=1)).isoformat()
    elif case == "bad_periods":
        # An indexed period without an index fails the set's validation after
        # the new account was already created.
        extra["periods"] = [
            {"start_date": app_today().isoformat(), "rate_type": "indexed", "spread": 1}
        ]
    elif case == "bad_asset":
        extra["secured_asset_id"] = str(uuid.uuid4())

    before = await _counts(session)
    response = await client.post(
        f"/api/accounts/{target}/refinance", headers=auth_headers, json=_refinance_body(**extra)
    )
    assert response.status_code == 422, response.text
    if case.startswith("payoff_"):
        # Says what the loan owes and how to bring it to the lender's figure.
        assert "10000.00" in response.json()["detail"]
        assert '"Update balance"' in response.json()["detail"]
    assert await _counts(session) == before
    session.expire_all()
    old_row = await session.get(Account, uuid.UUID(old["id"]))
    assert old_row is not None
    assert old_row.is_closed is (case == "closed")


@pytest.mark.asyncio
async def test_refinance_of_an_unknown_loan_is_404(client: AsyncClient, auth_headers):
    response = await client.post(
        f"/api/accounts/{uuid.uuid4()}/refinance", headers=auth_headers, json=_refinance_body()
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_viewer_cannot_refinance(
    client: AsyncClient, auth_headers, viewer_auth_headers, session: AsyncSession
):
    old = await _old_loan(client, auth_headers)
    before = await _counts(session)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance", headers=viewer_auth_headers, json=_refinance_body()
    )
    assert response.status_code == 403
    assert await _counts(session) == before


@pytest.mark.asyncio
async def test_create_transfer_and_close_account_still_commit_by_default(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    assert inspect.signature(transaction_service.create_transfer).parameters["commit"].default is True
    assert inspect.signature(account_service.close_account).parameters["commit"].default is True

    a = await client.post("/api/accounts", headers=auth_headers, json={"name": "A", "type": "checking"})
    b = await client.post("/api/accounts", headers=auth_headers, json={"name": "B", "type": "checking"})
    from app.schemas.transaction import TransferCreate

    # Filling a missing FX rate commits on its own; keep it out of the count.
    async def no_stamp(*args, **kwargs):
        return None

    monkeypatch.setattr(transaction_service, "stamp_primary_amount", no_stamp)

    committed = {"count": 0}
    original = session.commit

    async def counting_commit():
        committed["count"] += 1
        await original()

    session.commit = counting_commit  # type: ignore[method-assign]
    try:
        transfer = TransferCreate(
            from_account_id=uuid.UUID(a.json()["id"]),
            to_account_id=uuid.UUID(b.json()["id"]),
            amount=Decimal("5"),
            date=app_today(),
            description="t",
        )
        await transaction_service.create_transfer(session, test_workspace.id, test_user.id, transfer, commit=False)
        assert committed["count"] == 0
        await transaction_service.create_transfer(session, test_workspace.id, test_user.id, transfer)
        assert committed["count"] >= 1
        before = committed["count"]
        await account_service.close_account(
            session, uuid.UUID(b.json()["id"]), test_workspace.id, commit=False
        )
        assert committed["count"] == before
        await account_service.close_account(session, uuid.UUID(a.json()["id"]), test_workspace.id)
        assert committed["count"] == before + 1
    finally:
        session.commit = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_an_fx_fetch_mid_refinance_does_not_commit_and_a_late_failure_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
):
    from app.services import fx_rate_service

    # A primary currency other than the loan's: stamping the transfer needs a
    # EUR rate nobody has stored, so it fetches one on demand.
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "USD"}
    await session.commit()
    old = await _old_loan(client, auth_headers)
    old_id = uuid.UUID(old["id"])
    before = await _counts(session)

    async def fetch(provider, target):
        return {"USD": Decimal("1"), "EUR": Decimal("0.9")}

    monkeypatch.setattr(fx_rate_service, "_fetch", fetch)

    # The request's own session stores the fetched rates: by then the new
    # loan is written but not committed.
    accounts_at_fetch: list[int] = []
    upsert = fx_rate_service._upsert_rates

    async def counting_upsert(sess, *args, **kwargs):
        accounts_at_fetch.append(await sess.scalar(select(func.count()).select_from(Account)))
        return await upsert(sess, *args, **kwargs)

    monkeypatch.setattr(fx_rate_service, "_upsert_rates", counting_upsert)

    async def failing_close(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(account_service, "close_account", failing_close)

    response = await client.post(
        f"/api/accounts/{old['id']}/refinance", headers=auth_headers, json=_refinance_body()
    )
    assert response.status_code == 422
    assert accounts_at_fetch == [before[0] + 1]
    # Had the fetch committed, the new loan and the transfer would remain.
    assert await _counts(session) == before
    session.expire_all()
    old_row = await session.get(Account, old_id)
    assert old_row is not None
    assert old_row.is_closed is False


@pytest.mark.asyncio
async def test_the_answer_carries_the_new_loans_balance(client: AsyncClient, auth_headers):
    old = await _old_loan(client, auth_headers)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance", headers=auth_headers, json=_refinance_body()
    )
    assert response.status_code == 201, response.text
    assert response.json()["current_balance"] == -10000


@pytest.mark.parametrize("old_amortization", ["sac", None])
@pytest.mark.asyncio
async def test_the_new_loan_keeps_the_old_amortization_unless_set(
    old_amortization, client: AsyncClient, auth_headers
):
    old = await _old_loan(client, auth_headers, loan_amortization=old_amortization)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(loan_amortization=None),
    )
    assert response.status_code == 201, response.text
    new = response.json()
    assert new["loan_amortization"] == (old_amortization or "price")
    schedule = await client.get(f"/api/accounts/{new['id']}/loan-schedule", headers=auth_headers)
    assert schedule.json()["configured"] is True


@pytest.mark.asyncio
async def test_a_refinance_dated_before_a_later_payment_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession
):
    old = await _old_loan(client, auth_headers)
    checking = await client.post(
        "/api/accounts", headers=auth_headers, json={"name": "Checking", "type": "checking"}
    )
    paid = await client.post(
        "/api/transactions/transfer",
        headers=auth_headers,
        json={
            "from_account_id": checking.json()["id"],
            "to_account_id": old["id"],
            "amount": 500,
            "date": (app_today() - timedelta(days=5)).isoformat(),
            "description": "Instalment",
        },
    )
    assert paid.status_code in (200, 201), paid.text

    before = await _counts(session)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(date=(app_today() - timedelta(days=10)).isoformat()),
    )
    assert response.status_code == 422
    assert "transactions after" in response.json()["detail"]
    assert await _counts(session) == before

    # On the day of the payment or later the debt is what is left.
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(date=(app_today() - timedelta(days=5)).isoformat()),
    )
    assert response.status_code == 201, response.text
    assert await _debt(client, auth_headers, response.json()["id"]) == 9500
    assert await _debt(client, auth_headers, old["id"]) == 0


@pytest.mark.asyncio
async def test_a_loan_that_owes_nothing_is_not_refinanced(
    client: AsyncClient, auth_headers, session: AsyncSession
):
    old = await _old_loan(client, auth_headers, balance=0)
    before = await _counts(session)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance", headers=auth_headers, json=_refinance_body()
    )
    assert response.status_code == 422
    assert "owes nothing" in response.json()["detail"]
    assert await _counts(session) == before


@pytest.mark.asyncio
async def test_a_loan_in_another_workspace_is_404(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User
):
    other = Workspace(id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    loan = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=other.id,
        name="Their mortgage",
        type="loan",
        balance=Decimal("-10000"),
        currency="EUR",
    )
    session.add(loan)
    await session.commit()
    before = await _counts(session)

    response = await client.post(
        f"/api/accounts/{loan.id}/refinance", headers=auth_headers, json=_refinance_body()
    )
    assert response.status_code == 404
    assert await _counts(session) == before


@pytest.mark.asyncio
async def test_the_lender_goes_in_the_transfers_notes(
    client: AsyncClient, auth_headers, session: AsyncSession
):
    old = await _old_loan(client, auth_headers)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json=_refinance_body(institution_name="Banco Novo"),
    )
    assert response.status_code == 201, response.text
    notes = (
        await session.execute(select(Transaction.notes).where(Transaction.source == "transfer"))
    ).scalars().all()
    assert notes == ["Lender: Banco Novo", "Lender: Banco Novo"]


@pytest.mark.asyncio
async def test_long_names_fit_or_are_refused(client: AsyncClient, auth_headers, session: AsyncSession):
    old = await _old_loan(client, auth_headers, name="O" * 255)
    for body in (
        _refinance_body(name="N" * 256),
        _refinance_body(name="   "),
        _refinance_body(institution_name="L" * 256),
    ):
        response = await client.post(f"/api/accounts/{old['id']}/refinance", headers=auth_headers, json=body)
        assert response.status_code == 422, body

    response = await client.post(
        f"/api/accounts/{old['id']}/refinance", headers=auth_headers, json=_refinance_body(name="N" * 255)
    )
    assert response.status_code == 201, response.text
    descriptions = (
        await session.execute(select(Transaction.description).where(Transaction.source == "transfer"))
    ).scalars().all()
    assert descriptions and all(len(d) == 500 for d in descriptions)
