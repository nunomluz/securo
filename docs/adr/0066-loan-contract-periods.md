# 0066. A loan's rate comes from contract periods, overrides and a shared index table

- Status: Accepted
- Date: 2026-11-23
- Origin: mortgages whose rate changes over their life: fixed periods, Euribor plus a spread, renegotiations

## Context

A loan schedule assumed one rate for the whole life of the loan. A mortgage runs for decades and its rate changes: fixed for a while, then an index (Euribor) plus a spread that resets every few months, with renegotiations along the way. One rate on the account makes the schedule wrong as soon as any of that happens. Published index values are not workspace data: every workspace reads the same Euribor.

## Decision

A loan's terms are a timeline. `loan_contract_periods` holds the periods (a start date, fixed or indexed, the rate or the index with its spread and reset interval) and `loan_rate_overrides` holds the rate the person states the lender applied on a date; an override wins over a published index value for that date, and stands in for it when the index has not been published yet. Both carry `workspace_id`. `reference_rates` holds published index values by month and has no `workspace_id`; it is reference data shared by every workspace (listed with its reason in `tests/test_workspace_boundary_schema.py`).

The schedule is rebuilt from the timeline whenever it is read, in `backend/app/services/loan_schedule.py`; nothing stores the resulting instalments. `backend/app/services/loan_terms_service.py` replaces a loan's whole set of periods, or of overrides, in one call and validates the set as a whole. A loan with no periods delegates to `build_schedule` with the account's own terms, so plain loans give the schedule they always gave.

An instalment pays interest for the month before its due date, and takes the terms and rate in force when that month starts. A period, a reset or an override dated on a due date is first charged by the instalment after it, which is how lenders bill a new rate. An early repayment (ADR 0068) follows the same rule: one made on a due date lowers the balance the next instalment charges interest on. A period dated on the first payment date covers the loan from its start, a month before; an indexed one counts its resets from there, on the due dates' day of the month. A reset anchor later than a period's start moves its resets, not its start: the rate until the first reset is set when the period starts.

Routes: `GET|PUT /api/accounts/{id}/loan-periods`, `GET|PUT /api/accounts/{id}/loan-rate-overrides` (writes behind `current_writable_workspace`, an invalid set is a 422), and `GET /api/reference-rates?index_code=` (read only, open to any access token like the other reference data).

## Consequences

- Changing a period or an override changes every past and future instalment the next time the schedule is read; there is no history of earlier schedules.
- Replacing the set at once keeps the timeline consistent; there is no per-row edit route.
- A loan with periods keeps its type, and its first payment date moves only as far as its periods allow: the period dated on the first payment moves with it, and a later period, or an override, has to be changed on the loan first.
- An index value that is missing is reported by the schedule as missing and projected, not guessed silently.
- The index table is global, so filling it is an instance-level job, not a workspace one.

## Enforced by

`backend/tests/test_loan_timeline.py`: the schedule across periods, resets and overrides, and plain loans matching `build_schedule`. `backend/tests/test_loan_terms_service.py`: validation of sets, workspace isolation, the routes, the write gate and the token scope. `backend/tests/test_write_permission_coverage.py`: the two PUT routes carry a write gate.
