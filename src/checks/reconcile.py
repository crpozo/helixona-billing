"""Three lists of checks, one answer per check number.

* copies   — check images from SharePoint (or the S3 inbox), as read by
             src/checks/read_check.py: {'check_number', 'amount', 'file', ...}
* checks  — what Blue Shield says (the helixona-eobs table Remittance
             captured): {'check_eft', 'check_amount', 'check_status',
             'check_date', 'cashed_date', ...}
* payments — what eCW has on file (Billing → Payments since a date):
             {'check_no', 'amount', 'posted', 'unposted', 'payment_id', ...}
* eras     — the 835s eCW holds and nobody posted (Billing → ERA, Posting
             Status UnPosted): {'check_no' (the trace number), 'amount',
             'era_file', 'payer', 'dated', ...}
* tracker  — the billing team's own sheet of checks received (Insurance
             Check Tracker): {'check_no', 'amount', 'received',
             'deposit_date', 'payer', 'posted', 'sheet', 'row'}

The verdict, per check — eCW is the source of truth (the operator,
2026-09-18: "if it is not in eCW, we do not have the check"), whatever the
payer:

    posted           in eCW, nothing left unposted
    unposted         in eCW, but a balance is still unposted — the payment
                     was created and the lines never finished
    not cashed       a Blue Shield check the bank has not cashed yet —
                     nothing to enter
    not in eCW       eCW has no payment under the number: a cashed Blue
                     Shield check, or a scanned check from any payer
    eCW not checked  eCW was not read this run, so nothing can be said

An ERA is the payer saying "this payment is yours". It proves the money was
sent; it does not prove the check reached Helixona, and unposted means
nobody applied it either. So an ERA never settles a check on its own: it
adds the flag `835 in eCW, not posted` and, when nothing else knows the
number, the verdict `835 only`.

The tracker is the one source that says Helixona received the check. A
check in it with no scan found in any SharePoint folder is flagged
`in tracker, no scan found` — the team has it, the image is missing or
misfiled — and not `no copy of the check`, which is kept for the cashed
checks nobody logged. A check the tracker lists is not `835 only` either:
Helixona confirmed it.

Flags alongside: `no copy of the check` (Blue Shield cashed it, no scan),
`other payer` (Blue Shield's results do not list it — Cigna, Aetna…, or
outside the search window; informational), `amounts differ: …`. Pure: no
browser, no AWS.
"""
import datetime
import re
from decimal import Decimal, InvalidOperation

from src.eob.parse import money, norm_text


def norm_check(s):
    """A check number as a key: digits only, leading zeros dropped — a scan
    reads 0031401901 where the portal prints 31401901."""
    digits = ''.join(ch for ch in str(s or '') if ch.isdigit())
    return digits.lstrip('0') or ('0' if digits else '')


def _d(v):
    try:
        return Decimal(str(v).replace('$', '').replace(',', '').strip())
    except (InvalidOperation, ValueError):
        return None


def _cashed(status):
    return 'cashed' in norm_text(status).lower()


HELIXONA_RX = re.compile(r'helixona', re.I)
REISSUE_AFTER_DAYS = 45   # a check issued this long ago, not cashed, not in hand: ask Blue Shield to reissue


def _days_since(text, today):
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', str(text or ''))
    if not m:
        return None
    try:
        return (today - datetime.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))).days
    except ValueError:
        return None


def _name_tokens(name):
    return {t for t in re.split(r'[^a-z]+', str(name or '').lower()) if len(t) > 1}


def payee_kind(r):
    """Who the check is made out to: 'Helixona', 'patient' (the EOB says
    paid to the member, or the payee is one of the patients on the check's
    claims), 'other' (a provider, a subscriber — anyone else), or '' when
    the portal gave no payee. 2026-09-28: 'not Helixona' was read as 'the
    patient' and the clinicians Blue Shield pays by name became patients."""
    payee = norm_text(r.get('bs_payee'))
    if not payee:
        return ''
    if HELIXONA_RX.search(payee):
        return 'Helixona'
    if r.get('bs_paid_to_member'):
        return 'patient'
    pt = _name_tokens(payee)
    for patient in re.split(r'[·|]', str(r.get('bs_patients') or '')):
        st = _name_tokens(patient)
        # First and last name both on the check, or the whole (short) name.
        if st and (len(pt & st) >= 2 or (st <= pt and len(st) >= 2)):
            return 'patient'
    return 'other'


