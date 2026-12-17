"""
Blue Shield's Provider Connection, read for one claim: the search of
"Check claim status", the list it answers with, and a claim's detail
(docs/b06, sections 3.3–3.5). The sign-in is the one every bot uses
(src/blueshield/session), and so is the one seat at the portal
(src/eob/capture._take_portal).

Read-only: a search form is filled and searched, a claim's own link is
followed. Never "Export", never "View EOB", never the chat, never "Attach
supporting documents" or "Resolve claim issue or dispute".

Nothing of the member is taken off a page: of a results row only the
status, the claim number, the dates, the amounts and the check number; of a
detail only the labels named in DETAIL_LABELS, the lines' table and the
"Claim notes" that begin "LINE n". The "Claim message" is not read — it
carries the patient's name.
"""
import re
import time

from src.blueshield.session import CLAIM_STATUS_URL
from src.eob.capture import _type_into, _wait_for, _wait_results, _no_results
from src.payerstatus import rules
from src.utils.logger import get_logger

logger = get_logger(__name__)

NEVER_PRESS = ('Export', 'Export (5k claims max)', 'Print', 'View EOB', 'Attach supporting documents', 'Resolve claim issue or dispute', 'Start a conversation')
DETAIL_LABELS = ('Dates of service', 'Claim received', 'Amount billed', 'Allowed amount', 'Patient responsibility', 'Amount paid',
                 'Check/EFT date', 'Check/EFT status', 'Check/EFT amount')

FIELDS_JS = r"""(() => {
    // Every input of the search form with what names it: the label of its
    // mat-form-field, its aria-label, its placeholder. Names only.
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    return Array.from(document.querySelectorAll('input')).map((el, i) => {
        const r = el.getBoundingClientRect();
        const ff = el.closest('mat-form-field, .mat-form-field, .form-group, label');
        const lab = ff ? (ff.querySelector('mat-label, label') || ff) : null;
        const id = el.id && document.querySelector('label[for="' + el.id + '"]');
        return {i, shown: r.width > 0 && r.height > 0, type: el.type || '',
                name: [lab ? txt(lab) : '', id ? txt(id) : '', el.getAttribute('aria-label') || '', el.placeholder || '', el.getAttribute('formcontrolname') || '']
                    .filter(Boolean).join(' | ').slice(0, 120)};
    }).filter(d => d.shown && !/hidden|checkbox|radio/.test(d.type));
})"""

RESULTS_JS = r"""(() => {
    // The results table: its headers and, of each row, every cell's text and
    // the links it holds. What is kept of a row is decided in Python, by
    // the header of each cell.
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    let best = null;
    for (const c of document.querySelectorAll('table, mat-table, [role="table"], [role="grid"]')) {
        const hdrs = Array.from(c.querySelectorAll('th, [role="columnheader"], mat-header-cell')).map(txt);
        if (!hdrs.some(h => /claim number/i.test(h))) continue;
        const rows = [];
        for (const r of c.querySelectorAll('tbody tr, tr[mat-row], mat-row, [role="row"]')) {
            const cells = Array.from(r.querySelectorAll('td, mat-cell, [role="cell"], [role="gridcell"]')).map(txt);
            if (cells.length >= 4) rows.push(cells);
        }
        if (!best || rows.length > best.rows.length) best = {hdrs, rows};
    }
    const body = (document.body && document.body.innerText) || '';
    const form = Array.from(document.querySelectorAll('mat-error, .mat-error, [role="alert"], .error-message')).map(txt).filter(t => t && t.length < 120).slice(0, 6);
    const search = Array.from(document.querySelectorAll('button')).find(b => txt(b) === 'Search');
    if (best) { best.errors = form; best.search_disabled = !!search && (search.disabled || search.getAttribute('aria-disabled') === 'true'); }
    const showing = (body.match(/showing\s+[\d,]+\s*[–-]\s*[\d,]+\s+of\s+[\d,]+\s+claims?/i) || [''])[0];
    const buttons = Array.from(document.querySelectorAll('button, a')).map(txt).filter(t => /export|print|show more|next|previous/i.test(t) && t.length < 40);
    return {hdrs: best ? best.hdrs : [], rows: best ? best.rows : [], showing, buttons: Array.from(new Set(buttons)).slice(0, 10),
            errors: best ? best.errors : form, search_disabled: best ? best.search_disabled : (!!search && search.disabled)};
})"""

