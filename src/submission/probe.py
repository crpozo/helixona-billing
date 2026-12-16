"""
B02, phase 0 — what the Claims screen and a claim's Billing Logs really look
like, before the reader is written (docs/b02, section 12).

Read-only, on a handful of claims. It answers, in the log:
    1. every option of the Claim Status drop-down (all of them);
    2. the options of "No. of Results" in the Billing Logs window;
    3. the Balance filter as the screen opens, and the totals with and
       without it;
    4. whether the row's scope carries the full status name;
    5. which tab of Billing Logs (Claim / Account) is on;
    6. what Log Type "Claim Submission" shows, and what "View Status Log"
       opens (one claim);
    7. the browser's time zone (the log's own zone is not on the screen);
    8. whether the log's rows can be read off the Angular scope;
    9. how long one claim takes: open → logs → close.

What it may click is listed in MAY_CLICK and nothing else is ever clicked:
filters of a search, a log viewer's own radios, tabs and close, and Cancel
on the claim. NEVER_PRESS names the claim window's buttons that save or
change a status; a test holds the two lists apart.

What is written to the log: names of screen controls, statuses, dates and
counts. A log's description is written with the patient's own words taken
out of it — every word of the window's title bar (name, birth date,
account), long numbers and slashed dates — so its fixed wording can be
read; a "Changed From: X to Y" line holds statuses only and is left whole.
The name of the user who made an entry is not written, only whether it was
eCW's own "support" user.

Second probe (2026-12-16), after the first one's five faults: the list's
rows were read after a search that returned nothing; the logs window was
taken to be its body, which holds neither its pager nor its ✕; the first
row came twice.
"""
import json
import re
import time

from src.denials.ecw import (open_claims, set_dates, set_page_size, set_status, status_options, lookup, read_rows,
                             PAGE_JS, ROW_SEL)
from src.eob.post import _js
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SINCE = '07/01/2025'
ALL_CLAIMS = 'All Claims'
DEFAULT_CLAIMS = ['65']
# The claim window's buttons that save or change the claim. Never pressed.
NEVER_PRESS = ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)')
# Everything this module clicks by its label.
MAY_CLICK = ('Billing Logs', 'Claim Status', 'Claim Submission', 'All', 'View Status Log', 'Next', 'Close')
DIAG_DIR = '/tmp'

BALANCE_READ_JS = r"""() => {
    // The Balance filter as it stands: its operator and its amount. Read only.
    const lab = Array.from(document.querySelectorAll('label, span, td, div'))
        .find(el => el.children.length === 0 && /^\s*balance\s*$/i.test(el.textContent || '') && vis(el));
    if (!lab) return {found: false};
    let box = lab.closest('tr, .form-group, .row, div');
    for (let hop = 0; hop < 4 && box; hop++) {
        const sel = Array.from(box.querySelectorAll('select')).find(s => vis(s) && Array.from(s.options).some(o => /^\s*[<>=]+\s*$/.test(o.text)));
        const inp = Array.from(box.querySelectorAll('input')).find(i => vis(i) && /^(text|number)?$/.test(i.type || '') && /^-?\d*\.?\d*$/.test((i.value || '').trim()));
        if (sel && inp) {
            sel.setAttribute('data-hx-bal', 'op'); inp.setAttribute('data-hx-bal', 'amt');
            return {found: true, op: sel.options[sel.selectedIndex].text.trim(), ops: Array.from(sel.options).map(o => o.text.trim()), value: inp.value};
        }
        box = box.parentElement;
    }
    return {found: false};
}"""

BALANCE_SET_JS = r"""([op, amount]) => {
    // A search filter, not data: the operator and the amount of Balance.
    const sel = document.querySelector('select[data-hx-bal="op"]'), inp = document.querySelector('input[data-hx-bal="amt"]');
    if (!sel || !inp) return {ok: false};
    const fire = el => { for (const ev of ['input', 'change', 'blur']) el.dispatchEvent(new Event(ev, {bubbles: true}));
        const ng = window.angular && window.angular.element(el); if (ng && ng.scope && ng.scope()) { try { ng.scope().$apply(); } catch (e) {} } };
    if (op !== null) { const i = Array.from(sel.options).findIndex(o => o.text.trim() === op); if (i < 0) return {ok: false, why: 'no ' + op}; sel.selectedIndex = i; fire(sel); }
    if (amount !== null) { inp.value = amount; fire(inp); }
    return {ok: true, op: sel.options[sel.selectedIndex].text.trim(), value: inp.value};
}"""