def bs_bucket(r, today):
    """Who has Blue Shield's money — the operator's four buckets (2026-09-28):
    checks sent · cashed by Helixona · cashed by the patient · missing, never
    cashed. Blue Shield says whether the check was cashed and to whom it was
    made out; the scans, the tracker and eCW say whether Helixona has it."""
    if not r['in_blue_shield']:
        return ''
    status = norm_text(r['bs_status']).lower()
    in_hand = r['has_copy'] or r['in_tracker'] or r['in_ecw']
    to_patient = payee_kind(r) == 'patient'
    if 'void' in status or 'stop' in status:
        return 'voided'
    if _cashed(status) or r['cashed_date']:
        if in_hand:
            return 'cashed by Helixona'
        if to_patient:
            return 'cashed by patient'
        return 'cashed, not on file'
    if in_hand:
        return 'in hand, not cleared'
    if to_patient:
        return 'sent to patient, not cashed'
    age = _days_since(r['bs_date'], today)
    if age is not None and age > REISSUE_AFTER_DAYS:
        return 'missing, ask Blue Shield to reissue'
    return 'in transit'


def reconcile(copies, checks, payments, ecw_checked=True, eras=(), tracker=(), today=None):
    """Rows keyed by check number, plus a summary.

    `ecw_checked`: True/False for every check, or the set of check numbers
    that were looked up in eCW this run — the rest say 'eCW not checked'
    instead of 'not in eCW'.
    """
    by = {}
    if isinstance(ecw_checked, (set, frozenset, list, tuple)):
        checked_keys = {norm_check(k) for k in ecw_checked}
        checked = lambda key: key in checked_keys
    else:
        checked = lambda key: bool(ecw_checked)

    def row(key):
        return by.setdefault(key, {
            'check_number': key, 'has_copy': False, 'copy_amount': '', 'copy_file': '', 'copy_url': '',
            'copy_date': '', 'in_blue_shield': False, 'bs_amount': '', 'bs_status': '', 'bs_date': '',
            'bs_payee': '', 'bs_paid_to_member': False, 'bs_patients': '', 'bs_bucket': '', 'bs_payee_kind': '',
            'cashed_date': '', 'in_ecw': False, 'ecw_amount': '', 'ecw_posted': '', 'ecw_unposted': '',
            'ecw_payment_id': '', 'in_era': False, 'era_amount': '', 'era_file': '',
            'era_dated': '', 'era_payer': '', 'in_tracker': False, 'tracker_received': '',
            'tracker_deposit': '', 'tracker_amount': '', 'tracker_payer': '', 'tracker_posted': '',
            'tracker_sheet': '', 'tracker_claim': '', 'flags': [], 'verdict': '',
        })

    for c in copies:
        key = norm_check(c.get('check_number'))
        if not key:
            continue
        r = row(key)
        r.update(has_copy=True, copy_amount=money(c.get('amount')), copy_file=c.get('file', ''),
                 copy_url=c.get('url', ''), copy_date=c.get('check_date', ''))
    for q in checks:
        key = norm_check(q.get('check_eft'))
        if not key:
            continue
        r = row(key)
        patients = sorted({norm_text(c.get('member_name')) for c in (q.get('claims') or []) if c.get('member_name')})
        r.update(in_blue_shield=True, bs_amount=money(q.get('check_amount')), bs_status=q.get('check_status', ''),
                 bs_date=q.get('check_date', ''), cashed_date=q.get('cashed_date', ''),
                 bs_payee=norm_text(q.get('payee_name', '')), bs_paid_to_member=bool(q.get('paid_to_member')),
                 # ' · ' between names: the portal writes them 'DOE, JANE'.
                 bs_patients=' · '.join(patients[:4]) + (' …' if len(patients) > 4 else ''))
    for p in payments:
        key = norm_check(p.get('check_no'))
        if not key:
            continue
        r = row(key)
        r.update(in_ecw=True, ecw_amount=money(p.get('amount')), ecw_posted=money(p.get('posted')),
                 ecw_unposted=money(p.get('unposted')), ecw_payment_id=str(p.get('payment_id', '')))

    for e in eras or ():
        key = norm_check(e.get('check_no'))
        if not key:
            continue
        r = row(key)
        r.update(in_era=True, era_amount=money(e.get('amount')), era_file=str(e.get('era_file', '')),
                 era_dated=e.get('dated', ''), era_payer=e.get('payer', ''))

    for t in tracker or ():
        key = norm_check(t.get('check_no'))
        if not key:
            continue
        r = row(key)
        # The same check logged twice keeps the first row: the sheet's own order.
        if not r['in_tracker']:
            r.update(in_tracker=True, tracker_received=t.get('received', ''),
                     tracker_deposit=t.get('deposit_date', ''), tracker_amount=money(t.get('amount')),
                     tracker_payer=t.get('payer', ''), tracker_posted=t.get('posted', ''),
                     tracker_claim=t.get('claim_no', ''),
                     tracker_sheet=f"{t.get('sheet', '')}:{t.get('row', '')}".strip(':'))

    today = today or datetime.date.today()
    for r in by.values():
        cashed = _cashed(r['bs_status']) or bool(r['cashed_date'])
        r['bs_payee_kind'] = payee_kind(r)
        r['bs_bucket'] = bs_bucket(r, today)
        if r['in_ecw']:
            unposted = _d(r['ecw_unposted'])
            # Unposted under zero is not "posted and matching": more was
            # applied than the check holds — an adjusted payment whose
            # reversal is missing, or an overpayment. A person looks.
            # (Until 2026-12-18 anything not above zero read as posted.)
            r['verdict'] = UNPOSTED_NEGATIVE if (unposted is not None and unposted < 0) \
                else 'unposted' if (unposted is not None and unposted > 0) else 'posted'
            if r['verdict'] == UNPOSTED_NEGATIVE:
                r['flags'].append(NEGATIVE_FLAG)
        elif not checked(r['check_number']):
            r['verdict'] = 'eCW not checked'
        elif r['in_blue_shield'] and not cashed:
            r['verdict'] = 'not cashed'
        elif r['in_era'] and not r['in_blue_shield'] and not r['has_copy'] and not r['in_tracker']:
            # Only the 835 knows this payment: no scan, no portal row, no
            # payment in eCW. The payer sent money nobody has accounted for.
            r['verdict'] = '835 only'
        else:
            r['verdict'] = 'not in eCW'

        if r['in_era'] and r['verdict'] != 'posted':
            r['flags'].append('835 in eCW, not posted')
        # Every unposted 835 against the payment in eCW, by its check number
        # (2026-12-18: 136 of the 142 unposted 835s are Blue Shield's, whose
        # payments the team posts by hand from the EOB — E-post on one of
        # those would enter the payment twice).
        if r['in_era']:
            r['flags'].append(ERA_PAID if r['in_ecw'] else ERA_NOT_PAID if checked(r['check_number']) else ERA_NOT_LOOKED)
        if not r['in_blue_shield']:
            r['flags'].append('other payer')
        # No scan: the check is in hand when the team logged it, when Blue
        # Shield saw it cashed, or when eCW has the payment — a payment
        # entered in eCW came off a check someone held (2026-09-24: 31127027,
        # posted in eCW, no scan, read as "the three sources agree").
        if r['in_tracker'] and not r['has_copy']:
            r['flags'].append('in tracker, no scan found')
        elif ((r['in_blue_shield'] and cashed) or r['in_ecw']) and not r['has_copy']:
            r['flags'].append('no copy of the check')
        if r['bs_bucket'] == 'cashed by patient':
            r['flags'].append('cashed by patient, bill the patient')
        elif r['bs_bucket'] == 'missing, ask Blue Shield to reissue':
            r['flags'].append('missing, ask Blue Shield to reissue')
        amounts = {k: _d(r[k]) for k in ('copy_amount', 'bs_amount', 'ecw_amount', 'era_amount', 'tracker_amount') if _d(r[k]) is not None}
        if len(set(amounts.values())) > 1:
            r['flags'].append('amounts differ: ' + ', '.join(f"{k.split('_')[0]} {v:.2f}" for k, v in amounts.items()))

    flag_misreads(by.values())
    rows = sorted(by.values(), key=lambda r: (r['bs_date'] or r['copy_date'] or r['era_dated'] or r['tracker_received'] or '', r['check_number']), reverse=True)
    return rows, summarize(rows)


