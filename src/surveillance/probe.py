"""
B04, phase 0 — what a claim's header, its Follow up panel and its Follow
Up Logs look like on eCW, before the reader is extended (docs/b04,
section 10). Read-only, on a handful of claims.

For each claim it answers, in the log (lines that begin B04-PROBE):
    1. the header: Claim Date, Service Date, Claim Status — where each
       value sits and how it is written;
    2. the "Last Updated By: … Notes: …" box of the Follow up panel;
    3. the window the panel's "Logs" button opens: its rows (on the
       Angular scope or not, the names the scope carries), whether it has
       a pager or a count, how DateTime is written, how it closes;
    4. whether that window's latest row is the one the box shows;
    5. Claim Status and Claim Submission, by the reader the B02 uses;
    6. the seconds each of the three readings takes.
And once: whether the Claims screen offers an export (looked at, never
pressed — a download would leave a file with patients' data on the host).

Clicked: the panel's "Logs" button, that window's own "Close", and what
src/ecw/billing_logs clicks. Never "Print", never "Claims Logs" of the
claim's left menu, never OK or the F6–F8 buttons; the claim is closed
with Cancel.

In the log: control names, dates, statuses, counts, and the name of the
team's user who wrote a note. A note's text is not written — its length
is. Nothing of the patient.
"""
import json
import re
import time

from src.claimlogs import run as reader
from src.denials import ecw as grid
from src.ecw import billing_logs as logs
from src.eob.post import _js
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SINCE = '07/01/2025'
DEFAULT_CLAIMS = ['9349', '2524', '4886']
# Never pressed: what saves or changes the claim, and Print.
NEVER_PRESS = ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)', 'Print', 'Claims Logs')
# Everything this module itself clicks by its label.
MAY_CLICK = ('Logs', 'Close')
DIAG_DIR = '/tmp'

COMMON = r"""
    const MODALISH = '.modal, .modal-dialog, .modal-content, [role="dialog"], .ui-dialog, .popup, div[class*="modal"]';
    const said = e => txt(e) || e.value || '';
    const press = el => Array.from(el.querySelectorAll('button, input[type="button"], a')).filter(vis);
    // The claim window is told by the button the B02 reader presses in it
    // every day — "Billing Logs" — and by its (F6) button. The first probe
    // looked for a box of class "modal" around an (F6) <button> and found
    // none on any of five claims that had opened.
    const F6 = el => press(el).some(b => /\(F6\)/.test(said(b)) || said(b) === 'Billing Logs');
    const claimWindow = () => {
        const mark = press(document).find(b => said(b) === 'Billing Logs') || press(document).find(b => /\(F6\)/.test(said(b)));
        if (!mark) return null;
        // Outward from the button to the box that holds the whole claim: the
        // nearest one that also holds Cancel and the words "Claim No".
        let best = null;
        for (let el = mark.parentElement, hop = 0; el && el !== document.body && hop < 25; el = el.parentElement, hop++) {
            if (el.querySelector('tr[ng-repeat*="lstClaimReport"]')) break;
            const whole = /claim\s*no/i.test(el.innerText || '') && press(el).some(b => said(b) === 'Cancel');
            if (whole) { best = el; if (el.matches(MODALISH)) break; }
        }
        return best || mark.closest(MODALISH) || mark.parentElement;
    };
    // The Follow Up Logs window: a box that holds the "Entered By" column
    // and is not the claim window itself.
    const fuWindow = () => {
        const c = Array.from(document.querySelectorAll(MODALISH)).filter(el => vis(el) && !F6(el)
            && Array.from(el.querySelectorAll('th, td, div, span')).some(h => vis(h) && /^entered\s*by$/i.test(txt(h))));
        c.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
        let el = c[0] || null;
        if (!el) return null;
        let best = el;
        for (let hop = 0; hop < 8; hop++) {
            const up = el.parentElement;
            if (!up || up === document.body || up === document.documentElement || F6(up) || up.querySelector('tr[ng-repeat*="lstClaimReport"]')) break;
            el = up;
            if (el.matches(MODALISH)) best = el;
        }
        return best;
    };
    const mask = t => String(t || '').replace(/[A-Za-z]/g, 'a').replace(/\d/g, '9');
    const STAMP = /\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?|\d{1,2}[-\/]\d{1,2}[-\/]\d{4}( \d{1,2}:\d{2}(:\d{2})?( ?[AP]M)?)?/i;
    const how = el => !el ? '' : (el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.getAttribute('ng-model') ? '[ng-model=' + el.getAttribute('ng-model') + ']' : '')
        + (el.name ? '[name=' + el.name + ']' : '')).slice(0, 90);
"""