SCREEN_JS = r"""() => {
    // The Claims screen's own controls: every visible select (its label and
    // options), every checkbox with its label, and the line that counts.
    const body = (document.body && document.body.innerText) || '';
    const selects = Array.from(document.querySelectorAll('select')).filter(vis).map(s => ({
        label: labelOf(s).slice(0, 60), chosen: (s.options[s.selectedIndex] || {}).text || '', n: s.options.length,
        options: s.options.length <= 12 ? Array.from(s.options).map(o => o.text.trim()) : null}));
    const checks = Array.from(document.querySelectorAll('input[type="checkbox"]')).filter(vis).slice(0, 40)
        .map(c => [labelOf(c).slice(0, 50), c.checked]).filter(c => c[0]);
    const total = (body.match(/total\s*counts?\s*:?\s*[\d,]+/i) || [''])[0];
    return {selects, checks, total};
}"""

ROW_SCOPE_JS = r"""(sel) => {
    // The list's rows, the way the Denials bot reads them (ROWS_JS): the
    // row's Angular scope. For each: the status the scope holds, and the
    // STATUS cell as drawn and its title — and the names (not the values)
    // of what the scope carries.
    const rows = Array.from(document.querySelectorAll(sel)).slice(0, 60);
    const out = {rows: rows.length, with_scope: 0, keys: [], pairs: []};
    for (const tr of rows) {
        let obj = null;
        try {
            const sc = window.angular && window.angular.element(tr).scope();
            if (sc) obj = sc.claim || sc.item || sc.row || sc.x || sc.c || null;
            if (!obj && sc) { for (const k of Object.keys(sc)) { const v = sc[k]; if (v && typeof v === 'object' && !Array.isArray(v) && ('claimNo' in v || 'patName' in v || 'claimStatus' in v)) { obj = v; break; } } }
        } catch (e) {}
        if (!obj) continue;
        out.with_scope++;
        if (!out.keys.length) out.keys = Object.keys(obj).filter(k => k[0] !== '$').slice(0, 90);
        const scope = String(obj.claimStatus || '');
        const stem = t => t.replace(/[.…]+$/, '').trim();
        const td = Array.from(tr.querySelectorAll('td')).find(c => { const t = txt(c); return t && scope && (t === scope || (stem(t).length >= 4 && scope.startsWith(stem(t)))); });
        out.pairs.push([scope, td ? txt(td) : '', td ? (td.title || (td.querySelector('[title]') || {}).title || '') : '', String(obj.claimNo || '')]);
    }
    return out;
}"""

LOGIN_TIME_JS = r"""() => {
    // A hint of the zone eCW shows times in: the session table ("Device ·
    // Login Time · Log Out Time"), whose newest login is this run's own.
    const DT = /\d{1,2}[-\/]\d{1,2}[-\/]\d{2,4}[ ,T]+\d{1,2}:\d{2}(:\d{2})?(\s*[AP]M)?|\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?/i;
    const out = [];
    for (const t of Array.from(document.querySelectorAll('table'))) {
        const heads = Array.from(t.querySelectorAll('th')).map(th => (th.textContent || '').replace(/\s+/g, ' ').trim());
        if (!heads.some(h => /login\s*time/i.test(h))) continue;
        for (const tr of Array.from(t.querySelectorAll('tr')).slice(0, 6)) {
            const times = Array.from(tr.querySelectorAll('td')).map(td => ((td.textContent || '').match(DT) || [''])[0]).filter(Boolean);
            if (times.length) out.push(times);
        }
    }
    return {found: out.length, logins: out.slice(0, 3), utc_now: new Date().toISOString()};
}"""

CLICK_JS = r"""([label, inside]) => {
    // One visible control whose whole text is `label` — a button, a link —
    // optionally only inside the Billing Logs window.
    const root = inside ? logsWindow() : document;
    if (!root) return 'no window';
    const el = Array.from(root.querySelectorAll('button, a, input[type="button"], span[ng-click], div[ng-click]'))
        .find(e => vis(e) && txt(e) === label);
    if (!el) return 'not found';
    el.click();
    return 'clicked';
}"""

