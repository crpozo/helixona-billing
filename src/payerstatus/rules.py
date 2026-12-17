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


# ── Phase 1: what the bot proposes (docs/b06, sections 3.6 and 4) ──────────
import json as _json
import os as _os

CONFIG_FILE = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))), 'data', 'payer_status.json')
DEFAULTS = {'payer': 'Blue Shield', 'payer_pattern': r'blue\s*shield', 'statuses': [], 'only_overdue': True, 'max_claims': 50,
            'skip_reviewed_days': 7, 'recheck_days': 7, 'proposed_status': 'Payer Contact', 'writing': False}

# What a review of one claim comes to.
DENIED = 'DENIED_LINES'            # lines the payer allowed nothing for → a note and "Payer Contact"
NO_ACTION = 'NO_ACTION'            # finalized, nothing denied → the summary, no status change
RECHECK = 'RECHECK'                # the payer has not finished → look again in N days
NEEDS_HUMAN = 'NEEDS_HUMAN'
READ_INCOMPLETE = 'READ_INCOMPLETE'
PORTAL_LOGIN_FAILED = 'PORTAL_LOGIN_FAILED'
READ_ERROR = 'READ_ERROR'            # the portal could not be read for this claim: nothing is stored, it is tried again
EXCEPTIONS = (NOT_FOUND_IN_PORTAL, AMBIGUOUS_PAYER_CLAIM, NEEDS_HUMAN, READ_INCOMPLETE, PORTAL_LOGIN_FAILED)
NO_REASON = '(the portal gives no note for this line)'


def load(path=None):
    """data/payer_status.json over the defaults. The Phase B switch is read
    as a strict true; anything else is off."""
    cfg = dict(DEFAULTS)
    try:
        with open(path or CONFIG_FILE, encoding='utf-8') as fh:
            cfg.update({k: v for k, v in _json.load(fh).items() if not k.startswith('_')})
    except (OSError, ValueError):
        pass
    cfg['writing'] = cfg.get('writing') is True
    cfg['statuses'] = [str(x).strip() for x in (cfg.get('statuses') or []) if str(x).strip()]
    return cfg


def _reason(text):
    """The payer's words for a denial, on one line. The portal's detail
    breaks a long reason with "|" ("…NOT A PREFERRED PROVIDER|BENEFITS ARE
    NOT AVAILABLE."): that is a line break, written here as a space."""
    return re.sub(r'\s+', ' ', str(text or '').replace('|', ' ')).strip()


unbar = _reason


def group_denied(lines, notes):
    """The denied lines (allowed 0) by the payer's reason, in the order the
    reasons first appear → [{'reason', 'lines': [n], 'codes': [code]}].
    2026-12-17, claims 2524 and 4886: every line denied for one reason —
    said once, with the codes it covers, not ten times."""
    groups, order = {}, []
    for l in denied_lines(lines):
        reason = _reason((notes or {}).get(l['line'])) or NO_REASON
        key = reason.upper()
        if key not in groups:
            groups[key] = {'reason': reason, 'lines': [], 'codes': []}
            order.append(key)
        groups[key]['lines'].append(l['line'])
        groups[key]['codes'].append(str(l.get('code') or '?'))
    return [groups[k] for k in order]


def _codes(codes):
    """96365, J3490 ×3, 96375 — each code once, with how many lines."""
    seen = {}
    for c in codes:
        seen[c] = seen.get(c, 0) + 1
    return ', '.join(c if n == 1 else f'{c} ×{n}' for c, n in seen.items())


def _spans(nums):
    """[1,2,3,5] → "1–3, 5"."""
    out, nums = [], sorted(nums)
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f'{nums[i]}–{nums[j]}')
        i = j + 1
    return ', '.join(out)


def _day(d):
    return d.strftime('%m/%d/%Y') if d else ''


def mark(payer, number, processed):
    """The first line of a note: what makes it the same note if the bot
    comes by again (docs/b06, section 6.2)."""
    return f"[B06 · {payer} · claim {number} · processed {_day(processed) or 'date unknown'}]"


