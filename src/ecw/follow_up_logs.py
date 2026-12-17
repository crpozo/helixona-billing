"""
A claim's header, the "Last Updated By" box of its Follow up panel, and its
Follow Up Logs — read (docs/b04, section 3; the probe of 2026-12-17).

What the probe found on eCW, and this module is built on:
  - Header: Claim Date is input[ng-model="ClaimData.ClaimDate"]
    (MM/DD/YYYY), Service Date input[ng-model="ClaimData.ServiceDt"], Claim
    Status select[ng-model="ClaimData.ClaimStatus"].
  - Under the Follow up panel: "Last Updated By: <user> <YYYY-MM-DD
    HH:MM:SS> Notes: …" — the latest note. On five claims of five it was
    the latest row of the Follow Up Logs, to the second; with no note at
    all, both are empty.
  - The panel's "Logs" button (button#claimFollowDataBtn4, beside Billing
    Logs) opens div.modal.printable: "Claim No : N", columns DateTime ·
    Entered By · Action · Notes. No Angular scope, no pager, no count: read
    by its cells. It closes with its own Close.

Read-only. Clicked here: that Logs button and that window's Close. Never
Print, never "Claims Logs" of the claim's left menu, never what
NEVER_PRESS names. A note's words are not kept — who wrote it, when, and
how long it is.
"""
import re
import time

from src.eob.post import _js
from src.utils.logger import get_logger

logger = get_logger(__name__)

NEVER_PRESS = ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)', 'Print', 'Claims Logs')
MAY_CLICK = ('Logs', 'Close')

COMMON = r"""
    const said = e => txt(e) || e.value || '';
    const STAMP = /\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?/;
    // The Follow Up Logs window: the printable modal that holds the
    // "Entered By" column.
    const fuWindow = () => {
        const all = Array.from(document.querySelectorAll('.modal, [role="dialog"], div[class*="modal"]')).filter(el => vis(el)
            && Array.from(el.querySelectorAll('th, td')).some(h => vis(h) && /^entered\s*by$/i.test(txt(h)))
            && !Array.from(el.querySelectorAll('button, input[type="button"], a')).some(b => said(b) === 'Billing Logs'));
        all.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
        let el = all[0] || null;
        if (!el) return null;
        // Outward to the whole window, the box that also holds its Close.
        for (let up = el, hop = 0; up && up !== document.body && hop < 8; up = up.parentElement, hop++) {
            if (Array.from(up.querySelectorAll('button, input[type="button"], a')).some(b => said(b) === 'Billing Logs')) break;
            if (Array.from(up.querySelectorAll('button, input[type="button"], a')).some(b => vis(b) && said(b) === 'Close')) { el = up; break; }
        }
        return el;
    };
"""

HEADER_JS = r"""() => {
    const pick = sel => document.querySelector(sel);
    const d = pick('input[ng-model="ClaimData.ClaimDate"]'), s = pick('input[ng-model="ClaimData.ServiceDt"]'), st = pick('select[ng-model="ClaimData.ClaimStatus"]');
    if (!d && !s && !st) return {found: false};
    return {found: true, claim_date: d && vis(d) ? (d.value || '').trim() : '', service_date: s && vis(s) ? (s.value || '').trim() : '',
            status: st && vis(st) ? ((st.options[st.selectedIndex] || {}).text || '').trim() : '', shown: !!((d && vis(d)) || (s && vis(s)))};
}"""

BOX_JS = r"""() => {
    // "Last Updated By: <user> <date and time> Notes: …". Who and when; the
    // note's length, not its words.
    const el = Array.from(document.querySelectorAll('div, span, td, p, label')).filter(e => vis(e) && /last\s*updated\s*by/i.test(txt(e)))
        .sort((a, b) => txt(a).length - txt(b).length)[0] || null;
    if (!el) return {found: false};
    const t = txt(el);
    const at = (t.match(STAMP) || [''])[0];
    const by = t.split(/notes\s*:/i)[0].replace(/last\s*updated\s*by\s*:?/i, '').replace(at, '').trim();
    return {found: true, by: by.slice(0, 80), at, note_chars: (t.split(/notes\s*:/i)[1] || '').trim().length};
}"""