WHAT_IS_THERE_JS = r"""() => {
    // When the claim window is not found: what IS on the screen, by the
    // names of its controls. Nothing a patient's.
    const shown = Array.from(document.querySelectorAll(MODALISH)).filter(vis);
    const labels = Array.from(new Set(press(document).map(said).filter(t => t && t.length <= 28 && !/\d{3,}/.test(t)))).slice(0, 60);
    return {windows: shown.length, window_classes: Array.from(new Set(shown.map(m => m.tagName.toLowerCase() + '.' + String(m.className || '').trim().split(/\s+/).slice(0, 3).join('.')))).slice(0, 12),
            billing_logs_button: labels.includes('Billing Logs'), f6_button: labels.some(t => /\(F6\)/.test(t)), cancel_button: labels.includes('Cancel'),
            says_claim_no: /claim\s*no/i.test((document.body && document.body.innerText) || ''), frames: window.frames.length, buttons: labels};
}"""

HEADER_JS = r"""() => {
    // The claim's own header: for each label, the control that follows it.
    const root = claimWindow();
    if (!root) return {open: false};
    const out = {open: true};
    const labels = {claim_no: /^claim\s*no\.?\s*:?$/i, service_date: /^service\s*date\s*:?$/i, claim_date: /^claim\s*date\s*:?$/i, claim_status: /^claim\s*status\s*:?$/i};
    const leaves = Array.from(root.querySelectorAll('label, span, td, th, div, b, strong')).filter(el => vis(el) && el.children.length <= 1);
    for (const [key, rx] of Object.entries(labels)) {
        const lab = leaves.find(el => rx.test(txt(el)));
        if (!lab) { out[key] = {found: false}; continue; }
        // The first input or select after the label, in the page's order,
        // within the same row or the cell that follows.
        let ctl = null;
        for (let box = lab.parentElement, hop = 0; box && hop < 4 && !ctl; box = box.parentElement, hop++) {
            ctl = Array.from(box.querySelectorAll('input, select')).find(c => vis(c) && (lab.compareDocumentPosition(c) & Node.DOCUMENT_POSITION_FOLLOWING)) || null;
        }
        let value = '';
        if (ctl) value = ctl.tagName === 'SELECT' ? ((ctl.options[ctl.selectedIndex] || {}).text || '').trim() : (ctl.value || '').trim();
        else { const sib = lab.nextElementSibling; value = sib ? txt(sib).slice(0, 40) : ''; }
        // Dates, numbers and statuses only: anything else is masked.
        const safe = key === 'claim_status' || STAMP.test(value) || /^\d+$/.test(value) ? value : mask(value);
        out[key] = {found: true, value: safe, control: how(ctl), label: lab.tagName.toLowerCase()};
    }
    return out;
}"""

BOX_JS = r"""() => {
    // "Last Updated By: <user> <date and time> Notes: …" under the Follow up
    // panel. The user and the time are written; the note is not.
    const root = claimWindow();
    if (!root) return {open: false};
    const el = Array.from(root.querySelectorAll('div, span, td, p, label')).filter(e => vis(e) && /last\s*updated\s*by/i.test(txt(e)))
        .sort((a, b) => txt(a).length - txt(b).length)[0] || null;
    if (!el) return {open: true, found: false};
    const t = txt(el);
    const at = (t.match(STAMP) || [''])[0];
    const head = t.split(/notes\s*:/i)[0].replace(/last\s*updated\s*by\s*:?/i, '').replace(at, '').trim();
    const note = (t.split(/notes\s*:/i)[1] || '').trim();
    return {open: true, found: true, by: head.slice(0, 60), at, note_chars: note.length, shape: mask(t.split(/notes\s*:/i)[0]).slice(0, 80), box: how(el)};
}"""

LOGS_BUTTON_JS = r"""() => {
    // The Follow up panel's own "Logs" — the button that says exactly that
    // and stands beside "Billing Logs". Not the left menu's "Claims Logs".
    const root = claimWindow();
    if (!root) return {clicked: false, why: 'no claim window'};
    const all = Array.from(root.querySelectorAll('button, a, input[type="button"]')).filter(vis);
    const billing = all.find(e => said(e) === 'Billing Logs');
    const cands = all.filter(e => said(e) === 'Logs');
    if (!cands.length) return {clicked: false, why: 'no button says Logs', near: all.filter(e => /logs/i.test(said(e))).map(said)};
    let el = cands[0];
    if (billing && cands.length > 1) {
        const b = billing.getBoundingClientRect();
        cands.sort((x, y) => Math.abs(x.getBoundingClientRect().top - b.top) + Math.abs(x.getBoundingClientRect().left - b.left)
                           - Math.abs(y.getBoundingClientRect().top - b.top) - Math.abs(y.getBoundingClientRect().left - b.left));
        el = cands[0];
    }
    const beside = !!billing && Math.abs(el.getBoundingClientRect().top - billing.getBoundingClientRect().top) < 40;
    el.click();
    return {clicked: true, candidates: cands.length, beside_billing_logs: beside, control: how(el)};
}"""

