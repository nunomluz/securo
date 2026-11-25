# 0069. A rule can split a mortgage payment

- Status: Accepted
- Date: 2026-11-25
- Origin: feat/variable-rate-loans
- Extends: [0011](0011-logic-lives-in-services.md), [0066](0066-loan-contract-periods.md)

## Context

A monthly mortgage payment leaves the bank account as one debit. Its breakdown into principal and interest (`MortgagePaymentAllocation`, with the principal posted to the loan) was only ever typed by hand, once a month, for every loan. The loan now knows its rate in force on any date (ADR 0066) and its ledger knows what is owed, so the split can be computed. Rule actions so far only set fields of the row they match; they never wrote another row, and Securo still creates no transactions on its own.

## Decision

- A rule action `{"op": "split_loan_payment", "value": "<loan account id>"}`. Saving the rule (`rule_service.validate_rule_definition`) accepts only a loan in the workspace that is linked to a property and not connected to a bank. It is not in the plugin manifest's `ActionOp`: a plugin cannot know an account id. `rule_engine.apply_rule_actions` ignores it; it is not a field.
- On a new or settling transaction, the first matching rule with the action, by priority, names the loan; "apply to existing" for one rule (`apply_single_rule`) uses that rule's loan, as it already applies only that rule's field actions. After the rules ran, `rule_service._split_loan_payment` saves one regular part through `mortgage_service.replace_allocations(commit=False)`, figures from `mortgage_service.suggest_payment_split`. The caller commits, as for every other rule effect.
- It splits only a real, persisted, posted, not ignored debit, not a transfer leg, with no category lines and no mortgage split yet, in the loan's currency, paid from an account that is not a loan, when the suggestion exists, its rate is confirmed (a published value or an override, never a projected or estimated one) and `mortgage_service.posts_principal` holds. Otherwise, or when the service refuses the split, the row is left unsplit and the person can split it by hand.
- It runs where rules run on real rows: `apply_rules_to_transaction` (import, sync, manual create, recurring), `apply_rules_to_settled_transaction` (a pending row splits when it posts), a charge folded into a recurring placeholder (import and sync take the loan from `preview_rules_and_loan` and call `split_loan_payment` on the placeholder), `apply_single_rule` and `apply_all_rules` ("apply to existing", oldest payment first, since each split's principal is the next one's balance). Previews (`preview_rules_for_transaction`, `preview_rule`) never split.
- A split across categories wins over the mortgage split: `apply_rules_to_transaction(split_loan_payments=False)` leaves it out for an imported row that brings its own split, and for a charge a split recurring bill claims (`category_line_service.bill_split_claims`, import and sync), whose parts `apply_template_split` hands over afterwards. A placeholder that already has parts is never split.

## Consequences

- A rule may now write rows other than the one it matched, of this one kind: the breakdown and its principal entry. Any further kind needs its own ADR.
- An existing split is never replaced, by a rule or by "apply to existing", and a split made by a rule is never recomputed when a rate is entered later.
- A wrong confirmed rate posts a wrong principal; the split is edited or removed by hand as any other.

## Enforced by

`backend/tests/test_rule_loan_payment_split.py`.
