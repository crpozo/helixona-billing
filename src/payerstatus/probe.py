"""
B06, phase 0 — the payer's portal read for a handful of claims, and one
look at where a note would be written in eCW (docs/b06, section 10).
Read-only in both. The answers go to the log on lines that begin B06-PROBE.

In the portal, for each claim:
    1. the search form's boxes, by name (once);
    2. which search finds the claim: the names with the date of service;
       else "Patient number" = the eCW claim number (four characters or
       more); else the date alone; else the names a week either side, and
       the names with no dates — typed into the form, never written to the
       log. With each: what the date boxes held when Search was pressed and
       what the form's drop-downs were on;
    3. the list: its columns, "Showing … of …", each row (status, when it
       was last modified, the claim number's last six, its marks, the
       amounts), whether an Export button is there (never pressed);
    4. which claim the rule of section 3.4 takes, and why;
    5. that claim's detail: the amounts, the dates, the lines, the payer's
       note for each line; whether the lines add up to the claim;
    6. the seconds it took.
In eCW, on the first claim only: where the Follow up panel's Notes box and
the Claim Status drop-down are, and what the window's buttons are bound to
— looked at, nothing typed, nothing chosen, closed with Cancel.

Not in the log: a member's name, birth date, ID or address; the "Claim
message" of a detail (it names the patient). A payer's claim number is
written by its last six.
"""
import json
import re
import time

from src.blueshield.session import login_to_provider_portal
from src.claimlogs import run as reader
from src.denials import ecw as grid
from src.ecw import billing_logs as logs
from src.eob.capture import _take_portal, _leave_portal
from src.eob.post import _js
from src.payerstatus import portal, rules
from src.submission import status_rules as base
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_CLAIMS = ['136']
PAYER_RX = re.compile(r'blue\s*shield', re.I)
# In eCW nothing is pressed here but Cancel (by the caller's close_claim).
NEVER_PRESS = ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)', 'Add Notes', 'Clear All')
DIAG_DIR = '/tmp'
PATIENT_NUMBER_MIN = 4      # the portal's box refuses fewer characters
WIDER_DAYS = 7              # the second look by name: this many days either side of the visit

ECW_LOOK_JS = r"""() => {
    // Where a note would go and what would save it — read off the claim
    // window, nothing touched. Names of controls and what they are bound to.
    const said = e => txt(e) || e.value || '';
    const how = el => !el ? '' : (el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.getAttribute('ng-model') ? '[ng-model=' + el.getAttribute('ng-model') + ']' : '')
        + (el.name ? '[name=' + el.name + ']' : '')).slice(0, 110);
    const billing = Array.from(document.querySelectorAll('button, a, input[type="button"]')).find(b => vis(b) && said(b) === 'Billing Logs');
    if (!billing) return {found: false};
    // The Follow up panel: outward from its Billing Logs button to the box
    // that also holds "Recall After".
    let panel = billing.parentElement;
    for (let hop = 0; panel && hop < 10 && !/recall\s*after/i.test(panel.innerText || ''); hop++) panel = panel.parentElement;
    const areas = panel ? Array.from(panel.querySelectorAll('textarea, input[type="text"]')).filter(vis) : [];
    const notes = areas.filter(a => a.tagName === 'TEXTAREA' || /note/i.test([a.id, a.name, a.getAttribute('ng-model'), a.placeholder].join(' ')));
    const status = document.querySelector('select[ng-model="ClaimData.ClaimStatus"]');
    const buttons = Array.from(document.querySelectorAll('button, input[type="button"]')).filter(vis)
        .filter(b => /^(ok|cancel|add notes|clear all|logs|billing logs)$/i.test(said(b)))
        .map(b => ({says: said(b), how: how(b), bound_to: (b.getAttribute('ng-click') || b.getAttribute('onclick') || '').slice(0, 90), disabled: !!b.disabled}));
    return {found: true, panel: panel ? how(panel) : '', panel_fields: areas.map(a => ({how: how(a), empty: !(a.value || '').length, max: a.getAttribute('maxlength') || ''})).slice(0, 12),
            notes_box: notes.map(how).slice(0, 4), claim_status: {how: how(status), options: status ? status.options.length : 0,
            has_payer_contact: !!status && Array.from(status.options).some(o => (o.text || '').trim() === 'Payer Contact'), disabled: !!status && status.disabled}, buttons};
}"""


