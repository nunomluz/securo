# 0068. An early repayment's principal is not an expense

- Status: Accepted
- Date: 2026-11-23
- Origin: early repayments of a mortgage, recorded from the transaction that paid them
- Extends: [0011](0011-logic-lives-in-services.md)

## Context

A bank payment can be marked as an early repayment of a loan: its mortgage breakdown (`MortgagePaymentAllocation` with `kind = "early_repayment"`) splits the debit into principal, a fee and maybe interest. The principal is posted to the loan and cuts the debt; it is money moved between the person's own accounts, not money spent. Counting the whole debit as an expense would show a 10 000 € early repayment as a month of 10 000 € spending. Regular instalments already count in full under their category, and people who use breakdowns today rely on those numbers.

## Decision

- The principal of an early-repayment breakdown is left out of income and expense. The fee and any interest still count, under the payment's category. A regular breakdown is unchanged: its whole debit counts, as before.
- The rule lives in `backend/app/services/_query_filters.py`, beside the rest of what counts as income and expense (ADR 0011):
  - `early_repayment_principal()` is the row's early-repayment principal: a correlated sum built by `early_repayment_principal_of` in `backend/app/models/mortgage_payment_allocation.py`, counted for any row status.
  - `pnl_share(expr)` scales an amount of the row to the part that counts. For a row without an early repayment it returns `expr` itself.
  - The `line_*` helpers (`line_amount`, `line_amount_primary`, `line_amount_account` and their fallbacks) apply `pnl_share` to a plain row. A row with a breakdown can never have category lines.
  - Loops over loaded rows read `Transaction.early_repayment_principal`, a deferred `column_property` in `backend/app/models/transaction.py`. Reading it unloaded raises, so a loop that forgets `undefer` fails rather than counting the principal. `pnl_fraction(tx)` is the Python version used by `user_pnl_parts`.

## Consequences

- Surfaces that follow the rule: the dashboard (summary, spending by category, trend, forecast), the income and expense reports, the category statement, budgets (actuals and forecast), the cash-flow report, the transaction calendar's income and expense, per-account P/L summaries, report plugins (query reports and the `my_share_amount` inputs of code reports, ADR 0028), the accountant export's P/L summary, and the transaction list footer. In the footer the principal appears under "excluded".
- Group-split shares are shares of the whole debit, so P/L sums of them use `pnl_share(TransactionSplit.share_amount)`: each member keeps their part of what counts.
- Balances keep the whole amount by design: account balances, group balances, settlements and the group and payee summaries do not go through the P/L helpers, because a balance is what moved, not what was spent.
- These deliberately keep the whole amount, through the helpers' `pnl=False`:
  - the accountant export's ledger rows;
  - the MCP `aggregate` tool, which sums transactions as they are;
  - the cash-flow Sankey's investments node.
- A new P/L aggregation that sums a raw amount (not a `line_*` helper) has to wrap it in `pnl_share`. A new loop over loaded rows has to load `early_repayment_principal`.
- Open question for upstream: applying the same rule to regular instalments, so that loan principal is never an expense and only interest and fees are. This is more correct for an expense view, but it moves the numbers of everyone who already uses mortgage breakdowns, so it belongs in its own issue and pull request.

## Enforced by

`backend/tests/test_early_repayment_reporting.py`, rerun on PostgreSQL by `backend/tests/test_early_repayment_reporting_postgres.py`. It checks the fee-only totals on each surface, that a regular breakdown counts in full, group splits, the code-report input and the list footer.
