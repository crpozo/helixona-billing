"""
A claim's Billing Logs, read: one Log Type at a time, every page, each row
once (docs/b02, sections 3 and 14). Shared by the claim-logs reader; the
claim window is already open when these are called.

What the probes of 2026-12-16 found, and this module is built on:
  - "Billing Logs" is a button of the claim's Follow up panel; it opens a
    window (div.modal.fade.bluetheme) on the Claim tab, Logs Generated = All.
  - Log Type is a group of radios. Not every claim has every one: claims 2
    and 4 had no "Claim Submission". A radio that is not there means an
    empty list — the rows on screen then belong to the radio before.
  - The rows are Angular rows ("obj in listclaimBillingLogs"); each scope
    object carries LogType, logDate, LogTime, UserName, desc. The data is
    taken from the scope; the Date/Time cell gives the time as eCW prints
    it ("MM-DD-YYYY HH:MM:SS").
  - "No. of Results" goes up to 30; the pager says "Total Counts : N".

Read-only. Clicked here: the Billing Logs button, a Log Type radio, Next,
and the window's own ✕ — each looked for inside the logs window only.
NEVER_PRESS names what the claim window offers that saves or changes the
claim; nothing here asks for them.
"""
import re
import time

from src.eob.post import _js
from src.utils.logger import get_logger

logger = get_logger(__name__)

CLAIM_STATUS = 'Claim Status'
CLAIM_SUBMISSION = 'Claim Submission'
# The claim window's buttons that save or change the claim. Never pressed.
NEVER_PRESS = ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)')
# Every label this module clicks.
MAY_CLICK = ('Billing Logs', CLAIM_STATUS, CLAIM_SUBMISSION, 'Next')
MAX_LOG_PAGES = 60

COMMON = r"""
    const MODALISH = '.modal, .modal-dialog, .modal-content, [role="dialog"], .ui-dialog, .popup, div[class*="modal"]';
    // The whole logs window: from the smallest box that holds "Log Type"
    // outward, never as far as the claim window (its F6 button) or the
    // claims list. Its body alone holds neither its pager nor its ✕.
    const foreign = el => !!el.querySelector('tr[ng-repeat*="lstClaimReport"]')
        || Array.from(el.querySelectorAll('button, input[type="button"], a')).some(b => /\(F6\)/.test(txt(b) || b.value || ''));
    const logsWindow = () => {
        const cands = Array.from(document.querySelectorAll(MODALISH)).filter(el => vis(el) && /log\s*type/i.test(el.innerText || '') && !foreign(el));
        cands.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
        let el = cands[0] || null;
        if (!el) return null;
        let best = el;
        for (let hop = 0; hop < 8; hop++) {
            const up = el.parentElement;
            if (!up || up === document.body || up === document.documentElement || foreign(up)) break;
            el = up;
            if (el.matches(MODALISH)) best = el;
        }
        return best;
    };
    const DT = /^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$/;
    const radioName = r => { const lab = r.closest('label'); let name = lab ? txt(lab) : '';
        if (!name) { let n = r.nextSibling; while (n && !String(n.textContent || '').trim()) n = n.nextSibling; name = n ? String(n.textContent).replace(/\s+/g, ' ').trim() : ''; }
        return name; };
    // The Log Type radios: the group that holds "Claim Status" ("All" is
    // also the name of a Logs Generated radio).
    const typeRadios = root => {
        const all = Array.from(root.querySelectorAll('input[type="radio"]')).filter(vis);
        const anchor = all.find(r => radioName(r) === 'Claim Status');
        const group = anchor && (anchor.name || anchor.getAttribute('ng-model'));
        return group ? all.filter(r => (r.name || r.getAttribute('ng-model')) === group) : all;
    };
    const pagerOf = root => {
        const body = root.innerText || '';
        const total = (body.match(/total\s*counts?\s*:?\s*([\d,]+)/i) || [])[1] || '';
        const pages = (body.match(/page\s*\d*\s*of\s*(\d+)/i) || [])[1] || '';
        let page = (body.match(/page\s*(\d+)\s*of\s*\d+/i) || [])[1] || '';
        if (!page) { const inp = Array.from(root.querySelectorAll('input')).find(i => vis(i) && /^\d{1,4}$/.test((i.value || '').trim()) && /of\s*\d+/i.test((i.parentElement && i.parentElement.innerText) || '')); if (inp) page = inp.value.trim(); }
        const nexts = Array.from(root.querySelectorAll('button, a, input[type="button"], li, span')).filter(e => vis(e) && /^next$/i.test(txt(e) || e.value || ''));
        const next = nexts.find(e => e.matches('button, a, input')) || nexts[0] || null;
        const off = e => !!e && (e.disabled || e.getAttribute('disabled') !== null || /disabled/i.test((e.className || '') + ' ' + ((e.parentElement && e.parentElement.className) || '')));
        return {total, page, pages, next, nextOn: !!next && !off(next)};
    };
"""