def _say(label, value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= 900:
        logger.info(f"B06-PROBE {label}: {text}")
        return
    for i in range(0, len(text), 900):
        logger.info(f"B06-PROBE {label} [{i // 900 + 1}]: {text[i:i + 900]}")


def _shot(page, name):
    try:
        page.screenshot(path=f'{DIAG_DIR}/b06_probe_{name}.png')
    except Exception:
        pass


def row_line(r):
    """A results row as it may be written down."""
    return [r['status'], r['modified'].strftime('%m/%d/%Y') if r.get('modified') else '?', rules.short(r['number']),
            '+'.join(sorted(r['marks'])) or '-', rules.dollars(r.get('billed')), rules.dollars(r.get('paid')), rules.dollars(r.get('resp'))]


def name_parts(patient):
    """"Last, First M" as eCW lists it → (last, first)."""
    last, _, rest = str(patient or '').partition(',')
    first = (rest.strip().split() or [''])[0]
    return last.strip(), first


def to_mdy(iso_or_mdy):
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(iso_or_mdy or ''))
    if m:
        return f'{m.group(2)}/{m.group(3)}/{m.group(1)}'
    m = re.match(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{4})', str(iso_or_mdy or ''))
    return f'{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}' if m else ''


def pick_overdue(known, today, cfg, n):
    """Blue Shield claims the Surveillance tab would show as OVERDUE, the
    oldest first."""
    from src.surveillance import rules as watch
    table = base.known_statuses(cfg)
    rows = []
    for cid, c in known.items():
        if not PAYER_RX.search(str(c.get('payer') or '')):
            continue
        r = watch.assess({**c, 'claim_id': cid}, today, cfg, table)
        if r['alert'] == watch.OVERDUE:
            rows.append(r)
    rows.sort(key=lambda r: watch.rank(r, cfg.get('sort_by')))
    return [r['claim_id'] for r in rows[:n]]


