"""
B00 — From Encounter to Claim.

The operator's flow (Vignesh and Kai, the B00 call of 2026-11-24):
    1. eCW → Billing → Encounters. Providers: all. Facility: none. Insurance:
       all. Service date from 07/01/2025 to today.
    2. Select: "Progress Notes Locked" — locked ONLY. In the call the list
       was empty, so "Progress Notes Done/Locked" was chosen to show the
       steps; both said the real flow waits until the note is locked ("the
       system won't know", so it is written here and checked before any
       click).
    3. Anything listed → "Claims IPE All (F4)" → Yes. eCW says "Creating
       Claims for All encounters. Please wait…" and opens the Claims IPE
       window.
    4. That window offers Process Claims, Set Elec. Status, Set Paper
       Status, Print Batch and Submit Batch. NONE is pressed: the coding is
       checked first (B02). The window is closed with its X. The claims
       exist in eCW and nothing goes out to the payer.

Without "create": true the task only reads the list (steps 1–2) — what is
waiting to become a claim. With it, steps 3–4 run: the one thing this bot
writes in eCW.
"""
import os
import re
import time
from datetime import datetime

from src.utils.logger import get_logger

logger = get_logger(__name__)

ENCOUNTERS_TABLE = 'helixona-encounters'
DEFAULT_SINCE = '07/01/2025'
LOCKED = 'Progress Notes Locked'
ENCOUNTERS_HASH = '/mobiledoc/jsp/webemr/webpm/billing/encounter.jsp'
# More encounters than this waiting at once is not a normal day: a person
# looks before a claim is created for each of them.
MAX_ENCOUNTERS = 150
MAX_PAGES = 40
KEEP_ROWS = 400       # one DynamoDB item holds the list
KEEP_HISTORY = 60
# The Claims IPE window's own buttons. Listed so that nothing here can ever
# be asked to press one: submitting belongs to a later step, after coding.
NEVER_PRESS = ('Process Claims', 'Set Elec. Status', 'Set Paper Status', 'Print Batch', 'Submit Batch')
DIAG_DIR = '/tmp'

_VIS = "const vis = el => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };"


def _now():
    return datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')


def _today():
    return datetime.now().strftime('%m/%d/%Y')


