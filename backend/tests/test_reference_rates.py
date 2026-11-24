from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.models.loan_contract_period import LoanContractPeriod
from app.models.reference_rate import ReferenceRate
from app.providers import ecb_euribor
from app.providers.ecb_euribor import EcbEuriborProvider
from app.services import reference_rate_service

FIXTURE = Path(__file__).parent / "fixtures" / "ecb_euribor_3m.csv"


@pytest.fixture
def ecb(monkeypatch):
    """Serve the recorded response and log every request; no network."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=FIXTURE.read_text())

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
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 3, 15)))
    session.add(_period(test_account, test_workspace, "CUSTOM", date(2026, 1, 1)))
    await session.commit()

    needed = await reference_rate_service.needed_indices(session)
    assert needed == {"EURIBOR_3M": date(2025, 2, 1)}  # one month of lookback

    written = await reference_rate_service.sync_euribor(session)
    assert written == 3
    assert [r.url.path.split("/")[-1] for r in ecb] == ["M.U2.EUR.RT.MM.EURIBOR3MD_.HSTA"]
    assert ecb[0].url.params["startPeriod"] == "2025-02"
    rows = (await session.execute(select(ReferenceRate))).scalars().all()
    assert {r.index_code for r in rows} == {"EURIBOR_3M"}
    assert all(r.source == "ecb" and r.fetched_at is not None for r in rows)
    jan = next(r for r in rows if r.period == date(2025, 1, 1))
    assert jan.value == Decimal("2.704273")


async def test_sync_is_idempotent(session, test_account, test_workspace, ecb, switch_on):
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    await session.commit()

    assert await reference_rate_service.sync_euribor(session) == 3
    assert await reference_rate_service.sync_euribor(session) == 0
    rows = (await session.execute(select(ReferenceRate))).scalars().all()
    assert len(rows) == 3


async def test_sync_does_nothing_when_switched_off(session, test_account, test_workspace, ecb):
    session.add(_period(test_account, test_workspace, "EURIBOR_3M", date(2025, 2, 1)))
    await session.commit()

    assert await reference_rate_service.sync_euribor(session) == 0
    assert ecb == []
    assert (await session.execute(select(ReferenceRate))).first() is None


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