VALUES_JS = r"""((wanted) => {
    // Did what was typed arrive in its box? Yes or no for each — the values
    // themselves stay on the page.
    const inputs = Array.from(document.querySelectorAll('input'));
    const out = {};
    for (const [name, i, value] of wanted) out[name] = !!inputs[i] && (inputs[i].value || '').trim().toLowerCase() === String(value).trim().toLowerCase();
    return out;
})"""

ROW_CLICKS_JS = r"""((number) => {
    // What can be clicked in the row of this claim: tag, role, where it
    // leads (the path only), and whether its text is the claim's number.
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const row = Array.from(document.querySelectorAll('tbody tr, tr[mat-row], mat-row, [role="row"]')).find(r => txt(r).includes(number));
    if (!row) return {row: false, items: []};
    const items = Array.from(row.querySelectorAll('a, button, [role="link"], [role="button"], [tabindex], [routerlink], [ng-reflect-router-link]')).map(e => {
        const t = txt(e);
        let href = '';
        try { href = e.href ? new URL(e.href).pathname : (e.getAttribute('routerlink') || e.getAttribute('ng-reflect-router-link') || ''); } catch (x) {}
        return {tag: e.tagName.toLowerCase(), role: e.getAttribute('role') || '', is_number: t.replace(/\(.*?\)/g, '').trim() === number, says: t.includes(number) ? 'the claim number' : t.slice(0, 20), href: href.slice(0, 60),
                target: e.getAttribute('target') || ''};
    });
    row.setAttribute('data-hx-row', '1');
    const cellPointer = Array.from(row.querySelectorAll('td, mat-cell')).some(c => getComputedStyle(c).cursor === 'pointer');
    return {row: true, items, row_is_clickable: getComputedStyle(row).cursor === 'pointer' || cellPointer};
})"""

ON_DETAIL_JS = r"""(() => {
    // A claim's detail is on the screen: by what the page says, not by its
    // address alone.
    const body = (document.body && document.body.innerText) || '';
    return /allowed amount/i.test(body) && /claim received/i.test(body) && /procedure code/i.test(body);
})"""

DETAIL_JS = r"""((labels) => {
    // Of the detail page: the value beside each label asked for, the claim's
    // heading, every table (its headers and its rows), and what follows the
    // words "Claim notes".
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const leaves = Array.from(document.querySelectorAll('dt, th, td, span, div, label, p, strong, b, h3, h4')).filter(el => vis(el) && el.children.length === 0 && txt(el).length < 60);
    const fields = {};
    for (const label of labels) {
        const want = label.toLowerCase();
        const el = leaves.find(e => { const t = txt(e).toLowerCase().replace(/:$/, ''); return t === want; });
        if (!el) continue;
        let v = '';
        const sib = el.nextElementSibling;
        if (sib && txt(sib)) v = txt(sib);
        if (!v && el.parentElement) { const ps = el.parentElement.nextElementSibling; if (ps && txt(ps)) v = txt(ps); }
        if (!v && el.parentElement) v = txt(el.parentElement).slice(txt(el).length).trim();
        fields[label] = v.slice(0, 60);
    }
    const tables = [];
    for (const c of document.querySelectorAll('table, mat-table, [role="table"], [role="grid"]')) {
        const hdrs = Array.from(c.querySelectorAll('th, [role="columnheader"], mat-header-cell')).map(txt);
        const rows = [];
        for (const r of c.querySelectorAll('tbody tr, tr[mat-row], mat-row, [role="row"]')) {
            const cells = Array.from(r.querySelectorAll('td, mat-cell, [role="cell"], [role="gridcell"]')).map(txt);
            if (cells.length >= 4) rows.push(cells);
        }
        if (hdrs.length && rows.length) tables.push({hdrs, rows});
    }
    const body = (document.body && document.body.innerText) || '';
    const head = (body.match(/claim\s+\S+\s*(\((adjusted|denied)\)\s*)*[^\n]{0,60}?(finalized|pending|in process|received|denied)[^\n]{0,40}/i) || [''])[0];
    const at = body.search(/claim notes/i);
    const notes = at >= 0 ? body.slice(at, at + 4000) : '';
    const sections = Array.from(document.querySelectorAll('h1, h2, h3, h4, mat-panel-title, [role="heading"]')).filter(vis).map(txt).filter(t => t && t.length < 50).slice(0, 30);
    return {url: location.pathname, fields, tables, head, notes, sections};
})"""


