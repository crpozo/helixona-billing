"""
B09 — Expected Reimbursement and Variance Engine, phase B09A (docs/b09).

Pure rules: in goes what the B06 stored of a payer's claim (its totals and
its lines, in cents — helixona-payer-status), out comes SHOULD_FIGHT or
NO_FIGHT with the rules that failed. Nothing here reads a portal, eCW or a
table, and nothing writes anywhere. The bot flags; people fight.

For an out-of-network payer's FINALIZED claim:
    1. the allowed total is at least 50 % of the billed total;
    2. vitamin C — a J3490 line, told by its billed amount, the EOB does
       not name the drug — is not denied;
    3. no administration code (96365, 96366, 96367, 96375, probably 96368)
       is denied.
Any of them failing → SHOULD_FIGHT, with the flags. A claim with nothing
allowed on any line is not an underpayment but a denial: FULL_DENIAL, which
the B06 already works (its note and "Payer Contact").

Every threshold and list comes from data/reimbursement.json.
"""
import json
import os
import re

CONFIG_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'data', 'reimbursement.json')
DEFAULTS = {'threshold': 0.50, 'basis': 'allowed',
            'j3490': {'code': 'J3490', 'vitamin_c_amounts': ['900.00'], 'other_amounts': {'125.00': 'methylcobalamin', '40.00': 'B complex'}},
            'admin_codes': ['96365', '96366', '96367', '96368', '96375'], 'min_worth_fighting': '2.00',
            'in_network': ['anthem', 'blue cross', 'medicare'], 'excluded': ['cigna'], 'cigna_threshold': 0.40, 'payers': ['blue shield'],
            'posted_statuses': ['Paid in Full', 'Partial Payment', 'Patient', 'Payment Posting']}

SHOULD_FIGHT, NO_FIGHT = 'SHOULD_FIGHT', 'NO_FIGHT'
FULL_DENIAL = 'FULL_DENIAL'                 # → B06 / B07; not counted as a variance
NO_PAYER_DATA, NOT_FINALIZED, READ_INCOMPLETE = 'NO_PAYER_DATA', 'NOT_FINALIZED', 'READ_INCOMPLETE'
IN_NETWORK_SKIPPED, CIGNA_SKIPPED, OTHER_PAYER_SKIPPED = 'IN_NETWORK_SKIPPED', 'CIGNA_SKIPPED', 'OTHER_PAYER_SKIPPED'
EXCEPTIONS = (NO_PAYER_DATA, NOT_FINALIZED, READ_INCOMPLETE, IN_NETWORK_SKIPPED, CIGNA_SKIPPED, OTHER_PAYER_SKIPPED)
FLAG_UNDER_50, FLAG_VITC_DENIED, FLAG_ADMIN_DENIED = 'FLAG_UNDER_50', 'FLAG_VITC_DENIED', 'FLAG_ADMIN_DENIED'
J3490_UNKNOWN_AMOUNT = 'J3490_UNKNOWN_AMOUNT'    # a datum, never an alert
VITAMIN_C = 'vitamin C'
# What a stored line must carry for the rules to be worked out.
LINE_NEEDS = ('code', 'billed', 'allowed', 'paid')


def cents(text):
    """"900.00" → 90000. None when it is not an amount."""
    m = re.fullmatch(r'\s*\$?\s*(\d[\d,]*)(?:\.(\d{1,2}))?\s*', str(text if text is not None else ''))
    if not m:
        return None
    return int(m.group(1).replace(',', '')) * 100 + int((m.group(2) or '0').ljust(2, '0'))


def dollars(c):
    return '' if c is None else f"${int(c) / 100:,.2f}"


def pct(part, whole):
    """A share as a percentage with one decimal, or None with nothing to divide by."""
    if part is None or not whole:
        return None
    return round(int(part) * 100.0 / int(whole), 1)


