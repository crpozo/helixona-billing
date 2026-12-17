# B02 — Submission monitor: what is built and how to turn it on

Spec: `B02 - Implementation Spec.md` in this folder.

## Pieces

| Piece | Where |
|---|---|
| Billing Logs reader (one Log Type, every page, each row once) | `src/ecw/billing_logs.py` |
| The claim-logs reader: list of claims, which to open, the ledger | `src/claimlogs/run.py` · task `claim_logs_sync` |
| The rules: parser, dates, days, TAT, exceptions | `src/submission/status_rules.py` |
| TAT table (from the Excel of 2026-12-01), aliases, holidays | `data/claim_tat.json` |
| Table | DynamoDB `helixona-claim-ledger`: `claim#<n>`, `_run`, `_summary`, `_history`, `_full` |
| Tab "Submission", `/api/submission`, `/api/submission.csv` | `dashboard.py` |
| Phase 0 probe (kept for diagnosis) | `src/submission/probe.py` · task `submission_probe` |

## Read-only

Clicked in eCW: search filters, the Billing Logs button, a Log Type radio,
Next, the logs window's own ✕, and Cancel on the claim. `NEVER_PRESS` names
OK, F6, F7 and F8; a test keeps them out of the code. "View Status Log" is
not used.

## Running it today

The reader's own bot is **not installed**. Until it is, the Submission tab
sends its tasks to the Priority bot (same eCW screens, read-only). While a
task runs, Priority does nothing else.

- **B02 · Read only these claims** — Run & log, with claim numbers. No list
  is read; about 11 s a claim.
- **Batch: new and changed claims** — reads the list, opens at most
  `max_claims` (300).
- **Begin a full pass** — every claim again, in batches; each later batch
  goes on where the last stopped.

## Turning on its own bot and the nightly run (not done)

    sudo bash -c 'ROLE=claimlogs bash /opt/helixona-agent/setup_denials_host.sh 108 6089'
    # allow inbound TCP 6089 on the security group
    bash infra/setup_claimlogs_schedule.sh            # shows what it would do
    APPLY=1 bash infra/setup_claimlogs_schedule.sh    # creates the schedule

`helixona-agent-claimlogs.service` is in `infra/` and is deliberately not in
`auto_deploy.sh` or `deploy_code.sh`: to keep it updated by the deploy, add
it to their lists when the bot is installed.

## Decided by the clinic (2026-12-18)

- **"Patient" keeps its TAT of 2 business days** and is shown as overdue past it.
- **The date a claim was sent is the Claim Submission log's** (Billing Logs →
  Claim Submission) — also for paper claims. Not the change to "Submitted",
  not a "Paper claim mailed" note.
  - Column **Sent**: the last entry of that log (the first is kept: CSV and
    tooltip), with its channel (paper / electronic) and its payer.
  - A claim with no entry in that log: the column is empty and says
    **no submission log**. The change of status is not put in its place —
    it has its own column, **Submitted**, which is as it was.

## Not decided yet (configurable in `data/claim_tat.json`)

- `1 Day` (Ready to Submit (Electronic)): calendar here; business?
- `3-5 business days`: alerts at 5.
- Holidays: none listed.
- Paid in Full and Settled are **closed** (decided 2026-12-16): shown with their dates, never overdue. The list is `closed` in the file.
- "Today" is the clinic's day (`timezone`, America/Los_Angeles), not the server's.
- Statuses with no TAT: shown as "no TAT".
- First or last Submitted / Clearinghouse Accepted on screen: the last is shown, the first is kept (CSV and tooltip).
- The time zone of eCW's log times: unknown; days are counted by date.

## Not built

- Follow Up Logs (B04) and its own trigger.
- Reading logs through `claimBillingLogsReport.jsp` without opening the claim: not looked into.
- The real rows of claims 2, 4 and 7: section 14.3 gives what was found on each, not their rows; the tests use rows of that shape.