def open_search(page):
    page.goto(CLAIM_STATUS_URL, wait_until='domcontentloaded', timeout=60000)
    _wait_for(page, lambda: page.query_selector('mat-select, [role="combobox"]') is not None, timeout=25)
    time.sleep(0.6)
    return bool(page.query_selector('mat-select, [role="combobox"]'))


def form_fields(page):
    try:
        return page.evaluate(FIELDS_JS) or []
    except Exception:
        return []


def _field(fields, pattern, nth=0):
    hits = [f for f in fields if re.search(pattern, f['name'], re.I)]
    return hits[nth] if len(hits) > nth else None


def search(page, dos, member='', last='', first=''):
    """Fill the form — dates of service (start = end = the visit's date) and,
    if given, the "Member ID/Subscriber ID/Patient number" box or the two
    name boxes — and Search. Returns {'filled' (names of the boxes),
    'arrived' (did each value reach its box), 'ran', 'why'}. What is typed
    is not logged."""
    out = {'filled': [], 'arrived': {}, 'ran': False, 'why': '', 'dates': f'{dos} → {dos}' if dos else ''}
    if not open_search(page):
        out['why'] = 'the search form did not open'
        return out
    time.sleep(1.0)
    # The list the page opens with: its count line and its first rows.
    sig = lambda g: ((g.get('showing') or ''), len(g.get('rows') or []), tuple(' '.join(r[:4]) for r in (g.get('rows') or [])[:3]))
    before = sig(page.evaluate(RESULTS_JS) or {})
    fields = form_fields(page)
    handles = page.query_selector_all('input')
    start = _field(fields, r'start') or _field(fields, r'date', 0)
    end = _field(fields, r'end') or _field(fields, r'date', 1)
    typed = []

    def put(name, box, value):
        _type_into(page, handles[box['i']], value)
        typed.append([name, box['i'], value])
        out['filled'].append(name)

    if member:
        box = _field(fields, r'member id|subscriber|patient number')
        if not box:
            out['why'] = 'no Member ID / Patient number box on the form'
            return out
        put('Member ID/Subscriber ID/Patient number', box, member)
    if last:
        lb, fb = _field(fields, r'last name'), _field(fields, r'first name')
        if not lb or not fb:
            out['why'] = 'no name boxes on the form'
            return out
        put('Last name', lb, last)
        put('First name', fb, first)
    if dos and start and end:
        put('Start date', start, dos)
        put('End date', end, dos)
    elif dos:
        out['why'] = 'no date boxes on the form'
        return out
    try:
        out['arrived'] = page.evaluate(VALUES_JS, typed) or {}
    except Exception:
        out['arrived'] = {}
    state = page.evaluate(RESULTS_JS) or {}
    out['form_errors'] = state.get('errors') or []
    out['search_disabled'] = bool(state.get('search_disabled'))
    try:
        page.locator('button', has_text=re.compile(r'^\s*Search\s*$')).first.click(timeout=5000)
    except Exception:
        try:
            page.click('button[type="submit"]', timeout=5000)
        except Exception:
            out['why'] = 'the Search button did not take the click'
            return out
    # The page opens with a list of everything ("Showing 1–50 of 7,099").
    # The search has run when what is listed is no longer that — the count
    # line or the first rows changed — or the portal says it found nothing.
    # Until then what is on the screen is not an answer.
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(0.7)
        now = page.evaluate(RESULTS_JS) or {}
        if _no_results(page) or sig(now) != before:
            out['ran'] = True
            break
    if not out['ran']:
        out['why'] = 'the list did not change after Search — the portal did not run it' + (' (the button is disabled)' if out['search_disabled'] else '') \
                     + (f" · the form says: {out['form_errors']}" if out['form_errors'] else '')
    time.sleep(0.8)
    return out


def same_person(member_cell, last, first):
    """Is this row's member the claim's patient — by the words of the name,
    whatever their order, case or punctuation. Used to tell rows apart in
    memory; neither name is kept or logged."""
    words = lambda t: {w for w in re.sub(r'[^A-Za-z ]', ' ', str(t or '')).upper().split() if len(w) > 1}
    cell = words(member_cell)
    want_last, want_first = words(last), words(first)
    return bool(cell) and bool(want_last) and want_last <= cell and (not want_first or bool(want_first & cell))