# Helpers shared by the Billing Logs evaluates.
LOGS_COMMON = r"""
    const MODALISH = '.modal, .modal-dialog, .modal-content, [role="dialog"], .ui-dialog, .popup, div[class*="modal"]';
    // The whole Billing Logs window. The first probe took the smallest box
    // holding "Log Type" — the window's body — and so saw neither the pager
    // under it nor the ✕ over it. Now: from that box upward, as far as the
    // boxes still belong to this window, i.e. hold neither the claims list
    // nor the claim window's own F6 button.
    const foreign = el => !!el.querySelector('tr[ng-repeat*="lstClaimReport"]')
        || Array.from(el.querySelectorAll('button, input[type="button"]')).some(b => /\(F6\)/.test(txt(b)));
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
    const mask = t => String(t || '').replace(/[A-Za-z]/g, 'a').replace(/\d/g, '9');
    // The patient's own words: whatever the window's title bar says, before
    // its first filter. Taken out of every description that is written.
    const STOP = new Set(['billing', 'logs', 'log', 'claim', 'claims', 'account', 'dob', 'acc', 'the', 'and', 'for', 'assigned', 'all', 'type', 'date', 'status', 'submission']);
    const ownWords = root => {
        const top = (root.innerText || '').split(/assigned\s*to/i)[0].slice(0, 400);
        return Array.from(new Set((top.match(/[A-Za-z][A-Za-z'’-]{2,}/g) || []).map(w => w.toLowerCase()).filter(w => !STOP.has(w))));
    };
    const scrub = (t, words) => {
        let s = String(t || '');
        if (/^\s*changed\s+from\s*:?/i.test(s)) return s.trim();
        for (const w of words) s = s.replace(new RegExp('\\b' + w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\b', 'gi'), '▒');
        return s.replace(/\b\d{1,2}\/\d{1,2}\/\d{2,4}\b/g, '99/99/9999').replace(/\d{5,}/g, m => '9'.repeat(m.length)).trim();
    };
    const radioName = r => { const lab = r.closest('label'); let name = lab ? txt(lab) : '';
        if (!name) { let n = r.nextSibling; while (n && !String(n.textContent || '').trim()) n = n.nextSibling; name = n ? String(n.textContent).replace(/\s+/g, ' ').trim() : ''; }
        return name; };
    const logRows = root => {
        // Every row that carries a Date/Time, each once. Where the row sits
        // is kept, to tell a real second entry from a row the grid draws twice.
        const tbodies = Array.from(root.querySelectorAll('tbody'));
        const seen = new Map(), out = [];
        let drawn = 0;
        for (const tr of Array.from(root.querySelectorAll('tr')).filter(vis)) {
            if (tr.closest('thead')) continue;
            const cells = Array.from(tr.querySelectorAll('td')).filter(td => td.closest('tr') === tr);
            const at = cells.findIndex(c => DT.test(txt(c)));
            if (at < 0) continue;
            drawn++;
            const row = {type: at > 0 ? txt(cells[at - 1]) : '', at: txt(cells[at]), user: txt(cells[at + 1] || {}), text: txt(cells[at + 2] || {}),
                         where: tbodies.indexOf(tr.closest('tbody')) + (tr.hasAttribute('ng-repeat') || tr.hasAttribute('data-ng-repeat') ? 'r' : '-'),
                         extra: cells.slice(at + 3).map(c => txt(c)).filter(Boolean).join(' / ').slice(0, 60)};
            const key = [row.type, row.at, row.user, row.text].join('|');
            if (seen.has(key)) { seen.get(key).twice = (seen.get(key).twice || row.where) ; continue; }
            seen.set(key, row); out.push(row);
        }
        return {rows: out, drawn};
    };
    const pagerOf = root => {
        const body = root.innerText || '';
        const total = (body.match(/total\s*counts?\s*:?\s*([\d,]+)/i) || [])[1] || '';
        let pages = (body.match(/page\s*\d*\s*of\s*(\d+)/i) || [])[1] || '';
        let page = (body.match(/page\s*(\d+)\s*of\s*\d+/i) || [])[1] || '';
        if (!page) { const inp = Array.from(root.querySelectorAll('input')).find(i => vis(i) && /^\d{1,4}$/.test((i.value || '').trim()) && /of\s*\d+/i.test((i.parentElement && i.parentElement.innerText) || '')); if (inp) page = inp.value.trim(); }
        const nexts = Array.from(root.querySelectorAll('button, a, input[type="button"], li, span')).filter(e => vis(e) && /^next$/i.test(txt(e) || e.value || ''));
        const next = nexts.find(e => e.matches('button, a, input')) || nexts[0] || null;
        const off = e => !!e && (e.disabled || e.getAttribute('disabled') !== null || /disabled/i.test((e.className || '') + ' ' + ((e.parentElement && e.parentElement.className) || '')));
        return {total, page, pages, next, nextOn: !!next && !off(next)};
    };
"""

RADIO_JS = r"""([label]) => {
    // The Log Type radio whose own label is `label`. A viewer's filter.
    const root = logsWindow();
    if (!root) return 'no window';
    // "All" is the name of two radios (Logs Generated, Log Type): only the
    // group that holds "Claim Status" is the Log Type.
    const all = Array.from(root.querySelectorAll('input[type="radio"]')).filter(vis);
    const anchor = all.find(r => radioName(r) === 'Claim Status');
    const group = anchor && (anchor.name || anchor.getAttribute('ng-model'));
    const mine = group ? all.filter(r => (r.name || r.getAttribute('ng-model')) === group) : all;
    for (const r of mine) {
        if (radioName(r) === label) { r.click(); return r.checked ? 'on' : 'clicked'; }
    }
    return 'not found';
}"""