OPEN_JS = r"""() => {
    // The claim's own "Billing Logs" button — not "Logs" beside it, not
    // "Claims Logs" in the claim's left menu.
    const el = Array.from(document.querySelectorAll('button, a, input[type="button"], span[ng-click], div[ng-click]'))
        .find(e => vis(e) && (txt(e) || e.value || '') === 'Billing Logs');
    if (!el) return 'not found';
    el.click();
    return 'clicked';
}"""

STATE_JS = r"""() => {
    const root = logsWindow();
    if (!root) return {open: false};
    const types = typeRadios(root).map(r => [radioName(r), r.checked]);
    const pg = pagerOf(root);
    return {open: true, types, total: pg.total, page: pg.page, pages: pg.pages, next: pg.nextOn,
            rows: root.querySelectorAll('tr[ng-repeat*="listclaimBillingLogs"], tr[data-ng-repeat*="listclaimBillingLogs"]').length};
}"""

RADIO_JS = r"""([label]) => {
    // The Log Type radio whose own label is `label`. A viewer's filter.
    const root = logsWindow();
    if (!root) return 'no window';
    const r = typeRadios(root).find(x => radioName(x) === label);
    if (!r) return 'not found';
    if (r.checked) return 'on';
    r.click();
    return 'clicked';
}"""

SIZE_JS = r"""() => {
    // "No. of Results" inside the logs window → its largest option.
    const root = logsWindow();
    if (!root) return '';
    for (const s of Array.from(root.querySelectorAll('select')).filter(vis)) {
        const opts = Array.from(s.options).map(o => o.text.trim());
        if (opts.length >= 2 && opts.every(t => /^\d+$/.test(t))) {
            const i = opts.map(Number).indexOf(Math.max(...opts.map(Number)));
            if (s.selectedIndex === i) return '';
            s.selectedIndex = i; s.dispatchEvent(new Event('change', {bubbles: true}));
            const ng = window.angular && window.angular.element(s);
            if (ng && ng.scope && ng.scope()) { try { ng.scope().$apply(); } catch (e) {} }
            return opts[i];
        }
    }
    return '';
}"""

ROWS_JS = r"""() => {
    // The rows on this page. From each row's Angular scope (LogType,
    // UserName, desc); the time as its Date/Time cell prints it, and from
    // the scope's logDate + LogTime where the cell is not there. A row
    // without a scope is read from its cells.
    const root = logsWindow();
    if (!root) return {open: false, rows: []};
    let trs = Array.from(root.querySelectorAll('tr[ng-repeat*="listclaimBillingLogs"], tr[data-ng-repeat*="listclaimBillingLogs"]')).filter(vis);
    const scoped = trs.length > 0;
    if (!scoped) trs = Array.from(root.querySelectorAll('tr')).filter(tr => vis(tr) && !tr.closest('thead') && Array.from(tr.querySelectorAll('td')).some(td => DT.test(txt(td))));
    const rows = [];
    for (const tr of trs) {
        const cells = Array.from(tr.querySelectorAll('td')).filter(td => td.closest('tr') === tr).map(td => txt(td));
        const at = cells.findIndex(c => DT.test(c));
        let obj = null;
        try {
            const sc = window.angular && window.angular.element(tr).scope();
            if (sc) obj = sc.obj || null;
            if (!obj && sc) { for (const k of Object.keys(sc)) { const v = sc[k]; if (k[0] !== '$' && v && typeof v === 'object' && !Array.isArray(v) && ('LogType' in v || 'desc' in v)) { obj = v; break; } } }
        } catch (e) {}
        const pick = (...names) => { for (const n of names) { if (obj && obj[n] != null && String(obj[n]).trim() !== '') return String(obj[n]).trim(); } return ''; };
        const scopeAt = [pick('logDate', 'LogDate'), pick('LogTime', 'logTime')].filter(Boolean).join(' ');
        rows.push({
            // The Log Type as the row's own cell prints it, and what the
            // scope holds under the names that might say it. They are not
            // the same words (2026-12-16: the scope's LogType matched
            // neither "Claim Status" nor "Claim Submission").
            type: at > 0 ? cells[at - 1] : '',
            scope_type: pick('LogType', 'logType'), category: pick('LogCategory', 'logCategory'), action: pick('action', 'Action'),
            at: at >= 0 ? cells[at] : scopeAt, scope_at: scopeAt,
            user: pick('UserName', 'userName') || (at >= 0 ? (cells[at + 1] || '') : ''),
            text: (pick('desc', 'Desc', 'description') || (at >= 0 ? (cells[at + 2] || '') : '')).replace(/\s+/g, ' ').trim(),
            total: pick('totalCount', 'TotalCount'), from_scope: !!obj,
            // What makes this row itself and not another with the same
            // words: its id in the scope, else Angular's own key for it.
            id: pick('Id', 'id', 'ID', 'logId', 'LogId', 'logID') || (obj && obj.$$hashKey ? String(obj.$$hashKey) : '')});
    }
    const pg = pagerOf(root);
    return {open: true, scoped, rows, total: pg.total, page: pg.page, pages: pg.pages, next: pg.nextOn};
}"""

