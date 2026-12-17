# B04 — Open claim surveillance: what is built

Spec: `B04 - Implementation Spec.md` in this folder. It is built on the
B02's reader (`docs/b02/README.md`): one opening of a claim feeds both tabs.

## Pieces

| Piece | Where |
|---|---|
| Header, "Last Updated By" box, Follow Up Logs | `src/ecw/follow_up_logs.py` |
| The reader, extended: header + notes + Billing Logs in one opening; the second look | `src/claimlogs/run.py` |
| The rules: open, last work, the two ages, alerts, order, owner | `src/surveillance/rules.py` |
| What can be changed without code | `data/claim_surveillance.json` (and `data/claim_tat.json`) |
| Tab "Surveillance", `/api/surveillance`, `/api/surveillance.csv[?category=…]` | `dashboard.py` |
| Phase 0 probe (kept for diagnosis) | `src/surveillance/probe.py` |

## What it reads, and when

- **Whole reading** (a new claim, a changed status, a claim read before its
  notes were, a named claim): header (Claim Date), the box, the Follow Up
  Logs window (closed with Close), Claim Status and Claim Submission.
  About 16 s. A reading that is not whole is not kept.
- **Second look** (a claim the ledger would alert on, or about to pass its
  TAT; not one looked at today): the claim is opened and only the box is
  read — on the five claims of the probe it was the latest note, to the
  second. About 8–9 s, not measured yet.
- A batch opens at most `max_claims`: whole readings first, then second
  looks, the oldest alerts first. What it did not reach shows "looked at N
  day(s) ago".

## Rules (defaults, all in the two JSON files)

- Open = status not in `closed` (Paid in Full, Settled).
- Last work = the later of the last note and the last status change.
- NEVER_FOLLOWED_UP: notes read, and none. OVERDUE: more days since the
  last work than the status's TAT (business days where the TAT is).
- TAT: the sheet of 2026-12-01; a status it lacks takes the SOP sheet's
  (`sop_tat`); else no TAT (never overdue, still "never followed up").
- Order: alerts first; oldest by service date (`sort_by`), then balance.
- Owner: the SOP sheet's Category; the person per status (`owner`) is empty.
- "Alerted N times since": counted once a day by a batch run.

## Read-only

Clicked: the Follow up panel's Logs button and that window's Close, plus
what the Billing Logs reader clicks, and Cancel on the claim. Never Print,
Claims Logs, OK or F6–F8 (tests). A note's words are not kept or logged:
who, when, how long.

## Not decided / not built

- Which age orders the list; whether "never followed up" should alert on
  a claim created days ago; the person per status; statuses with no
  category (the SOP rows not seen); what to do with claims in retired
  statuses (marked RETIRED_STATUS, watched like the rest).
- Alerts by e-mail or Teams: the tab and the CSV only.
- The nightly schedule and the reader's own bot: prepared for the B02,
  installed by nothing.
- With thousands of open claims alerting, the second looks of one night do
  not reach them all: the budget per night is to be set once it is measured.
