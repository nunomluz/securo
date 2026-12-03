import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import get_args

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.loan_contract_period import LoanContractPeriod
from app.models.reference_rate import ReferenceRate
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.loan_terms import IndexCode, IndexMethod, LoanContractPeriodsReplace, LoanRateOverridesReplace
from app.services import loan_schedule, loan_terms_service
from app.services.loan_schedule import INDEX_CODES, INDEX_METHODS, MAX_TERM_MONTHS, add_months

TERMS = {
    "loan_kind": "mortgage",
    "loan_original_amount": 10000,
    "loan_interest_rate": 1,
    "loan_rate_period": "monthly",
    "loan_term_months": 12,
    "loan_amortization": "price",
}
FIRST = date(2025, 1, 15)


def _first_payment(months_ago: int) -> date:
    return add_months(app_today().replace(day=1), -months_ago).replace(day=10)


async def _loan(client: AsyncClient, headers: dict, **overrides) -> dict:
    body = {
        "name": "Mortgage",
        "type": "loan",
        "balance": 10000,
        "loan_first_payment_date": FIRST.isoformat(),
        **TERMS,
        **overrides,
    }
    response = await client.post("/api/accounts", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def _schedule(client: AsyncClient, headers: dict, loan: dict):
    return await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=headers)


def _periods(*periods: dict) -> LoanContractPeriodsReplace:
    return LoanContractPeriodsReplace.model_validate({"periods": list(periods)})


def _overrides(*overrides: dict) -> LoanRateOverridesReplace:
    return LoanRateOverridesReplace.model_validate({"overrides": list(overrides)})


def _indexed(start: date, code: str = "EURIBOR_6M", spread: str = "1", **extra) -> dict:
    return {"start_date": start, "rate_type": "indexed", "index_code": code, "spread": spread, **extra}


def _fixed(start: date, rate: str = "3", period: str = "yearly_nominal", **extra) -> dict:
    return {"start_date": start, "rate_type": "fixed", "fixed_rate": rate, "rate_period": period, **extra}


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


def _old_payload(loan: dict, schedule: list, summary, current_debt: Decimal) -> dict:
    """Today's payload for a plain loan, as JSON, built from build_schedule directly."""

    def installment(row) -> dict:
        return {
            "number": row.number,
            "due_date": row.due_date.isoformat(),
            "payment": float(row.payment),
            "interest": float(row.interest),
            "principal": float(row.principal),
            "balance": float(row.balance),
        }

    return {
        "account_id": loan["id"],
        "currency": loan["currency"],
        "current_debt": float(current_debt),
        "configured": True,
        "missing": [],
        "monthly_payment": float((summary.next_payment or schedule[0]).payment),
        "payments_due": summary.payments_due,
        "remaining_payments": summary.remaining_payments,
        "next_payment": installment(summary.next_payment) if summary.next_payment else None,
        "scheduled_balance": float(summary.scheduled_balance),
        "ahead_by": float(summary.ahead_by),
        "total_interest": float(summary.total_interest),
        "total_paid": float(summary.total_paid),
        "payoff_date": summary.payoff_date.isoformat(),
        "projected_payoff_date": (
            summary.projected_payoff_date.isoformat() if summary.projected_payoff_date else None
        ),
        "paid_off": summary.paid_off,
        "installments": [installment(row) for row in schedule],
    }


def test_the_index_codes_match_the_engine():
    assert get_args(IndexCode) == INDEX_CODES
    assert get_args(IndexMethod) == INDEX_METHODS


@pytest.mark.asyncio
async def test_a_plain_loan_schedule_is_unchanged(client: AsyncClient, auth_headers, monkeypatch):
    first = _first_payment(3)
    loan = await _loan(client, auth_headers, loan_first_payment_date=first.isoformat())
    schedule = loan_schedule.build_schedule(
        principal=Decimal("10000"),
        rate_percent=Decimal("1"),
        rate_period="monthly",
        term_months=12,
        first_payment_date=first,
        method="price",
    )
    summary = loan_schedule.summarize(
        schedule,
        actual_balance=Decimal("10000"),
        today=app_today(),
        method="price",
        rate=loan_schedule.monthly_rate(Decimal("1"), "monthly"),
    )
    expected = _old_payload(loan, schedule, summary, Decimal("10000"))

    def no_timeline(**_kwargs):
        raise AssertionError("a plain loan must keep today's code path")

    monkeypatch.setattr(loan_schedule, "build_timeline", no_timeline)
    response = await _schedule(client, auth_headers, loan)

    assert response.status_code == 200, response.text
    body = response.json()
    installment_keys = ("number", "due_date", "payment", "interest", "principal", "balance")

    def old_keys(row: dict | None) -> dict | None:
        return {key: row[key] for key in installment_keys} if row else row

    actual = {key: body[key] for key in expected}
    actual["next_payment"] = old_keys(body["next_payment"])
    actual["installments"] = [old_keys(row) for row in body["installments"]]
    assert actual == expected
    assert body["missing_rates"] == []
    assert body["current_rate"] == 1
    assert body["current_rate_period"] == "monthly"
    assert body["next_reset_date"] is None
    for row in body["installments"]:
        assert (row["rate"], row["rate_period"], row["projected_rate"]) == (1, "monthly", False)