def _norm(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip().lower()


def pick_locked(options):
    """The value of the "Progress Notes Locked" option among [(value, text)].

    Exactly that one. "Progress Notes Done/Locked" also lists notes that are
    done and not locked, and a claim must not be created from those; when
    the exact option is missing the answer is None and the run stops."""
    for value, text in options or []:
        if _norm(text) == _norm(LOCKED):
            return value
    return None


def is_locked_only(text):
    return _norm(text) == _norm(LOCKED)


def parse_total(text):
    """"Total Encounters: 13" → 13; "No records found." → 0; else None."""
    m = re.search(r'total\s+encounters\s*:?\s*([\d,]+)', str(text or ''), re.I)
    if m:
        return int(m.group(1).replace(',', ''))
    if re.search(r'no\s+records\s+found', str(text or ''), re.I):
        return 0
    return None


def parse_ipe_summary(text):
    """The numbers the Claims IPE window prints, as it words them."""
    t = str(text or '')

    def num(rx):
        m = re.search(rx, t, re.I)
        return int(m.group(1).replace(',', '')) if m else None

    def money(rx):
        m = re.search(rx, t, re.I)
        return m.group(1).replace(',', '') if m else ''

    return {'with_errors': num(r'claims\s+with\s+errors\s*:?\s*([\d,]+)'),
            'electronic': num(r'electronic\s+claims\s*:?\s*([\d,]+)'),
            'electronic_value': money(r'electronic\s+claims\s*:?\s*[\d,]+\s*,\s*total\s+value\s*:?\s*\$?\s*([\d,]+\.?\d*)'),
            'paper': num(r'paper\s+claims\s*:?\s*([\d,]+)'),
            'paper_value': money(r'paper\s+claims\s*:?\s*[\d,]+\s*,\s*total\s+value\s*:?\s*\$?\s*([\d,]+\.?\d*)')}


def row_key(row):
    return '|'.join(_norm(row.get(k)) for k in ('service_date', 'provider', 'resource', 'patient', 'insurance'))


def summarize(rows):
    by_payer, by_provider = {}, {}
    for r in rows:
        by_payer[r.get('insurance') or '(none)'] = by_payer.get(r.get('insurance') or '(none)', 0) + 1
        by_provider[r.get('provider') or '(none)'] = by_provider.get(r.get('provider') or '(none)', 0) + 1
    dates = sorted((d for d in (_iso(r.get('service_date')) for r in rows) if d))
    return {'waiting': len(rows), 'by_payer': by_payer, 'by_provider': by_provider,
            'oldest': dates[0] if dates else '', 'newest': dates[-1] if dates else ''}


def _iso(mdy):
    m = re.match(r'^\s*(\d{1,2})[-/](\d{1,2})[-/](\d{4})', str(mdy or ''))
    return f'{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}' if m else ''


# ── DynamoDB ──

def ensure_table(aws_client):
    ddb = aws_client.dynamodb
    if ENCOUNTERS_TABLE in [t.name for t in ddb.tables.all()]:
        return ddb.Table(ENCOUNTERS_TABLE)
    logger.info(f"🆕 creating table {ENCOUNTERS_TABLE}")
    t = ddb.create_table(TableName=ENCOUNTERS_TABLE,
                         KeySchema=[{'AttributeName': 'item_id', 'KeyType': 'HASH'}],
                         AttributeDefinitions=[{'AttributeName': 'item_id', 'AttributeType': 'S'}],
                         BillingMode='PAY_PER_REQUEST')
    t.wait_until_exists()
    return t


def _put(table, key, item):
    table.put_item(Item={'item_id': key, **item})


def _get(table, key):
    try:
        return table.get_item(Key={'item_id': key}).get('Item') or {}
    except Exception:
        return {}


# ── The Encounters screen ──

def _shot(page, name):
    path = os.path.join(DIAG_DIR, f'encounters_{name}.png')
    try:
        page.screenshot(path=path)
        logger.info(f"  📸 {path}")
    except Exception:
        pass
    return path


def open_encounters(page, dismiss):
    page.evaluate(f"window.location.hash = '{ENCOUNTERS_HASH}'")
    time.sleep(4)
    try:
        page.wait_for_load_state('networkidle', timeout=10000)
    except Exception:
        pass
    dismiss(page, 'encounters')
    for _ in range(20):
        if page.query_selector('#btnFilter'):
            return True
        time.sleep(0.5)
    return False


DATES_JS = """([since, until]) => {
    %s
    const boxes = Array.from(document.querySelectorAll('input[type="text"], input:not([type])'))
        .filter(i => vis(i) && /^\\d{2}\\/\\d{2}\\/\\d{4}$/.test((i.value || '').trim()));
    if (boxes.length < 2) return {found: boxes.length};
    const put = (el, v) => {
        el.focus(); el.value = v;
        for (const ev of ['input', 'change', 'blur']) el.dispatchEvent(new Event(ev, {bubbles: true}));
    };
    put(boxes[0], since); put(boxes[1], until);
    return {found: boxes.length, from: boxes[0].value, to: boxes[1].value};
}""" % _VIS

SELECT_JS = """() => {
    %s
    for (const sel of Array.from(document.querySelectorAll('select')).filter(vis)) {
        const opts = Array.from(sel.options).map(o => [o.value, (o.text || '').trim()]);
        if (opts.some(o => /progress notes/i.test(o[1]))) {
            sel.setAttribute('data-helixona-enc', '1');
            return {options: opts, current: (sel.options[sel.selectedIndex] || {}).text || ''};
        }
    }
    return null;
}""" % _VIS

CURRENT_JS = """() => {
    const sel = document.querySelector('select[data-helixona-enc="1"]');
    return sel ? ((sel.options[sel.selectedIndex] || {}).text || '').trim() : '';
}"""

LIST_JS = """() => {
    %s
    const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
    let best = null;
    for (const t of Array.from(document.querySelectorAll('table')).filter(vis)) {
        const heads = Array.from(t.querySelectorAll('th, thead td')).map(h => clean(h.innerText));
        if (heads.some(h => /^service date$/i.test(h)) && heads.some(h => /^patient$/i.test(h))) { best = [t, heads]; break; }
    }
    const body = (document.body && document.body.innerText) || '';
    const foot = (body.match(/total\\s+encounters\\s*:?\\s*[\\d,]+/i) || body.match(/no\\s+records\\s+found/i) || [''])[0];
    const pager = body.match(/page\\s*(\\d+)\\s*of\\s*(\\d+)/i);
    let pageNo = pager ? +pager[1] : 0, pages = pager ? +pager[2] : 0;
    if (!pager) {
        const of = body.match(/\\bof\\s+(\\d+)\\s*(?:next|$)/im);
        const box = Array.from(document.querySelectorAll('input')).find(i => vis(i) && /^\\d{1,3}$/.test(i.value || '') && /page/i.test((i.parentElement && i.parentElement.innerText) || ''));
        if (of) pages = +of[1];
        if (box) pageNo = +box.value;
    }
    if (!best) return {found: false, foot, pageNo, pages, heads: [], rows: []};
    const [table, heads] = best;
    const col = rx => heads.findIndex(h => rx.test(h));
    const ix = {service_date: col(/^service date$/i), provider: col(/^provider$/i), resource: col(/^resource$/i),
                patient: col(/^patient$/i), insurance: col(/insurance/i)};
    // The rows are found by what they hold, not by where the header says
    // they are. Twice on the real screen (2026-12-14, 2026-12-15) eCW
    // printed a total and no row was read: first because the body is not
    // laid out under the header cell for cell, then because the rows are
    // not where the header table is in the page. So: every visible element
    // whose whole text is a date is a row's Service Date; its row is the
    // <tr> (or grid row) around it, or failing that the nearest ancestor
    // with four or more cells; the other columns are counted from the date.
    const DATE = /^\\d{1,2}[-\\/]\\d{1,2}[-\\/]\\d{4}$/;
    const isDate = el => DATE.test(clean(el.innerText));
    const skip = el => !!el.closest('thead, .modal, [role="dialog"], select, option, script, style');
    const leaves = Array.from(document.querySelectorAll('td, div, span, li, a, label, p, b, strong, font'))
        .filter(el => vis(el) && !skip(el) && isDate(el) && !Array.from(el.children).some(isDate));
    const kids = el => Array.from(el.children).filter(vis);
    const rowOf = leaf => {
        const tr = leaf.closest('tr, [role="row"]');
        if (tr) {
            const cells = Array.from(tr.querySelectorAll('td, [role="gridcell"]')).filter(c => c.closest('tr, [role="row"]') === tr);
            if (cells.length >= 4) return [tr, cells];
        }
        for (let cur = leaf; cur.parentElement && cur.parentElement !== document.body; cur = cur.parentElement) {
            const cells = kids(cur.parentElement);
            if (cells.length >= 4) return [cur.parentElement, cells];
        }
        return null;
    };
    const mask = t => clean(t).slice(0, 14).replace(/[A-Za-z]/g, 'a').replace(/\\d/g, '9');
    const path = el => { const out = []; for (let c = el, n = 0; c && n < 6; c = c.parentElement, n++) out.push(c.tagName.toLowerCase() + (c.getAttribute('role') ? '[' + c.getAttribute('role') + ']' : '') + ':' + c.children.length); return out.join(' < '); };
    const rows = [], seen = new Set();
    const shape = {dates: leaves.length, first: leaves[0] ? path(leaves[0]) : '', rows: []};
    for (const leaf of leaves) {
        const got = rowOf(leaf);
        if (!got || seen.has(got[0])) continue;
        seen.add(got[0]);
        const tds = got[1];
        const at = tds.findIndex(c => c === leaf || c.contains(leaf));
        if (shape.rows.length < 3) shape.rows.push([tds.length, at]);
        if (at < 0) continue;
        const off = at - (ix.service_date >= 0 ? ix.service_date : at);
        const cell = i => i >= 0 && tds[i + off] ? clean(tds[i + off].innerText) : '';
        const r = {service_date: clean(leaf.innerText)};
        for (const k of ['provider', 'resource', 'patient', 'insurance']) r[k] = cell(ix[k]);
        // The tick eCW draws at the left of some rows. What it means was not
        // known in the call; it is kept as seen.
        r.ticked = tds.slice(0, at).some(c => !!c.querySelector('.fa-check, .glyphicon-ok, [class*="check"]:not(input)'));
        rows.push(r);
    }
    if (!rows.length) {
        // Nothing read: what the screen's rows look like, letters and digits
        // masked, so the next fix does not need a second guess.
        const trs = Array.from(document.querySelectorAll('tr, [role="row"]')).filter(el => vis(el) && !el.closest('thead'));
        shape.trs = trs.length;
        shape.sample = trs.slice(0, 3).map(tr => Array.from(tr.children).slice(0, 9).map(c => mask(c.innerText)));
        shape.frames = window.frames.length;
    }
    return {found: true, foot, pageNo, pages, heads, rows, shape};
}""" % _VIS

NEXT_JS = """() => {
    %s
    const el = Array.from(document.querySelectorAll('a, button, span, li')).find(e => vis(e) && /^next$/i.test((e.innerText || '').trim()));
    if (!el) return 'none';
    const off = n => n && (n.disabled || /disabled/i.test(n.className || '') || n.getAttribute('disabled') !== null);
    if (off(el) || off(el.parentElement)) return 'end';
    el.click(); return 'clicked';
}""" % _VIS

DIALOG_JS = """() => {
    %s
    const body = (document.body && document.body.innerText) || '';
    const btn = label => Array.from(document.querySelectorAll('button, input[type="button"], input[type="submit"], a'))
        .find(el => ((el.innerText || el.value || '') + '').trim() === label && vis(el));
    if (/no encounters selected/i.test(body)) { const ok = btn('OK') || btn('Ok'); if (ok) { ok.click(); return 'no-encounters'; } }
    const yes = btn('Yes');
    if (yes) { yes.click(); return 'yes'; }
    return null;
}""" % _VIS

IPE_JS = """() => {
    %s
    const x = document.querySelector('#ClaimIPEBtn1');
    const body = (document.body && document.body.innerText) || '';
    return {open: vis(x), creating: /creating claims for all encounters/i.test(body),
            text: vis(x) ? ((x.closest('.modal, .modal-dialog, .modal-content, [role="dialog"]') || document.body).innerText || '').slice(0, 20000) : ''};
}""" % _VIS


def set_filters(page, since, until, dismiss):
    """Dates, then Progress Notes Locked, then Filter. Returns the text of
    the option really selected, or '' when Locked could not be chosen."""
    try:
        got = page.evaluate(DATES_JS, [since, until]) or {}
    except Exception as e:
        got = {'error': str(e)[:120]}
    if got.get('from') == since and got.get('to') == until:
        logger.info(f"  ✅ service date {since} → {until}")
    else:
        logger.error(f"  ❌ service dates not set: {got}")
        return ''
    try:
        page.keyboard.press('Escape')
    except Exception:
        pass
    found = page.evaluate(SELECT_JS)
    if not found:
        logger.error("  ❌ the Select drop-down (Progress Notes …) is not on the screen")
        return ''
    value = pick_locked(found.get('options'))
    if value is None:
        logger.error(f"  ❌ no '{LOCKED}' option; the screen offers: {[o[1] for o in found.get('options', [])]}")
        return ''
    page.select_option('select[data-helixona-enc="1"]', value=str(value))
    time.sleep(0.5)
    current = page.evaluate(CURRENT_JS) or ''
    if not is_locked_only(current):
        logger.error(f"  ❌ the drop-down shows '{current}', not '{LOCKED}'")
        return ''
    logger.info(f"  ✅ Select: {current}")
    btn = page.query_selector('#btnFilter')
    if not btn:
        logger.error("  ❌ Filter button not found")
        return ''
    btn.click()
    time.sleep(2.5)
    try:
        page.wait_for_load_state('networkidle', timeout=15000)
    except Exception:
        pass
    for _ in range(3):
        if not dismiss(page, 'encounters-filter'):
            break
        time.sleep(0.4)
    return current


def read_list(page):
    """Every page of the filtered list → (rows, total printed by eCW or None)."""
    rows, last, total = [], None, None
    for n in range(1, MAX_PAGES + 1):
        got = page.evaluate(LIST_JS) or {}
        if n == 1:
            total = parse_total(got.get('foot'))
            logger.info(f"  list: columns {got.get('heads')} · eCW says: {got.get('foot') or '(no total printed)'}")
        if n == 1 and total and not got.get('rows'):
            # eCW printed a total before the rows were on the screen.
            for _ in range(4):
                time.sleep(2)
                got = page.evaluate(LIST_JS) or {}
                if got.get('rows'):
                    break
            if not got.get('rows'):
                logger.warning(f"  ⚠️ no row could be read; what the screen holds (text masked): {got.get('shape')}")
        here = got.get('rows', [])
        # Two visits of one patient to one resource on one day are two equal
        # rows, so rows are never de-duplicated; a Next that did not turn the
        # page is told by the whole page coming back the same.
        sig = [row_key(r) for r in here]
        if not here or sig == last:
            break
        rows.extend(here)
        last = sig
        if (got.get('pages') and n >= got['pages']) or (total is not None and len(rows) >= total):
            break
        if page.evaluate(NEXT_JS) != 'clicked':
            break
        time.sleep(2)
    return rows, total


def create_claims(page, dismiss, wait_seconds=300):
    """Claims IPE All → Yes → the Claims IPE window read and closed with its X.
    No button of that window is pressed."""
    btn = page.query_selector('#btnClaimIPEAll')
    if not btn:
        return {'ok': False, 'reason': 'the Claims IPE All button is not on the screen'}
    btn.click()
    logger.info("  ✅ clicked Claims IPE All")
    decision = None
    for _ in range(12):
        try:
            decision = page.evaluate(DIALOG_JS)
        except Exception:
            decision = None
        if decision:
            break
        time.sleep(0.8)
    if decision == 'no-encounters':
        return {'ok': True, 'created': False, 'reason': 'eCW: no encounters selected to run IPE'}
    if decision != 'yes':
        _shot(page, 'no_dialog')
        return {'ok': False, 'reason': 'eCW did not ask to confirm Claims IPE All'}
    logger.info("  ✅ Yes — eCW is creating the claims")
    deadline = time.time() + wait_seconds
    state = {}
    while time.time() < deadline:
        try:
            state = page.evaluate(IPE_JS) or {}
        except Exception:
            state = {}
        if state.get('open') and not state.get('creating'):
            break
        time.sleep(2)
    if not state.get('open'):
        _shot(page, 'ipe_not_open')
        return {'ok': False, 'created': True,
                'reason': f'Yes was pressed, but the Claims IPE window did not open in {wait_seconds}s — look at eCW'}
    time.sleep(2)   # its three lists fill a moment after it opens
    state = page.evaluate(IPE_JS) or state
    summary = parse_ipe_summary(state.get('text'))
    shot = _shot(page, 'claims_ipe')
    logger.info(f"  Claims IPE window: {summary} — closing it with X; nothing in it is pressed ({', '.join(NEVER_PRESS)})")
    closed = False
    for _ in range(5):
        x = page.query_selector('#ClaimIPEBtn1')
        if not x or not x.is_visible():
            closed = True
            break
        try:
            x.click()
        except Exception:
            pass
        time.sleep(1)
    dismiss(page, 'after-ipe')
    return {'ok': True, 'created': True, 'closed': closed, 'screenshot': shot, **summary}


def run_encounter_claims(aws_client, body, login, get_page, dismiss):
    """The task. body: since (07/01/2025), create (false: list only),
    max_encounters, by (who asked, for the record)."""
    since = str(body.get('since') or DEFAULT_SINCE)
    until = _today()
    do_create = bool(body.get('create'))
    ceiling = int(body.get('max_encounters') or MAX_ENCOUNTERS)
    logger.info(f"B00 — {LOCKED}, service date {since} → {until}, create={do_create}")
    table = ensure_table(aws_client)
    run = {'started_at': _now(), 'steps': {}, 'order': [], 'create': do_create}

    def progress(step, text):
        run['steps'][step] = text
        if step not in run['order']:
            run['order'].append(step)
        run['updated_at'] = _now()
        _put(table, '_run', run)
        logger.info(f"▶ {step}: {text}")

    def fail(step, reason):
        progress(step, reason)
        logger.error(f"❌ {reason}")
        return {'ok': False, 'reason': reason}

    page = get_page()
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
        return fail('ecw', 'eCW login failed')
    progress('ecw', 'signed in · Billing → Encounters')
    if not open_encounters(page, dismiss):
        _shot(page, 'not_open')
        return fail('ecw', 'the Encounters screen did not open')
    chosen = set_filters(page, since, until, dismiss)
    if not chosen:
        _shot(page, 'filters')
        return fail('filters', f"the filters could not be set to '{LOCKED}' — nothing was read or created")
    progress('filters', f'{chosen} · {since} → {until} · all providers, all insurances')

    rows, total = read_list(page)
    _shot(page, 'list')
    if total is not None and total != len(rows):
        logger.warning(f"  ⚠️ eCW prints {total} encounter(s); {len(rows)} row(s) were read")
    if total is None and not rows:
        # Zero is said only when eCW says it ("No records found."): a list
        # that could not be read must never look like an empty one.
        return fail('list', 'the list could not be read: eCW printed neither a total nor "No records found" — see /tmp/encounters_list.png')
    waiting = total if total is not None else len(rows)
    # Every listed encounter must have been read before a claim is created
    # for it: what is converted is then on record, row by row.
    all_read = len(rows) == waiting
    summary = summarize(rows)
    summary['waiting'] = waiting
    listed = {'rows': rows[:KEEP_ROWS], 'read_at': _now(), 'since': since, 'until': until, 'filter': chosen,
              'total': waiting, 'rows_read': len(rows)}
    progress('list', (f"{waiting} encounter(s) with a locked note and no claim"
                      + ('' if all_read else f" · ⚠️ only {len(rows)} row(s) could be read")) if waiting else 'nothing waiting — eCW: "No records found."')

    result = {'ok': True, 'waiting': waiting, 'created': False}
    if not do_create:
        progress('claims', 'not asked to create (list only) — nothing was written in eCW')
    elif not waiting:
        progress('claims', 'nothing to convert')
    elif not all_read:
        result = fail('claims', f'eCW lists {waiting} encounter(s) and {len(rows)} row(s) were read: not converted')
    elif waiting > ceiling:
        result = fail('claims', f'{waiting} encounters are waiting, more than {ceiling}: not converted — a person looks first '
                                f'(raise max_encounters to go ahead)')
    elif not is_locked_only(page.evaluate(CURRENT_JS) or ''):
        result = fail('claims', f"the drop-down no longer shows '{LOCKED}' — not converted")
    else:
        progress('claims', f'Claims IPE All for {waiting} encounter(s)…')
        got = create_claims(page, dismiss)
        if not got.get('ok'):
            result = fail('claims', got.get('reason') or 'Claims IPE All did not finish')
            result['created'] = bool(got.get('created'))
        elif not got.get('created'):
            progress('claims', got.get('reason') or 'nothing was created')
        else:
            # What is left is what eCW could not convert.
            left_rows, left_total = [], None
            if set_filters(page, since, until, dismiss):
                left_rows, left_total = read_list(page)
            left = left_total if left_total is not None else len(left_rows)
            entry = {'at': _now(), 'by': str(body.get('by') or '')[:80], 'since': since, 'until': until,
                     'encounters': waiting, 'left': left,
                     **{k: v for k, v in got.items() if k in ('with_errors', 'electronic', 'electronic_value', 'paper', 'paper_value', 'closed')
                        and v is not None}}
            hist = (_get(table, '_history').get('runs') or [])
            _put(table, '_history', {'runs': ([entry] + list(hist))[:KEEP_HISTORY]})
            _put(table, '_converted', {'rows': rows[:KEEP_ROWS], 'at': entry['at']})
            listed.update({'rows': left_rows[:KEEP_ROWS], 'total': left, 'rows_read': len(left_rows), 'read_at': _now()})
            summary = {**summarize(left_rows), 'waiting': left}
            note = '' if got.get('closed') else ' · ⚠️ the Claims IPE window may still be open'
            progress('claims', f"claims created for {waiting} encounter(s) · {left} still listed · not submitted: the Claims IPE "
                               f"window was closed without pressing anything{note}")
            result = {'ok': True, 'waiting': left, 'created': True, 'encounters': waiting, **entry}

    _put(table, '_list', listed)
    _put(table, '_summary', {'run_at': _now(), 'since': since, 'until': until, 'filter': chosen, 'created': bool(result.get('created')),
                             **summary})
    if result.get('ok'):
        progress('done', f"{result['waiting']} waiting" + (f" · {result.get('encounters')} converted, none submitted" if result.get('created') else ''))
    return result