UNPOSTED_NEGATIVE = 'unposted negative'
NEGATIVE_FLAG = 'unposted negative: possible adjusted payment / overpayment'
# An unposted 835 beside what eCW's Payments says of the same check.
ERA_PAID = 'ERA unposted, payment already in eCW'
ERA_NOT_PAID = 'ERA unposted, no payment in eCW'
ERA_NOT_LOOKED = 'ERA unposted, eCW not looked up for this check'


def near_number(a, b):
    """Two check numbers one misread apart: one digit different, one digit
    dropped or added, or two neighbours swapped."""
    a, b = norm_check(a), norm_check(b)
    if not a or not b or a == b:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    if abs(len(a) - len(b)) == 1:
        long, short = (a, b) if len(a) > len(b) else (b, a)
        return any(long[:i] + long[i + 1:] == short for i in range(len(long)))
    return False


def flag_misreads(rows):
    """A scan whose number nobody else knows, beside a check everybody knows
    and nobody scanned, for the same amount and one digit apart, is very
    likely ONE check with a digit misread off the image (or mistyped in the
    tracker). Both rows say so — `possible misread of <other>` — and a
    person looks at the image; nothing is merged on a guess."""
    rows = list(rows)

    def amount(r, keys):
        for k in keys:
            v = _d(r.get(k))
            if v is not None:
                return v
        return None
    # Known only from the image: no payer, no eCW payment, no 835, no tracker line.
    lonely = [r for r in rows if r['has_copy'] and not (r['in_blue_shield'] or r['in_ecw'] or r['in_era'] or r['in_tracker'])]
    # Known to somebody, and no image of it.
    wanted = [r for r in rows if not r['has_copy'] and (r['in_blue_shield'] or r['in_ecw'] or r['in_era'] or r['in_tracker'])]
    if not lonely or not wanted:
        return
    by_amount = {}
    for w in wanted:
        a = amount(w, ('bs_amount', 'ecw_amount', 'tracker_amount', 'era_amount'))
        if a is not None:
            by_amount.setdefault(a, []).append(w)
    for c in lonely:
        a = amount(c, ('copy_amount',))
        twins = [w for w in by_amount.get(a, []) if near_number(c['check_number'], w['check_number'])] if a is not None else []
        if len(twins) != 1:
            continue   # none, or more than one candidate: no guess
        w = twins[0]
        c['flags'].append(f"possible misread of {w['check_number']}")
        w['flags'].append(f"possible misread: scan filed as {c['check_number']}")


