"""
B10 probe · G7 — the 835s eCW holds and nobody posted, looked at and
counted (docs/b10, section 3). Read-only: Billing → ERA, the Posting Status
filter as the team has it (UnPosted), the list read page by page with the
reader Remittance already uses (src/checks/ecw_era). "E-post" is never
pressed, no ERA is opened, imported or marked.

The answers go to the log on lines that begin B10-ERA: the list's columns,
how many ERAs are unposted, of which payers, how old, by which method.
An ERA row names a payer and a payment — no patient.
"""
import json
import re
from datetime import date, datetime

from src.checks import ecw_era
from src.checks.ecw_payments import _read_grid
from src.utils.logger import get_logger

logger = get_logger(__name__)

NEVER_PRESS = ('E-Post', 'E-post', 'ePost', 'Mark as Post', 'Post', 'Import ERA', 'Import', 'Delete', 'Process', 'Save')
AGE_BANDS = ((7, '0–7 days'), (30, '8–30 days'), (60, '31–60 days'), (90, '61–90 days'), (10 ** 6, 'over 90 days'))


def _say(label, value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for i in range(0, max(len(text), 1), 900):
        logger.info(f"B10-ERA {label}{f' [{i // 900 + 1}]' if len(text) > 900 else ''}: {text[i:i + 900]}")


def day_of(text):
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', str(text or ''))
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    m = re.search(r'(\d{4})-(\d{2})-(\d{2})', str(text or ''))
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except ValueError:
        return None


def cents(text):
    m = re.fullmatch(r'-?\d+(\.\d{1,2})?', str(text or '').strip())
    return int(round(float(text) * 100)) if m else None


def summarize(eras, today):
    """The unposted ERAs by payer, by age and by method. Amounts in dollars."""
    money = lambda c: f"${c / 100:,.2f}"
    by_payer, by_age, by_method, undated, total = {}, {label: 0 for _, label in AGE_BANDS}, {}, 0, 0
    for e in eras:
        amount = cents(e.get('amount')) or 0
        total += amount
        d = day_of(e.get('dated'))
        age = (today - d).days if d else None
        p = by_payer.setdefault(str(e.get('payer') or '(no payer shown)').strip()[:50], {'eras': 0, 'cents': 0, 'oldest': None, 'newest': None})
        p['eras'] += 1
        p['cents'] += amount
        if age is None:
            undated += 1
        else:
            p['oldest'] = age if p['oldest'] is None else max(p['oldest'], age)
            p['newest'] = age if p['newest'] is None else min(p['newest'], age)
            by_age[next(label for limit, label in AGE_BANDS if age <= limit)] += 1
        m = str(e.get('method') or '(none shown)').strip()[:20]
        by_method[m] = by_method.get(m, 0) + 1
    payers = sorted(by_payer.items(), key=lambda kv: -kv[1]['eras'])
    return {'unposted': len(eras), 'total': money(total), 'undated': undated, 'by_age': by_age, 'by_method': by_method,
            'by_payer': [{'payer': name, 'eras': v['eras'], 'amount': money(v['cents']), 'oldest (days)': v['oldest'], 'newest (days)': v['newest']} for name, v in payers]}


def run_era_probe(aws_client, body, login, get_page):
    """The task. body: max_pages (default 60)."""
    logger.info("B10-ERA — read-only: Billing → ERA, the unposted 835s counted. E-post is not pressed")
    page = get_page()
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
        _say('eCW', 'the sign-in did not go through — nothing was read')
        return {'ok': False, 'reason': 'ecw login'}
    if not ecw_era.open_era(page):
        _say('1. screen', 'Billing → ERA was not reached — nothing was read')
        return {'ok': False, 'reason': 'no ERA screen'}
    # The screen before anything is touched: its columns and its buttons, by name.
    try:
        hdrs, rows, recognised = _read_grid(page)
        _say('1. columns of the list (as eCW shows them)', [h for h in hdrs if h][:24])
        _say('1. rows on the first page, before the filter', len(rows))
        buttons = page.evaluate(r"""() => Array.from(new Set(Array.from(document.querySelectorAll('button, input[type="button"], a.btn'))
            .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
            .map(b => (b.innerText || b.value || '').replace(/\s+/g, ' ').trim()).filter(t => t && t.length < 30))).slice(0, 40)""")
        _say('1. buttons on the screen (named, none pressed but Filter and Next)', buttons)
    except Exception as e:
        _say('1. screen', f'could not be described: {str(e)[:120]}')
    eras = ecw_era.list_unposted(page, navigate=False, max_pages=int(body.get('max_pages') or 60))
    if eras is None:
        _say('2. unposted', 'the list was not read — nothing is concluded')
        return {'ok': False, 'reason': 'list not read'}
    got = summarize(eras, date.today())
    _say('2. unposted 835s', {'unposted': got['unposted'], 'total amount': got['total'], 'without a date': got['undated']})
    _say('3. by age (from the DATED column)', got['by_age'])
    _say('3. by method', got['by_method'])
    _say('4. by payer (payer · ERAs · amount · oldest and newest, in days)', got['by_payer'][:60])
    _say('done', f"{got['unposted']} unposted ERA(s) read; nothing was posted, opened or changed in eCW")
    return {'ok': True, **{k: got[k] for k in ('unposted', 'total')}}
