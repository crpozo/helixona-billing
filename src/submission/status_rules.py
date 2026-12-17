"""
B02 — the rules: a claim's status history read into dates, days and a TAT
(docs/b02, sections 4, 5, 6, 10). No browser and no AWS here: what the
reader stored goes in, what the Submission tab shows comes out.

    parse_change        "Changed From: X to Y" → (X, Y), by the list of
                        known statuses, because several names hold " to ".
    parse_submission    "Electronic Submission to <payer>" → channel, payer.
    digest              a claim's two logs → last change, first and last
                        Submitted / Clearinghouse Accepted / sent.
    assess              that digest and today → days in status, TAT, overdue.
"""
import json
import os
import re
from datetime import date, datetime, timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TAT_FILE = os.path.join(_ROOT, 'data', 'claim_tat.json')

# eCW's Claim Status drop-down as the probe read it (2026-12-16; 51 options,
# the first three and the blank one are not statuses) …
DROPDOWN_STATUSES = [
    '277 Accepted', '277 Finalized', '277 Pending', '277 Rejected', '277 Review', '277 Timeout', '997 Accepted', '997 Rejected',
    'Appeals sent via Fax', 'Appeals sent via paper', 'Appeals sent via Portal', 'BS of CA appeals- underpayment',
    'Claim / Notes sent via Fax', 'Claim / Notes sent via paper', 'Claim / Notes sent via Portal', 'Claim sent via Symplisend',
    'Clearinghouse Accepted', 'Clearinghouse Rejected', 'Code Correct Error', 'Crossover', 'ERA PAYER DENIED', 'In Appeal', 'In Process',
    'Insur Sent Check to Pt', 'Insurance Accepted', 'Insurance Rejected', 'Paid in Full', 'Paid to Patient', 'Paid to Provider - Not cleared',
    'Paid to Provider Wrong Address', 'Paper Claim Mailed', 'Partial Payment', 'Patient', 'Payer Contact', 'Payment Posting', 'Pending',
    'Pending With Errors', 'Print HCFA', 'Provider Assistance', 'Ready to Bill - Symplisend CC', 'Ready to Submit (Electronic)',
    'Ready to Submit to Symplisend', 'Requires Further Review', 'Rule Engine Error', 'Settled', 'Submitted', 'Underpayment',
]
# … and the two that only the logs know (claim 65).
LOG_ONLY_STATUSES = ['To Coding Team', 'To Annex AR']
# … and the statuses the clinic no longer works in (the red rows of the SOP
# sheet "Claim Status Codes", docs/b04 14.4) and those the other bots already
# name. They are gone from the drop-down and still stand in old log lines.
RETIRED_STATUSES = ['EV Pending', 'To AM Team', 'To Billing Team', 'To Credentialing', 'To Karina', 'Waiting for Denial',
                    'Submitted to Symplisend', 'Paid', 'Requires review - eligibility', 'Revision required - Symplisend',
                    'EOB Payer Denied', 'Denied', 'Rejected']
KNOWN_STATUSES = DROPDOWN_STATUSES + LOG_ONLY_STATUSES + RETIRED_STATUSES
# Another way a log writes a status → the name it is known by.
STATUS_ALIASES = {
    'Revision Required SympliSend': 'Revision required - Symplisend',     # two claims, batch of 2026-12-16
}

SUBMITTED = 'Submitted'
CH_ACCEPTED = 'Clearinghouse Accepted'

NO_STATUS_LOG = 'NO_STATUS_LOG'
STATUS_MISMATCH = 'STATUS_MISMATCH'
UNPARSED_DESCRIPTION = 'UNPARSED_DESCRIPTION'
UNKNOWN_STATUS = 'UNKNOWN_STATUS'
READ_ERROR = 'READ_ERROR'
INCOMPLETE_LOG = 'INCOMPLETE_LOG'