def summarize(rows):
    """The counts behind the dashboard tiles, from any reconciled rows —
    this run's, or the whole helixona-checks table so the tiles always agree
    with the table below them after a run that looked at one check."""
    def flags(r):
        return [str(f) for f in (r.get('flags') or [])]
    return {
        'checks': len(rows),
        'posted': sum(r.get('verdict') == 'posted' for r in rows),
        'unposted': sum(r.get('verdict') == 'unposted' for r in rows),
        'unposted_negative': sum(r.get('verdict') == UNPOSTED_NEGATIVE for r in rows),
        'era_paid_in_ecw': sum(ERA_PAID in flags(r) for r in rows),
        'era_no_payment': sum(ERA_NOT_PAID in flags(r) for r in rows),
        'era_not_looked': sum(ERA_NOT_LOOKED in flags(r) for r in rows),
        'not_in_ecw': sum(r.get('verdict') == 'not in eCW' for r in rows),
        'not_cashed': sum(r.get('verdict') == 'not cashed' for r in rows),
        'ecw_unchecked': sum(r.get('verdict') == 'eCW not checked' for r in rows),
        'era_only': sum(r.get('verdict') == '835 only' for r in rows),
        'era_unposted': sum('835 in eCW, not posted' in flags(r) for r in rows),
        'in_tracker': sum(bool(r.get('in_tracker')) for r in rows),
        'tracker_no_scan': sum('in tracker, no scan found' in flags(r) for r in rows),
        'other_payer': sum('other payer' in flags(r) for r in rows),
        'no_copy': sum('no copy of the check' in flags(r) for r in rows),
        'amount_mismatch': sum(any(f.startswith('amounts differ') for f in flags(r)) for r in rows),
        'possible_misread': sum(any(f.startswith('possible misread') for f in flags(r)) for r in rows),
        # Blue Shield's checks by who has the money (bs_bucket).
        'bs_sent': sum(bool(r.get('in_blue_shield')) for r in rows),
        'bs_cashed_helixona': sum(r.get('bs_bucket') == 'cashed by Helixona' for r in rows),
        'bs_cashed_patient': sum(r.get('bs_bucket') == 'cashed by patient' for r in rows),
        'bs_cashed_unknown': sum(r.get('bs_bucket') == 'cashed, not on file' for r in rows),
        'bs_missing': sum(r.get('bs_bucket') == 'missing, ask Blue Shield to reissue' for r in rows),
        'bs_in_transit': sum(r.get('bs_bucket') == 'in transit' for r in rows),
        'bs_in_hand_uncleared': sum(r.get('bs_bucket') == 'in hand, not cleared' for r in rows),
        'bs_to_patient_uncashed': sum(r.get('bs_bucket') == 'sent to patient, not cashed' for r in rows),
        'bs_voided': sum(r.get('bs_bucket') == 'voided' for r in rows),
    }