def probe_portal_claim(page, cid, claim, first):
    out = {'claim': cid, 'payer_is_blue_shield': bool(PAYER_RX.search(str(claim.get('payer') or ''))), 'status': claim.get('status') or ''}
    dos = to_mdy(claim.get('service_date') or claim.get('dos'))
    if not dos:
        _say(f'claim {cid}', {**out, 'why': 'its date of service is not in the ledger — read it once with "B04 · Read only these claims"'})
        return out
    out['dos'] = dos
    t0 = time.time()
    want = rules.mdy(dos)
    last, first_name = name_parts(claim.get('patient'))
    names = {'last': last, 'first': first_name} if last and first_name else None
    from datetime import timedelta
    wide = ((want - timedelta(days=WIDER_DAYS)).strftime('%m/%d/%Y'), (want + timedelta(days=WIDER_DAYS)).strftime('%m/%d/%Y'))
    found, tried = None, []
    # The ways to find the claim, in order: the names with the visit's date
    # first (what the biller does). A row counts only if its date of
    # service is the visit's; a list with none of them is not an answer.
    ways = [('last name + first name + the date of service', names, (dos, dos), False),
            ('Patient number = eCW claim number + the date of service', {'member': cid} if len(cid) >= PATIENT_NUMBER_MIN else 'short', (dos, dos), False),
            ('the date of service only, the rows then told apart by the member', {}, (dos, dos), True),
            (f'last name + first name + {WIDER_DAYS} days either side', names, wide, False),
            ('last name + first name, no dates — the rows told apart by their date of service', names, ('', ''), False)]
    for how, kw, (start, end), by_member in ways:
        if kw is None:
            tried.append({'way': how, 'result': 'no name in the ledger'})
            continue
        if kw == 'short':
            tried.append({'way': how, 'result': f'not tried: the box wants {PATIENT_NUMBER_MIN} or more characters'})
            continue
        ts = time.time()
        ran = portal.search(page, start, end, **kw)
        got = portal.read_results(page, (last, first_name) if (by_member and last) else None) if ran['ran'] else {'rows': [], 'showing': '', 'none': False}
        mine = portal.for_this_visit(got, want)
        if by_member:
            mine = [r for r in mine if r.get('mine')]
        verdict = ('not run: ' + ran['why']) if not ran['ran'] else 'the portal found none' if (not got['rows'] and (ran.get('none') or got.get('none'))) else \
            f"{len(mine)} row(s) of this visit" + ('' if mine or not got['rows'] else ' — none of the rows is of this visit')
        if ran['ran'] and ran.get('settled') is False:
            verdict += ' · the list was still loading after 45 s'
        tried.append({'way': how, 'boxes filled': ran['filled'], 'each value arrived': ran['arrived'], 'dates asked': ran['dates'],
                      'date boxes when Search was pressed': ran.get('date boxes'), 'kind of date': ran.get('date kind'), 'drop-downs': ran.get('selects'),
                      **({'boxes emptied first': ran['boxes emptied first']} if ran.get('boxes emptied first') else {}),
                      **({'form loaded again': True} if ran.get('attempts', 1) > 1 else {}),
                      'showing': got.get('showing') or '', 'rows on screen': len(got['rows']), 'result': verdict, 'seconds': round(time.time() - ts, 1),
                      **({'dates of service on the list': portal.dates_seen(got)} if got['rows'] and not mine else {}),
                      **({'form says': ran['form_errors']} if ran.get('form_errors') else {})})
        if mine:
            got = {**got, 'rows': mine}
            found = (how, got)
            break
    out['search_s'] = round(time.time() - t0, 1)
    for t in tried:
        _say(f'claim {cid} · 2. search', t)
    if not found:
        _shot(page, f'{cid}_not_found')
        _say(f'claim {cid}', {**out, 'code': rules.NOT_FOUND_IN_PORTAL})
        return out
    how, got = found
    out['found_by'] = how
    if first:
        _say('3. list columns', got['columns'])
        _say('3. columns taken', got['mapped'])
        _say('3. Export / Print / paging on the list (named, not pressed)', got['buttons'] or 'none seen')
        _shot(page, f'{cid}_results')
    _say(f"claim {cid} · 3. the list — {got['showing']}", [row_line(r) for r in got['rows']][:20])
    pick = rules.choose(got['rows'], want)
    _say(f'claim {cid} · 4. the claim taken', {'claim': rules.short(pick['choice']['number']) if pick['choice'] else None, 'why': pick['rule'], 'code': pick['code'] or 'ok',
                                               'rows of another date of service': sum(1 for r in got['rows'] if r.get('dos') and r['dos'] != want)})
    if not pick['choice']:
        out['code'] = pick['code']
        return out
    t1 = time.time()
    number = pick['choice']['number']
    offered = portal.row_clicks(page, number)
    _say(f'claim {cid} · 5. what can be clicked in its row', {'row is clickable': offered.get('row_is_clickable'), 'items': offered.get('items')})
    where, how_opened, led = portal.open_detail(page, number)
    _say(f'claim {cid} · 5. opening the detail', {'opened by': how_opened, 'each click led to (path · title)': led})
    if where is None:
        _shot(page, f'{cid}_no_detail')
        return out
    detail = portal.read_detail(where)
    if where is not page:
        try:
            where.close()
        except Exception:
            pass
    out['detail_s'] = round(time.time() - t1, 1)
    f = detail['fields']
    money = lambda k: rules.dollars(f.get(k))
    day = lambda k: f[k].strftime('%m/%d/%Y') if f.get(k) else ''
    _say(f'claim {cid} · 5. detail', {'heading': detail['head'], 'marks': sorted(detail['marks']), 'received': day('received'), 'billed': money('billed'), 'allowed': money('allowed'),
                                      'patient responsibility': money('resp'), 'paid': money('paid'), 'check date': day('check_date'), 'check status': f.get('check_status'),
                                      'labels found': f.get('labels_found')})
    if first:
        _say('5. detail page sections', detail['sections'])
        _say('5. line columns', detail['line_columns'])
        _shot(page, f'{cid}_detail')
    lines = detail['lines']
    _say(f'claim {cid} · 5. lines (line · code · units · billed · allowed · deductible · copay · co-ins · paid)',
         [[l['line'], l['code'], l['units']] + [rules.dollars(l.get(k)) for k in ('billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'paid')] for l in lines][:40])
    tot = rules.totals(lines)
    why = rules.read_whole(f, lines)
    denied = rules.denied_lines(lines)
    _say(f'claim {cid} · 5. sums and what was denied', {'lines': len(lines), **{k: rules.dollars(v) for k, v in tot.items()}, 'read whole': why or 'yes',
                                                       'denied (allowed 0)': [[l['line'], l['code'], detail['notes'].get(l['line'], '(no note for this line)')] for l in denied],
                                                       'notes for lines': sorted(detail['notes'])})
    out['total_s'] = round(time.time() - t0, 1)
    out.update({'lines': len(lines), 'denied': len(denied), 'whole': not why})
    _say(f'claim {cid} · 6. seconds', out)
    return out


def look_at_ecw(page, cid, aws_client, login, open_claim, close_claim):
    """Point 7: where the note and the status are, and what the buttons are
    bound to. Nothing typed or chosen; Cancel."""
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client) or not grid.open_claims(page):
        _say('7. eCW', 'not reached')
        return
    reader.settle(page, close_claim)
    got = open_claim(page, cid)
    if not bool(got[0] if isinstance(got, tuple) else got):
        _say(f'7. eCW claim {cid}', 'did not open')
        return
    try:
        seen = None
        for _ in range(12):
            for ctx in logs._contexts(page):
                try:
                    seen = ctx.evaluate(_js(ECW_LOOK_JS))
                except Exception:
                    seen = None
                if seen and seen.get('found'):
                    break
            if seen and seen.get('found'):
                break
            time.sleep(0.5)
        _say(f'7. eCW claim {cid} · the Follow up panel and the buttons (looked at, nothing typed)', seen or 'the panel was not found')
        _shot(page, f'{cid}_ecw')
    finally:
        try:
            close_claim(page)
        except Exception:
            pass
        time.sleep(0.6)
        _say('7. eCW · left open after Cancel', [k for k, v in logs.windows_open(page).items() if v] or 'nothing')


def run_payer_status_probe(aws_client, body, login, get_page, open_claim, close_claim):
    """The task. body: claims (default 136), extra (Blue Shield claims the
    Surveillance tab shows OVERDUE to add, default 3), ecw (look at the
    claim window: default true)."""
    from src.surveillance import rules as watch
    named = reader.claim_numbers(body.get('claims')) or list(DEFAULT_CLAIMS)
    extra = int(body.get('extra') if body.get('extra') is not None else 3)
    cfg = watch.load()
    today = base.today_at(cfg)
    table = reader.ensure_table(aws_client)
    known = reader.load_snapshots(table)
    claims = list(named)
    for c in pick_overdue(known, today, cfg, extra + len(named)):
        if len(claims) >= len(named) + extra:
            break
        if c not in claims:
            claims.append(c)
    blue = {cid: c for cid, c in known.items() if PAYER_RX.search(str(c.get('payer') or ''))}
    _say('claims', {'asked': f'{len(named)} named + {extra} overdue', 'looked at': claims,
                    'Blue Shield claims in the ledger': len(blue), 'of them read whole (with notes)': sum(1 for c in blue.values() if c.get('follow_up_read_at')),
                    'of them the Surveillance tab shows OVERDUE': len(pick_overdue(known, today, cfg, 10 ** 6)),
                    'note': '' if len(claims) >= len(named) + extra else 'fewer than asked: an overdue claim must have been read whole first (B04) to be told overdue'})
    logger.info(f"B06-PROBE — read-only; claims {claims}")
    page = get_page()
    seat = _take_portal('the B06 probe', wait_seconds=1800)
    if seat is None:
        _say('portal', "Blue Shield's portal stayed in use by another bot for 30 minutes — nothing was read")
        return {'ok': False, 'reason': 'portal busy'}
    done = []
    try:
        t0 = time.time()
        if not login_to_provider_portal(page, aws_client):
            _say('1. portal', 'the sign-in did not go through (if the log says it waits for a code, type it in the Blue Shield code box)')
            return {'ok': False, 'reason': 'PORTAL_LOGIN_FAILED'}
        _say('1. portal', f'signed in · {round(time.time() - t0, 1)} s')
        if portal.open_search(page):
            _say('1. search form boxes', [f['name'] for f in portal.form_fields(page)])
            _shot(page, 'form')
        for i, cid in enumerate(claims):
            try:
                done.append(probe_portal_claim(page, cid, known.get(cid) or {}, first=(i == 0)))
            except Exception as e:
                _say(f'claim {cid}', f'error: {str(e)[:160]}')
    finally:
        _leave_portal(seat)
    times = [d['total_s'] for d in done if d.get('total_s')]
    if times:
        _say('6. one claim in the portal, on average', f"{sum(times) / len(times):.1f} s over {len(times)} claim(s)")
    if body.get('ecw', True):
        try:
            look_at_ecw(page, named[0], aws_client, login, open_claim, close_claim)
        except Exception as e:
            _say('7. eCW', f'error: {str(e)[:160]}')
    _say('done', f"{len(claims)} claim(s) looked at; nothing was changed in the portal or in eCW")
    return {'ok': True, 'claims': claims}
