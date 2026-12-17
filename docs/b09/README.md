# B09 · Expected Reimbursement and Variance Engine — what is built

Spec: `B09 - Implementation Spec.md` (this folder). **Phase B09A, read-only.
The bot flags; people fight. Nothing is written in eCW or in the portal,
and the B09 visits neither: it works on what the B06 already read.**

## The rules — `src/reimbursement/rules.py` (pure functions)

For a FINALIZED claim of an out-of-network payer (phase A: Blue Shield):

| # | Rule | Flag when it fails |
|---|---|---|
| 1 | Allowed total ≥ 50 % of billed total | `FLAG_UNDER_50` |
| 2 | Vitamin C — a J3490 line, told by its **billed amount** — not denied (allowed $0.00) | `FLAG_VITC_DENIED` |
| 3 | No administration code denied | `FLAG_ADMIN_DENIED` |

- Any flag → **`SHOULD_FIGHT`**; none → **`NO_FIGHT`**.
- Nothing allowed on any line → **`FULL_DENIAL`**: a denial, not an
  underpayment. The B06 works it (its note and "Payer Contact"); it is not
  counted as should fight.
- A J3490 whose amount is in no list → `J3490_UNKNOWN_AMOUNT`: shown, never
  an alert.
- A line allowed and paid $0.00 because it went to the deductible is **not**
  denied.
- Without a result: `NO_PAYER_DATA` (the B06 has not looked it up),
  `NOT_FINALIZED`, `READ_INCOMPLETE`, `IN_NETWORK_SKIPPED`, `CIGNA_SKIPPED`,
  `OTHER_PAYER_SKIPPED`.

## Configuration — `data/reimbursement.json`

`threshold` (0.50) · `basis` ("allowed" or "paid") · `j3490.vitamin_c_amounts`
(["900.00"] — the list is pending) · `j3490.other_amounts` ($125
methylcobalamin, $40 B complex) · `admin_codes` (96365, 96366, 96367, 96368,
96375 — 96374 is not in it until confirmed) · `min_worth_fighting` ·
`in_network` · `excluded` · `cigna_threshold` (0.40) · `payers` ·
`posted_statuses`.

After changing a list: Run & log → **Check everything again** (`redo: true`).

## The tab — "Reimbursement" (All bots → Payments)

`/api/reimbursement`, `/api/reimbursement.csv`
(`?show=should_fight|no_fight|full_denial|no_data|other_payer`).
Per claim: the payer claim, billed / allowed / paid and their shares, each
rule's result, the J3490 lines with their drug, the administration codes,
the bot's result and why.

**"Should fight" / "No fight" only record a person's decision**
(`POST /api/reimbursement/decision` → `run.decide`): who and when, beside the
bot's result, in `helixona-reimbursement`. Nothing is queued or written
anywhere else. A read-only (viewer) PIN cannot decide. Where a person has
spoken, their word is what the tiles count. A decision stays with the check
it was made on: if the payer finalizes another claim, the check is new.

## Running it

- **B09 · Check these claims** — `reimbursement_review` with
  `{"claims": [...], "named_only": true}`.
- **Batch** — no claims: every Blue Shield claim the B06 found FINALIZED and
  that has no check yet, or whose payer claim changed.
- **B09 check** (phase 0, in the Payer Status tab) — the same rules, to the
  log only.

No browser is opened. The data comes from `helixona-payer-status` (B06);
the claim's eCW status today, for "payment posted in eCW", from
`helixona-claim-ledger`. **No service and no schedule are installed.**

## Tests

`tests/test_reimbursement.py`: claims 136 (SHOULD_FIGHT, 22.7 %), 2524 and
4886 (FULL_DENIAL) as the B06 read them on 2026-12-17; the example of the
meeting (billed $2,742.50, paid $2,000, a $125 J3490 denied → NO_FIGHT);
each rule; the run; the decisions; the tab.

## Pending (spec, section 8)

The vitamin C amounts · the fifth administration code and 96374 · allowed
or paid as the basis · what "vitamin C paid correctly" means (a floor per
line) · the minimum worth fighting · United Healthcare and the in-network
payers.
