# B06 · Payer Status Inquiry Assistant — what is built

Spec: `B06 - Implementation Spec.md` (this folder). **Phase A only: the bot
proposes, a person decides. Nothing is written in eCW, and the review task
does not open eCW at all.**

## What it does

For each claim it looks up (Blue Shield of California):

1. **Find** the payer's claims for the visit in Provider Connection →
   Claims → Check claim status (`src/payerstatus/portal.py`, `find`):
   1. "Patient number" = the eCW claim number + the date of service (only
      with 4 or more characters — the box refuses fewer; no name is typed);
   2. last name + first name + the date of service;
   3. the date of service alone, rows told apart by the member;
   4. the names, 7 days either side; 5. the names, no dates.
   A row counts only if its date of service is the visit's.
2. **Take one** by the rule of section 3.4 (`rules.choose`): the most recent
   "Last modified"; on that date, the adjusted one over the denied; anything
   else is `AMBIGUOUS_PAYER_CLAIM` for a person.
3. **Read its detail**: received, billed, allowed, patient responsibility,
   paid, check date, every line, and the "Claim notes" that begin `LINE n`.
   The lines must add up to the claim, or it is `READ_INCOMPLETE`.
4. **Propose** (`rules.propose`):

   | What the portal shows | Outcome | Proposed status |
   |---|---|---|
   | Lines with allowed $0.00 | `DENIED_LINES` — a note, the denied lines grouped by reason | **Payer Contact** |
   | Finalized, nothing denied | `NO_ACTION` — the summary | none |
   | Not finalized (in process…) | `RECHECK` — look again in `recheck_days` | none |

5. **Store** the review in DynamoDB `helixona-payer-status` (`run.record`).

The note (section 3.6), first line = the idempotency mark:

```
[B06 · Blue Shield · claim <payer claim> · processed MM/DD/YYYY]
Allowed $… · Paid $… · Deductible $… · Copay $… · Coinsurance $… · Patient responsibility $…
Denied: all 9 lines · 96365, J3490 ×2, … · "<the payer's words, once>"
Please look into it — billing team. (B06 bot, MM/DD/YYYY)
```

## The tab — "Payer Status" (All bots → Claims)

`/api/payerstatus`, `/api/payerstatus.csv` (`?show=to_review|approved|rejected|needs_human`).
Per claim: the payer claim taken and why, the amounts, the denied lines by
reason, the proposed note and status, and **Approve / Reject / Edit note**.

**Approve only records the decision** (`POST /api/payerstatus/decision` →
`run.decide`): who and when, in the bot's own table. It queues nothing and
writes nothing in eCW. A read-only (viewer) PIN cannot decide. A decision
stays with the proposal it was made on: if the payer finalizes another
claim later, the new proposal is pending again and the old one goes to the
item's history.

## Running it

Run & log, tab Payer Status:

- **B06 · Read only these claims** — `payer_status_review` with
  `{"claims": ["136", "2524", "4886"], "named_only": true}`.
- **Batch** — no claims: the Blue Shield claims the Surveillance tab shows
  OVERDUE, the oldest first, not looked up in the last `skip_reviewed_days`,
  at most `max_claims`.

The task runs on the bot that reads the claim logs (today the Priority
bot). **No service and no schedule are installed.** One bot at a time uses
the portal (the seat of `src/eob/capture`); if the log says it waits for a
Blue Shield code, type it in the dashboard's code box.

## Configuration — `data/payer_status.json`

| Key | Default | Meaning |
|---|---|---|
| `statuses` | `[]` | eCW statuses to look up; empty = any that is OVERDUE |
| `only_overdue` | `true` | only claims the Surveillance rules show OVERDUE |
| `max_claims` | `50` | a batch's budget |
| `skip_reviewed_days` | `7` | a batch skips claims looked up this recently |
| `recheck_days` | `7` | "look again in N days" for claims still in process |
| `proposed_status` | `Payer Contact` | proposed when lines were denied |
| `writing` | `false` | Phase B switch. Writing to eCW is **not built** |

## Never

- In the portal: Export, Print, View EOB, the chat, attach or dispute.
- In eCW: nothing — it is not opened. (F6, F7, F8 and OK stay forbidden.)
- In the table, the journal or the note: a member's name, birth date, ID or
  address; the detail's "Claim message". A patient's name goes from the
  ledger to the portal's search box and nowhere else. In the journal a
  payer's claim number is its last six.

## Exceptions

`NOT_FOUND_IN_PORTAL`, `AMBIGUOUS_PAYER_CLAIM`, `NEEDS_HUMAN`,
`READ_INCOMPLETE`, `PORTAL_LOGIN_FAILED`. A run never stops for a claim.

## Tests

`tests/test_payer_status.py` (the portal's reading and the rule of choice)
and `tests/test_payer_status_phase1.py` (claims 136, 2524 and 4886 as the
probe of 2026-12-17 read them; the grouped note; selection; decisions).

## Not built yet (needs approval)

Phase B (writing the approved note and status in eCW), its own bot and
schedule, other payers, the export shortcut (section 5.3).
