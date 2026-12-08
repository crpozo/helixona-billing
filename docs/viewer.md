# The dashboard for people who only look

The operator, 2026-12-08: "a dashboard for each bot that non-technical users
can see, who do not need to do anything with the bot — they only want to see
the information, with the files attached: the EOB and so on."

`/view` is the same seven pages — Intake, Follow-up, Remittance, Denials,
Priority, Reminders, Posting — with nothing to press that changes anything:
no run buttons, no *Run & log* drawer, no live screen, no noVNC, no Stop, no
logs. What stays: the numbers, the tables, the filters, the search, the
exports, the audit log, and the files.

## The files a viewer can open

| Page | File |
|---|---|
| Posting | **EOB** (the PDF saved from the payer's portal) and **Check scan** (the scan in SharePoint) on each row |
| Reminders | the drafted message (*View*), and the **EOB** in a row's details when one is saved |
| Remittance | the scanned check, linked on each row |
| Intake · Follow-up | **HCFA**, **IV Note**, **Progress Note** on each claim |

`/api/eob_pdf/<check number>` serves the EOB; it takes digits only.

## Who gets in

- With the main PIN, `/view` shows the read-only pages (useful to see what a
  viewer sees).
- With **`VIEWER_PIN`** set in the host's `.env`, that second PIN opens
  `/view` and nothing else. The server enforces it, not the page: a viewer's
  requests may only read. Starting a run, stopping a bot, sending the Blue
  Shield code, marking a bank line, uploading or deleting anything answers
  `403 read-only`; the logs, the admin corner and the bots' screens are closed
  to it. Without `VIEWER_PIN` there is no second door.