@pytest.mark.asyncio
async def test_a_variable_loan_from_day_one_needs_no_origin_rate(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    await loan_terms_service.replace_periods(
        session, uuid.UUID(loan["id"]), test_workspace.id, _periods(_indexed(FIRST, "EURIBOR_3M"))
    )
    # The loan starts a month before its first payment: resets on Dec 15, Mar 15,
    # Jun 15 and Sep 15 use the previous month's average.
    await _publish(
        session,
        "EURIBOR_3M",
        {date(2024, 11, 1): "2.5", date(2025, 2, 1): "2.0", date(2025, 5, 1): "1.5", date(2025, 8, 1): "1.0"},
    )
    # Another index is never read for this loan.
    await _publish(session, "EURIBOR_12M", {date(2025, 2, 1): "9"})

    response = await _schedule(client, auth_headers, loan)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["missing"] == []
    assert body["missing_rates"] == []
    assert [row["rate"] for row in body["installments"]] == [3.5] * 3 + [3.0] * 3 + [2.5] * 3 + [2.0] * 3
    assert {row["rate_period"] for row in body["installments"]} == {"yearly_nominal"}
    assert not any(row["projected_rate"] for row in body["installments"])
    assert body["installments"][-1]["balance"] == 0
    # The contract ended: the rate in force is the last instalment's.
    assert body["current_rate"] == 2.0
    assert body["current_rate_period"] == "yearly_nominal"
    assert body["next_reset_date"] is None


@pytest.mark.asyncio
async def test_a_mixed_loan_reports_the_rate_in_force_and_the_next_reset(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    first = _first_payment(6)
    turns_variable = add_months(first, 12)
    loan = await _loan(
        client, auth_headers, loan_first_payment_date=first.isoformat(), loan_term_months=36
    )
    await loan_terms_service.replace_periods(
        session, uuid.UUID(loan["id"]), test_workspace.id, _periods(_indexed(turns_variable, "EURIBOR_12M", "0.5"))
    )
    # The month the reset reads is not published yet: the latest value is carried.
    await _publish(session, "EURIBOR_12M", {add_months(first.replace(day=1), -1): "2.25"})

    body = (await _schedule(client, auth_headers, loan)).json()

    assert body["configured"] is True
    rows = body["installments"]
    # The instalment due on the day the period starts pays interest for the month
    # before it, at the old rate; the next one is the first at the new rate.
    assert (rows[12]["rate"], rows[12]["rate_period"], rows[12]["projected_rate"]) == (1, "monthly", False)
    assert (rows[13]["rate"], rows[13]["rate_period"], rows[13]["projected_rate"]) == (2.75, "yearly_nominal", True)
    assert body["current_rate"] == 1
    assert body["current_rate_period"] == "monthly"
    assert body["next_reset_date"] == turns_variable.isoformat()
    assert rows[-1]["balance"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "periods,message",
    [
        ([_fixed(date(2024, 12, 15))], "before the first payment"),
        ([_fixed(FIRST), _indexed(FIRST)], "2025-01-15"),
        ([{"start_date": FIRST, "rate_type": "fixed", "rate_period": "monthly"}], "fixed_rate"),
        ([_indexed(FIRST, fixed_rate="2")], "fixed_rate"),
        ([_indexed(FIRST, "CUSTOM")], "reset_months"),
        ([_indexed(FIRST, reset_anchor_date=date(2025, 2, 15))], "reset_anchor_date"),
        ([_fixed(FIRST, term_end_date=date(2075, 1, 15))], "600 months"),
        # First charged by the instalment due on Jul 15, which it cannot end before.
        ([_fixed(date(2025, 6, 15), term_end_date=date(2025, 7, 14))], "first instalment, due 2025-07-15"),
    ],
    ids=[
        "start-before-first-payment",
        "duplicate-start",
        "fixed-without-rate",
        "indexed-with-fixed-rate",
        "custom-without-reset-months",
        "anchor-after-start",
        "term-beyond-600-months",
        "term-ending-before-its-first-instalment",
    ],
)
async def test_periods_are_validated_together(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_workspace: Workspace,
    periods: list,
    message: str,
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])

    with pytest.raises(ValueError, match=message):
        await loan_terms_service.replace_periods(session, account_id, test_workspace.id, _periods(*periods))

    assert await loan_terms_service.list_periods(session, account_id, test_workspace.id) == []


@pytest.mark.asyncio
async def test_replacing_periods_that_orphan_an_override_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(session, account_id, test_workspace.id, _periods(_indexed(FIRST)))
    await loan_terms_service.replace_overrides(
        session, account_id, test_workspace.id, _overrides({"effective_date": date(2025, 7, 15), "rate": "3.1"})
    )

    with pytest.raises(ValueError, match="2025-07-15"):
        await loan_terms_service.replace_periods(
            session, account_id, test_workspace.id, _periods(_indexed(FIRST), _fixed(date(2025, 6, 15)))
        )

    periods = await loan_terms_service.list_periods(session, account_id, test_workspace.id)
    assert periods is not None
    assert [(p.start_date, p.rate_type) for p in periods] == [(FIRST, "indexed")]


@pytest.mark.asyncio
async def test_missing_index_values_are_listed_not_failed(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_term_months=36)
    await loan_terms_service.replace_periods(
        session,
        uuid.UUID(loan["id"]),
        test_workspace.id,
        _periods(_indexed(FIRST), _indexed(date(2026, 1, 15), "EURIBOR_12M")),
    )

    response = await _schedule(client, auth_headers, loan)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is False
    assert body["missing"] == []
    # A period from the first payment starts with the loan, a month before it.
    assert body["missing_rates"] == ["2024-12-15", "2026-01-15"]
    assert body["installments"] == []


@pytest.mark.asyncio
async def test_an_override_must_sit_in_an_indexed_period(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    account_id = uuid.UUID(loan["id"])

    with pytest.raises(ValueError, match="2025-03-15"):
        await loan_terms_service.replace_overrides(
            session, account_id, test_workspace.id, _overrides({"effective_date": date(2025, 3, 15), "rate": "4"})
        )

    await loan_terms_service.replace_periods(
        session, account_id, test_workspace.id, _periods(_fixed(FIRST), _indexed(date(2025, 7, 15)))
    )
    for bad in (date(2025, 3, 15), date(2025, 7, 14)):
        with pytest.raises(ValueError, match=bad.isoformat()):
            await loan_terms_service.replace_overrides(
                session,
                account_id,
                test_workspace.id,
                _overrides({"effective_date": date(2025, 7, 15), "rate": "4"}, {"effective_date": bad, "rate": "4"}),
            )
    with pytest.raises(ValueError, match="2025-07-15"):
        await loan_terms_service.replace_overrides(
            session,
            account_id,
            test_workspace.id,
            _overrides({"effective_date": date(2025, 7, 15), "rate": "4"}, {"effective_date": date(2025, 7, 15), "rate": "5"}),
        )
    assert await loan_terms_service.list_overrides(session, account_id, test_workspace.id) == []

    saved = await loan_terms_service.replace_overrides(
        session, account_id, test_workspace.id, _overrides({"effective_date": date(2025, 7, 15), "rate": "4"})
    )

    assert saved is not None
    assert [(o.effective_date, o.rate) for o in saved] == [(date(2025, 7, 15), Decimal("4"))]
    body = (await _schedule(client, auth_headers, loan)).json()
    assert body["configured"] is True
    rates = [(row["rate"], row["projected_rate"]) for row in body["installments"]]
    # The override is the rate of the interest periods from its date until the
    # next reset (2026-01-15, after the last instalment), even with no published
    # index values. The instalment due on 2025-07-15 pays for the month before.
    assert rates == [(3, False)] * 7 + [(4, False)] * 5


@pytest.mark.asyncio
async def test_replace_periods_without_commit_only_flushes(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])
    workspace_id = test_workspace.id

    flushed = await loan_terms_service.replace_periods(
        session, account_id, workspace_id, _periods(_fixed(FIRST)), commit=False
    )
    assert flushed is not None and len(flushed) == 1
    assert len(await loan_terms_service.list_periods(session, account_id, workspace_id) or []) == 1
    await session.rollback()

    assert await loan_terms_service.list_periods(session, account_id, workspace_id) == []


@pytest.mark.asyncio
async def test_periods_of_another_workspace_are_not_found(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    other = Workspace(id=uuid.uuid4(), name="Other household", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    other_headers = {**auth_headers, "X-Workspace-Id": str(other.id)}
    loan = await _loan(client, other_headers, loan_interest_rate=None, loan_rate_period=None)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(session, account_id, other.id, _periods(_indexed(FIRST, "CUSTOM", reset_months=12)))
    checking = (
        await client.post(
            "/api/accounts", headers=auth_headers, json={"name": "Checking", "type": "checking", "balance": 0}
        )
    ).json()

    assert await loan_terms_service.list_periods(session, account_id, test_workspace.id) is None
    assert await loan_terms_service.list_overrides(session, account_id, test_workspace.id) is None
    assert await loan_terms_service.replace_periods(
        session, account_id, test_workspace.id, _periods(_fixed(FIRST))
    ) is None
    assert await loan_terms_service.replace_overrides(session, account_id, test_workspace.id, _overrides()) is None
    assert await loan_terms_service.list_periods(session, uuid.UUID(checking["id"]), test_workspace.id) is None
    assert (await _schedule(client, auth_headers, loan)).status_code == 404
    # The owner's workspace still has its period.
    periods = await loan_terms_service.list_periods(session, account_id, other.id)
    assert periods is not None and [p.index_code for p in periods] == ["CUSTOM"]
    assert (await _schedule(client, other_headers, loan)).json()["missing_rates"] == ["2024-12-15"]


@pytest.mark.asyncio
async def test_periods_and_overrides_round_trip_through_the_routes(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    base = f"/api/accounts/{loan['id']}"
    body = {"periods": [_fixed(FIRST, "3")]}
    body["periods"][0]["start_date"] = FIRST.isoformat()

    put = await client.put(f"{base}/loan-periods", headers=auth_headers, json=body)
    assert put.status_code == 200, put.text
    listed = await client.get(f"{base}/loan-periods", headers=auth_headers)
    assert [p["rate_type"] for p in listed.json()] == ["fixed"]

    assert (await client.get(f"{base}/loan-rate-overrides", headers=auth_headers)).json() == []
    cleared = await client.put(f"{base}/loan-periods", headers=auth_headers, json={"periods": []})
    assert cleared.status_code == 200 and cleared.json() == []
    assert (await client.get(f"{base}/loan-periods", headers=auth_headers)).json() == []
    bad = await client.put(
        f"{base}/loan-periods",
        headers=auth_headers,
        json={"periods": [{"start_date": FIRST.isoformat(), "rate_type": "fixed"}]},
    )
    assert bad.status_code == 422
    assert bad.json()["detail"] == f"The fixed period from {FIRST} needs fixed_rate and rate_period"
    missing = f"/api/accounts/{uuid.uuid4()}"
    assert (await client.get(f"{missing}/loan-periods", headers=auth_headers)).status_code == 404
    assert (await client.put(f"{missing}/loan-rate-overrides", headers=auth_headers, json={"overrides": []})).status_code == 404


@pytest.mark.asyncio
async def test_a_viewer_cannot_change_periods(client: AsyncClient, auth_headers, viewer_auth_headers):
    loan = await _loan(client, auth_headers)
    base = f"/api/accounts/{loan['id']}"
    put = await client.put(f"{base}/loan-periods", headers=viewer_auth_headers, json={"periods": []})
    assert put.status_code == 403
    put = await client.put(f"{base}/loan-rate-overrides", headers=viewer_auth_headers, json={"overrides": []})
    assert put.status_code == 403
    assert (await client.get(f"{base}/loan-periods", headers=viewer_auth_headers)).status_code == 200


@pytest.mark.asyncio
async def test_an_access_token_with_accounts_read_can_list_periods(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)
    created = await client.post(
        "/api/access-tokens", headers=auth_headers, json={"name": "script", "scopes": ["accounts:read"]}
    )
    bearer = {"Authorization": f"Bearer {created.json()['token']}"}
    base = f"/api/accounts/{loan['id']}"
    assert (await client.get(f"{base}/loan-periods", headers=bearer)).status_code == 200
    assert (await client.get(f"{base}/loan-rate-overrides", headers=bearer)).status_code == 200
    assert (await client.put(f"{base}/loan-periods", headers=bearer, json={"periods": []})).status_code == 403


@pytest.mark.asyncio
async def test_reference_rates_are_readable_by_any_token(
    client: AsyncClient, auth_headers, session: AsyncSession
):
    for month, value in ((date(2025, 2, 1), "2.5"), (date(2025, 1, 1), "2.7")):
        session.add(
            ReferenceRate(
                index_code="EURIBOR_3M", period=month, value=Decimal(value), source="ecb",
                fetched_at=datetime.now(timezone.utc),
            )
        )
    await session.commit()
    created = await client.post(
        "/api/access-tokens", headers=auth_headers, json={"name": "script", "scopes": ["goals:read"]}
    )
    bearer = {"Authorization": f"Bearer {created.json()['token']}"}

    resp = await client.get("/api/reference-rates", params={"index_code": "EURIBOR_3M"}, headers=bearer)
    assert resp.status_code == 200
    assert resp.json() == [
        {"period": "2025-01-01", "value": 2.7},
        {"period": "2025-02-01", "value": 2.5},
    ]
    assert (await client.get("/api/reference-rates", params={"index_code": "NOPE"}, headers=bearer)).status_code == 422
    assert (await client.get("/api/reference-rates", headers=bearer)).status_code == 422
    assert (await client.get("/api/reference-rates", params={"index_code": "CUSTOM"})).status_code == 401


@pytest.mark.asyncio
async def test_a_period_may_end_on_its_first_instalment(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])

    saved = await loan_terms_service.replace_periods(
        session,
        account_id,
        test_workspace.id,
        _periods(_fixed(FIRST, term_end_date=FIRST), _fixed(date(2025, 6, 15), term_end_date=date(2025, 7, 15))),
    )

    assert saved is not None and len(saved) == 2


@pytest.mark.asyncio
async def test_a_custom_rate_missing_at_the_loan_start_is_filled_by_an_override_there(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    account_id = uuid.UUID(loan["id"])
    # An anchor on the first payment, after the loan starts on Dec 15.
    await loan_terms_service.replace_periods(
        session,
        account_id,
        test_workspace.id,
        _periods(_indexed(FIRST, "CUSTOM", "0", reset_months=6, reset_anchor_date=FIRST)),
    )
    await loan_terms_service.replace_overrides(
        session, account_id, test_workspace.id, _overrides({"effective_date": FIRST, "rate": "4"})
    )

    body = (await _schedule(client, auth_headers, loan)).json()
    assert body["missing_rates"] == ["2024-12-15"]

    await loan_terms_service.replace_overrides(
        session,
        account_id,
        test_workspace.id,
        _overrides({"effective_date": date(2024, 12, 15), "rate": "3"}, {"effective_date": FIRST, "rate": "4"}),
    )

    body = (await _schedule(client, auth_headers, loan)).json()
    assert body["missing_rates"] == []
    assert [row["rate"] for row in body["installments"][:3]] == [3, 4, 4]


async def _patch(client: AsyncClient, headers: dict, loan: dict, **changes):
    return await client.patch(f"/api/accounts/{loan['id']}", headers=headers, json=changes)


async def _starts(session: AsyncSession, loan: dict, workspace: Workspace) -> list[date]:
    result = await session.execute(
        select(LoanContractPeriod.start_date)
        .where(
            LoanContractPeriod.loan_account_id == uuid.UUID(loan["id"]),
            LoanContractPeriod.workspace_id == workspace.id,
        )
        .order_by(LoanContractPeriod.start_date)
    )
    return list(result.scalars())


@pytest.mark.asyncio
async def test_moving_the_first_payment_moves_the_period_from_the_first_payment(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(
        session, account_id, test_workspace.id, _periods(_indexed(FIRST), _fixed(date(2026, 1, 15)))
    )

    response = await _patch(client, auth_headers, loan, loan_first_payment_date="2025-02-15")

    assert response.status_code == 200, response.text
    assert await _starts(session, loan, test_workspace) == [date(2025, 2, 15), date(2026, 1, 15)]
    body = (await _schedule(client, auth_headers, loan)).json()
    assert body["missing"] == []
    assert body["missing_rates"] == ["2025-01-15"]


@pytest.mark.asyncio
async def test_moving_the_first_payment_past_a_later_period_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(
        session, account_id, test_workspace.id, _periods(_fixed(date(2025, 6, 15)))
    )

    response = await _patch(client, auth_headers, loan, loan_first_payment_date="2025-07-15")
    assert response.status_code == 400, response.text
    assert "2025-06-15" in response.json()["detail"]
    # Up to the period's start, it stays where it was.
    for moved in ("2025-03-15", "2025-06-15"):
        response = await _patch(client, auth_headers, loan, loan_first_payment_date=moved)
        assert response.status_code == 200, response.text
        assert await _starts(session, loan, test_workspace) == [date(2025, 6, 15)]


@pytest.mark.asyncio
async def test_a_moved_period_cannot_strand_an_override(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(session, account_id, test_workspace.id, _periods(_indexed(FIRST)))
    await loan_terms_service.replace_overrides(
        session, account_id, test_workspace.id, _overrides({"effective_date": date(2024, 12, 15), "rate": "3"})
    )

    response = await _patch(client, auth_headers, loan, loan_first_payment_date="2025-03-15")

    assert response.status_code == 400, response.text
    assert "2024-12-15" in response.json()["detail"]
    assert await _starts(session, loan, test_workspace) == [FIRST]
    assert (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()[
        "loan_first_payment_date"
    ] == FIRST.isoformat()


@pytest.mark.parametrize(
    ("periods", "moved"),
    [
        # A later period would end before its first instalment, now due on the 20th.
        ([_fixed(FIRST), _fixed(date(2025, 6, 15), term_end_date=date(2025, 7, 15))], "2025-01-20"),
        # The period from the first payment would reset before it starts.
        ([_indexed(FIRST, "CUSTOM", "0", reset_months=6, reset_anchor_date=FIRST)], "2024-12-15"),
        # The period would end past the longest term counted from the new first payment.
        ([_fixed(FIRST, term_end_date=add_months(FIRST, MAX_TERM_MONTHS - 1))], "2024-12-15"),
    ],
)
@pytest.mark.asyncio
async def test_moving_the_first_payment_keeps_every_period_one_the_loan_page_could_save(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace, periods, moved
):
    loan = await _loan(client, auth_headers, loan_interest_rate=None, loan_rate_period=None)
    await loan_terms_service.replace_periods(
        session, uuid.UUID(loan["id"]), test_workspace.id, _periods(*periods)
    )
    before = await _starts(session, loan, test_workspace)

    response = await _patch(client, auth_headers, loan, loan_first_payment_date=moved)

    assert response.status_code == 400, response.text
    assert "Change the periods first" in response.json()["detail"]
    assert await _starts(session, loan, test_workspace) == before
    assert (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()[
        "loan_first_payment_date"
    ] == FIRST.isoformat()


@pytest.mark.asyncio
async def test_a_loan_with_periods_keeps_its_type_and_first_payment(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    loan = await _loan(client, auth_headers)
    await loan_terms_service.replace_periods(
        session, uuid.UUID(loan["id"]), test_workspace.id, _periods(_fixed(date(2025, 6, 15)))
    )

    retyped = await _patch(client, auth_headers, loan, type="checking")
    cleared = await _patch(client, auth_headers, loan, loan_first_payment_date=None)

    assert retyped.status_code == 400 and "contract periods" in retyped.json()["detail"]
    assert cleared.status_code == 400 and "first payment date" in cleared.json()["detail"]


@pytest.mark.asyncio
async def test_a_euribor_period_without_an_index_method_is_stored_as_monthly_average(
    client: AsyncClient, auth_headers
):
    loan = await _loan(client, auth_headers)
    base = f"/api/accounts/{loan['id']}/loan-periods"
    period = {"start_date": FIRST.isoformat(), "rate_type": "indexed", "index_code": "EURIBOR_6M", "spread": "1"}

    put = await client.put(base, headers=auth_headers, json={"periods": [period]})

    assert put.status_code == 200, put.text
    assert put.json()[0]["index_method"] == "monthly_average"
    assert (await client.get(base, headers=auth_headers)).json()[0]["index_method"] == "monthly_average"


@pytest.mark.asyncio
async def test_a_fixing_index_method_round_trips(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)
    base = f"/api/accounts/{loan['id']}/loan-periods"
    period = {
        "start_date": FIRST.isoformat(),
        "rate_type": "indexed",
        "index_code": "EURIBOR_12M",
        "spread": "1",
        "index_method": "fixing",
    }

    put = await client.put(base, headers=auth_headers, json={"periods": [period]})

    assert put.status_code == 200, put.text
    assert put.json()[0]["index_method"] == "fixing"
    assert (await client.get(base, headers=auth_headers)).json()[0]["index_method"] == "fixing"


@pytest.mark.asyncio
async def test_an_unknown_index_method_is_rejected(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)
    period = {
        "start_date": FIRST.isoformat(),
        "rate_type": "indexed",
        "index_code": "EURIBOR_6M",
        "spread": "1",
        "index_method": "daily",
    }

    put = await client.put(f"/api/accounts/{loan['id']}/loan-periods", headers=auth_headers, json={"periods": [period]})

    assert put.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "period",
    [
        _fixed(FIRST, index_method="fixing"),
        _indexed(FIRST, "CUSTOM", reset_months=3, index_method="monthly_average"),
    ],
    ids=["fixed", "custom"],
)
async def test_only_a_euribor_period_has_an_index_method(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace, period: dict
):
    loan = await _loan(client, auth_headers)
    account_id = uuid.UUID(loan["id"])

    with pytest.raises(ValueError, match="index_method"):
        await loan_terms_service.replace_periods(session, account_id, test_workspace.id, _periods(period))

    assert await loan_terms_service.list_periods(session, account_id, test_workspace.id) == []


@pytest.mark.asyncio
async def test_a_fixing_period_reads_the_resets_own_month(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    # The period from the first payment starts with the loan, a month before it:
    # its first reset is in that month.
    anchor = add_months(FIRST, -1).replace(day=1)
    loan = await _loan(client, auth_headers)
    account = await session.get(loan_terms_service.Account, uuid.UUID(loan["id"]))
    assert account is not None
    await _publish(
        session,
        "EURIBOR_6M",
        {add_months(anchor, -2): "2.1", add_months(anchor, -1): "2.2", anchor: "2.3"},
    )

    for method, expected_old in (("fixing", False), ("monthly_average", True)):
        await loan_terms_service.replace_periods(
            session,
            account.id,
            test_workspace.id,
            _periods(_indexed(FIRST, index_method=method)),
        )
        _, values, _, _ = await loan_terms_service.schedule_inputs(session, account)
        assert (("EURIBOR_6M", anchor) in values) is True
        assert (("EURIBOR_6M", add_months(anchor, -2)) in values) is expected_old


@pytest.mark.asyncio
async def test_a_fixing_loan_lists_the_past_resets_still_to_confirm(
    client: AsyncClient, auth_headers, session: AsyncSession, test_workspace: Workspace
):
    first = _first_payment(8)
    # The loan starts a month before its first payment: that is its first reset.
    start = add_months(first, -1)
    second = add_months(start, 6)
    loan = await _loan(client, auth_headers, loan_first_payment_date=first.isoformat(), loan_term_months=36)
    account_id = uuid.UUID(loan["id"])
    await loan_terms_service.replace_periods(
        session, account_id, test_workspace.id, _periods(_indexed(first, index_method="fixing"))
    )
    await _publish(session, "EURIBOR_6M", {start.replace(day=1): "2.2", second.replace(day=1): "2.4"})
    await loan_terms_service.replace_overrides(
        session, account_id, test_workspace.id, _overrides({"effective_date": start, "rate": "3.25"})
    )

    body = (await _schedule(client, auth_headers, loan)).json()

    assert body["configured"] is True
    assert body["rates_to_confirm"] == [second.isoformat()]
    by_due = {row["due_date"]: row["rate_estimated"] for row in body["installments"]}
    assert by_due[first.isoformat()] is False
    # The instalment due on the second reset pays for the month before it.
    assert by_due[second.isoformat()] is False
    assert by_due[add_months(second, 1).isoformat()] is True
    assert by_due[add_months(second, 2).isoformat()] is True


@pytest.mark.asyncio
async def test_a_schedule_that_is_not_computed_has_nothing_to_confirm(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers, loan_term_months=None)

    body = (await _schedule(client, auth_headers, loan)).json()

    assert body["configured"] is False
    assert body["rates_to_confirm"] == []
