"""
B02, phase 0 — what the Claims screen and a claim's Billing Logs really look
like, before the reader is written (docs/b02, section 12).

Read-only, on a handful of claims. It answers, in the log:
    1. every option of the Claim Status drop-down (all of them);
    2. the options of "No. of Results" in the Billing Logs window;
    3. the Balance filter as the screen opens, and the totals with and
       without it;
    4. whether the row's scope carries the full status name;
    5. which tab of Billing Logs (Claim / Account) is on, and what each lists;
    6. what Log Type "Claim Submission" shows;
    7. the browser's time zone (the log's own zone is not on the screen);
    8. whether the log's rows can be read off the Angular scope;
    9. how long one claim takes: open → logs → close.

What it may click is listed in MAY_CLICK and nothing else is ever clicked:
filters of a search, a log viewer's own radios, tabs and close, and Cancel
on the claim. NEVER_PRESS names the claim window's buttons that save or
change a status; a test holds the two lists apart.

What is written to the log: names of screen controls, statuses, dates and
counts. Free text off the screen is masked (letters → a, digits → 9) unless
it is a "Changed From: X to Y" line, which holds statuses only.
"""
import json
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
MAY_CLICK = ('Billing Logs', 'Claim', 'Account', 'Claim Status', 'Claim Submission', 'All')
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
    inp.value = amount; fire(inp);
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
    // For the first rows: the status as the scope holds it and as the cell
    // shows it, and the names (not the values) of what the scope carries.
    const rows = Array.from(document.querySelectorAll(sel)).slice(0, 60);
    const out = {keys: [], pairs: []};
    for (const tr of rows) {
        let obj = null;
        try {
            const sc = window.angular && window.angular.element(tr).scope();
            if (sc) { for (const k of Object.keys(sc)) { const v = sc[k]; if (v && typeof v === 'object' && !Array.isArray(v) && ('claimNo' in v || 'claimStatus' in v)) { obj = v; break; } } }
        } catch (e) {}
        if (!obj) continue;
        if (!out.keys.length) out.keys = Object.keys(obj).filter(k => k[0] !== '$').slice(0, 80);
        const scope = String(obj.claimStatus || '');
        const cell = Array.from(tr.querySelectorAll('td')).map(td => txt(td)).find(t => t && scope && (scope.startsWith(t.replace(/[.…]+$/, '')) || t === scope)) || '';
        out.pairs.push([scope, cell, String(obj.claimNo || '')]);
    }
    return out;
}"""

CLICK_JS = r"""([label, inside]) => {
    // One visible control whose whole text is `label` — a button, a link, a
    // tab — optionally only inside the window that holds "Log Type".
    const root = inside ? logsWindow() : document;
    if (!root) return 'no window';
    const el = Array.from(root.querySelectorAll('button, a, input[type="button"], li, span[ng-click], div[ng-click]'))
        .find(e => vis(e) && txt(e) === label);
    if (!el) return 'not found';
    el.click();
    return 'clicked';
}"""

# Helpers shared by the Billing Logs evaluates: the window is the smallest
# visible modal that holds the words "Log Type".
LOGS_COMMON = r"""
    const logsWindow = () => {
        const cands = Array.from(document.querySelectorAll('.modal, .modal-dialog, .modal-content, [role="dialog"], .ui-dialog, .popup, div[class*="modal"]'))
            .filter(el => vis(el) && /log\s*type/i.test(el.innerText || ''));
        cands.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
        return cands[0] || null;
    };
    const mask = t => String(t || '').replace(/[A-Za-z]/g, 'a').replace(/\d/g, '9');
    const safe = t => /^\s*changed\s+from\s*:/i.test(t || '') ? String(t).trim() : mask(t);
