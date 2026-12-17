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
    const showing = (body.match(/showing\s+[\d,]+\s*[–-]\s*[\d,]+\s+of\s+[\d,]+\s+claims?/i) || [''])[0];
    const buttons = Array.from(document.querySelectorAll('button, a')).map(txt).filter(t => /export|print|show more|next|previous/i.test(t) && t.length < 40);
    return {hdrs: best ? best.hdrs : [], rows: best ? best.rows : [], showing, buttons: Array.from(new Set(buttons)).slice(0, 10)};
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
    """Fill the form — dates of service (start = end = the visit's date) and
    either the "Member ID/Subscriber ID/Patient number" box or the two name
    boxes — and Search. Returns what was filled ('member', 'name', …) or ''
    when a box it needs is not on the form. What is typed is not logged."""
    if not open_search(page):
        return ''
    fields = form_fields(page)
    handles = page.query_selector_all('input')
    start = _field(fields, r'start') or _field(fields, r'date', 0)
    end = _field(fields, r'end') or _field(fields, r'date', 1)
    filled = []
    if member:
        box = _field(fields, r'member id|subscriber|patient number')
        if not box:
            return ''
        _type_into(page, handles[box['i']], member)
        filled.append('member')
    if last:
        lb, fb = _field(fields, r'last name'), _field(fields, r'first name')
        if not lb or not fb:
            return ''
        _type_into(page, handles[lb['i']], last)
        _type_into(page, handles[fb['i']], first)
        filled.append('name')
    if dos and start and end:
        _type_into(page, handles[start['i']], dos)
        _type_into(page, handles[end['i']], dos)
        filled.append('dates of service')
    try:
        page.click('button:has-text("Search")', timeout=5000)
    except Exception:
        try:
            page.click('button[type="submit"]', timeout=5000)
        except Exception:
            return ''
    _wait_results(page, timeout=60)
    time.sleep(0.8)
    return ' + '.join(filled)


def _col(hdrs, pattern):
    for i, h in enumerate(hdrs):
        if re.search(pattern, h, re.I):
            return i
    return -1


def read_results(page):
    """The list the search answered with → {'rows', 'showing', 'columns',
    'buttons', 'none'}. Of each row: status, when it was last modified, the
    claim number, its marks, the dates of service, the three amounts and
    the check number. The member's name and ID are not taken."""
    got = page.evaluate(RESULTS_JS) or {}
    hdrs = got.get('hdrs') or []
    ix = {'status': _col(hdrs, r'claim status'), 'number': _col(hdrs, r'claim number'), 'type': _col(hdrs, r'claim type'),
          'dos': _col(hdrs, r'dates? of service'), 'billed': _col(hdrs, r'billed'), 'paid': _col(hdrs, r'amount paid|\bpaid\b'),
          'resp': _col(hdrs, r'patient responsibility'), 'check': _col(hdrs, r'check')}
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
                     'check': re.sub(r'\D', '', cell('check'))})
    return {'rows': rows, 'showing': got.get('showing') or '', 'columns': hdrs, 'buttons': got.get('buttons') or [],
            'none': not rows and _no_results(page), 'mapped': {k: v for k, v in ix.items()}}


def open_detail(page, number, wait_s=40):
    """Follow the claim's own link in the results. True on its detail page."""
    try:
        link = page.locator(f'a:has-text("{number}"), button:has-text("{number}")').first
        link.scroll_into_view_if_needed(timeout=5000)
        link.click(timeout=8000)
    except Exception as e:
        logger.warning(f"  ⚠️ the claim's link did not take the click: {str(e)[:100]}")
        return False
    ok = _wait_for(page, lambda: 'claimdetails' in (page.url or '').lower(), timeout=wait_s, poll=0.5)
    time.sleep(1.5)
    return bool(ok)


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
