# 0067. Euribor comes from the ECB Data Portal, behind one switch, off by default

- Status: Accepted
- Date: 2026-11-23
- Origin: loans indexed to Euribor, whose rate should follow the published index without typing it in
- Extends: [0016](0016-outbound-calls-and-no-telemetry.md)

## Context

A loan with a Euribor period (ADR 0066) needs the published monthly values to compute its schedule. Typing them in as overrides works but is tedious, and the values are public. The ECB Data Portal publishes the monthly averages without a key or an account.

## Decision

`EURIBOR_SYNC_ENABLED` (off by default) turns on a daily job, also queued right after a loan gets a Euribor period, that fetches the monthly Euribor averages and stores them in `reference_rates` with `source="ecb"`. The job fetches only the tenors some loan period uses, from the earliest month a period can read: its first reset (a period from the first payment starts with the loan, a month before it), stepped back by the period's lookback for a monthly-average period; a fixing period reads the reset's own month. It never asks from later than two months ago, the latest month the ECB is sure to have published, so a loan whose resets are all ahead still gets a value to carry forward. Off, no job is scheduled, nothing is imported, and `sync_euribor` returns without a request even if the task is enqueued by hand.

The call, added to the list of ADR 0016:

| Call | Where | Happens only when |
|---|---|---|
| ECB Data Portal (Euribor) | `providers/ecb_euribor.py` | `EURIBOR_SYNC_ENABLED` and a loan with a Euribor period; daily, and right after a loan gets one |

The request is a plain `GET` of `https://data-api.ecb.europa.eu/service/data/FM/M.U2.EUR.RT.MM.EURIBOR{1M|3M|6M|1Y}D_.HSTA?format=csvdata&startPeriod=YYYY-MM`. The series key and the CSV columns were confirmed against the live service on 2026-11-23: the response has a header row with, among others, `TIME_PERIOD` (`2025-01`) and `OBS_VALUE` (a percent, seven decimals, for example `2.7042727`). Values are rounded to the six decimals `reference_rates.value` keeps. A row that does not parse is skipped. The request carries nothing about the instance, a workspace or a loan.

## Consequences

- To know which tenors to fetch, the job reads loan contract periods one workspace at a time (ADR 0043), but only index codes and dates, never amounts or names. The values it stores are shared, so it writes them once for the instance, like FX rates.
- A value is rewritten when the ECB later revises it; an unchanged value is not touched, so a repeat run writes nothing. Values are upserted, so two runs that overlap both finish.
- A failed fetch raises `ValueError("Euribor provider request failed")` without the URL; the job logs it, carries on with the other tenors, and the next daily run retries.
- A Euribor period's `index_method` is `monthly_average` or `fixing`. Values are applied rounded to 3 decimals, as banks apply them. A fixing-day contract is estimated from the ECB monthly average of the reset's own month and marked estimated (`rate_estimated`, and the reset in `rates_to_confirm` once it is past) until the person enters the bank's rate as an override, because no free daily source exists (EMMI requires registration, a 25-day delay, non-commercial use and no redistribution).
- Without the switch nothing changes for anyone: rates come from overrides.

## Enforced by

`backend/tests/test_reference_rates.py`: the provider's parsing against a recorded response, fetching only the tenors loans use from the month they read, idempotent upserts and revisions, no HTTP call with the switch off, and no beat entry by default. `backend/tests/test_reference_rates_postgres.py`: overlapping runs. `backend/tests/test_row_security_postgres.py`: the job reads loans one workspace at a time.
