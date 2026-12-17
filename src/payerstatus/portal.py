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
    // A refusal is a FIELD's own validation message ("Enter 4 or more
    // characters"): a mat-error inside a form field. A note of the page
    // ("To get more information about missing claims…") is not one.
    const form = Array.from(document.querySelectorAll('mat-form-field mat-error, .mat-form-field .mat-error, mat-form-field .mat-mdc-form-field-error'))
        .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).map(txt).filter(t => t && t.length < 80).slice(0, 6);
    const search = Array.from(document.querySelectorAll('button')).find(b => txt(b) === 'Search');
    if (best) { best.errors = form; best.search_disabled = !!search && (search.disabled || search.getAttribute('aria-disabled') === 'true'); }
    const showing = (body.match(/showing\s+[\d,]+\s*[–-]\s*[\d,]+\s+of\s+[\d,]+\s+claims?/i) || [''])[0];
    const buttons = Array.from(document.querySelectorAll('button, a')).map(txt).filter(t => /export|print|show more|next|previous/i.test(t) && t.length < 40);
    const seen = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const loading = Array.from(document.querySelectorAll('mat-spinner, mat-progress-spinner, mat-progress-bar, [role="progressbar"], .spinner, .loading')).some(seen);
    return {hdrs: best ? best.hdrs : [], rows: best ? best.rows : [], showing, loading, buttons: Array.from(new Set(buttons)).slice(0, 10),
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

SELECTS_JS = r"""(() => {
    // Every drop-down of the search form: what names it and what it is set
    // to. A form's own choices — nothing of a member.
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    return Array.from(document.querySelectorAll('mat-select, select, [role="combobox"]')).map((el, i) => {
        const r = el.getBoundingClientRect();
        const ff = el.closest('mat-form-field, .mat-form-field, .form-group');
        const lab = ff ? ff.querySelector('mat-label, label') : null;
        const value = el.tagName === 'SELECT' ? ((el.selectedOptions[0] || {}).text || '') : txt(el.querySelector('.mat-mdc-select-value-text, .mat-select-value-text, .mat-select-min-line') || el);
        return {i, shown: r.width > 0 && r.height > 0, name: ((lab ? txt(lab) : '') || el.getAttribute('aria-label') || el.getAttribute('formcontrolname') || el.getAttribute('placeholder') || '').slice(0, 60),
                value: value.slice(0, 60)};
    }).filter(d => d.shown);
})"""

SET_BOX_JS = r"""(([i, value]) => {
    // Put a value in a box the way the page's own code hears it: the
    // input's native setter, then input, change and blur — what a date
    // picker needs when the typing did not take.
    const el = Array.from(document.querySelectorAll('input'))[i];
    if (!el) return false;
    const set = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    el.focus();
    set.call(el, value);
    for (const ev of ['input', 'change', 'blur']) el.dispatchEvent(new Event(ev, {bubbles: true}));
    return (el.value || '') === value;
})"""

BOX_VALUES_JS = r"""((idx) => {
    // What each of these boxes holds — asked only of the date boxes.
    const inputs = Array.from(document.querySelectorAll('input'));
    return idx.map(i => inputs[i] ? (inputs[i].value || '') : null);
})"""

AFTER_CLICK_JS = r"""(() => ({path: location.pathname, title: (document.title || '').slice(0, 60)}))"""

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
    const link = Array.from(row.querySelectorAll('a[href]')).find(a => /claimdetails/i.test(a.getAttribute('href') || ''));
    if (link) link.setAttribute('data-hx-detail', '1');
    const cellPointer = Array.from(row.querySelectorAll('td, mat-cell')).some(c => getComputedStyle(c).cursor === 'pointer');
    return {row: true, items, row_is_clickable: getComputedStyle(row).cursor === 'pointer' || cellPointer};
})"""

ON_DETAIL_JS = r"""(() => {
    // A claim's detail is on the screen: by what the page says, not by its
    // address alone.
    // The address says "claimDetails" before the page has drawn; the page
    // is the detail once it shows the claim's own labels.
    const body = (document.body && document.body.innerText) || '';
    const labels = /allowed amount/i.test(body) && /claim received/i.test(body);
    const table = !!Array.from(document.querySelectorAll('th, [role="columnheader"], mat-header-cell')).find(h => /claim number/i.test(h.innerText || ''));
    return {labels, at: /claimdetails/i.test(location.pathname), list: table && !labels, lines: /procedure code/i.test(body)};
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


def _fmt(d):
    return d.strftime('%m/%d/%Y') if d else ''


def form_selects(page):
    try:
        return page.evaluate(SELECTS_JS) or []
    except Exception:
        return []


def date_kind(page, out):
    """Is there a drop-down for a KIND of date, and what is it on — written
    down, never opened. The portal's one ("Status/payment date": Status
    change / Payment date) rules the second pair of date boxes, which this
    search leaves empty; the dates of service are the first pair."""
    kinds = [f"{sel['name'] or 'drop-down'}: {sel['value'] or '(nothing chosen)'}" for sel in form_selects(page) if re.search(r'\bdate', f"{sel['name']} {sel['value']}", re.I)]
    out['date kind'] = '; '.join(kinds) + ' — left as found' if kinds else 'no drop-down for the kind of date on the form'


def _held(page, i):
    try:
        return ((page.evaluate(BOX_VALUES_JS, [i]) or [''])[0] or '').strip()
    except Exception:
        return None


def set_box(page, handle, i, value):
    """Put `value` in the box at input index `i` and see that it stayed →
    True/False. 2026-12-17: the second claim's dates did not take — the
    boxes kept the first claim's date and the search ran with it. Three
    ways, each checked: empty the box and type; select all, delete and
    type; the value set in the page with the events a date picker hears."""
    same = lambda: (_held(page, i) or '').lower() == str(value).strip().lower()
    try:
        handle.fill('')
        if value:
            handle.type(value, delay=40)
        page.keyboard.press('Tab')
        time.sleep(0.3)
        if same():
            return True
    except Exception:
        pass
    try:
        page.keyboard.press('Escape')              # a calendar left open over the box
        _type_into(page, handle, value)
        if same():
            return True
    except Exception:
        pass
    try:
        page.evaluate(SET_BOX_JS, [i, value])
        time.sleep(0.3)
    except Exception:
        pass
    return same()


# A note the portal shows with an empty answer. Not a refusal of the form.
NOTHING_NOTE = 'missing claims or claims that are more than 5 years old'
EMPTY_IS_NONE_S = 8
# The boxes a search of ours may fill, and so the ones emptied when it does not.
OURS_RX = r'date|\bstart\b|\bend\b|member|subscriber|patient|last name|first name'


def no_claims(page, rows):
    """The portal answered "none": its own words for it, or no row and the
    note it shows with an empty answer."""
    if _no_results(page):
        return True
    if rows:
        return False
    try:
        return NOTHING_NOTE in page.inner_text('body').lower()
    except Exception:
        return False


def search(page, start='', end='', member='', last='', first=''):
    """One search, on a form made ready: see _search. If a box did not take
    its value the form is loaded again and filled once more; a search is
    never pressed with a box holding something else."""
    out = {}
    for attempt in (1, 2):
        out = _search(page, start, end, member, last, first)
        if not out.get('box_failed'):
            break
        out['why'] = f"{out['box_failed']} did not take its value" + (' — the form was loaded again' if attempt == 1 else ', twice — Search was not pressed')
        try:
            page.goto('about:blank')                # a full load, not the page's own memory of the form
        except Exception:
            pass
    out['attempts'] = attempt
    return out


def _search(page, start='', end='', member='', last='', first=''):
    """Fill the form — the dates of service from `start` to `end` (MM/DD/YYYY;
    none = no dates) and, if given, the "Member ID/Subscriber ID/Patient
    number" box or the two name boxes — and Search. Returns {'filled' (names
    of the boxes), 'arrived' (did each value reach its box), 'date boxes'
    (what each date box held when Search was pressed), 'selects', 'date
    kind', 'ran', 'why'}. Of what is typed only the dates are logged."""
    out = {'filled': [], 'arrived': {}, 'ran': False, 'why': '', 'dates': f'{start} → {end}' if start else 'none', 'date boxes': {}, 'selects': {}}
    if not open_search(page):
        out['why'] = 'the search form did not open'
        return out
    time.sleep(1.0)
    # The list the page opens with: its count line and its first rows.
    sig = lambda g: ((g.get('showing') or ''), len(g.get('rows') or []), tuple(' '.join(r[:4]) for r in (g.get('rows') or [])[:3]))
    before = sig(page.evaluate(RESULTS_JS) or {})
    try:
        note_fixed = NOTHING_NOTE in page.inner_text('body').lower()     # there before any search: it says nothing
    except Exception:
        note_fixed = False
    date_kind(page, out)
    out['selects'] = {(s['name'] or f"drop-down {s['i']}"): s['value'] for s in form_selects(page)}
    fields = form_fields(page)
    handles = page.query_selector_all('input')
    dated = [f for f in fields if re.search(r'date|\bstart\b|\bend\b', f['name'], re.I)]
    # Two pairs of date boxes may be on the form: dates of service first,
    # status / payment dates second. The first pair is the one filled.
    start_box = _field(fields, r'start') or (dated[0] if dated else None)
    end_box = _field(fields, r'end') or (dated[1] if len(dated) > 1 else None)
    typed = []

    def put(name, box, value):
        if not set_box(page, handles[box['i']], box['i'], value) and not out.get('box_failed'):
            out['box_failed'] = name
        typed.append([name, box['i'], value])
        out['filled'].append(name)

    # First, every box of ours that this search does not fill is emptied:
    # the portal keeps the last search's values on the form, and a name or
    # a number left behind would narrow this one. (The status / payment
    # dates, the second pair, are always left empty.)
    using = set()
    if member:
        using |= {b['i'] for b in [_field(fields, r'member id|subscriber|patient number')] if b}
    if last:
        using |= {b['i'] for b in (_field(fields, r'last name'), _field(fields, r'first name')) if b}
    if start and start_box and end_box:
        using |= {start_box['i'], end_box['i']}
    for f in fields:
        if f['i'] in using or not re.search(OURS_RX, f['name'], re.I) or not _held(page, f['i']):
            continue
        was = _held(page, f['i']) if f in dated else 'a value'
        emptied = set_box(page, handles[f['i']], f['i'], '')
        out.setdefault('boxes emptied first', []).append(f"{f['name'][:40]} (#{f['i']}) held {was}" + ('' if emptied else ' — AND DID NOT EMPTY'))
        if not emptied and not out.get('box_failed'):
            out['box_failed'] = f"{f['name'][:40]} (#{f['i']}), to be emptied,"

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
    if start and start_box and end_box:
        put('Start date', start_box, start)
        put('End date', end_box, end or start)
    elif start:
        out['why'] = 'no date boxes on the form'
        return out
    try:
        out['arrived'] = page.evaluate(VALUES_JS, typed) or {}
    except Exception:
        out['arrived'] = {}
    # What every date box holds as Search is pressed.
    try:
        held = page.evaluate(BOX_VALUES_JS, [f['i'] for f in dated]) or []
        out['date boxes'] = {f"{f['name'][:40]} (#{f['i']})": value for f, value in zip(dated, held)}
    except Exception:
        pass
    if not out.get('box_failed'):
        wrong = [name for name, ok in out['arrived'].items() if not ok]
        if wrong:
            out['box_failed'] = wrong[0]
    if out.get('box_failed'):
        return out                                  # Search is not pressed with a box holding something else
    state = page.evaluate(RESULTS_JS) or {}
    out['form_errors'] = state.get('errors') or []
    out['search_disabled'] = bool(state.get('search_disabled'))
    if out['form_errors']:
        # The form refuses what was typed ("Enter 4 or more characters"):
        # there is nothing to wait for.
        out['why'] = f"the form refuses it: {out['form_errors']}"
        return out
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
    # And it has ANSWERED only when the list has stopped moving: an empty
    # table while the portal is still fetching is not "none".
    deadline = time.time() + 45
    last_seen, still, empty_since = None, 0, None
    while time.time() < deadline:
        time.sleep(0.7)
        now = page.evaluate(RESULTS_JS) or {}
        said_none = _no_results(page) or (not note_fixed and no_claims(page, now.get('rows')))
        if not (said_none or sig(now) != before):
            continue
        out['ran'] = True
        quiet = not now.get('rows') and not now.get('loading')
        empty_since = (empty_since or time.time()) if quiet else None
        # "None" is the portal's own word for it — or, where it has none, a
        # list that stays empty and still for EMPTY_IS_NONE_S seconds.
        none = said_none or (empty_since is not None and time.time() - empty_since >= EMPTY_IS_NONE_S)
        answered = (bool(now.get('rows')) or none) and not now.get('loading')
        seen = (sig(now), none)
        still = still + 1 if (answered and seen == last_seen) else 0
        last_seen = seen
        if still >= 2:                              # the same answer three reads running
            out['settled'] = True
            out['none'] = bool(none and not now.get('rows'))
            break
    if not out['ran']:
        now = page.evaluate(RESULTS_JS) or {}
        out['form_errors'] = now.get('errors') or []
        out['why'] = 'the list did not change after Search — the portal did not run it' + (' (the button is disabled)' if out['search_disabled'] else '') \
                     + (f" · the form says: {out['form_errors']}" if out['form_errors'] else '')
    elif not out.get('settled'):
        out['settled'] = False                      # read as it stood after 45 s; the caller says so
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
            'none': not rows and no_claims(page, rows), 'mapped': {k: v for k, v in ix.items()}, 'total': total_of(got.get('showing'))}


def total_of(showing):
    m = re.search(r'of\s+([\d,]+)\s+claims?', str(showing or ''), re.I)
    return int(m.group(1).replace(',', '')) if m else None


def for_this_visit(got, dos):
    """Did the search answer for this visit? Rows of the visit's date are
    the answer. A list with none of them is the portal's list of everything
    — the filter did not take — and is no answer at all."""
    rows = [r for r in got.get('rows') or [] if r.get('dos') == dos]
    return rows


def dates_seen(got):
    """The dates of service on the list, each with how many rows — to see
    what the portal answered with when none is the visit's."""
    seen = {}
    for r in got.get('rows') or []:
        key = _fmt(r.get('dos')) or '?'
        seen[key] = seen.get(key, 0) + 1
    return dict(sorted(seen.items())[:12])


PATIENT_NUMBER_MIN = 4      # the portal's box refuses fewer characters
WIDER_DAYS = 7              # the second look by name: this many days either side of the visit


def find(page, claim_id, dos, last='', first=''):
    """The payer's claims for one eCW claim → ((how it was found, the list)
    or None, what each way tried came to). `dos` MM/DD/YYYY.

    The ways, in order (2026-12-17, four probes):
      1. "Patient number" = the eCW claim number, with the date of service —
         no name is typed into the portal. Only with four characters or
         more: the box refuses fewer.
      2. last name + first name + the date of service (what the biller does).
      3. the date of service alone, the rows told apart by the member.
      4. the names, a week either side.
      5. the names, no dates.
    Whatever the way, a row counts only if its date of service is the
    visit's. Nothing of the member is in what is returned."""
    from datetime import timedelta
    cid = str(claim_id)
    want = rules.mdy(dos)
    names = {'last': last, 'first': first} if last and first else None
    wide = ((want - timedelta(days=WIDER_DAYS)).strftime('%m/%d/%Y'), (want + timedelta(days=WIDER_DAYS)).strftime('%m/%d/%Y'))
    ways = [('Patient number = eCW claim number + the date of service', {'member': cid} if len(cid) >= PATIENT_NUMBER_MIN else 'short', (dos, dos), False),
            ('last name + first name + the date of service', names, (dos, dos), False),
            ('the date of service only, the rows then told apart by the member', {} if names else None, (dos, dos), True),
            (f'last name + first name + {WIDER_DAYS} days either side', names, wide, False),
            ('last name + first name, no dates — the rows told apart by their date of service', names, ('', ''), False)]
    found, tried = None, []
    for how, kw, (start, end), by_member in ways:
        if kw is None:
            tried.append({'way': how, 'result': 'no name in the ledger'})
            continue
        if kw == 'short':
            tried.append({'way': how, 'result': f'not tried: the box wants {PATIENT_NUMBER_MIN} or more characters'})
            continue
        ts = time.time()
        ran = search(page, start, end, **kw)
        got = read_results(page, (last, first) if by_member else None) if ran['ran'] else {'rows': [], 'showing': '', 'none': False}
        mine = for_this_visit(got, want)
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
                      'ran': bool(ran['ran']),
                      **({'dates of service on the list': dates_seen(got)} if got['rows'] and not mine else {}),
                      **({'form says': ran['form_errors']} if ran.get('form_errors') else {})})
        if mine:
            found = (how, {**got, 'rows': mine})
            break
    return found, tried


