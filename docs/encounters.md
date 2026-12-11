# Encounters bot — B00, from encounter to claim

Source: the B00 call of 2026-11-24 (Vignesh showing the steps, Kai asking).

## What it does

1. eCW → Billing → Encounters. Providers: all. Facility: none. Insurance: all.
   Service date from 07/01/2025 to today.
2. Select: **Progress Notes Locked**. Locked only. In the call the list was
   empty, so "Progress Notes Done/Locked" was chosen to show the steps; the
   real flow waits until the provider locks the note. If the exact option is
   not on the screen the run stops — it never falls back to Done/Locked.
3. The list is read: every encounter with a locked note and no claim yet.
4. Only when the task says `"create": true`: **Claims IPE All (F4)** → **Yes**.
   eCW creates one claim per encounter and opens the Claims IPE window.
5. That window is closed with its X. Process Claims, Set Elec. Status, Set
   Paper Status, Print Batch and Submit Batch are never pressed: the coding is
   checked first (B02). Claims exist in eCW; nothing goes to a payer.

## The tab

- **List the locked encounters** — reads only.
- **Create the claims (Claims IPE All)** — in the Run panel, asks first.
  Refuses when more than `max_encounters` (150) are waiting.
- The table shows what is waiting; "Claims created by this bot" keeps each
  conversion (when, how many, what the Claims IPE window counted).
- Data: DynamoDB `helixona-encounters` (`_list`, `_summary`, `_run`,
  `_history`, `_converted`). Screenshots: `/tmp/encounters_*.png` on the host.

## One time on the host

    sudo bash -c 'ROLE=encounters bash /opt/helixona-agent/setup_denials_host.sh 107 6088'

Creates display :107, VNC 5908, noVNC 6088 and the queue
`helixona-agent-tasks-encounters` (URL written to `.env` as
`SQS_QUEUE_URL_ENCOUNTERS`). Then allow inbound TCP 6088 on the security
group. The bot signs in to eCW with `prod/helixona/ecw_credentials`.

## Not known yet

- How often it should run, and at what time (not said in the call).
- What the tick at the left of some rows means (Vignesh was not sure).
- Whether "Claims IPE Selected (F6)" could convert a single encounter as a
  smaller first test.
- The first real conversion has not been run by the bot: do it supervised,
  on the live screen, after a list run looks right.