def load(path=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(path or CONFIG_FILE, encoding='utf-8') as fh:
            for k, v in json.load(fh).items():
                if k.startswith('_'):
                    continue
                cfg[k] = {kk: vv for kk, vv in v.items() if not kk.startswith('_')} if isinstance(v, dict) else v
    except (OSError, ValueError):
        pass
    cfg['basis'] = 'paid' if str(cfg.get('basis')).lower() == 'paid' else 'allowed'
    cfg['threshold'] = float(cfg.get('threshold') or 0.5)
    return cfg


def payer_scope(payer, cfg):
    """'' when the payer is one the phase covers, else why it is skipped."""
    name = str(payer or '').lower()
    if any(str(p).lower() in name for p in cfg.get('in_network') or []):
        return IN_NETWORK_SKIPPED
    if any(str(p).lower() in name for p in cfg.get('excluded') or []):
        return CIGNA_SKIPPED
    if cfg.get('payers') and not any(str(p).lower() in name for p in cfg['payers']):
        return OTHER_PAYER_SKIPPED
    return ''


def what_j3490_is(line, cfg):
    """A J3490 line by its billed amount → 'vitamin C', the other drug's
    name, or J3490_UNKNOWN_AMOUNT. None for a line of another code."""
    j = cfg.get('j3490') or {}
    if str(line.get('code') or '').upper() != str(j.get('code') or 'J3490').upper():
        return None
    billed = line.get('billed')
    if billed is not None and billed in {cents(a) for a in j.get('vitamin_c_amounts') or []}:
        return VITAMIN_C
    for amount, name in (j.get('other_amounts') or {}).items():
        if billed is not None and cents(amount) == billed:
            return str(name)
    return J3490_UNKNOWN_AMOUNT


def lines_complete(lines):
    """'' when every line carries what the rules need, else what is missing."""
    if not lines:
        return 'no line of the claim is stored'
    for l in lines:
        missing = [k for k in LINE_NEEDS if l.get(k) is None or l.get(k) == '']
        if missing:
            return f"line {l.get('line') or '?'} has no {', '.join(missing)}"
    return ''


def evaluate(review, cfg):
    """One claim, as the B06 stored it → {'result', 'flags', 'why',
    'billed', 'allowed', 'paid', 'pct_allowed', 'pct_paid', 'rule1',
    'rule2', 'rule3', 'j3490', 'admin', 'not_worth'}. Amounts in cents."""
    review = review or {}
    lines = [dict(l, **{k: (int(l[k]) if l.get(k) is not None else None) for k in ('billed', 'allowed', 'paid', 'deductible', 'copay', 'coinsurance')}) for l in review.get('lines') or []]
    out = {'result': '', 'flags': [], 'why': '', 'billed': None, 'allowed': None, 'paid': None, 'pct_allowed': None, 'pct_paid': None,
           'rule1': None, 'rule2': None, 'rule3': None, 'j3490': [], 'admin': [], 'not_worth': [], 'data': []}

    def stop(code, why):
        out.update(result=code, why=why)
        return out

    skipped = payer_scope(review.get('payer'), cfg)
    if skipped:
        return stop(skipped, f"payer {review.get('payer') or '?'} is not in this phase")
    if not review.get('payer_claim'):
        return stop(NO_PAYER_DATA, 'the B06 has no claim of the payer for it' + (f" ({review.get('outcome')})" if review.get('outcome') else ''))
    if not re.search(r'finali[sz]ed', str(review.get('payer_status') or ''), re.I):
        return stop(NOT_FINALIZED, f"the payer shows it as {review.get('payer_status') or 'not finalized'}")
    if review.get('outcome') == READ_INCOMPLETE:
        return stop(READ_INCOMPLETE, review.get('why') or 'the detail was not read whole')
    missing = lines_complete(lines)
    if missing:
        return stop(NO_PAYER_DATA if not lines else READ_INCOMPLETE, missing)
    total = lambda k: sum(l.get(k) or 0 for l in lines)
    billed = int(review['billed']) if review.get('billed') is not None else total('billed')
    allowed = int(review['allowed']) if review.get('allowed') is not None else total('allowed')
    paid = int(review['paid']) if review.get('paid') is not None else total('paid')
    if total('billed') != billed:
        return stop(READ_INCOMPLETE, f"the lines' billed adds up to {dollars(total('billed'))} and the claim says {dollars(billed)}")
    out.update(billed=billed, allowed=allowed, paid=paid, pct_allowed=pct(allowed, billed), pct_paid=pct(paid, billed))

    # The lines the rules look at, whatever the claim comes to.
    admin_codes = {str(c) for c in cfg.get('admin_codes') or []}
    for l in lines:
        kind = what_j3490_is(l, cfg)
        if kind:
            out['j3490'].append({'line': l.get('line'), 'is': kind, 'billed': l['billed'], 'allowed': l['allowed'], 'paid': l['paid'],
                                 'pct_allowed': pct(l['allowed'], l['billed']), 'denied': l['allowed'] == 0})
            if kind == J3490_UNKNOWN_AMOUNT and J3490_UNKNOWN_AMOUNT not in out['data']:
                out['data'].append(J3490_UNKNOWN_AMOUNT)
        if str(l.get('code')) in admin_codes:
            out['admin'].append({'line': l.get('line'), 'code': str(l['code']), 'billed': l['billed'], 'allowed': l['allowed'], 'denied': l['allowed'] == 0})

    if allowed == 0 and all(l['allowed'] == 0 for l in lines):
        return stop(FULL_DENIAL, f"nothing allowed on any of the {len(lines)} line(s): a denial, not an underpayment — the B06 works it")

    # Rule 1: the allowed (or paid) total against the billed total.
    basis = cfg['basis']
    share = (allowed if basis == 'allowed' else paid) / billed if billed else 0.0
    out['rule1'] = {'pass': share >= cfg['threshold'], 'basis': basis, 'pct': pct(allowed if basis == 'allowed' else paid, billed), 'needs': round(cfg['threshold'] * 100, 1)}
    if not out['rule1']['pass']:
        out['flags'].append(FLAG_UNDER_50)
    # Rule 2: vitamin C not denied. Denied = nothing allowed. A line allowed
    # and paid $0 because it went to the deductible is not denied.
    vitc = [j for j in out['j3490'] if j['is'] == VITAMIN_C]
    out['rule2'] = {'pass': not any(j['denied'] for j in vitc), 'vitamin_c_lines': len(vitc), 'denied': [j['line'] for j in vitc if j['denied']]}
    if not out['rule2']['pass']:
        out['flags'].append(FLAG_VITC_DENIED)
    # Rule 3: no administration code denied.
    gone = [a for a in out['admin'] if a['denied']]
    out['rule3'] = {'pass': not gone, 'present': sorted({a['code'] for a in out['admin']}), 'denied': sorted({a['code'] for a in gone})}
    if gone:
        out['flags'].append(FLAG_ADMIN_DENIED)
    # Denied lines that are no ground for a fight: a known J3490 that is not
    # vitamin C (it pays cents). Shown, not flagged.
    out['not_worth'] = [{'line': j['line'], 'is': j['is'], 'billed': j['billed']} for j in out['j3490']
                        if j['denied'] and j['is'] not in (VITAMIN_C, J3490_UNKNOWN_AMOUNT)]
    if out['flags']:
        said = {FLAG_UNDER_50: f"{basis} is {out['rule1']['pct']} % of billed, under {out['rule1']['needs']} %",
                FLAG_VITC_DENIED: f"vitamin C denied (line {', '.join(str(n) for n in out['rule2']['denied'])})",
                FLAG_ADMIN_DENIED: f"administration code denied ({', '.join(out['rule3']['denied'])})"}
        return stop(SHOULD_FIGHT, ' · '.join(said[f] for f in out['flags']))
    return stop(NO_FIGHT, f"{basis} is {out['rule1']['pct']} % of billed; vitamin C and the administration codes were not denied")