def note_text(payer, choice, fields, lines, notes, today, outcome, recheck_on=None):
    """The note proposed for eCW's Follow up → Notes. Amounts and the
    payer's own words for a denial; nothing of the member."""
    tot = totals(lines)
    head = mark(payer, choice['number'], choice.get('modified'))
    money = f"Allowed {dollars(fields.get('allowed'))} · Paid {dollars(fields.get('paid'))} · Deductible {dollars(tot['deductible'])} · " \
            f"Copay {dollars(tot['copay'])} · Coinsurance {dollars(tot['coinsurance'])} · Patient responsibility {dollars(fields.get('resp'))}"
    sign = f"(B06 bot, {_day(today)})"
    if outcome == DENIED:
        groups = group_denied(lines, notes)
        whole = len(denied_lines(lines)) == len(lines)
        body = []
        for g in groups:
            if len(g['lines']) == 1:
                body.append(f"Denied: line {g['lines'][0]} · {g['codes'][0]} · \"{g['reason']}\"")
            else:
                which = f"all {len(g['lines'])} lines" if whole and len(groups) == 1 else f"{len(g['lines'])} lines ({_spans(g['lines'])})"
                body.append(f"Denied: {which} · {_codes(g['codes'])} · \"{g['reason']}\"")
        return '\n'.join([head, money] + body + [f"Please look into it — billing team. {sign}"])
    if outcome == NO_ACTION:
        return '\n'.join([head, money, f"Finalized, no line denied. No action proposed. {sign}"])
    if outcome == RECHECK:
        return '\n'.join([head.replace('processed', 'last modified'), f"The payer shows it as {choice.get('status') or 'not finalized'}. Billed {dollars(choice.get('billed'))}.",
                          f"No action proposed; to be looked up again on {_day(recheck_on)}. {sign}"])
    return ''


def propose(choice, detail, cfg, today):
    """What the bot proposes for a claim, from the row taken and its detail
    → {'outcome', 'note', 'status', 'recheck_on', 'groups', 'why'}.
        lines the payer allowed nothing for  → the note and "Payer Contact"
        finalized, nothing denied            → the summary, no action
        not finalized (in process, pending)  → look again in N days
    None of the last two proposes a status. A detail that did not add up
    is no ground for a proposal."""
    from datetime import timedelta
    fields, lines, notes = detail.get('fields') or {}, detail.get('lines') or [], detail.get('notes') or {}
    payer = cfg.get('payer') or 'Blue Shield'
    out = {'outcome': '', 'note': '', 'status': '', 'recheck_on': None, 'groups': [], 'why': ''}
    finalized = bool(re.search(r'finali[sz]ed', str(choice.get('status') or ''), re.I))
    if not finalized and not denied_lines(lines):
        out.update(outcome=RECHECK, recheck_on=today + timedelta(days=int(cfg.get('recheck_days') or 7)),
                   why=f"the payer shows it as {choice.get('status') or 'not finalized'}")
        out['note'] = note_text(payer, choice, fields, lines, notes, today, RECHECK, out['recheck_on'])
        return out
    why = read_whole(fields, lines)
    if why:
        out.update(outcome=READ_INCOMPLETE, why=why)
        return out
    groups = group_denied(lines, notes)
    if groups:
        n = sum(len(g['lines']) for g in groups)
        out.update(outcome=DENIED, status=cfg.get('proposed_status') or 'Payer Contact', groups=groups,
                   why=f"{n} of {len(lines)} line(s) with nothing allowed" + (' — the whole claim' if n == len(lines) else ''))
        out['note'] = note_text(payer, choice, fields, lines, notes, today, DENIED)
        return out
    out.update(outcome=NO_ACTION, why='finalized and no line denied')
    out['note'] = note_text(payer, choice, fields, lines, notes, today, NO_ACTION)
    return out