LOGS_JS = r"""() => {
    // Everything the Billing Logs window shows about itself, and its rows.
    const root = logsWindow();
    if (!root) return {open: false};
    const words = ownWords(root);
    const radios = Array.from(root.querySelectorAll('input[type="radio"]')).filter(vis).map(r => [r.name || r.getAttribute('ng-model') || '', radioName(r).slice(0, 40), r.checked]);
    const selects = Array.from(root.querySelectorAll('select')).filter(vis).map(s => ({
        model: s.getAttribute('ng-model') || s.id || '', chosen: Array.from(s.options).every(o => /^\s*\d+\s*$/.test(o.text)) ? ((s.options[s.selectedIndex] || {}).text || '').trim() : mask((s.options[s.selectedIndex] || {}).text || ''),
        options: Array.from(s.options).every(o => /^\s*\d+\s*$/.test(o.text)) ? Array.from(s.options).map(o => o.text.trim()) : s.options.length + ' option(s)'}));
    const tabs = Array.from(root.querySelectorAll('li, a, button, span')).filter(e => vis(e) && /^(claim|account)$/i.test(txt(e)))
        .map(e => [txt(e), e.tagName.toLowerCase(), /active|selected|current/i.test((e.className || '') + ' ' + ((e.parentElement && e.parentElement.className) || ''))]);
    const table = Array.from(root.querySelectorAll('table')).filter(vis).find(t => /date\s*\/?\s*time/i.test(t.innerText || '')) || null;
    const heads = table ? Array.from(table.querySelectorAll('th')).map(th => txt(th)) : [];
    const got = logRows(root);
    let scopeKeys = [], repeat = '';
    const first = Array.from(root.querySelectorAll('tr[ng-repeat], tr[data-ng-repeat]')).filter(vis)[0] || null;
    if (first) {
        repeat = first.getAttribute('ng-repeat') || first.getAttribute('data-ng-repeat') || '';
        try {
            const sc = window.angular && window.angular.element(first).scope();
            if (sc) for (const k of Object.keys(sc)) { const v = sc[k]; if (k[0] !== '$' && v && typeof v === 'object' && !Array.isArray(v)) { scopeKeys = [k + ':'].concat(Object.keys(v).filter(x => x[0] !== '$').slice(0, 40)); break; } }
        } catch (e) {}
    }
    const pg = pagerOf(root);
    const rows = got.rows.map(r => ({type: r.type, at: r.at, by: /support/i.test(r.user) ? 'support' : (r.user ? 'user' : ''), text: scrub(r.text, words).slice(0, 220),
                                     where: r.where, twice: r.twice || '', extra: /view status log/i.test(r.extra) ? 'View Status Log' : ''}));
    const buttons = Array.from(new Set(Array.from(root.querySelectorAll('button, a, input[type="button"]')).filter(vis)
        .map(b => (txt(b) || b.title || b.getAttribute('aria-label') || ('.' + String(b.className || '').split(' ')[0])).slice(0, 30)).filter(Boolean))).slice(0, 30);
    return {open: true, box: root.tagName.toLowerCase() + '.' + String(root.className || '').trim().split(/\s+/).slice(0, 3).join('.'), own_words: words.length,
            radios, selects, tabs, heads, repeat, scopeKeys, rows, drawn: got.drawn, total: pg.total, page: pg.page, pages: pg.pages, next: pg.nextOn, buttons};
}"""

LOGS_SIZE_JS = r"""() => {
    // "No. of Results" inside the logs window → its largest option.
    const root = logsWindow();
    if (!root) return '';
    for (const s of Array.from(root.querySelectorAll('select')).filter(vis)) {
        const opts = Array.from(s.options).map(o => o.text.trim());
        if (opts.length >= 2 && opts.every(t => /^\d+$/.test(t))) {
            const i = opts.map(Number).indexOf(Math.max(...opts.map(Number)));
            if (s.selectedIndex === i) return opts[i] + ' (already)';
            s.selectedIndex = i; s.dispatchEvent(new Event('change', {bubbles: true}));
            const ng = window.angular && window.angular.element(s);
            if (ng && ng.scope && ng.scope()) { try { ng.scope().$apply(); } catch (e) {} }
            return opts[i];
        }
    }
    return '';
}"""

LOGS_NEXT_JS = r"""() => {
    // The logs window's own Next. Only inside that window.
    const root = logsWindow();
    if (!root) return 'no window';
    const pg = pagerOf(root);
    if (!pg.next) return 'none';
    if (!pg.nextOn || (pg.pages && pg.page && +pg.page >= +pg.pages)) return 'end';
    pg.next.click();
    return 'clicked';
}"""