OPEN_JS = r"""() => {
    // The Follow up panel's own Logs button: the one eCW names
    // claimFollowDataBtn4, else the button that says exactly "Logs" nearest
    // to "Billing Logs". Never the left menu's "Claims Logs".
    const all = Array.from(document.querySelectorAll('button, a, input[type="button"]')).filter(vis);
    const billing = all.find(e => said(e) === 'Billing Logs');
    let el = document.querySelector('#claimFollowDataBtn4');
    if (!el || !vis(el) || said(el) !== 'Logs') {
        const cands = all.filter(e => said(e) === 'Logs');
        if (!cands.length || !billing) return 'not found';
        const b = billing.getBoundingClientRect();
        const far = e => Math.abs(e.getBoundingClientRect().top - b.top) + Math.abs(e.getBoundingClientRect().left - b.left);
        cands.sort((x, y) => far(x) - far(y));
        el = cands[0];
        if (Math.abs(el.getBoundingClientRect().top - b.top) > 60) return 'not found';
    }
    el.click();
    return 'clicked';
}"""

ROWS_JS = r"""() => {
    const root = fuWindow();
    if (!root) return {open: false, rows: []};
    const heads = Array.from(root.querySelectorAll('th')).filter(vis).map(th => txt(th).toLowerCase());
    const col = rx => heads.findIndex(h => rx.test(h));
    const ix = {at: col(/date\s*time/), by: col(/entered\s*by/), action: col(/^action$/), note: col(/^notes?$/)};
    const rows = [];
    for (const tr of Array.from(root.querySelectorAll('tr')).filter(tr => vis(tr) && !tr.closest('thead'))) {
        const cells = Array.from(tr.querySelectorAll('td')).filter(td => td.closest('tr') === tr).map(td => txt(td));
        if (!cells.length) continue;
        let at = ix.at >= 0 ? (cells[ix.at] || '') : '';
        let shift = 0;
        if (!STAMP.test(at)) { const i = cells.findIndex(c => STAMP.test(c) && c.length <= 24); if (i < 0) continue; shift = i - (ix.at >= 0 ? ix.at : i); at = cells[i]; }
        const cell = k => ix[k] >= 0 ? (cells[ix[k] + shift] || '') : '';
        rows.push({at: (at.match(STAMP) || [''])[0], by: cell('by').slice(0, 80), action: cell('action').slice(0, 60), note_chars: cell('note').length});
    }
    const title = ((root.innerText || '').match(/claim\s*no\s*:?\s*(\d+)/i) || [])[1] || '';
    return {open: true, heads, rows, claim: title, has_columns: ix.at >= 0 && ix.by >= 0};
}"""

CLOSE_JS = r"""() => {
    const root = fuWindow();
    if (!root) return 'no window';
    const el = Array.from(root.querySelectorAll('button, a, input[type="button"]')).find(e => vis(e) && said(e) === 'Close');
    if (!el) return 'no Close';
    el.click();
    return 'clicked';
}"""


def _fu_js(src):
    return _js(src).replace('\nreturn (', COMMON + '\nreturn (', 1)


def _contexts(page):
    return [page] + [f for f in page.frames if f != page.main_frame]


def _first(page, script, want):
    for ctx in _contexts(page):
        try:
            got = ctx.evaluate(script)
        except Exception:
            continue
        if want(got):
            return got, ctx
    return None, None


def stamp(text):
    """"2026-11-10 12:29:39" → the same, or '' when it is not such a stamp."""
    m = re.search(r'(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?', str(text or ''))
    return f"{m.group(1)} {m.group(2)}{m.group(3) or ':00'}" if m else ''


def same_minute(a, b):
    a, b = stamp(a), stamp(b)
    return bool(a) and a[:16] == b[:16]