"""

RADIO_JS = r"""([label]) => {
    // The Log Type radio whose own label is `label`. A viewer's filter.
    const root = logsWindow();
    if (!root) return 'no window';
    for (const r of Array.from(root.querySelectorAll('input[type="radio"]')).filter(vis)) {
        const lab = r.closest('label');
        let name = lab ? txt(lab) : '';
        if (!name) { let n = r.nextSibling; while (n && !String(n.textContent || '').trim()) n = n.nextSibling; name = n ? String(n.textContent).replace(/\s+/g, ' ').trim() : ''; }
        if (name === label) { r.click(); return r.checked ? 'on' : 'clicked'; }
    }
    return 'not found';
}"""

LOGS_JS = r"""() => {
    // Everything the Billing Logs window shows about itself.
    const root = logsWindow();
    if (!root) return {open: false};
    const radios = Array.from(root.querySelectorAll('input[type="radio"]')).filter(vis).map(r => {
        const lab = r.closest('label'); let name = lab ? txt(lab) : '';
        if (!name) { let n = r.nextSibling; while (n && !String(n.textContent || '').trim()) n = n.nextSibling; name = n ? String(n.textContent).replace(/\s+/g, ' ').trim() : ''; }
        return [r.name || r.getAttribute('ng-model') || '', name.slice(0, 40), r.checked];
    });
    const selects = Array.from(root.querySelectorAll('select')).filter(vis).map(s => ({
        model: s.getAttribute('ng-model') || s.id || '', chosen: mask((s.options[s.selectedIndex] || {}).text || ''),
        options: Array.from(s.options).every(o => /^\s*\d+\s*$/.test(o.text)) ? Array.from(s.options).map(o => o.text.trim()) : s.options.length + ' option(s)'}));
    const tabs = Array.from(root.querySelectorAll('li, a, button, span')).filter(e => vis(e) && /^(claim|account)$/i.test(txt(e)))
        .map(e => [txt(e), e.tagName.toLowerCase(), /active|selected|current/i.test((e.className || '') + ' ' + ((e.parentElement && e.parentElement.className) || ''))]);
    const table = Array.from(root.querySelectorAll('table')).filter(vis).find(t => /date\s*\/?\s*time/i.test(t.innerText || '')) || null;
    const heads = table ? Array.from(table.querySelectorAll('th')).map(th => txt(th)) : [];
    let trs = table ? Array.from(table.querySelectorAll('tbody tr')).filter(tr => vis(tr) && tr.querySelectorAll('td').length >= 3) : [];
    if (!trs.length) trs = Array.from(root.querySelectorAll('tr')).filter(tr => vis(tr) && Array.from(tr.querySelectorAll('td')).some(td => /^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$/.test(txt(td))));
    const first = trs[0] || null;
    let scopeKeys = [], repeat = '';
    if (first) {
        repeat = first.getAttribute('ng-repeat') || first.getAttribute('data-ng-repeat') || '';
        try {
            const sc = window.angular && window.angular.element(first).scope();
            if (sc) for (const k of Object.keys(sc)) { const v = sc[k]; if (k[0] !== '$' && v && typeof v === 'object' && !Array.isArray(v)) { scopeKeys = [k + ':'].concat(Object.keys(v).filter(x => x[0] !== '$').slice(0, 40)); break; } }
        } catch (e) {}
    }
    const DT = /^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$/;
    const rows = trs.map(tr => {
        const cells = Array.from(tr.querySelectorAll('td')).map(td => txt(td));
        const at = cells.findIndex(c => DT.test(c));
        // Log type and date as they are; the user's name is not written; the
        // description only when it is a status change.
        return {n: cells.length, type: at > 0 ? cells[at - 1] : '', at: at >= 0 ? cells[at] : '', user: at >= 0 && cells[at + 1] ? 'yes' : 'no',
                text: at >= 0 ? safe(cells[at + 2] || '').slice(0, 160) : cells.map(mask).join(' | ').slice(0, 160)};
    });
    const body = root.innerText || '';
    const pager = (body.match(/page\s*\d*\s*of\s*\d+/i) || [''])[0];
    const total = (body.match(/total\s*(counts?|records?|logs?)?\s*:?\s*[\d,]+/i) || [''])[0];
    const buttons = Array.from(root.querySelectorAll('button, a, input[type="button"]')).filter(vis).map(b => (txt(b) || b.title || b.getAttribute('aria-label') || b.className || '').slice(0, 30)).filter(Boolean).slice(0, 40);
    const title = txt(root.querySelector('.modal-title, .modal-header, h3, h4') || root).slice(0, 40);
    return {open: true, title: mask(title).length > 30 ? 'Billing Logs?' : title, radios, selects, tabs, heads, repeat, scopeKeys, rows, pager, total, buttons};
}"""

LOGS_SIZE_JS = r"""() => {
    // "No. of Results" inside the logs window → its largest option.
    const root = logsWindow();
    if (!root) return '';
    for (const s of Array.from(root.querySelectorAll('select')).filter(vis)) {
        const opts = Array.from(s.options).map(o => o.text.trim());
        if (opts.length >= 2 && opts.every(t => /^\d+$/.test(t))) {
            const i = opts.map(Number).indexOf(Math.max(...opts.map(Number)));
            s.selectedIndex = i; s.dispatchEvent(new Event('change', {bubbles: true}));
            const ng = window.angular && window.angular.element(s);
            if (ng && ng.scope && ng.scope()) { try { ng.scope().$apply(); } catch (e) {} }
            return opts[i];
        }
    }
    return '';
}"""

LOGS_CLOSE_JS = r"""() => {
    // The logs window's own ✕. Only inside that window.
    const root = logsWindow();
    if (!root) return 'no window';
    const x = Array.from(root.querySelectorAll('button.close, [aria-label="Close"], .close, button, a'))
        .find(e => vis(e) && (/^(×|x|✕)$/i.test(txt(e)) || /\bclose\b/i.test((e.className || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.title || ''))));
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


def probe_claims_screen(page, since):
    """Points 1, 3, 4: the drop-down, the Balance filter, the scope's status."""
    if not open_claims(page):
        _say('claims screen', 'did not open')
        return []
    set_dates(page, since)
    opts = status_options(page)
    _say(f'1. Claim Status options ({len(opts)})', opts)
    bal = page.evaluate(_js(BALANCE_READ_JS)) or {}
    _say('3. Balance filter as the screen opens', bal)
    _say('   screen controls', page.evaluate(_js(SCREEN_JS)))
    size = set_page_size(page)
    _say('   No. of Result set to', size or '(not found)')
    if not set_status(page, ALL_CLAIMS):
        _say('   All Claims', 'NOT in the drop-down')
    t0 = time.time()
    lookup(page)
    with_default = page.evaluate(_js(SCREEN_JS)).get('total')
    pager = (page.evaluate(_js(PAGE_JS)) or {})
    _say('3. All Claims with the Balance filter as found', {'total': with_default, 'pager': pager.get('pager'), 'seconds': round(time.time() - t0, 1)})
    # The same search with the Balance filter taken off, each way it might be.
    if bal.get('found'):
        tries = [(op, '0') for op in bal.get('ops', []) if op in ('>=', '=>')] + [(None, '')]
        for op, amount in tries:
            got = page.evaluate(_js(BALANCE_SET_JS), [op, amount]) or {}
            if not got.get('ok'):
                continue
            t0 = time.time()
            lookup(page)
            _say(f"3. All Claims with Balance {got.get('op')} '{got.get('value')}'",
                 {'total': page.evaluate(_js(SCREEN_JS)).get('total'), 'seconds': round(time.time() - t0, 1)})
    rows, hdrs = read_rows(page)
    _say('   grid columns', hdrs[:20])
    scope = page.evaluate(_js(ROW_SCOPE_JS), ROW_SEL) or {}
    _say('4. scope keys of a row', scope.get('keys'))
    cut = [[s, c] for s, c, _n in scope.get('pairs', []) if c and c != s][:8]
    statuses = sorted({s for s, _c, _n in scope.get('pairs', []) if s})
    _say('4. statuses on the first page, from the scope', statuses)
    _say('4. scope status vs the cell where they differ', cut or 'no cell was cut on this page')
    _shot(page, 'claims')
    return [n for _s, _c, n in scope.get('pairs', []) if n]


def probe_claim(page, claim_id, open_claim, close_claim, shot=False):
    """Points 2, 5, 6, 8, 9 on one claim. Closes the claim with Cancel."""
    out = {'claim': claim_id}
    t0 = time.time()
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
        out['logs_open_s'] = round(time.time() - t1, 1)
        if not state.get('open'):
            # The window may live in another frame than its button.
            state, ctx2 = _in_any(page, _logs_js(LOGS_JS), want=lambda g: bool(g and g.get('open')))
            ctx = ctx2 or ctx
            state = state if isinstance(state, dict) else {}
        _say(f'claim {claim_id} · 5. Billing Logs as it opens', {k: state.get(k) for k in ('open', 'title', 'tabs', 'radios', 'selects', 'heads', 'pager', 'total', 'buttons')})
        _say(f'claim {claim_id} · 8. rows: ng-repeat and scope keys', {'repeat': state.get('repeat'), 'scope': state.get('scopeKeys'), 'rows_on_page': len(state.get('rows') or [])})
        if shot:
            _shot(page, f'claim_{claim_id}_logs_all')
        if not state.get('open'):
            return out

        def view(label):
            r = ctx.evaluate(_logs_js(RADIO_JS), [label])
            time.sleep(1.5)
            size = ctx.evaluate(_logs_js(LOGS_SIZE_JS))
            time.sleep(1.5 if size else 0)
            s = ctx.evaluate(_logs_js(LOGS_JS)) or {}
            return r, size, s

        t2 = time.time()
        r, size, s = view('Claim Status')
        out['status_view_s'] = round(time.time() - t2, 1)
        _say(f'claim {claim_id} · 2. Log Type = Claim Status', {'radio': r, 'no_of_results_max': size, 'selects': s.get('selects'), 'pager': s.get('pager'),
                                                               'total': s.get('total'), 'rows_on_page': len(s.get('rows') or [])})
        _say(f'claim {claim_id} ·    its rows', [[x.get('type'), x.get('at'), x.get('text')] for x in (s.get('rows') or [])][:40])
        if shot:
            _shot(page, f'claim_{claim_id}_logs_status')
        counts = {}
        for tab in [t[0] for t in (s.get('tabs') or [])][:2]:
            c = ctx.evaluate(_logs_js(CLICK_JS), [tab, True])
            time.sleep(1.5)
            ctx.evaluate(_logs_js(RADIO_JS), ['Claim Status'])
            time.sleep(1.2)
            st = ctx.evaluate(_logs_js(LOGS_JS)) or {}
            counts[tab] = {'click': c, 'rows_on_page': len(st.get('rows') or []), 'pager': st.get('pager'), 'total': st.get('total'),
                           'tabs': st.get('tabs')}
        _say(f'claim {claim_id} · 5. Claim Status under each tab', counts or 'no Claim / Account tab found')
        r, size, s = view('Claim Submission')
        _say(f'claim {claim_id} · 6. Log Type = Claim Submission', {'radio': r, 'heads': s.get('heads'), 'pager': s.get('pager'), 'total': s.get('total'),
                                                                   'rows': [[x.get('type'), x.get('at'), x.get('text')] for x in (s.get('rows') or [])][:12]})
        if shot:
            _shot(page, f'claim_{claim_id}_logs_submission')
        out['logs_close'] = ctx.evaluate(_logs_js(LOGS_CLOSE_JS))
        time.sleep(0.8)
    except Exception as e:
        out['error'] = str(e)[:160]
    finally:
        t3 = time.time()
        try:
            out['cancel'] = bool(close_claim(page))
        except Exception:
            out['cancel'] = False
        out['close_s'] = round(time.time() - t3, 1)
    out['total_s'] = round(time.time() - t0, 1)
    _say(f'claim {claim_id} · 9. seconds', out)
    return out


def run_submission_probe(aws_client, body, login, get_page, open_claim, close_claim):
    """The task. body: since, claims (numbers; 65 is always among them),
    extra (how many more to take from the list, default 3)."""
    since = str(body.get('since') or DEFAULT_SINCE)
    named = [str(c) for c in (body.get('claims') or [])]
    extra = int(body.get('extra') if body.get('extra') is not None else 3)
    logger.info(f"B02-PROBE — read-only; since {since}; claims {named or DEFAULT_CLAIMS} + {extra} from the list")
    page = get_page()
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
        _say('eCW', 'login failed')
        return {'ok': False, 'reason': 'eCW login failed'}
    try:
        _say('7. browser time zone', page.evaluate("() => Intl.DateTimeFormat().resolvedOptions().timeZone + ' · ' + new Date().toString()"))
    except Exception:
        pass
    listed = probe_claims_screen(page, since)
    claims = []
    for c in (named or DEFAULT_CLAIMS) + listed:
        if c and c not in claims:
            claims.append(c)
    claims = claims[:len(named or DEFAULT_CLAIMS) + extra][:8]
    times = []
    for i, cid in enumerate(claims):
        got = probe_claim(page, cid, open_claim, close_claim, shot=(i == 0))
        if got.get('total_s') and got.get('billing_logs_button') == 'clicked':
            times.append(got['total_s'])
    if times:
        avg = sum(times) / len(times)
        _say('9. one claim, on average', f"{avg:.1f} s over {len(times)} claim(s) — with this probe's extra views; 10,000 claims at this pace ≈ {avg * 10000 / 3600:.1f} h")
    _say('done', f"{len(claims)} claim(s) looked at; nothing was changed in eCW")
    return {'ok': True, 'claims': claims}