FU_JS = r"""() => {
    // Everything the Follow Up Logs window shows about itself, and its rows.
    const root = fuWindow();
    if (!root) return {open: false};
    const body = root.innerText || '';
    const title = (body.match(/claim\s*no\s*:?\s*\d+/i) || [''])[0];
    const table = Array.from(root.querySelectorAll('table')).filter(vis).find(t => /entered\s*by/i.test(t.innerText || '')) || null;
    const heads = Array.from(root.querySelectorAll('th')).filter(vis).map(th => txt(th)).filter(Boolean).slice(0, 10);
    let trs = Array.from(root.querySelectorAll('tr[ng-repeat], tr[data-ng-repeat]')).filter(vis);
    const repeat = trs[0] ? (trs[0].getAttribute('ng-repeat') || trs[0].getAttribute('data-ng-repeat') || '') : '';
    if (!trs.length) trs = Array.from(root.querySelectorAll('tr')).filter(tr => vis(tr) && !tr.closest('thead') && Array.from(tr.querySelectorAll('td')).some(td => STAMP.test(txt(td))));
    let scopeKeys = [];
    const rows = trs.map(tr => {
        const cells = Array.from(tr.querySelectorAll('td')).filter(td => td.closest('tr') === tr).map(td => txt(td));
        const at = cells.findIndex(c => STAMP.test(c) && c.length <= 24);
        let obj = null;
        try {
            const sc = window.angular && window.angular.element(tr).scope();
            if (sc) for (const k of Object.keys(sc)) { const v = sc[k]; if (k[0] !== '$' && v && typeof v === 'object' && !Array.isArray(v)) { obj = v; if (!scopeKeys.length) scopeKeys = [k + ':'].concat(Object.keys(v).filter(x => x[0] !== '$').slice(0, 40)); break; } }
        } catch (e) {}
        // DateTime as printed; who entered it (a team user); the action; the
        // note's length, never its words.
        return {cells: cells.length, at: at >= 0 ? cells[at] : '', by: at >= 0 ? (cells[at + 1] || '').slice(0, 60) : '', action: at >= 0 ? (cells[at + 2] || '').slice(0, 40) : '',
                note_chars: at >= 0 ? (cells[at + 3] || '').length : 0, from_scope: !!obj};
    });
    const pager = (body.match(/page\s*\d*\s*of\s*\d+/i) || [''])[0];
    const total = (body.match(/total\s*(counts?|records?)?\s*:?\s*[\d,]+/i) || [''])[0];
    const selects = Array.from(root.querySelectorAll('select')).filter(vis).map(s => Array.from(s.options).map(o => o.text.trim()).slice(0, 8));
    const buttons = Array.from(new Set(Array.from(root.querySelectorAll('button, a, input[type="button"]')).filter(vis).map(b => (txt(b) || b.value || b.title || b.getAttribute('aria-label') || ('.' + String(b.className || '').split(' ')[0])).slice(0, 24)).filter(Boolean))).slice(0, 14);
    const empty = (body.match(/no\s+(records?|data|logs?)[^\n]{0,30}/i) || [''])[0];
    return {open: true, box: root.tagName.toLowerCase() + '.' + String(root.className || '').trim().split(/\s+/).slice(0, 3).join('.'), title, heads, repeat, scopeKeys,
            rows, has_table: !!table, pager, total, selects, buttons, says_empty: empty, scrolls: !!table && table.parentElement.scrollHeight > table.parentElement.clientHeight + 4};
}"""

FU_CLOSE_JS = r"""() => {
    // The Follow Up Logs window's own Close. Only inside that window.
    const root = fuWindow();
    if (!root) return 'no window';
    const el = Array.from(root.querySelectorAll('button, a, input[type="button"]')).find(e => vis(e) && (txt(e) || e.value || '') === 'Close');
    if (!el) return 'no Close button';
    el.click();
    return 'clicked';
}"""

EXPORT_JS = r"""() => {
    // Does the Claims screen offer an export? Named, never pressed.
    const hits = Array.from(document.querySelectorAll('button, a, input[type="button"], li, span[ng-click], i[title], img[title]')).filter(vis)
        .map(e => (txt(e) || e.value || e.title || e.getAttribute('aria-label') || '').trim()).filter(t => /export|excel|csv|download/i.test(t) && t.length < 40);
    return Array.from(new Set(hits)).slice(0, 10);
}"""