LOGS_CLOSE_JS = r"""() => {
    // The logs window's own ✕. Only inside that window, and never a button
    // that says anything but ✕ / Close.
    const root = logsWindow();
    if (!root) return 'no window';
    const said = e => txt(e);
    const looks = e => /^(×|x|✕|✖|close)$/i.test(said(e)) || (!said(e) && /\b(close|times|remove|dismiss)\b/i.test([e.className, e.getAttribute('aria-label'), e.title, e.getAttribute('ng-click'), e.getAttribute('data-dismiss')].join(' ')));
    const box = root.getBoundingClientRect();
    const cands = Array.from(root.querySelectorAll('button, a, span, i, img, input[type="button"]')).filter(e => vis(e) && looks(e));
    // The one in the title bar: highest, then rightmost.
    cands.sort((a, b) => (a.getBoundingClientRect().top - b.getBoundingClientRect().top) || (b.getBoundingClientRect().right - a.getBoundingClientRect().right));
    const x = cands.find(e => e.getBoundingClientRect().top - box.top < 90) || null;
    if (!x) return 'no close (' + cands.length + ' candidate(s) lower down)';
    const what = (x.tagName.toLowerCase() + '.' + String(x.className || '').split(' ')[0] + ' "' + said(x) + '"').slice(0, 50);
    x.click();
    return 'closed with ' + what;
}"""

VSL_OPEN_JS = r"""() => {
    // "View Status Log" on the first row that has one. What is on screen
    // before the click is marked, so that what the click adds can be told.
    const root = logsWindow();
    if (!root) return 'no window';
    const el = Array.from(root.querySelectorAll('button, a, input[type="button"], span[ng-click]')).find(e => vis(e) && (txt(e) || e.value || '') === 'View Status Log');
    if (!el) return 'not found';
    for (const m of Array.from(document.querySelectorAll(MODALISH + ', .popover, .dropdown-menu, .tooltip')).filter(vis)) m.setAttribute('data-hx-seen', '1');
    window.__hxLogsText = (root.innerText || '').length;
    el.click();
    return 'clicked';
}"""

VSL_READ_JS = r"""() => {
    // Whatever "View Status Log" put on the screen.
    const root = logsWindow();
    const words = root ? ownWords(root) : [];
    const fresh = Array.from(document.querySelectorAll(MODALISH + ', .popover, .dropdown-menu, .tooltip')).filter(m => vis(m) && !m.hasAttribute('data-hx-seen') && !m.closest('[data-hx-fresh]'));
    fresh.sort((a, b) => (b.innerText || '').length - (a.innerText || '').length);
    const win = fresh[0] || null;
    if (!win) return {opened: false, logs_text_grew_by: root ? (root.innerText || '').length - (window.__hxLogsText || 0) : null};
    win.setAttribute('data-hx-fresh', '1');
    const heads = Array.from(win.querySelectorAll('th')).map(th => txt(th)).filter(Boolean).slice(0, 14);
    const trs = Array.from(win.querySelectorAll('tr')).filter(tr => vis(tr) && !tr.closest('thead') && tr.querySelectorAll('td').length);
    const rows = trs.slice(0, 10).map(tr => Array.from(tr.querySelectorAll('td')).map(td => scrub(txt(td), words).slice(0, 80)));
    const buttons = Array.from(new Set(Array.from(win.querySelectorAll('button, a, input[type="button"]')).filter(vis).map(b => (txt(b) || b.title || b.getAttribute('aria-label') || '').slice(0, 24)).filter(Boolean))).slice(0, 16);
    const lines = (win.innerText || '').split('\n').map(l => l.trim()).filter(Boolean).slice(0, 14).map(l => scrub(l, words).slice(0, 120));
    return {opened: true, box: win.tagName.toLowerCase() + '.' + String(win.className || '').trim().split(/\s+/).slice(0, 3).join('.'), heads, row_count: trs.length, rows, buttons, first_lines: lines};
}"""

VSL_CLOSE_JS = r"""() => {
    // Close what View Status Log opened, by its own ✕ or its Close.
    const win = document.querySelector('[data-hx-fresh="1"]');
    if (!win || !vis(win)) return 'nothing open';
    const x = Array.from(win.querySelectorAll('button, a, span, i, input[type="button"]')).filter(vis)
        .find(e => /^(×|x|✕|✖|close)$/i.test(txt(e) || e.value || '') || (!txt(e) && /\b(close|times|dismiss)\b/i.test([e.className, e.getAttribute('aria-label'), e.title, e.getAttribute('data-dismiss')].join(' '))));
    if (!x) return 'no close';
    x.click();
    return 'closed';
}"""