def row_clicks(page, number):
    try:
        return page.evaluate(ROW_CLICKS_JS, number) or {}
    except Exception:
        return {}


def detail_state(page):
    try:
        return page.evaluate(ON_DETAIL_JS) or {}
    except Exception:
        return {}


def on_detail(page):
    """The claim's detail is drawn: its own labels are on the screen."""
    return bool(detail_state(page).get('labels'))


def after_click(page):
    """Where the page is and what it is called — the path only, never the
    query (it may carry the claim)."""
    try:
        return page.evaluate(AFTER_CLICK_JS) or {}
    except Exception:
        return {}


DETAIL_WAIT_S = 15


def open_detail(page, number, wait_s=DETAIL_WAIT_S):
    """Open the claim's detail from its row → (the page it is on, how it was
    opened, what each try led to). The claim number is the way in: a link
    to …/claims/claimDetails that the portal follows inside the same page,
    or in a new tab. After each click up to `wait_s` seconds are given for
    the address to say claimDetails or the claim's labels to show. The last
    resort is the link's own address, followed as the browser would.
    "View EOB" in the same row is never the thing clicked."""
    offered = row_clicks(page, number)
    if not offered.get('row'):
        return None, 'the row of the claim is not on the screen', []
    row = page.locator('[data-hx-row="1"]').first
    tries = []
    exact = re.compile(r'^\s*' + re.escape(number) + r'(\s*\(.*\))*\s*$')

    def arrived(where, how):
        """Wait for the detail on `where`; note where the click led."""
        came = _wait_for(where, lambda: (lambda st: st.get('labels') or st.get('at'))(detail_state(where)), timeout=wait_s, poll=0.5)
        if came:                                   # the address changed: now the page's own labels
            _wait_for(where, lambda: on_detail(where), timeout=wait_s, poll=0.5)
        st, at = detail_state(where), after_click(where)
        tries.append({'clicked': how, 'path': at.get('path', ''), 'title': at.get('title', ''), 'labels shown': bool(st.get('labels')),
                      'still the list': bool(st.get('list'))})
        return bool(st.get('labels'))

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
                with page.context.expect_page(timeout=3000) as fresh:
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
            label = how + (' · in a new tab' if opened else '')
            if arrived(where, label):
                time.sleep(1.0)
                return where, label, tries
            if opened:
                try:
                    opened.close()
                except Exception:
                    pass
            if not detail_state(page).get('list'):
                break                              # the page left the list for somewhere else: no second click here
        except Exception as e:
            tries.append({'clicked': how, 'error': str(e)[:60]})
    # The link's own address, as the browser would follow it. Read in the
    # page and used there — it is not written down.
    try:
        href = page.evaluate("""(() => { const a = document.querySelector('a[data-hx-detail="1"]'); return a ? a.href : ''; })""")
        if href and re.search(r'claimdetails', href, re.I):
            page.goto(href, wait_until='domcontentloaded', timeout=45000)
            if arrived(page, "the link's own address"):
                time.sleep(1.0)
                return page, "the link's own address", tries
    except Exception as e:
        tries.append({'clicked': "the link's own address", 'error': str(e)[:60]})
    return None, 'no detail came', tries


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
