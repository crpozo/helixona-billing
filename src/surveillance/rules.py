"""
B04 — the rules: which open claims need someone, and in what order
(docs/b04, sections 4 and 7). No browser and no AWS: a claim as the ledger
holds it goes in, the Surveillance tab's row comes out.

A claim is OPEN when its status is not a closed one (Paid in Full,
Settled). An open claim raises an alert when
    NEVER_FOLLOWED_UP   its Follow Up Log has no note at all, or
    OVERDUE             more days than its status's TAT have passed since
                        the last work on it — the later of the last note
                        and the last status change.
A status with no TAT is said so (NO_TAT) and does not alert. Alerts come
first, the oldest by service date and then the largest balance at the top.
"""
import json
import os
import re
from datetime import date, datetime

from src.submission import status_rules as base

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_FILE = os.path.join(_ROOT, 'data', 'claim_surveillance.json')

NEVER_FOLLOWED_UP = 'NEVER_FOLLOWED_UP'
OVERDUE = 'OVERDUE'
NO_TAT = 'NO_TAT'
RETIRED_STATUS = 'RETIRED_STATUS'
NOT_READ = 'NOT_READ'
UNASSIGNED = 'Unassigned'


def load(path=None, tat_path=None):
    """The B02 table (TAT of the sheet, closed statuses, holidays, the
    clinic's time zone) with what the B04 adds: the SOP sheet's TAT where
    the other has none, each status's category and person, the retired."""
    tat = base.load_tat(tat_path)
    with open(path or CONFIG_FILE, encoding='utf-8') as fh:
        cfg = json.load(fh)
    table = dict(tat['table'])
    for name, rule in (cfg.get('sop_tat') or {}).items():
        table.setdefault(base.norm(name), {**rule, 'name': name, 'source': 'SOP sheet'})
    return {**tat, 'table': table,
            'category': {base.norm(k): v for k, v in (cfg.get('category') or {}).items()},
            'owner': {base.norm(k): v for k, v in (cfg.get('owner') or {}).items()},
            'retired': {base.norm(x) for x in cfg.get('retired') or []},
            'sort_by': cfg.get('sort_by') or 'dos', 'last_work': cfg.get('last_work') or 'latest',
            'due_soon_days': int(cfg.get('due_soon_days') if cfg.get('due_soon_days') is not None else 2),
            'b04_version': cfg.get('version', '')}


def _day(text):
    """A date however the ledger holds it: ISO, a stamp, or MM/DD/YYYY."""
    s = str(text or '').strip()
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{4})', s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def _money(v):
    try:
        return float(str(v or '0').replace(',', '').replace('$', '').replace('(', '-').replace(')', ''))
    except ValueError:
        return 0.0


def last_note(claim):
    """(when, who) of the latest note: the later of the Follow Up Logs' own
    latest row and the "Last Updated By" box, which a later look at the
    claim may have found newer."""
    a, b = str(claim.get('last_note_at') or ''), str(claim.get('note_box_at') or '')
    if b > a:
        return b, str(claim.get('note_box_by') or '')
    return a, str(claim.get('last_note_by') or '')