def _logs_js(src):
    """_js with the logs-window helpers in front of the arrow."""
    return _js(src).replace('\nreturn (', LOGS_COMMON + '\nreturn (', 1)


def _contexts(page):
    return [page] + [f for f in page.frames if f != page.main_frame]


def _in_any(page, script, arg=None, want=None):
    """Run `script` in the page and its frames; the first answer that is not
    a miss, with the context it came from."""
    last = None
    for ctx in _contexts(page):
        try:
            got = ctx.evaluate(script, arg) if arg is not None else ctx.evaluate(script)
        except Exception as e:
            last = f'error: {str(e)[:80]}'
            continue
        if want(got) if want else got:
            return got, ctx
        last = got if got is not None else last
    return last, None


def _say(label, value):
    """One log line per answer; long lists in pieces, so journald cuts none."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= 900:
        logger.info(f"B02-PROBE {label}: {text}")
        return
    for i in range(0, len(text), 900):
        logger.info(f"B02-PROBE {label} [{i // 900 + 1}]: {text[i:i + 900]}")


def _shot(page, name):
    path = f'{DIAG_DIR}/b02_probe_{name}.png'
    try:
        page.screenshot(path=path)
    except Exception:
        return ''
    return path


def _count(total_text):
    m = re.search(r'([\d,]+)\s*$', str(total_text or ''))
    return int(m.group(1).replace(',', '')) if m else None


def probe_claims_screen(page, since):
    """Points 1, 3, 4: the drop-down, the Balance filter, the scope's status.
    Returns the claim numbers of the first page, read the Denials bot's way."""
    if not open_claims(page):
        _say('claims screen', 'did not open')
        return []
    set_dates(page, since)
    opts = status_options(page)
    _say(f'1. Claim Status options ({len(opts)})', opts)
    bal = page.evaluate(_js(BALANCE_READ_JS)) or {}
    _say('3. Balance filter as the screen opens', bal)
    size = set_page_size(page)
    _say('   No. of Result set to', size or '(not found)')
    if not set_status(page, ALL_CLAIMS):
        _say('   All Claims', 'NOT in the drop-down')
    # Each way the Balance filter might let every claim in: as found, >= 0,
    # and the operator left empty with the amount untouched (the operator's
    # own way, B04 call). The amount is never emptied: that returned nothing.
    tries = [('as found', None, None)]
    if bal.get('found'):
        tries += [(f'{op} 0', op, '0') for op in bal.get('ops', []) if op in ('>=', '=>')]
        if '' in bal.get('ops', []):
            tries.append(('operator empty', '', None))
    totals = []
    for name, op, amount in tries:
        if name != 'as found':
            got = page.evaluate(_js(BALANCE_SET_JS), [op, amount]) or {}
            if not got.get('ok'):
                _say(f'3. Balance {name}', got)
                continue
        t0 = time.time()
        lookup(page)
        total = (page.evaluate(_js(SCREEN_JS)) or {}).get('total')
        totals.append((_count(total) or 0, name, op, amount))
        _say(f'3. All Claims · Balance {name}', {'total': total, 'seconds': round(time.time() - t0, 1)})
    # The rows are read under the widest search — never after an empty one.
    best = max(totals) if totals else None
    if best and best[1] != tries[-1][0]:
        if best[1] == 'as found':
            page.evaluate(_js(BALANCE_SET_JS), [bal.get('op'), bal.get('value')])
        else:
            page.evaluate(_js(BALANCE_SET_JS), [best[2], best[3]])
        lookup(page)
    _say('3. widest search', f"Balance {best[1]} → {best[0]} claim(s)" if best else 'none')
    pager = page.evaluate(_js(PAGE_JS)) or {}
    rows, hdrs = read_rows(page)
    with_id = [r for r in rows if r.get('claim_id')]
    _say('4. first page, read as Denials reads it', {'rows': len(rows), 'with a claim number': len(with_id), 'pager': pager.get('pager'),
                                                    'page': pager.get('page'), 'pages': pager.get('pages'), 'columns': hdrs[:16]})
    scope = page.evaluate(_js(ROW_SCOPE_JS), ROW_SEL) or {}
    _say('4. rows on the page / with an Angular scope', [scope.get('rows'), scope.get('with_scope')])
    _say('4. scope keys of a row', scope.get('keys'))
    pairs = scope.get('pairs', [])
    _say('4. statuses on the first page, from the scope', sorted({p[0] for p in pairs if p[0]}))
    _say('4. scope status · cell as drawn · cell title, where the cell differs', [p[:3] for p in pairs if p[1] != p[0]][:8] or 'no cell differs on this page')
    _shot(page, 'claims')
    return [r['claim_id'] for r in with_id]


