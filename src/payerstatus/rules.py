"""
B06 — the rules that need no browser (docs/b06): which of the payer's
claims is the one to read, and whether a detail was read whole.

The payer answers a search with several claims for one visit: every
corrected claim makes the payer deny the one before and open a new one
that "adjusts". The operator's rule (the call of 2026-12-09, section 3.4):
    1. the most recent "Last modified" date decides;
    2. on that date, a denied and an adjusted claim → the adjusted one;
    3. on that date, only a denied claim → that one;
    4. different dates are different sendings: the most recent.
Anything else — two adjusted on the same day, nothing for the visit's date
— is for a person (AMBIGUOUS_PAYER_CLAIM, NOT_FOUND_IN_PORTAL). The place a
row has in the list decides nothing: rows of one date change places.
"""
import re
from datetime import date

NOT_FOUND_IN_PORTAL = 'NOT_FOUND_IN_PORTAL'
AMBIGUOUS_PAYER_CLAIM = 'AMBIGUOUS_PAYER_CLAIM'
READ_INCOMPLETE = 'READ_INCOMPLETE'


def mdy(text):
    """The first MM/DD/YYYY in a text → date, or None."""
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', str(text or ''))
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


def cents(text):
    """"$2,882.50" → 288250; '' or a dash → None. Money is compared in cents."""
    s = re.sub(r'[^0-9.\-()]', '', str(text or ''))
    if not re.search(r'\d', s):
        return None
    neg = s.startswith('(') or s.startswith('-')
    s = s.strip('()-')
    try:
        whole, _, frac = s.partition('.')
        value = int(whole or '0') * 100 + int((frac + '00')[:2])
    except ValueError:
        return None
    return -value if neg else value


def dollars(c):
    return '' if c is None else f"{'-' if c < 0 else ''}${abs(c) // 100:,}.{abs(c) % 100:02d}"


def short(number):
    """A payer's claim number as it may be written down: its last six."""
    digits = re.sub(r'\s+', '', str(number or ''))
    return ('…' + digits[-6:]) if len(digits) > 6 else digits


def marks_of(*texts):
    """{'adjusted', 'denied'} as the portal marks a claim: "(adjusted)"."""
    return {m.lower() for t in texts for m in re.findall(r'\((adjusted|denied)\)', str(t or ''), re.I)}


def choose(rows, dos=None):
    """rows: [{'number', 'modified' (date), 'marks' (set), 'dos' (date or
    None), …}] → {'choice', 'rule', 'code'}. `dos`: the visit's date; rows
    of another date are not this claim's."""
    mine = [r for r in rows if r.get('modified') and (dos is None or r.get('dos') is None or r.get('dos') == dos)]
    if not mine:
        return {'choice': None, 'rule': 'no claim of the payer for this date of service', 'code': NOT_FOUND_IN_PORTAL}
    latest = max(r['modified'] for r in mine)
    today = [r for r in mine if r['modified'] == latest]
    when = latest.strftime('%m/%d/%Y')
    if len(today) == 1:
        r = today[0]
        kind = 'adjusted' if 'adjusted' in r['marks'] else 'denied' if 'denied' in r['marks'] else 'the only one'
        return {'choice': r, 'rule': f"the one claim of the most recent date ({when}) — {kind}", 'code': ''}
    adjusted = [r for r in today if 'adjusted' in r['marks']]
    if len(adjusted) == 1:
        return {'choice': adjusted[0], 'rule': f"{len(today)} claims on the most recent date ({when}): the adjusted one, not the denied", 'code': ''}
    if not adjusted:
        why = f"{len(today)} claims on the most recent date ({when}) and none is marked adjusted"
    else:
        why = f"{len(adjusted)} adjusted claims on the most recent date ({when})"
    return {'choice': None, 'rule': why, 'code': AMBIGUOUS_PAYER_CLAIM}


def denied_lines(lines):
    """Lines the payer allowed nothing for: allowed exactly 0. A line allowed
    four cents is not denied."""
    return [l for l in lines if l.get('allowed') == 0]


def totals(lines):
    keys = ('billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'paid')
    return {k: sum(l.get(k) or 0 for l in lines) for k in keys}


def read_whole(detail, lines):
    """'' when the detail was read whole, else why not: there are lines, each
    has its amounts, and their "Amount paid" adds up to the claim's."""
    if not lines:
        return 'no line of the claim was read'
    if detail.get('paid') is None:
        return "the claim's Amount paid was not read"
    for l in lines:
        if l.get('allowed') is None or l.get('paid') is None or not l.get('code'):
            return f"line {l.get('line') or '?'} was not read whole"
    got = totals(lines)['paid']
    if got != detail['paid']:
        return f"the lines' Amount paid adds up to {dollars(got)} and the claim says {dollars(detail['paid'])}"
    if detail.get('billed') is not None and totals(lines)['billed'] != detail['billed']:
        return f"the lines' Amount billed adds up to {dollars(totals(lines)['billed'])} and the claim says {dollars(detail['billed'])}"
    return ''