def assess(claim, today, cfg, known=None):
    known = known or base.known_statuses(cfg)
    b02 = base.assess(claim, today, cfg, known)
    status = b02['status']
    key = base.norm(status)
    closed = b02['closed']
    rule = cfg['table'].get(key)
    read = bool(claim.get('follow_up_read_at'))
    note_at, note_by = last_note(claim)
    change_at = str(claim.get('last_change_at') or '')
    mode = cfg.get('last_work') or 'latest'
    work_at = note_at if mode == 'note' else change_at if mode == 'status' else max(note_at, change_at)
    work_day = _day(work_at)
    idle = counted = None
    if work_day:
        idle = max((today - work_day).days, 0)
        counted = base.business_days(work_day, today, cfg['holidays']) if rule and rule['type'] == 'business' else idle
    dos = _day(claim.get('service_date') or claim.get('dos'))
    claim_day = _day(claim.get('claim_date'))
    overdue = bool(read and not closed and rule and counted is not None and counted > rule['limit'])
    never = bool(read and not closed and not note_at)
    alert = '' if closed or not read else NEVER_FOLLOWED_UP if never else OVERDUE if overdue else ''
    flags = list(b02['exceptions'])
    if not closed and not rule:
        flags.append(NO_TAT)
    if key in cfg.get('retired', ()):
        flags.append(RETIRED_STATUS)
    if not read and not closed:
        flags.append(NOT_READ)
    checked = max(str(claim.get('note_checked_at') or ''), str(claim.get('follow_up_read_at') or ''))
    stale = (today - _day(checked)).days if _day(checked) else None
    due_in = (rule['limit'] - counted) if (rule and counted is not None and not closed) else None
    return {
        'claim_id': b02['claim_id'], 'patient': b02['patient'], 'payer': b02['payer'], 'balance': b02['balance'], 'status': status,
        'open': not closed, 'category': cfg['category'].get(key) or UNASSIGNED, 'owner': cfg['owner'].get(key) or '',
        'dos': dos.isoformat() if dos else '', 'claim_date': claim_day.isoformat() if claim_day else '',
        'aging_dos': (today - dos).days if dos else None, 'aging_claim': (today - claim_day).days if claim_day else None,
        'last_note_at': note_at, 'last_note_by': note_by, 'notes': int(claim.get('follow_up_rows') or 0),
        'last_status_change_at': change_at, 'last_work_at': work_at,
        'last_work_is': '' if not work_at else 'note' if work_at == note_at and note_at >= change_at else 'status change',
        'days_idle': idle, 'days_counted': counted, 'tat_limit': rule['limit'] if rule else None, 'tat_type': rule['type'] if rule else '',
        'tat_text': 'closed' if closed else (rule['text'] if rule else 'no TAT'), 'tat_source': (rule or {}).get('source', 'TAT sheet') if rule else '',
        'alert': alert, 'never_followed': never, 'overdue': overdue, 'days_over': (counted - rule['limit']) if overdue else 0,
        'due_in': due_in, 'due_soon': bool(read and not alert and due_in is not None and 0 <= due_in <= cfg.get('due_soon_days', 2)),
        'first_alert_at': str(claim.get('first_alert_at') or '') if alert else '', 'times_alerted': int(claim.get('times_alerted') or 0) if alert else 0,
        'stale_days': stale, 'read': read, 'flags': flags,
    }


def rank(row, sort_by='dos'):
    """Alerts first; among them the oldest — by service date unless the
    file says claim date — then the largest balance. Then the open claims
    not read yet, those within their TAT, and the closed last."""
    age = row['aging_claim'] if sort_by == 'claim_date' else row['aging_dos']
    tier = 0 if row['alert'] else 4 if not row['open'] else 1 if not row['read'] else 2 if row['due_soon'] else 3
    return (tier, -(age if age is not None else -1), -_money(row['balance']), row['claim_id'])


def summarize(rows):
    opened = [r for r in rows if r['open']]
    by_cat = {}
    for r in opened:
        c = by_cat.setdefault(r['category'], {'open': 0, 'alerts': 0})
        c['open'] += 1
        c['alerts'] += 1 if r['alert'] else 0
    flags = {}
    for r in opened:
        for f in r['flags']:
            flags[f] = flags.get(f, 0) + 1
    return {'claims': len(rows), 'open': len(opened), 'closed': len(rows) - len(opened), 'read': sum(1 for r in opened if r['read']),
            'alerts': sum(1 for r in opened if r['alert']), 'never_followed': sum(1 for r in opened if r['alert'] == NEVER_FOLLOWED_UP),
            'overdue': sum(1 for r in opened if r['alert'] == OVERDUE), 'due_soon': sum(1 for r in opened if r['due_soon']),
            'within': sum(1 for r in opened if r['read'] and not r['alert'] and r['tat_limit'] is not None),
            'no_tat': flags.get(NO_TAT, 0), 'not_read': flags.get(NOT_READ, 0), 'by_category': by_cat, 'flags': flags}


def to_verify(known, today, cfg):
    """The claims to look at again before they are shown as an alert, in
    order: those the ledger would alert on — someone may have written a
    note today — then those that would pass their TAT within the next days.
    Each with its reason. A claim looked at today already is left out."""
    table = base.known_statuses(cfg)
    alerts, soon = [], []
    for cid, c in known.items():
        if not c.get('follow_up_read_at'):
            continue
        if str(c.get('note_checked_at') or c.get('follow_up_read_at') or '')[:10] >= today.isoformat():
            continue
        row = assess({**c, 'claim_id': cid}, today, cfg, table)
        if row['alert']:
            alerts.append(row)
        elif row['due_soon']:
            soon.append(row)
    alerts.sort(key=lambda r: rank(r, cfg.get('sort_by')))
    soon.sort(key=lambda r: (r['due_in'], rank(r, cfg.get('sort_by'))))
    return [(r['claim_id'], 'verify') for r in alerts] + [(r['claim_id'], 'due soon') for r in soon]
