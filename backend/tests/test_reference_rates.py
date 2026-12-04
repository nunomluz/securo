import csv
import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.loan_contract_period import LoanContractPeriod
from app.models.reference_rate import ReferenceRate
from app.providers import ecb_euribor
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services import reference_rate_service
from app.services.loan_schedule import add_months

FIXTURE = Path(__file__).parent / "fixtures" / "ecb_euribor_3m.csv"


@pytest.fixture
def ecb(monkeypatch):
    """Serve the recorded response from startPeriod on and log every request; no network."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        header, *rows = list(csv.reader(io.StringIO(FIXTURE.read_text())))
        column = header.index("TIME_PERIOD")
        out = io.StringIO()
        csv.writer(out).writerows(
            [header, *(row for row in rows if row[column] >= request.url.params["startPeriod"])]
        )
        return httpx.Response(200, text=out.getvalue())

    real = httpx.AsyncClient
    monkeypatch.setattr(
        ecb_euribor.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return requests


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setattr(
        reference_rate_service,
        "get_settings",
        lambda: type("S", (), {"euribor_sync_enabled": True})(),
    )


def _period(account, workspace, code, start, **extra):
    return LoanContractPeriod(
        workspace_id=workspace.id,
        loan_account_id=account.id,
        start_date=start,
        rate_type="indexed",
        index_code=code,
        spread=Decimal("1"),
        reset_months=3,
        **extra,
    )


async def test_the_provider_reads_monthly_averages(ecb):
    rates = await EcbEuriborProvider().fetch_monthly("EURIBOR_3M", date(2025, 1, 1))
    assert rates[date(2025, 1, 1)] == Decimal("2.7042727")
    assert all(isinstance(v, Decimal) for v in rates.values())
    assert set(rates) == {date(2025, 1, 1), date(2025, 2, 1), date(2025, 3, 1)}
    request = ecb[0]
    assert request.url.path.endswith("/FM/M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA")
    assert request.url.params["startPeriod"] == "2025-01"
    assert request.url.params["format"] == "csvdata"


async def test_a_non_finite_value_is_not_a_rate(monkeypatch):
    body = (
        "TIME_PERIOD,OBS_VALUE\n"
        "2025-01,NaN\n"
        "2025-02,Infinity\n"
        "2025-03,2.5\n"
    )
    real = httpx.AsyncClient
    monkeypatch.setattr(
        ecb_euribor.httpx,
        "AsyncClient",
        lambda **kw: real(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)), **kw
        ),
    )

    rates = await EcbEuriborProvider().fetch_monthly("EURIBOR_3M", date(2025, 1, 1))

    assert rates == {date(2025, 3, 1): Decimal("2.5")}


async def test_a_failed_request_does_not_leak_the_url(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        ecb_euribor.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(503)), **kw),
    )
    with pytest.raises(ValueError, match="Euribor provider request failed") as exc:
        await EcbEuriborProvider().fetch_monthly("EURIBOR_3M", date(2025, 1, 1))
    assert "ecb.europa.eu" not in str(exc.value)


async def test_sync_fetches_only_the_tenors_loans_use(
    session, test_account, test_workspace, ecb, switch_on
):
    test_account.loan_first_payment_date = date(2025, 3, 15)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 3, 15)))
    session.add(_period(test_account, test_workspace, "CUSTOM", date(2026, 1, 1)))
    await session.commit()

    # The period from the first payment covers the loan from Feb 15, and that
    # first reset reads the month before it.
    needed = await reference_rate_service.needed_indices(session)
    assert needed == {"EURIBOR_3M": date(2025, 1, 1)}

    written = await reference_rate_service.sync_euribor(session)
    assert written == 3
    assert [r.url.path.split("/")[-1] for r in ecb] == ["M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA"]
    assert ecb[0].url.params["startPeriod"] == "2025-01"
    rows = (await session.execute(select(ReferenceRate))).scalars().all()
    assert {r.index_code for r in rows} == {"EURIBOR_3M"}
    assert all(r.source == "ecb" and r.fetched_at is not None for r in rows)
    jan = next(r for r in rows if r.period == date(2025, 1, 1))
    assert jan.value == Decimal("2.704273")


async def test_sync_is_idempotent(session, test_account, test_workspace, ecb, switch_on):
    test_account.loan_first_payment_date = date(2025, 2, 1)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    await session.commit()

    assert await reference_rate_service.sync_euribor(session) == 3
    assert await reference_rate_service.sync_euribor(session) == 0
    rows = (await session.execute(select(ReferenceRate))).scalars().all()
    assert len(rows) == 3


async def test_sync_does_nothing_when_switched_off(session, test_account, test_workspace, ecb):
    test_account.loan_first_payment_date = date(2025, 2, 1)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    await session.commit()

    assert await reference_rate_service.sync_euribor(session) == 0
    assert ecb == []
    assert (await session.execute(select(ReferenceRate))).first() is None


async def test_sync_writes_a_value_the_ecb_revised(session, test_account, test_workspace, ecb, switch_on):
    test_account.loan_first_payment_date = date(2025, 2, 1)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    session.add(
        ReferenceRate(
            index_code="EURIBOR_3M", period=date(2025, 1, 1), value=Decimal("2.5"), source="manual",
            fetched_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    assert await reference_rate_service.sync_euribor(session) == 3
    session.expire_all()
    jan = (
        await session.execute(select(ReferenceRate).where(ReferenceRate.period == date(2025, 1, 1)))
    ).scalar_one()
    assert (jan.value, jan.source) == (Decimal("2.704273"), "ecb")


async def test_a_fixing_period_from_the_first_payment_reads_its_own_month(
    session, test_account, test_workspace
):
    test_account.loan_first_payment_date = date(2025, 3, 15)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 3, 15), index_method="fixing"))
    await session.commit()

    assert await reference_rate_service.needed_indices(session) == {"EURIBOR_3M": date(2025, 2, 1)}


async def test_a_period_of_a_loan_without_a_first_payment_reads_nothing(session, test_account, test_workspace):
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 3, 15)))
    await session.commit()

    assert await reference_rate_service.needed_indices(session) == {}


async def test_a_loan_whose_resets_are_ahead_asks_from_a_published_month(
    session, test_account, test_workspace, ecb, switch_on
):
    later = add_months(app_today().replace(day=15), 24)
    test_account.loan_first_payment_date = app_today().replace(day=15)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", later))
    await session.commit()

    await reference_rate_service.sync_euribor(session)

    published = add_months(app_today().replace(day=1), -2)
    assert ecb[0].url.params["startPeriod"] == f"{published.year:04d}-{published.month:02d}"


async def test_one_tenor_failing_leaves_the_others_to_sync(
    session, test_account, test_workspace, switch_on
):
    test_account.loan_first_payment_date = date(2025, 2, 1)
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    session.add(_period(test_account, test_workspace, "EURIBOR_6M", date(2025, 8, 1)))
    await session.commit()

    class Provider(EcbEuriborProvider):
        async def fetch_monthly(self, index_code: str, start: date) -> dict[date, Decimal]:
            if index_code == "EURIBOR_3M":
                raise ValueError("Euribor provider request failed")
            return {date(2025, 1, 1): Decimal("2.6")}

    assert await reference_rate_service.sync_euribor(session, Provider()) == 1
    rows = (await session.execute(select(ReferenceRate.index_code))).scalars().all()
    assert rows == ["EURIBOR_6M"]


async def test_a_short_row_in_the_feed_is_skipped(monkeypatch):
    body = "TIME_PERIOD,OBS_VALUE\n2025-01\n2025-02,2.5\n"
    real = httpx.AsyncClient
    monkeypatch.setattr(
        ecb_euribor.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)), **kw),
    )

    rates = await EcbEuriborProvider().fetch_monthly("EURIBOR_3M", date(2025, 1, 1))

    assert rates == {date(2025, 2, 1): Decimal("2.5")}


def test_the_task_is_skipped_with_the_switch_off(monkeypatch):
    from app.tasks import reference_rate_tasks

    def no_sync():
        raise AssertionError("nothing runs with the switch off")

    monkeypatch.setattr(
        reference_rate_tasks, "get_settings", lambda: type("S", (), {"euribor_sync_enabled": False})()
    )
    monkeypatch.setattr(reference_rate_tasks, "_sync", no_sync)

    assert reference_rate_tasks.sync_euribor_rates() == {
        "skipped": True,
        "reason": "EURIBOR_SYNC_ENABLED is off",
    }


def test_the_beat_has_no_euribor_job_by_default(monkeypatch):
    from app.worker import optional_beat_entries

    monkeypatch.delenv("EURIBOR_SYNC_ENABLED", raising=False)
    assert "sync-euribor-rates-daily" not in optional_beat_entries()

    monkeypatch.setenv("EURIBOR_SYNC_ENABLED", "true")
    entry = optional_beat_entries()["sync-euribor-rates-daily"]
    assert entry["task"] == "app.tasks.reference_rate_tasks.sync_euribor_rates"
    assert entry["schedule"] == 60 * 60 * 24


# --- a loan that gets a Euribor period asks for the rates straight away ---

_LOAN = {
    "name": "Mortgage",
    "type": "loan",
    "balance": 10000,
    "currency": "EUR",
    "loan_kind": "mortgage",
    "loan_original_amount": 10000,
    "loan_interest_rate": 1,
    "loan_rate_period": "monthly",
    "loan_term_months": 12,
    "loan_amortization": "price",
    "loan_first_payment_date": "2025-01-15",
}


def _indexed_input(code="EURIBOR_6M"):
    return {"start_date": "2025-01-15", "rate_type": "indexed", "index_code": code, "spread": 1, "reset_months": 6}


@pytest.fixture
def queued(monkeypatch):
    from app.api import accounts as accounts_api
    from app.tasks import reference_rate_tasks

    class Calls(list):
        set_switch = None

    calls = Calls()
    monkeypatch.setattr(reference_rate_tasks.sync_euribor_rates, "delay", lambda *a, **k: calls.append(a))

    def set_switch(on: bool):
        monkeypatch.setattr(
            accounts_api, "get_settings", lambda: type("S", (), {"euribor_sync_enabled": on})()
        )

    set_switch(True)
    calls.set_switch = set_switch
    return calls


async def _new_loan(client, headers):
    response = await client.post("/api/accounts", headers=headers, json=_LOAN)
    assert response.status_code == 201, response.text
    return response.json()


async def _put_periods(client, headers, loan, periods):
    return await client.put(
        f"/api/accounts/{loan['id']}/loan-periods", headers=headers, json={"periods": periods}
    )


async def test_saving_a_euribor_period_queues_one_sync(client, auth_headers, queued):
    loan = await _new_loan(client, auth_headers)
    response = await _put_periods(client, auth_headers, loan, [_indexed_input()])
    assert response.status_code == 200, response.text
    assert queued == [()]


async def test_no_sync_is_queued_with_the_switch_off(client, auth_headers, queued):
    queued.set_switch(False)
    loan = await _new_loan(client, auth_headers)
    assert (await _put_periods(client, auth_headers, loan, [_indexed_input()])).status_code == 200
    assert queued == []


async def test_custom_and_fixed_periods_queue_nothing(client, auth_headers, queued):
    loan = await _new_loan(client, auth_headers)
    custom = _indexed_input("CUSTOM")
    fixed = {"start_date": "2025-06-15", "rate_type": "fixed", "fixed_rate": 3, "rate_period": "yearly_nominal"}
    response = await _put_periods(client, auth_headers, loan, [custom, fixed])
    assert response.status_code == 200, response.text
    assert queued == []


async def test_a_refinance_to_a_euribor_loan_queues_a_sync(client, auth_headers, queued):
    old = await _new_loan(client, auth_headers)
    response = await client.post(
        f"/api/accounts/{old['id']}/refinance",
        headers=auth_headers,
        json={
            "name": "New mortgage",
            "date": app_today().isoformat(),
            "loan_interest_rate": 2,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": (app_today() + timedelta(days=30)).isoformat(),
            "loan_amortization": "price",
            "periods": [
                {
                    "start_date": (app_today() + timedelta(days=30)).isoformat(),
                    "rate_type": "indexed",
                    "index_code": "EURIBOR_12M",
                    "spread": 1,
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    assert queued == [()]


async def test_a_failing_queue_does_not_fail_the_request(client, auth_headers, monkeypatch):
    from app.api import accounts as accounts_api
    from app.tasks import reference_rate_tasks

    def boom(*a, **k):
        raise RuntimeError("broker down")

    monkeypatch.setattr(reference_rate_tasks.sync_euribor_rates, "delay", boom)
    monkeypatch.setattr(accounts_api, "get_settings", lambda: type("S", (), {"euribor_sync_enabled": True})())
    loan = await _new_loan(client, auth_headers)
    response = await _put_periods(client, auth_headers, loan, [_indexed_input()])
    assert response.status_code == 200, response.text
