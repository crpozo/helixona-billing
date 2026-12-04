# Reminders — Blue Shield checks mailed to the patient

The operator (2026-11-12): *"Blue Shield: read if a new check arrives for
the patient; send a reminder to the patient or they will be charged credit
card."* The sixth bot: tab **💌 Reminders · Checks sent to patients**, unit
`helixona-agent-reminders`, display :105, noVNC 6086, queue
`SQS_QUEUE_URL_REMINDERS`, Chrome profile `browser-profile-reminders`, task
`patient_check_reminders` (src/reminders).

**The bot never charges a card.** It finds the checks, writes to the
patient, and lists the ones past the deadline for a person to decide.
Read-only in the Blue Shield portal and in eCW.

## The flow

1. **Blue Shield** — Claims → Check claim status → each Check/EFT: payee,
   amount, status, cashed date (the Remittance bot's reader). With
   `blue_shield: true` the run walks the portal itself; otherwise it uses
   the checks already on file (`helixona-eobs`).
2. **Made out to the patient** — the EOB says paid to the member, or the
   payee is the patient on the check's claim. Checks made out to Helixona or
   to a clinician are left out.
3. **Not at Helixona** — no scan, not in the Insurance Check Tracker, no
   payment in eCW (`helixona-checks`, written by Remittance's check
   reconciliation). A check Helixona holds is `received` and gets nothing.
   Run the Remittance reconciliation first, so a check the patient already
   handed in is not chased.
4. **The patient's e-mail** — kept from an earlier run, else the host's
   contact file, else eCW: the claim popup, then the patient's information
   window. No address → the row says `none on file` (call the patient).
5. **The reminder** — first notice when the check is first seen, then one
   every `reminder_every_days`, at most `max_reminders`; the last is the
   final notice. The deadline is `deadline_days` after the first notice and
   does not move. A check Blue Shield shows as cashed gets the "pay the
   amount" wording instead of "bring the check".
6. **Past the deadline** → `deadline passed`, no more e-mails. A person
   decides whether the card on file is charged.

## First run on the host (2026-11-16)

What the first test taught:

- The summary held floats and DynamoDB refused it ("Float types are not
  supported") — amounts are strings to the cent now.
- The newest checks carry no eCW claim (the portal walk pins a check to a
  claim by subscriber + DOS, and many do not pin). They are now matched by
  the patient's name: the claim on the check's DOS, else the patient's most
  recent claim — any claim of the patient opens the same patient record.
- A check issued days ago is still in the envelope: `in the mail` until
  `mail_days` (7) after the check date, unless Blue Shield shows it cashed.
- Without a sender the run says so once: set `from` in
  `data/patient_check_reminder.json`.

## Where the e-mail is (2026-11-17)

The operator: "you go inside Hub and check the email". The claim popup's
**Hub** button opens the Patient Hub; its header carries the patient's
mobile number and e-mail, and its Billing box says **Card on File** — a
card, or an "Add Card" button when there is none. The bot reads all three
and closes the Hub; the Info form is only the fallback.

A patient with **no card on file** gets `no_card_sentence` ("billed to you
as a patient balance") in place of `card_sentence`: the message never
promises a charge nobody can make. Not read keeps the card sentence. The
tab shows *no card on file* on the row and as a tile.

## Through OhMD (2026-11-25)

The operator: *"we have to send a message through here, not the SMS. We
need an integration."* The reminder now goes into the patient's own
conversation in **OhMD** (app.ohmd.io) — the inbox the team already reads —
and the patient's answer comes back there. `"channel": "ohmd"` in
`data/patient_check_reminder.json`; `"email"` brings back Amazon SES.

How (src/reminders/ohmd.py) — the bot drives the OhMD web app in its own
browser:

1. **Sign in** — the Chrome profile keeps the session. The first time, sign
   in on the bot's live screen (port 6086), or store
   `prod/helixona/ohmd_credentials` `{"username": "...", "password": "..."}`;
   a code or prompt is finished by a person on the live screen.
2. **Search the patient by name** and open the conversation.
3. **Prove it is the patient.** OhMD's Chat Details shows DOB, Mobile and
   ID/MRN; the MRN is eCW's account number, which the bot read on the
   Patient Hub. The account number must agree — or, when one side has none,
   the date of birth, or the mobile. **The name alone never sends a
   message**; an unproven conversation is listed for a person.
4. **Type the reminder** — the short wording (`ohmd_body`,
   `ohmd_cashed_body`), never in the internal Shared Notes box.
5. **Send**, and see the message in the thread.

**🧪 Test on 1 check** does steps 1–4, takes a screenshot
(`eob_post_ohmd_typed_<check>.png`), **clears the box and sends nothing**.

Each row shows the result: `OhMD: sent` · `typed` (a test) · `not found` ·
`unproven` · `failed`, with the reason on hover.

Not known yet, to tune on the first test: whether OhMD's search finds a
patient with no open chat, and the exact Send control. OhMD only texts
patients who have not opted out; an opted-out patient will show as a failed
send. OhMD also sells an HTTP API (API key, webhooks) that would replace
the clicking — it needs a key and its endpoint reference from OhMD.

## The clinic's wording (2026-11-30)

The message is the clinic's own text, received 2026-11-30, in
`data/patient_check_reminder.json` (`body`, used on both channels). The bot
fills `{first_name}`, `{insurance}`, `{check_number}`, `{check_date}` and
`{amount}` and changes nothing else. One wording for every case: a cashed
check and a patient without a card on file get the same text (option 2
covers the cashed check). The deadline is now **7 days** after the first
notice, as the message says. Later e-mails carry "Reminder:" in the subject;
in OhMD the same text is sent again.

The earlier per-case sentences (`card_sentence`, `no_card_sentence`, the
cashed wording) are gone from the file. eCW's *card on file* is still read
and shown on the tab: the text tells every patient the agreement authorizes
a charge to the card on file, and for a patient with none on file that is a
call for the clinic to make before the deadline passes.

## Stages

| stage | meaning |
|---|---|
| `in the mail` | issued less than `mail_days` ago — not chased yet |
| `to remind` | a reminder is due now; its draft is on the row |
| `reminded` | told, waiting for the patient |
| `deadline passed` | the deadline went by — a person decides on the card |
| `received` | the check is at Helixona |
| `voided` | Blue Shield voided or stopped the check |

## Nothing is e-mailed by default

| run card | what it does |
|---|---|
| 🧪 Test on 1 check | one check, e-mail looked up, draft written. Type your own address to get that one message as `[TEST]`; it counts nothing |
| 🔎 Find new checks and draft | walks the portal, drafts every reminder due. No e-mail |
| 💌 Send the reminders | e-mails the patients (asks for confirmation first) |

Task body: `since` · `blue_shield` · `limit_checks` · `check_eft` · `ecw`
(default true) · `send` (default false) · `test_to` · `limit` · `today`.

## Wording and numbers

`data/patient_check_reminder.json`: `mail_days` (7), `deadline_days` (14),
`reminder_every_days` (5), `max_reminders` (3), `clinic`, `phone`, `from`,
and the text (`subject`, `body`, `final_subject`, `cashed_subject`,
`cashed_body`). Placeholders: `{first_name}` `{clinic}` `{check_number}`
`{check_date}` `{amount}` `{dos_phrase}` `{deadline}` `{phone_phrase}`.

Before the first real send, the clinic should confirm: the card sentence
matches the financial policy the patient signed; the patient agreed to be
contacted by e-mail; the sender address is the one patients should reply to.

## Host, once

    sudo bash -c 'ROLE=reminders bash /opt/helixona-agent/setup_denials_host.sh 105 6086'

creates display :105, VNC 5906, noVNC 6086, the queue
`helixona-agent-tasks-reminders` and `SQS_QUEUE_URL_REMINDERS` in `.env`,
and restarts the bot and the dashboard. Open TCP 6086 on the security group
for the live screen.

E-mail goes through Amazon SES, like the unlocked-notes notices: the sender
(`from` in the policy file, else the roster's `from`, else `NOTIFY_FROM`)
must be verified in SES, the role needs `ses:SendEmail`, and the SES account
must be out of the sandbox to write to patients.

Optional contact file (host only, git-ignored — it is PHI),
`/opt/helixona-agent/data/patient_contacts.json`:

```json
{"claims": {"2187": {"email": "patient@example.com", "phone": "(415) 555-0100"}},
 "patients": {"DOE, JANE": {"email": "patient@example.com"}}}
```

## First run

💌 Reminders → ▶ Run → **Test on 1 check**. The log shows how many checks
are made out to patients, whether the e-mail was found in eCW
(`eob_post_reminders_claim_<n>.png` is the claim popup,
`eob_post_reminders_info_<n>.png` the patient's information window), and the
draft appears on the row (**View draft**). The button that opens the
patient's information (`PATIENT_INFO` in src/reminders/ecw.py) is the part
to tune against the real screen.

## A status that is not known holds the message (2026-12-04)

A reminder is sent only for a check that is **not at Helixona** (no scan, not
in the tracker, no payment in eCW) **and** whose status at Blue Shield was
read in the last `status_max_age_days` days (**3**, in
`data/patient_check_reminder.json`; 0 turns the hold off). Older than that,
the check moves to the stage **to verify** (tile *status not confirmed*): no
draft, no message, and the review workbook lists it under *Not due now* as
"Blue Shield status not confirmed — not sent". Running *Find new checks and
draft* reads the portal again and frees the ones whose status it confirms.

Why: check 31468143 was read on 11/07 as "Check Number Assigned", was never
read again (the portal's list did not load on 11/30), and by 12/04 Blue
Shield showed it "Void & Reissued" — its reminder was in the send list.

## What Blue Shield's status means (the clinic, 2026-12-04)

- **Check Number Assigned** — the check is ready to chase: the reminder is due
  (after `mail_days`).
- **Check Cashed** — Helixona cashed it, or the patient did; Blue Shield does
  not say which. **No reminder, ever**: the check takes the stage `cashed`
  (tile *cashed*), is counted apart from the checks still with patients, and
  appears on no sheet of the review workbook.

## Filters, sorting and a dated send (2026-12-04)

- The **Dates** bar at the top filters the Reminders table too: *Service date*
  or *Check date*, from → to. Quick choices sit above the table (*Checks of
  the last 7 days*, *Last 30 days*, *All dates*), next to a search box
  (patient, check number, claim). The tiles count what is filtered.
- Every column header sorts the table; a second click reverses it.
- **Send the reminders** and **Send the first 5 (pilot)** keep to that date
  range: the question before sending says "ONLY checks with check date … to …"
  or "ALL dates". The task carries `date_field` (`check` | `dos`),
  `date_from`, `date_to`; the run logs the step `window` with how many due
  reminders were kept. A check with no date is not sent on a dated run.
- *View draft* opens the message in a panel instead of a browser alert.
- The dashboard is light by default; the moon in the header switches to dark
  and the browser remembers it.