def _col(hdrs, pattern):
    for i, h in enumerate(hdrs):
        if re.search(pattern, h, re.I):
            return i
    return -1


def read_results(page, patient=None):
    """The list the search answered with → {'rows', 'showing', 'columns',
    'buttons', 'none'}. Of each row: status, when it was last modified, the
    claim number, its marks, the dates of service, the three amounts and
    the check number. The member's name and ID are not taken — with
    `patient` (last, first) each row only says whether it is that person's
    ('mine'), and the name goes no further."""
    got = page.evaluate(RESULTS_JS) or {}
    hdrs = got.get('hdrs') or []
    ix = {'status': _col(hdrs, r'claim status'), 'number': _col(hdrs, r'claim number'), 'type': _col(hdrs, r'claim type'),
          'dos': _col(hdrs, r'dates? of service'), 'billed': _col(hdrs, r'billed'), 'paid': _col(hdrs, r'amount paid|\bpaid\b'),
          'resp': _col(hdrs, r'patient responsibility'), 'check': _col(hdrs, r'check')}
    who = _col(hdrs, r'member name')
    # A table whose header row has one cell more or fewer than its rows
    # (a leading icon cell) is read from the right-hand side.
    rows = []
    for cells in got.get('rows') or []:
        shift = len(cells) - len(hdrs) if hdrs and len(cells) != len(hdrs) else 0
        cell = lambda k: cells[ix[k] + shift] if ix[k] >= 0 and 0 <= ix[k] + shift < len(cells) else ''
        number = re.sub(r'\(.*?\)', '', cell('number')).strip()
        m = re.search(r'[A-Z0-9]{8,}', number)
        number = m.group(0) if m else number
        if not number:
            continue
        rows.append({'number': number, 'status': re.sub(r'\d{1,2}/\d{1,2}/\d{4}.*', '', cell('status')).strip(),
                     'modified': rules.mdy(cell('status')), 'marks': rules.marks_of(cell('number'), cell('status')),
                     'type': cell('type'), 'dos': rules.mdy(cell('dos')), 'billed': rules.cents(cell('billed')),
                     'paid': rules.cents(cell('paid')), 'resp': rules.cents(cell('resp')),
                     'check': re.sub(r'\D', '', cell('check')),
                     'mine': same_person(cells[who + shift] if who >= 0 and 0 <= who + shift < len(cells) else '', *patient) if patient else None})
    return {'rows': rows, 'showing': got.get('showing') or '', 'columns': hdrs, 'buttons': got.get('buttons') or [],
            'none': not rows and _no_results(page), 'mapped': {k: v for k, v in ix.items()}, 'total': total_of(got.get('showing'))}


def total_of(showing):
    m = re.search(r'of\s+([\d,]+)\s+claims?', str(showing or ''), re.I)
    return int(m.group(1).replace(',', '')) if m else None


def for_this_visit(got, dos):
    """Did the search answer for this visit? Rows of the visit's date are
    the answer. A list with none of them is the portal's list of everything
    — the filter did not take — and is no answer at all."""
    rows = [r for r in got.get('rows') or [] if r.get('dos') == dos]
    return rows


def row_clicks(page, number):
    try:
        return page.evaluate(ROW_CLICKS_JS, number) or {}
    except Exception:
        return {}


def on_detail(page):
    try:
        return bool(page.evaluate(ON_DETAIL_JS))
    except Exception:
        return False