def read_all_log_pages(ctx, label):
    """One Log Type, every page: the radio, the largest "No. of Results",
    then Next until the window says it is the last page."""
    radio = ctx.evaluate(_logs_js(RADIO_JS), [label])
    time.sleep(1.5)
    size = ctx.evaluate(_logs_js(LOGS_SIZE_JS))
    time.sleep(1.8 if size and 'already' not in size else 0.2)
    first = ctx.evaluate(_logs_js(LOGS_JS)) or {}
    rows, seen, pages_read, twice = [], set(), 0, []
    state = first
    for _ in range(40):
        pages_read += 1
        for r in state.get('rows') or []:
            key = (r.get('type'), r.get('at'), r.get('by'), r.get('text'))
            if r.get('twice'):
                twice.append([r.get('at'), r.get('where'), r.get('twice')])
            if key not in seen:
                seen.add(key)
                rows.append(r)
        before = [(r.get('at'), r.get('text')) for r in state.get('rows') or []]
        if ctx.evaluate(_logs_js(LOGS_NEXT_JS)) != 'clicked':
            break
        for _w in range(12):
            time.sleep(0.5)
            state = ctx.evaluate(_logs_js(LOGS_JS)) or {}
            if [(r.get('at'), r.get('text')) for r in state.get('rows') or []] != before:
                break
        else:
            break
    return {'radio': radio, 'no_of_results': size, 'options': [s.get('options') for s in first.get('selects') or [] if isinstance(s.get('options'), list)],
            'total_counts': first.get('total'), 'pages': first.get('pages'), 'pages_read': pages_read, 'rows_read': len(rows),
            'all_read': bool(first.get('total')) and str(len(rows)) == str(first.get('total')).replace(',', ''),
            'drawn_twice': twice, 'heads': first.get('heads')}, rows


def probe_claim(page, claim_id, open_claim, close_claim, shot=False, status_log=False):
    """Points 2, 5, 6, 8, 9 on one claim. Closes the claim with Cancel."""
    out = {'claim': claim_id}
    t0 = time.time()
    calls = []

    def on_request(req):
        try:
            if req.resource_type in ('xhr', 'fetch'):
                path = re.sub(r'\d{4,}', '#', req.url.split('?', 1)[0].split('://', 1)[-1].split('/', 1)[-1])
                if path not in calls:
                    calls.append(path)
        except Exception:
            pass

    try:
        got = open_claim(page, claim_id)
        opened = bool(got[0] if isinstance(got, tuple) else got)
    except Exception as e:
        opened = False
        out['error'] = str(e)[:120]
    out['open_s'] = round(time.time() - t0, 1)
    if not opened:
        _say(f'claim {claim_id}', {**out, 'opened': False})
        return out
    try:
        if shot:
            page.on('request', on_request)
        t1 = time.time()
        res, ctx = _in_any(page, _logs_js(CLICK_JS), ['Billing Logs', False], want=lambda g: g == 'clicked')
        out['billing_logs_button'] = res
        if not ctx:
            if shot:
                _shot(page, f'claim_{claim_id}_no_button')
            _say(f'claim {claim_id}', out)
            return out
        state = {}
        for _ in range(20):
            time.sleep(0.5)
            state = ctx.evaluate(_logs_js(LOGS_JS)) or {}
            if state.get('open') and (state.get('rows') or state.get('heads')):
                break
        if not state.get('open'):
            # The window may live in another frame than its button.
            state, ctx2 = _in_any(page, _logs_js(LOGS_JS), want=lambda g: bool(g and g.get('open')))
            ctx = ctx2 or ctx
            state = state if isinstance(state, dict) else {}
        out['logs_open_s'] = round(time.time() - t1, 1)
        if shot:
            _say(f'claim {claim_id} · 5. Billing Logs as it opens', {k: state.get(k) for k in ('open', 'box', 'own_words', 'tabs', 'radios', 'selects', 'heads', 'total', 'page', 'pages', 'next', 'buttons')})
            _say(f'claim {claim_id} · 8. rows: ng-repeat and scope keys', {'repeat': state.get('repeat'), 'scope': state.get('scopeKeys'), 'drawn': state.get('drawn'), 'read_once': len(state.get('rows') or [])})
            _shot(page, f'claim_{claim_id}_logs_all')
        if not state.get('open'):
            _say(f'claim {claim_id}', {**out, 'logs_window': 'not found'})
            return out

        t2 = time.time()
        info, rows = read_all_log_pages(ctx, 'Claim Status')
        out['status_s'] = round(time.time() - t2, 1)
        out['status_rows'] = f"{info['rows_read']} of {info['total_counts'] or '?'}"
        _say(f'claim {claim_id} · 2. Claim Status, every page', info)
        _say(f'claim {claim_id} ·    its rows', [[r.get('at'), r.get('by'), r.get('text'), r.get('extra')] for r in rows][:80])
        if shot:
            _shot(page, f'claim_{claim_id}_logs_status')
        if status_log:
            click = ctx.evaluate(_logs_js(VSL_OPEN_JS))
            if click != 'clicked':
                # No such button under Claim Status: look where the first probe saw it.
                ctx.evaluate(_logs_js(RADIO_JS), ['All'])
                time.sleep(1.5)
                click = ctx.evaluate(_logs_js(VSL_OPEN_JS)) + ' (under Log Type All)'
            seen = {}
            if click.startswith('clicked'):
                for _ in range(10):
                    time.sleep(0.5)
                    seen = ctx.evaluate(_logs_js(VSL_READ_JS)) or {}
                    if seen.get('opened'):
                        break
                _shot(page, f'claim_{claim_id}_view_status_log')
                closed = ctx.evaluate(_logs_js(VSL_CLOSE_JS)) if seen.get('opened') else 'nothing to close'
                if closed == 'no close':
                    # A key, not a button: Escape leaves a viewer without saving.
                    page.keyboard.press('Escape')
                    closed = 'Escape'
                seen['closed'] = closed
                time.sleep(0.8)
            _say(f'claim {claim_id} · 6b. View Status Log', {'click': click, **seen})
        t3 = time.time()
        info, rows = read_all_log_pages(ctx, 'Claim Submission')
        out['submission_s'] = round(time.time() - t3, 1)
        _say(f'claim {claim_id} · 6. Claim Submission, every page', info)
        _say(f'claim {claim_id} ·    its rows (patient words taken out)', [[r.get('at'), r.get('by'), r.get('text'), r.get('extra')] for r in rows][:60])
        if shot:
            _shot(page, f'claim_{claim_id}_logs_submission')
            _say(f'claim {claim_id} · calls eCW made for the logs (paths only)', calls[:40])
        out['logs_close'] = ctx.evaluate(_logs_js(LOGS_CLOSE_JS))
        time.sleep(0.8)
        out['logs_still_open'] = bool((ctx.evaluate(_logs_js(LOGS_JS)) or {}).get('open'))
    except Exception as e:
        out['error'] = str(e)[:160]
    finally:
        if shot:
            try:
                page.remove_listener('request', on_request)
            except Exception:
                pass
        t4 = time.time()
        try:
            out['cancel'] = bool(close_claim(page))
        except Exception:
            out['cancel'] = False
        out['close_s'] = round(time.time() - t4, 1)
    out['total_s'] = round(time.time() - t0, 1)
    _say(f'claim {claim_id} · 9. seconds', out)
    return out