def norm(name):
    """A status name for comparing: case, spacing, and the two ways eCW and
    the TAT sheet write "(Electronic)" / "- Electronic"."""
    s = re.sub(r'\s+', ' ', str(name or '')).strip().lower()
    s = re.sub(r'\s*-\s*electronic$', ' (electronic)', s)
    return s


def load_tat(path=None):
    with open(path or TAT_FILE, encoding='utf-8') as fh:
        cfg = json.load(fh)
    table = {norm(k): {**v, 'name': k} for k, v in cfg.get('statuses', {}).items()}
    for other, name in cfg.get('aliases', {}).items():
        if norm(name) in table:
            table.setdefault(norm(other), table[norm(name)])
    holidays = set()
    for h in cfg.get('holidays', []):
        try:
            holidays.add(date.fromisoformat(h))
        except ValueError:
            continue
    return {'table': table, 'holidays': holidays, 'version': cfg.get('version', ''),
            'closed': {norm(x) for x in cfg.get('closed', [])}, 'timezone': cfg.get('timezone') or 'America/Los_Angeles'}


def today_at(tat, now=None):
    """Today where the clinic is. The server's clock is UTC: at five in the
    afternoon in California it already says tomorrow, and every claim would
    be a day older than it is (first run, 2026-12-16)."""
    from datetime import timezone
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tat.get('timezone') or 'America/Los_Angeles')
    except Exception:
        zone = timezone(timedelta(hours=-8))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(zone).date()


_KNOWN = None


def known_statuses(tat=None):
    """norm → the name as eCW writes it. The drop-down, the logs' own two,
    and whatever the TAT table names."""
    global _KNOWN
    if _KNOWN is None or tat is not None:
        known = {norm(s): s for s in KNOWN_STATUSES}
        for other, name in STATUS_ALIASES.items():
            known[norm(other)] = name
        for key, row in ((tat or {}).get('table') or {}).items():
            known.setdefault(key, row['name'])
        if tat is None:
            _KNOWN = known
        return known
    return _KNOWN


def canonical(name, known=None):
    """The status as eCW writes it, or '' when it is not one we know. A name
    the grid cut short ("Appeals sent via P…") is completed when only one
    status begins that way."""
    known = known or known_statuses()
    key = norm(name)
    if not key:
        return ''
    if key in known:
        return known[key]
    stem = re.sub(r'[.…]+$', '', key).strip()
    if stem != key and len(stem) >= 4:
        hits = [v for k, v in known.items() if k.startswith(stem)]
        if len(hits) == 1:
            return hits[0]
    return ''


CHANGE_RX = re.compile(r'^\s*changed\s+from\s*:?\s*(.*)$', re.I | re.S)
SOURCE_RX = re.compile(r'\s*\(\s*source\s*:.*\)\s*$', re.I | re.S)


def parse_change(description, known=None):
    """"Changed From: X to Y" → {'from', 'to', 'ok'}.

    Every " to " in the line is tried as the cut, and the cut is taken
    where both sides are statuses: "To Annex AR to Ready to Submit
    (Electronic)" has four of them. The words may be "Changed from" with
    no colon, the line may end "(Source : …)", and X may be empty — the
    claim's first status. No cut with a known status on both sides → ok
    False, and the raw text is what is kept."""
    known = known or known_statuses()
    m = CHANGE_RX.match(str(description or ''))
    if not m:
        return {'from': '', 'to': '', 'ok': False}
    rest = re.sub(r'\s+', ' ', SOURCE_RX.sub('', m.group(1))).strip()
    low = rest.lower()
    # X empty: "to Pending" is all that is left.
    if low.startswith('to '):
        to = canonical(rest[3:], known)
        if to and not _splits(rest, known):
            return {'from': '', 'to': to, 'ok': True}
    cuts = _splits(rest, known)
    if len(cuts) == 1:
        return {'from': cuts[0][0], 'to': cuts[0][1], 'ok': True}
    if len(cuts) > 1:
        # More than one cut reads as two statuses: not ours to choose.
        return {'from': '', 'to': '', 'ok': False}
    if low.startswith('to '):
        to = canonical(rest[3:], known)
        if to:
            return {'from': '', 'to': to, 'ok': True}
    # The status it came FROM is one this code has never been told of — an
    # old name — and the status it went TO is known: the line is taken, for
    # the new status is what every date and every count is read from, and
    # the unknown name is handed back to be written down.
    half = []
    start = 0
    while True:
        i = low.find(' to ', start)
        if i < 0:
            break
        b = canonical(rest[i + 4:], known)
        if b and rest[:i].strip():
            half.append((rest[:i].strip(), b))
        start = i + 1
    if len(half) == 1:
        return {'from': half[0][0], 'to': half[0][1], 'ok': True, 'unknown_from': half[0][0]}
    return {'from': '', 'to': '', 'ok': False}