NEXT_JS = r"""() => {
    // The logs window's own Next. Only inside that window.
    const root = logsWindow();
    if (!root) return 'no window';
    const pg = pagerOf(root);
    if (!pg.next) return 'none';
    if (!pg.nextOn || (pg.pages && pg.page && +pg.page >= +pg.pages)) return 'end';
    pg.next.click();
    return 'clicked';
}"""

CLOSE_JS = r"""() => {
    // The logs window's own ✕. The window is div.modal.fade.bluetheme — an
    // overlay as large as the screen — so "the top of the window" is the
    // top of the dialog inside it, not of the overlay (the two probes
    // looked 90 px under the overlay's top and found nothing). Never a
    // control that says a word.
    const root = logsWindow();
    if (!root) return 'no window';
    const dialog = root.querySelector('.modal-content') || root.querySelector('.modal-dialog') || root;
    const box = dialog.getBoundingClientRect();
    const said = e => txt(e) || e.value || '';
    const dismiss = e => /\b(close|times|remove|dismiss)\b/i.test([e.className, e.getAttribute('aria-label'), e.title, e.getAttribute('ng-click'), e.getAttribute('data-dismiss')].join(' '));
    const cands = Array.from(root.querySelectorAll('button, a, span, i, img, input[type="button"]')).filter(e => {
        if (!vis(e)) return false;
        const t = said(e);
        if (t && !/^(×|x|✕|✖)$/i.test(t)) return false;
        return t || dismiss(e);
    });
    // Highest first, then rightmost: the one in the title bar.
    cands.sort((a, b) => (a.getBoundingClientRect().top - b.getBoundingClientRect().top) || (b.getBoundingClientRect().right - a.getBoundingClientRect().right));
    let x = cands.find(e => e.getBoundingClientRect().top - box.top < 140) || null;
    if (!x) {
        // An icon that says nothing and has no telling class: the small
        // control in the dialog's own top right corner.
        x = Array.from(root.querySelectorAll('button, a, span, i, img')).find(e => {
            if (!vis(e) || said(e)) return false;
            const r = e.getBoundingClientRect();
            return r.width <= 44 && r.height <= 44 && r.top - box.top >= -6 && r.top - box.top < 60 && box.right - r.right >= -6 && box.right - r.right < 60;
        }) || null;
    }
    if (!x) return 'no close';
    (x.closest('button, a') || x).click();
    return 'clicked';
}"""

OPEN_WINDOWS_JS = r"""() => {
    // What is still on the screen, by what it IS — not by counting every
    // element of class "modal": eCW keeps some of those on the page at all
    // times, and counting them made every claim look left open (first run
    // on eCW, 2026-12-16). The logs window holds "Log Type"; the claim
    // window holds the (F6) button.
    const claim = Array.from(document.querySelectorAll('button, input[type="button"], a')).some(b => vis(b) && (/\(F6\)/.test(txt(b) || b.value || '') || (txt(b) || b.value || '') === 'Billing Logs'));
    return {logs: !!logsWindow(), claim};
}"""