def _b04_js(src):
    return _js(src).replace('\nreturn (', COMMON + '\nreturn (', 1)


def _say(label, value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= 900:
        logger.info(f"B04-PROBE {label}: {text}")
        return
    for i in range(0, len(text), 900):
        logger.info(f"B04-PROBE {label} [{i // 900 + 1}]: {text[i:i + 900]}")


def _shot(page, name):
    try:
        page.screenshot(path=f'{DIAG_DIR}/b04_probe_{name}.png')
    except Exception:
        pass


def _in_frames(page, script, want):
    """The first frame where `script` answers what is wanted → (answer, frame)."""
    last = None
    for ctx in logs._contexts(page):
        try:
            got = ctx.evaluate(script)
        except Exception as e:
            last = {'error': str(e)[:80]}
            continue
        if want(got):
            return got, ctx
        last = got if got else last
    return last, None


def same_moment(a, b):
    """Two stamps as eCW writes them in two places — the same minute?"""
    def parts(s):
        m = re.search(r'(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})', str(s or ''))
        if m:
            return m.groups()
        m = re.search(r'(\d{1,2})[-/](\d{1,2})[-/](\d{4})[ ,]+(\d{1,2}):(\d{2})(?::\d{2})?\s*([AP]M)?', str(s or ''), re.I)
        if not m:
            return None
        hour = int(m.group(4))
        if m.group(6):
            hour = hour % 12 + (12 if m.group(6).upper() == 'PM' else 0)
        return (m.group(3), f'{int(m.group(1)):02d}', f'{int(m.group(2)):02d}', f'{hour:02d}', m.group(5))
    pa, pb = parts(a), parts(b)
    return bool(pa) and pa == pb


def probe_claim(page, claim_id, open_claim, close_claim, shot=False):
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
        header, ctx = None, None
        for _ in range(12):                  # the window is drawn in pieces
            header, ctx = _in_frames(page, _b04_js(HEADER_JS), lambda g: bool(g and g.get('open')))
            if ctx:
                break
            time.sleep(0.5)
        _say(f'claim {claim_id} · 1. header', header)
        if not ctx:
            seen = []
            for frame in logs._contexts(page):
                try:
                    seen.append(frame.evaluate(_b04_js(WHAT_IS_THERE_JS)))
                except Exception as e:
                    seen.append({'error': str(e)[:80]})
            _say(f'claim {claim_id} · the claim window was not found; on the screen, frame by frame', seen)
            _shot(page, f'claim_{claim_id}_not_found')
            return out
        box = ctx.evaluate(_b04_js(BOX_JS)) or {}
        _say(f'claim {claim_id} · 2. Last Updated By box', box)
        out['header_s'] = round(time.time() - t1, 1)
        if shot:
            _shot(page, f'claim_{claim_id}')

        t2 = time.time()
        click = ctx.evaluate(_b04_js(LOGS_BUTTON_JS)) or {}
        fu, fctx = {}, None
        if click.get('clicked'):
            for _ in range(20):
                time.sleep(0.4)
                fu, fctx = _in_frames(page, _b04_js(FU_JS), lambda g: bool(g and g.get('open')))
                if fctx:
                    break
            time.sleep(0.8)                       # its rows come a moment after the window
            if fctx:
                fu = fctx.evaluate(_b04_js(FU_JS)) or fu
        _say(f'claim {claim_id} · 3. the Logs button', click)
        rows = (fu or {}).get('rows') or []
        _say(f'claim {claim_id} · 3. Follow Up Logs window', {k: (fu or {}).get(k) for k in ('open', 'box', 'title', 'heads', 'repeat', 'scopeKeys', 'has_table', 'pager', 'total',
                                                                                         'selects', 'buttons', 'says_empty', 'scrolls')} | {'rows': len(rows)})
        _say(f'claim {claim_id} ·    its rows (DateTime · entered by · action · note length)', [[r.get('at'), r.get('by'), r.get('action'), r.get('note_chars'), 'scope' if r.get('from_scope') else 'cells'] for r in rows][:40])
        stamps = sorted((r.get('at') or '' for r in rows if r.get('at')), reverse=True)
        latest = next((r for r in rows if r.get('at') == (stamps[0] if stamps else None)), None)
        _say(f'claim {claim_id} · 4. the box and the latest row', {
            'box': [box.get('by'), box.get('at'), box.get('note_chars')] if box.get('found') else 'no box',
            'latest row': [latest.get('by'), latest.get('at'), latest.get('note_chars')] if latest else 'no row',
            'same moment': same_moment(box.get('at'), latest.get('at')) if (latest and box.get('found')) else None,
            'first row is the latest': bool(rows and latest and rows[0].get('at') == latest.get('at')),
            'both empty': not rows and not (box.get('found') and box.get('at'))})
        if shot:
            _shot(page, f'claim_{claim_id}_follow_up_logs')
        if fctx:
            out['follow_up_close'] = fctx.evaluate(_b04_js(FU_CLOSE_JS))
            time.sleep(0.8)
            still, _c = _in_frames(page, _b04_js(FU_JS), lambda g: bool(g and g.get('open')))
            out['follow_up_still_open'] = bool(_c)
        out['follow_up_s'] = round(time.time() - t2, 1)
        out['follow_up_rows'] = len(rows)

        t3 = time.time()
        read = logs.read_claim_logs(page)
        out['billing_logs_s'] = round(time.time() - t3, 1)
        if read is None:
            out['billing_logs'] = 'did not open'
        else:
            out['billing_logs'] = {t: f"{len(v['rows'])} of {v['total'] if v['total'] is not None else '?'}"
                                   + ('' if v['found'] else ' (no such Log Type)') + ('' if v['complete'] or not v['found'] else ' — NOT whole')
                                   for t, v in read.items()}
            st = (read.get(logs.CLAIM_STATUS) or {}).get('rows') or []
            newest = max((r.get('at') or '' for r in st), key=lambda s: (s[6:10], s[0:5], s[11:]), default='')
            _say(f'claim {claim_id} · 5. Billing Logs', {**out['billing_logs'], 'newest status change': newest, 'whole': reader.whole(read) or 'yes'})
    except Exception as e:
        out['error'] = str(e)[:160]
    finally:
        t4 = time.time()
        try:
            out['cancel'] = bool(close_claim(page))
        except Exception:
            out['cancel'] = False
        time.sleep(0.6)
        out['left_open'] = [k for k, v in logs.windows_open(page).items() if v]
        out['close_s'] = round(time.time() - t4, 1)
    out['total_s'] = round(time.time() - t0, 1)
    _say(f'claim {claim_id} · 6. seconds', out)
    return out


def run_surveillance_probe(aws_client, body, login, get_page, open_claim, close_claim):
    """The task. body: since, claims (default 9349, 2524, 4886), extra (how
    many more to take from the list, default 2)."""
    since = str(body.get('since') or DEFAULT_SINCE)
    named = reader.claim_numbers(body.get('claims')) or list(DEFAULT_CLAIMS)
    extra = int(body.get('extra') if body.get('extra') is not None else 2)
    logger.info(f"B04-PROBE — read-only; claims {named} + {extra} from the list")
    page = get_page()
    if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
        _say('eCW', 'login failed')
        return {'ok': False, 'reason': 'eCW login failed'}
    listed = []
    # The two extra claims are taken from the first page of the list; then
    # each claim is opened exactly as "B02 · Read only these claims" opens
    # it — reader.settle, then the lookup by its number.
    if extra > 0 and reader.open_list(page, since) and grid.lookup(page):
        rows, _h = grid.read_rows(page)
        listed = [str(r.get('claim_id')) for r in rows if re.fullmatch(r'\d{1,9}', str(r.get('claim_id') or ''))]
        try:
            _say('7. export on the Claims screen (named, not pressed)', page.evaluate(_js(EXPORT_JS)) or 'no control says export, Excel, CSV or download')
        except Exception as e:
            _say('7. export', f'not looked at: {str(e)[:80]}')
    elif extra > 0:
        _say('claims list', 'did not open — only the claims named are looked at')
    grid.open_claims(page)
    claims = list(named)
    for c in listed:
        if len(claims) >= len(named) + extra:
            break
        if c not in claims:
            claims.append(c)
    claims = claims[:8]
    done = []
    for i, cid in enumerate(claims):
        reader.settle(page, close_claim)
        done.append(probe_claim(page, cid, open_claim, close_claim, shot=(i == 0)))
    times = [d['total_s'] for d in done if d.get('total_s') and d.get('billing_logs') and d.get('billing_logs') != 'did not open']
    if times:
        avg = sum(times) / len(times)
        _say('6. one claim with the three readings, on average', f"{avg:.1f} s over {len(times)} claim(s); 9,928 claims at this pace ≈ {avg * 9928 / 3600:.1f} h")
    _say('done', f"{len(claims)} claim(s) looked at; nothing was changed in eCW")
    return {'ok': True, 'claims': claims}