def open_detail(page, number, wait_s=40):
    """Open the claim's detail from its row → (the page it is on, how it was
    opened) or (None, why not). The claim number is the way in; it may be a
    link, a button or a cell that takes the click, and may open a new tab.
    "View EOB" in the same row is never the thing clicked."""
    offered = row_clicks(page, number)
    if not offered.get('row'):
        return None, 'the row of the claim is not on the screen'
    row = page.locator('[data-hx-row="1"]').first
    tries = []
    exact = re.compile(r'^\s*' + re.escape(number) + r'(\s*\(.*\))*\s*$')
    for how, target in (('the claim number (a link or a button)', row.locator('a, button, [role="link"], [role="button"]').filter(has_text=exact)),
                        ('the text of the claim number', row.get_by_text(number, exact=False)),
                        ('the cell of the claim number', row.locator('td, mat-cell, [role="cell"], [role="gridcell"]').filter(has_text=number))):
        try:
            if target.count() == 0:
                continue
            el = target.first
            el.scroll_into_view_if_needed(timeout=4000)
            opened = None
            try:
                with page.context.expect_page(timeout=3500) as fresh:
                    el.click(timeout=6000)
                opened = fresh.value
            except Exception:
                opened = None                     # no new tab: the same page, or nothing
            where = opened or page
            if opened:
                try:
                    opened.wait_for_load_state('domcontentloaded', timeout=20000)
                except Exception:
                    pass
            if _wait_for(where, lambda: on_detail(where), timeout=wait_s if not tries else 12, poll=0.5):
                time.sleep(1.0)
                return where, how + (' · in a new tab' if opened else '')
            tries.append(how)
            if opened:
                try:
                    opened.close()
                except Exception:
                    pass
        except Exception as e:
            tries.append(f'{how}: {str(e)[:60]}')
    return None, f"clicked {tries or 'nothing'} and no detail came"


LINE_COLS = (('line', r'^line'), ('dos', r'dates? of service'), ('pos', r'place of service'), ('units', r'units'), ('code', r'procedure'),
             ('modifier', r'modifier'), ('billed', r'billed'), ('allowed', r'allowed'), ('deductible', r'deductible'), ('copay', r'co-?pay'),
             ('coinsurance', r'co-?ins'), ('paid', r'paid'))


def read_detail(page):
    """The detail page → {'fields', 'lines', 'notes', 'marks', 'sections'}.
    Amounts in cents. notes: {line number: the payer's words for it}."""
    got = page.evaluate(DETAIL_JS, list(DETAIL_LABELS)) or {}
    f = got.get('fields') or {}
    fields = {'dos': rules.mdy(f.get('Dates of service')), 'received': rules.mdy(f.get('Claim received')),
              'billed': rules.cents(f.get('Amount billed')), 'allowed': rules.cents(f.get('Allowed amount')),
              'resp': rules.cents(f.get('Patient responsibility')), 'paid': rules.cents(f.get('Amount paid')),
              'check_date': rules.mdy(f.get('Check/EFT date')), 'check_status': (f.get('Check/EFT status') or '')[:40],
              'check_amount': rules.cents(f.get('Check/EFT amount')), 'labels_found': sorted(f)}
    lines = []
    table = next((t for t in got.get('tables') or [] if any(re.search(r'procedure', h, re.I) for h in t['hdrs'])), None)
    if table:
        hdrs = table['hdrs']
        ix = {k: _col(hdrs, rx) for k, rx in LINE_COLS}
        for cells in table['rows']:
            shift = len(cells) - len(hdrs) if len(cells) != len(hdrs) else 0
            cell = lambda k: cells[ix[k] + shift] if ix[k] >= 0 and 0 <= ix[k] + shift < len(cells) else ''
            if not re.search(r'\d', cell('line')) or not cell('code'):
                continue
            lines.append({'line': int(re.sub(r'\D', '', cell('line')) or 0), 'code': cell('code')[:12], 'modifier': cell('modifier')[:12],
                          'units': cell('units')[:6], 'dos': rules.mdy(cell('dos')),
                          **{k: rules.cents(cell(k)) for k in ('billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'paid')}})
    notes = {}
    # Only what the payer says of a line: "LINE 14 — …". The rest of the
    # page's free text is left where it is.
    for m in re.finditer(r'LINE\s*(\d+)\s*[—–\-:]*\s*([^\n]+(?:\n(?!\s*LINE\s*\d)(?!\s*$)[^\n]+)*)', got.get('notes') or '', re.I):
        text = re.sub(r'\s+', ' ', m.group(2)).strip()
        if text:
            notes[int(m.group(1))] = text[:400]
    return {'fields': fields, 'lines': lines, 'notes': notes, 'marks': rules.marks_of(got.get('head')),
            'head': re.sub(r'claim\s+\S+', 'Claim', (got.get('head') or ''), count=1, flags=re.I)[:90],
            'sections': got.get('sections') or [], 'line_columns': table['hdrs'] if table else [], 'url': got.get('url') or ''}