def _same(a, b):
    """Two Log Type names, compared without case, spaces or punctuation."""
    k = lambda v: re.sub(r'[^a-z0-9]', '', str(v or '').lower())
    return bool(k(a)) and k(a) == k(b)


def row_is(row, log_type):
    """Is this row of the Log Type asked for.

    By the row's own Log Type cell — the words the screen shows, the same
    as the radio's. Where the row has no such cell, by what its scope
    holds (LogType, LogCategory). A row that says another type, or says
    nothing, is not."""
    if str(row.get('type') or '').strip():
        return _same(row.get('type'), log_type)
    return _same(row.get('scope_type'), log_type) or _same(row.get('category'), log_type)


def _logs_js(src):
    """_js with this module's window helpers in front of the arrow."""
    return _js(src).replace('\nreturn (', COMMON + '\nreturn (', 1)


def _contexts(page):
    return [page] + [f for f in page.frames if f != page.main_frame]


def open_logs(page, wait_s=10.0):
    """Click the claim's Billing Logs button and wait for its window. The
    frame that holds the window, or None."""
    clicked = None
    # The claim window is drawn in pieces: its Follow up panel, with the
    # button, can come a moment after the rest ("Billing Logs did not open"
    # at the first try, 2026-12-16).
    until = time.time() + 6.0
    while clicked is None:
        for ctx in _contexts(page):
            try:
                if ctx.evaluate(_js(OPEN_JS)) == 'clicked':
                    clicked = ctx
                    break
            except Exception:
                continue
        if clicked is not None or time.time() > until:
            break
        time.sleep(0.5)
    if not clicked:
        return None
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(0.4)
        for ctx in [clicked] + [c for c in _contexts(page) if c is not clicked]:
            try:
                st = ctx.evaluate(_logs_js(STATE_JS)) or {}
            except Exception:
                continue
            if st.get('open') and st.get('types'):
                return ctx
    return None


def is_open(ctx):
    try:
        return bool((ctx.evaluate(_logs_js(STATE_JS)) or {}).get('open'))
    except Exception:
        return False


def log_types(ctx):
    try:
        return [t[0] for t in (ctx.evaluate(_logs_js(STATE_JS)) or {}).get('types', [])]
    except Exception:
        return []


def _wait_rows(ctx, before, timeout_s=6.0):
    """Until the page of rows differs from `before` and holds still."""
    deadline = time.time() + timeout_s
    last, got = None, {}
    while time.time() < deadline:
        time.sleep(0.4)
        got = ctx.evaluate(_logs_js(ROWS_JS)) or {}
        sig = [(r.get('type'), r.get('at'), r.get('text')) for r in got.get('rows', [])]
        if sig != before and sig == last:
            return got
        last = sig
    return got