def mdy_iso(text):
    """"04/30/2026" → "2026-04-30" ('' when it is not a date)."""
    m = re.match(r'^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})', str(text or ''))
    return f'{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}' if m else ''


def read_header(page, wait_s=6.0):
    """{'claim_date', 'service_date', 'status'} of the open claim (ISO dates),
    or None when its header is not on the screen."""
    deadline = time.time() + wait_s
    while True:
        got, _ctx = _first(page, _js(HEADER_JS), lambda g: bool(g and g.get('found') and g.get('shown')))
        if got:
            return {'claim_date': mdy_iso(got.get('claim_date')), 'service_date': mdy_iso(got.get('service_date')), 'status': got.get('status') or ''}
        if time.time() > deadline:
            return None
        time.sleep(0.5)


def read_box(page):
    """The "Last Updated By" box → {'found', 'by', 'at', 'note_chars'}.
    found False: there is no box under the panel — a claim with no note."""
    got = None
    # The panel is drawn a moment after the header: "not there" is said only
    # after it has been looked for more than once.
    for _ in range(4):
        got, _ctx = _first(page, _fu_js(BOX_JS), lambda g: bool(g and g.get('found')))
        if got:
            break
        time.sleep(0.5)
    if not got:
        return {'found': False, 'by': '', 'at': '', 'note_chars': 0}
    return {'found': True, 'by': got.get('by') or '', 'at': stamp(got.get('at')), 'note_chars': int(got.get('note_chars') or 0)}


def read_follow_up(page, box=None, wait_s=8.0):
    """The Follow Up Logs of the open claim → {'ok', 'rows', 'why'}.

    The window has no count of its own, so the box under the panel is what
    says whether it was read whole: a box with a note and a window with no
    row is a window that was not read (ok False), and so is a window with
    rows under a panel with no box. No row, and no box or an empty one: the
    claim was never followed up — eCW saying so in two places. (eCW draws
    the box only once the claim has a note: claim 4, 2026-12-17.)"""
    out = {'ok': False, 'rows': [], 'why': '', 'closed': False}
    clicked, ctx = None, None
    until = time.time() + 5.0
    while clicked != 'clicked' and time.time() < until:
        clicked, ctx = _first(page, _fu_js(OPEN_JS), lambda g: g == 'clicked')
        if clicked != 'clicked':
            time.sleep(0.5)
    if clicked != 'clicked':
        out['why'] = 'the Logs button of the Follow up panel was not found'
        return out
    got, fctx, last = {}, None, None
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(0.4)
        got, fctx = _first(page, _fu_js(ROWS_JS), lambda g: bool(g and g.get('open')))
        if not fctx:
            continue
        sig = [(r.get('at'), r.get('by')) for r in got.get('rows', [])]
        # Still for two looks; an empty window is given a moment longer.
        if sig == last and (sig or time.time() > deadline - wait_s + 2.0):
            break
        last = sig
    if not fctx:
        out['why'] = 'the Follow Up Logs window did not open'
        return out
    try:
        rows = [{'at': stamp(r.get('at')), 'by': r.get('by') or '', 'action': r.get('action') or '', 'note_chars': int(r.get('note_chars') or 0)}
                for r in got.get('rows', []) if stamp(r.get('at'))]
        out['rows'] = rows
        if not got.get('has_columns'):
            out['why'] = f"the window's columns were not recognised: {got.get('heads')}"
        elif box and box.get('found') and box.get('at') and not rows:
            out['why'] = 'the Follow up panel shows a note and the Follow Up Logs window showed no row'
        elif box is not None and not box.get('found') and rows:
            out['why'] = 'the Follow Up Logs window shows notes and the Follow up panel shows no Last Updated By box'
        else:
            out['ok'] = True
    finally:
        for _ in range(3):
            try:
                if fctx.evaluate(_fu_js(CLOSE_JS)) == 'no window':
                    out['closed'] = True
                    break
            except Exception:
                break
            time.sleep(0.5)
    return out