def _splits(rest, known):
    out = []
    low = rest.lower()
    start = 0
    while True:
        i = low.find(' to ', start)
        if i < 0:
            break
        a, b = canonical(rest[:i], known), canonical(rest[i + 4:], known)
        if a and b:
            out.append((a, b))
        start = i + 1
    return out


SUBMISSION_RX = re.compile(r'^\s*(electronic|paper)\s+submission\s+to\s+(.*?)\s*$', re.I | re.S)


SENT_SOURCE = 'Claim Submission'      # the one source of the "Sent" column


def parse_submission(description):
    """"Electronic Submission to <payer>" / "Paper Submission to <payer>"."""
    m = SUBMISSION_RX.match(re.sub(r'\s+', ' ', str(description or '')))
    if not m:
        return {'channel': '', 'payer': '', 'ok': False}
    return {'channel': m.group(1).lower(), 'payer': m.group(2).strip(), 'ok': True}


def parse_dt(text):
    """eCW's log time, "MM-DD-YYYY HH:MM:SS" → datetime (no zone: the zone
    eCW writes in is not known), or None. ISO is read too: it is how the
    ledger stores it."""
    s = str(text or '').strip()
    for fmt in ('%m-%d-%Y %H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%m/%d/%Y %H:%M:%S', '%m-%d-%Y %H:%M'):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def iso(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S') if dt else ''


def status_entries(rows, known=None):
    """The Claim Status rows as stored ({'at', 'user', 'text'}) → entries
    with their two statuses, each once, oldest first."""
    seen, out = set(), []
    for r in rows or []:
        at = parse_dt(r.get('at'))
        text = re.sub(r'\s+', ' ', str(r.get('text') or '')).strip()
        key = (iso(at) or str(r.get('at')), text)
        if key in seen:
            continue
        seen.add(key)
        got = parse_change(text, known)
        entry = {'at': iso(at), 'user': r.get('user') or '', 'text': text, 'from': got['from'], 'to': got['to'], 'ok': got['ok'] and at is not None}
        if got.get('unknown_from'):
            entry['unknown_from'] = got['unknown_from']
        out.append(entry)
    out.sort(key=lambda e: e['at'])
    return out


def submission_entries(rows):
    out = []
    for r in rows or []:
        # Every row is an entry: two sendings in the same second with the
        # same words are two sendings (the reader tells rows apart by their
        # id, not here by their words).
        at = parse_dt(r.get('at'))
        text = re.sub(r'\s+', ' ', str(r.get('text') or '')).strip()
        got = parse_submission(text)
        out.append({'at': iso(at), 'user': r.get('user') or '', 'text': text, 'channel': got['channel'], 'payer': got['payer'], 'ok': got['ok'] and at is not None})
    out.sort(key=lambda e: e['at'])
    return out


def digest(status_rows, submission_rows, known=None):
    """What the two logs say, whatever order their rows came in.

    The last change is the greatest Date/Time, never the top row. Submitted
    and Clearinghouse Accepted are the entries whose NEW status is that;
    the first and the last of each are kept (a claim sent back and sent
    again has several).

    "Sent" is the Claim Submission log's own date and nothing else (the
    clinic, 2026-12-18): the last sending, the first kept, each with its
    channel (paper or electronic) and its payer. It holds the paper
    sendings too, which change no status. A claim with no entry in that
    log has NO sent date — the change to Submitted is not put in its place;
    it has its own column."""
    st = status_entries(status_rows, known)
    sub = submission_entries(submission_rows)
    good = [e for e in st if e['ok']]
    last = good[-1] if good else None
    subm = [e for e in good if e['to'] == SUBMITTED]
    cha = [e for e in good if e['to'] == CH_ACCEPTED]
    sent = [e for e in sub if e['ok']]
    out = {
        'status_log': st, 'submission_log': sub,
        'last_change_at': last['at'] if last else '', 'last_change_from': last['from'] if last else '',
        'last_change_to': last['to'] if last else '', 'last_change_user': last['user'] if last else '',
        'submitted_first_at': subm[0]['at'] if subm else '', 'submitted_last_at': subm[-1]['at'] if subm else '',
        'ch_accepted_first_at': cha[0]['at'] if cha else '', 'ch_accepted_last_at': cha[-1]['at'] if cha else '',
        'submit_cycles': len(subm),
        'sent_source': SENT_SOURCE if sent else '',
        'sent_first_at': sent[0]['at'] if sent else '', 'sent_last_at': sent[-1]['at'] if sent else '',
        'sent_first_channel': sent[0]['channel'] if sent else '', 'sent_first_payer': sent[0]['payer'] if sent else '',
        'sent_last_channel': sent[-1]['channel'] if sent else '', 'sent_last_payer': sent[-1]['payer'] if sent else '',
        'sent_count': len(sent),
        'unparsed': [e['text'][:200] for e in st if not e['ok']][:10],
        'unknown_statuses': sorted({e['unknown_from'][:80] for e in st if e.get('unknown_from')})[:10],
    }
    return out


def business_days(start, end, holidays=()):
    """Weekdays after `start` up to and including `end`, holidays left out."""
    if end <= start:
        return 0
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in holidays:
            n += 1
    return n


def assess(claim, today, tat, known=None):
    """One ledger claim → the Submission tab's row.

    claim: the list's fields ('status', …) and the digest's. days_in_status:
    calendar days from the date of the last change to `today`. Overdue and
    days_over: in the TAT's own unit (days_counted) — business days where
    the status's TAT is in business days."""
    known = known or known_statuses(tat)
    listed = canonical(claim.get('status'), known)
    last_to = claim.get('last_change_to') or ''
    # The grid may cut the name; the log does not.
    status = listed or (last_to if last_to and norm(last_to).startswith(re.sub(r'[.…]+$', '', norm(claim.get('status'))).strip() or '\0') else '')
    status = status or str(claim.get('status') or '')
    codes = []
    if claim.get('read_error'):
        codes.append(READ_ERROR)
    logs_read = bool(claim.get('logs_read_at'))
    last = parse_dt(claim.get('last_change_at'))
    if logs_read and not claim.get('read_error'):
        if claim.get('status_complete') is False:
            codes.append(INCOMPLETE_LOG)
        if not last:
            codes.append(NO_STATUS_LOG)
        elif norm(last_to) != norm(status):
            codes.append(STATUS_MISMATCH)
        if claim.get('unparsed'):
            codes.append(UNPARSED_DESCRIPTION)
    rule = tat['table'].get(norm(status))
    from_log = claim.get('sent_source') == SENT_SOURCE
    if status and not rule and not canonical(status, known):
        codes.append(UNKNOWN_STATUS)
    # Days in the status are calendar days, always: it is what a person
    # counts ("352 days in Patient"). Against a TAT in business days the
    # business days of that stretch are what is compared.
    days = counted = None
    if last:
        days = max((today - last.date()).days, 0)
        counted = business_days(last.date(), today, tat['holidays']) if rule and rule['type'] == 'business' else days
    # A finished claim (Paid in Full, Settled; data/claim_tat.json 'closed')
    # keeps its status and its dates and is never overdue.
    closed = norm(status) in tat.get('closed', ())
    overdue = bool(rule and counted is not None and counted > rule['limit']) and not closed
    return {
        'claim_id': str(claim.get('claim_id') or ''), 'dos': claim.get('dos') or '', 'patient': claim.get('patient') or '',
        'payer': claim.get('payer') or '', 'balance': claim.get('balance') or '', 'charges': claim.get('charges') or '',
        'status': status,
        'last_change_at': claim.get('last_change_at') or '', 'last_change_from': claim.get('last_change_from') or '',
        'days_in_status': days, 'tat_limit': rule['limit'] if rule else None, 'tat_type': rule['type'] if rule else '',
        'tat_text': 'closed' if closed else (rule['text'] if rule else 'no TAT'), 'closed': closed, 'overdue': overdue,
        'days_counted': counted, 'days_over': (counted - rule['limit']) if overdue else 0,
        'submitted_at': claim.get('submitted_last_at') or '', 'submitted_first_at': claim.get('submitted_first_at') or '',
        'ch_accepted_at': claim.get('ch_accepted_last_at') or '', 'ch_accepted_first_at': claim.get('ch_accepted_first_at') or '',
        # Sent: from the Claim Submission log only. A claim stored before
        # 2026-12-18 may carry the change to Submitted in these fields
        # (sent_source 'Claim Status'): that is not shown as its sent date.
        'sent_at': (claim.get('sent_last_at') or '') if from_log else '', 'sent_first_at': (claim.get('sent_first_at') or '') if from_log else '',
        'sent_channel': (claim.get('sent_last_channel') or '') if from_log else '', 'sent_payer': (claim.get('sent_last_payer') or '') if from_log else '',
        'sent_source': SENT_SOURCE if from_log else '', 'no_submission_log': logs_read and not from_log,
        'group': (rule or {}).get('group') or '',
        'submit_cycles': int(claim.get('submit_cycles') or 0),
        'exceptions': codes, 'logs_read_at': claim.get('logs_read_at') or '', 'logs_read': logs_read,
    }


def rank(row):
    """Overdue first, the most days over at the top; then the longest in
    its status; claims whose logs were not read yet at the end."""
    return (0 if row['overdue'] else 3 if not row['logs_read'] else 2 if row.get('closed') else 1,
            -(row['days_over'] or 0), -(row['days_in_status'] or 0), row['claim_id'])


def summarize(rows):
    by = {}
    for r in rows:
        s = by.setdefault(r['status'] or '(none)', {'claims': 0, 'overdue': 0})
        s['claims'] += 1
        s['overdue'] += 1 if r['overdue'] else 0
    codes = {}
    for r in rows:
        for c in r['exceptions']:
            codes[c] = codes.get(c, 0) + 1
    groups = {}
    for r in rows:
        if r.get('group'):
            g = groups.setdefault(r['group'], {'claims': 0, 'overdue': 0})
            g['claims'] += 1
            g['overdue'] += 1 if r['overdue'] else 0
    return {'claims': len(rows), 'read': sum(1 for r in rows if r['logs_read']), 'overdue': sum(1 for r in rows if r['overdue']),
            'by_group': groups,
            'closed': sum(1 for r in rows if r.get('closed')),
            'no_tat': sum(1 for r in rows if r['tat_limit'] is None and not r.get('closed')),
            'within': sum(1 for r in rows if r['tat_limit'] is not None and r['days_in_status'] is not None and not r['overdue'] and not r.get('closed')),
            'by_status': by, 'exceptions': codes}