def read_log(ctx, log_type):
    """Every row of one Log Type → {'found', 'rows', 'total', 'complete',
    'other_type'}.

    found False: the claim has no such radio — the list is empty, and no
    row on the screen is taken (they belong to another Log Type). A row
    whose own LogType is not the one asked for is left out and counted in
    other_type. complete: as many rows read as the window's Total Counts."""
    out = {'found': False, 'rows': [], 'total': None, 'complete': False, 'other_type': 0, 'pages': 0, 'radio_on': False, 'radio': '', 'seen': {}, 'all_left_out': False}
    before = [(r.get('type'), r.get('at'), r.get('text')) for r in (ctx.evaluate(_logs_js(ROWS_JS)) or {}).get('rows', [])]
    radio = ctx.evaluate(_logs_js(RADIO_JS), [log_type])
    out['radio'] = radio
    if radio not in ('clicked', 'on'):
        return out
    out['found'] = True
    got = _wait_rows(ctx, before, 5.0) if radio == 'clicked' else (ctx.evaluate(_logs_js(ROWS_JS)) or {})
    if ctx.evaluate(_logs_js(SIZE_JS)):
        got = _wait_rows(ctx, [(r.get('type'), r.get('at'), r.get('text')) for r in got.get('rows', [])], 5.0)
    # Whether the radio now shows as checked is written down and not relied
    # on (the first run on eCW read nothing because of it): a row is taken
    # by its OWN Log Type, which every row carries.
    state = ctx.evaluate(_logs_js(STATE_JS)) or {}
    out['radio_on'] = any(t[0] == log_type and t[1] for t in state.get('types', []))
    seen, rows = set(), []
    total = None
    for n in range(MAX_LOG_PAGES):
        out['pages'] = n + 1
        if total is None:
            t = str(got.get('total') or '').replace(',', '')
            total = int(t) if t.isdigit() else None
        for idx, r in enumerate(got.get('rows', [])):
            if not out['seen']:
                # Once per reading: what the first row says its type is, in
                # the cell and in the scope. Names of log types, no more.
                out['seen'] = {k: str(r.get(k) or '')[:40] for k in ('type', 'scope_type', 'category', 'action')}
            if not row_is(r, log_type):
                out['other_type'] += 1      # another Log Type's row, or one that does not say
                continue
            # A row is itself by its id in the scope, or by where it stands
            # (page, place) — never by what it says: two sendings in the
            # same second with the same words are two entries (claim 65 has
            # them; the batch of 2026-12-16 read "2 of 4" on nine claims
            # for taking such rows as one).
            key = ('id', r['id']) if r.get('id') else ('at', n, idx)
            if key in seen:
                continue
            seen.add(key)
            rows.append({'at': r.get('at') or '', 'user': r.get('user') or '', 'text': r.get('text') or ''})
        if total is None:
            # The pager's count is missing: the scope's own, if it has one.
            t = next((str(r.get('total')) for r in got.get('rows', []) if str(r.get('total') or '').isdigit()), '')
            total = int(t) if t else None
        sig = [(r.get('type'), r.get('at'), r.get('text')) for r in got.get('rows', [])]
        if ctx.evaluate(_logs_js(NEXT_JS)) != 'clicked':
            break
        got = _wait_rows(ctx, sig, 6.0)
        if [(r.get('type'), r.get('at'), r.get('text')) for r in got.get('rows', [])] == sig:
            break            # Next did not turn the page
    out['rows'] = rows
    out['total'] = total
    # "Zero only when eCW says so": no count on the screen is not a full
    # read, and rows of another Log Type on it mean the filter did not take.
    out['complete'] = total is not None and len(rows) == total and not out['other_type']
    # Every row on the screen left out is not "another Log Type": it is the
    # reader not knowing this one's name. Said as what it is.
    out['all_left_out'] = bool(out['other_type']) and not rows
    return out


def close_logs(ctx):
    """The logs window's ✕. True when the window is gone afterwards."""
    for _ in range(2):
        try:
            if ctx.evaluate(_logs_js(CLOSE_JS)) == 'no window':
                return True
        except Exception:
            return False
        time.sleep(0.6)
        if not is_open(ctx):
            return True
    return not is_open(ctx)


def windows_open(page):
    """{'logs': bool, 'claim': bool} over the page and its frames."""
    out = {'logs': False, 'claim': False}
    for ctx in _contexts(page):
        try:
            got = ctx.evaluate(_logs_js(OPEN_WINDOWS_JS)) or {}
        except Exception:
            continue
        out['logs'] = out['logs'] or bool(got.get('logs'))
        out['claim'] = out['claim'] or bool(got.get('claim'))
    return out


def read_claim_logs(page, types=(CLAIM_STATUS, CLAIM_SUBMISSION)):
    """The open claim's logs, one Log Type after the other → {type: result}
    or None when the logs window did not open. If the window goes away
    between two reads it is opened again, once."""
    ctx = open_logs(page)
    if not ctx:
        return None
    out = {}
    reopened = False
    for t in types:
        if not is_open(ctx):
            if reopened:
                break
            reopened = True
            ctx = open_logs(page)
            if not ctx:
                break
        out[t] = got = read_log(ctx, t)
        # Counts and control names only.
        logger.info(f"     {t}: radio {got['radio'] or '?'}{'' if got['radio_on'] or not got['found'] else ' (not shown as on)'} · "
                    f"{len(got['rows'])} row(s) of {got['total'] if got['total'] is not None else '?'} over {got['pages']} page(s)"
                    + (f" · {got['other_type']} row(s) of another Log Type left out" if got['other_type'] else '')
                    + (f" · first row says: cell '{got['seen'].get('type')}' · scope LogType '{got['seen'].get('scope_type')}' · "
                       f"LogCategory '{got['seen'].get('category')}' · action '{got['seen'].get('action')}'" if got['seen'] else '')
                    + ('' if got['found'] else ' — the claim has no such Log Type'))
    if ctx and not close_logs(ctx):
        logger.info("     the logs window's ✕ was not found — the claim's Cancel closes it")
    return out