def run_submission_probe(aws_client, body, login, get_page, open_claim, close_claim):
    """The task. body: since, claims (numbers; default 65), extra (how many
    more to take from the list, default 3)."""
    since = str(body.get('since') or DEFAULT_SINCE)
    named = [str(c) for c in (body.get('claims') or [])] or list(DEFAULT_CLAIMS)
    extra = int(body.get('extra') if body.get('extra') is not None else 3)
    logger.info(f"B02-PROBE 2 — read-only; since {since}; claims {named} + {extra} from the list")
    page = get_page()
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
        _say('eCW', 'login failed')
        return {'ok': False, 'reason': 'eCW login failed'}
    try:
        _say('7. browser time zone', page.evaluate("() => Intl.DateTimeFormat().resolvedOptions().timeZone + ' · ' + new Date().toISOString()"))
        _say('7. eCW session table (Login Time), beside the clock in UTC', page.evaluate(LOGIN_TIME_JS))
    except Exception as e:
        _say('7. time zone', f'not read: {str(e)[:80]}')
    listed = probe_claims_screen(page, since)
    claims = list(named)
    for c in listed:
        if len(claims) >= len(named) + extra:
            break
        if c and c not in claims:
            claims.append(c)
    claims = claims[:8]
    if len(claims) < len(named) + extra:
        _say('claims', f"only {len(claims)} to look at: the list gave {len(listed)} claim number(s)")
    times = []
    for i, cid in enumerate(claims):
        got = probe_claim(page, cid, open_claim, close_claim, shot=(i == 0), status_log=(i == 0))
        if got.get('total_s') and got.get('billing_logs_button') == 'clicked':
            times.append(got['total_s'])
    if times:
        rest = times[1:] or times
        avg = sum(rest) / len(rest)
        _say('9. one claim, on average', f"{avg:.1f} s over {len(rest)} claim(s) reading Claim Status and Claim Submission on every page "
                                        f"(the first claim, with its extra views, apart); 9,744 claims at this pace ≈ {avg * 9744 / 3600:.1f} h")
    _say('done', f"{len(claims)} claim(s) looked at; nothing was changed in eCW")
    return {'ok': True, 'claims': claims}
