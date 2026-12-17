"""
B10 probe · G1 — UnitedHealthcare's provider portal, looked at (docs/b10,
section 2). Read-only, and it stops early rather than guess:

    0. are there credentials for UHC in Secrets Manager? If not, the
       sign-in page is opened and described, NOTHING IS TYPED, and it stops.
    1. sign in, in a browser profile of its own (the 30 days of a trusted
       device stay with it). The state it ends in is said: inside, the
       sign-in form, a verification step, or something else. A
       verification — the automatic phone call, a code, a question — IS
       NOT ATTEMPTED: nothing on that page is clicked. It stops.
    2. inside: "Claims and Payments" → "Search PRA"; what the menu and the
       search form offer, by name; a search by payment date over the last
       30 days where the form has the two date boxes; how many PRAs the
       list shows and its columns.
    3. ONE PRA opened: which of the fields the posting needs are on it —
       said as present or not, and by their SHAPE ("2 letters + 9 digits"),
       never by their value. A PRA that comes as a file is read in memory
       and the file is deleted at once; nothing with a patient in it stays
       on the server.

Nothing is saved, submitted, downloaded to keep, or changed in the portal.
The answers go to the log on lines that begin B10-UHC. No patient data, no
credential and no check or claim number is written there.
"""
import json
import os
import re
import time
from datetime import date, timedelta
from urllib.parse import urlparse

from src.utils.logger import get_logger

logger = get_logger(__name__)

START_URL = 'https://secure.uhcprovider.com/'
SECRET = 'uhc_credentials'
PROFILE = 'uhc'
# Words that mean the portal wants a second proof. On such a page nothing is clicked.
VERIFY_RX = r'verif|authenticat|one[- ]time|passcode|security code|access code|we.ll call|phone call|call me|text me|send (a )?code|security question|confirm your identity|two[- ]step|2[- ]step|multi[- ]factor'
INSIDE_RX = r'sign ?out|log ?out|claims (and|&) payments|prior authorization|eligibility'
NEVER_PRESS = ('Call me', 'Call', 'Text me', 'Send code', 'Send', 'Verify', 'Submit claim', 'Save', 'Download', 'Print', 'Export', 'Pay', 'Delete')
PRA_FIELDS = {'check or payment number': r'check\s*(number|no\.?|#)|payment\s*(number|no\.?|#)|eft\s*(number|no\.?|#)', 'trace / transaction number': r'trace|transaction\s*(number|no\.?|#|id)',
              'payment amount': r'(payment|check|paid)\s*amount|total\s*paid', 'payment date': r'(payment|check|issue)\s*date',
              'patient control number': r'patient\s*(control|account)\s*(number|no\.?|#)', 'claim number': r'claim\s*(number|no\.?|#|id)',
              'service lines (procedure code)': r'procedure|cpt|service\s*code', 'allowed': r'allowed', 'deductible': r'deductible',
              'coinsurance / copay': r'co-?ins|co-?pay', 'reason codes (PR / CO / PI)': r'\b(PR|CO|PI|OA)\s?-?\d{1,3}\b', 'payee / provider': r'payee|provider\s*name|tin\b'}

DESCRIBE_JS = r"""(() => {
    // The page by what it offers: its title, where it is (no query), its
    // headings, the labels of its boxes and the words on its buttons and
    // links. No value of any box.
    const txt = el => (el.innerText || el.textContent || el.value || '').replace(/\s+/g, ' ').trim();
    const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const uniq = a => Array.from(new Set(a.filter(Boolean)));
    const label = el => { const id = el.id && document.querySelector('label[for="' + el.id + '"]');
        return (id ? txt(id) : '') || el.getAttribute('aria-label') || el.placeholder || el.name || el.id || el.type || ''; };
    const body = (document.body && document.body.innerText) || '';
    return {title: (document.title || '').slice(0, 70), host: location.host, path: location.pathname.slice(0, 90),
            headings: uniq(Array.from(document.querySelectorAll('h1, h2, h3, [role="heading"]')).filter(vis).map(e => txt(e).slice(0, 60))).slice(0, 12),
            boxes: uniq(Array.from(document.querySelectorAll('input, select, textarea')).filter(vis).filter(e => !/hidden/.test(e.type || ''))
                .map(e => (e.tagName === 'SELECT' ? 'select: ' : (e.type || 'text') + ': ') + label(e).slice(0, 50))).slice(0, 30),
            buttons: uniq(Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], [role="button"]')).filter(vis).map(e => txt(e).slice(0, 40))).slice(0, 30),
            links: uniq(Array.from(document.querySelectorAll('a, [role="menuitem"], [role="tab"]')).filter(vis).map(e => txt(e).slice(0, 40)).filter(t => t.length > 2)).slice(0, 60),
            chars: body.length};
})"""

TABLE_JS = r"""(() => {
    // The biggest table on the page: its headers and how many rows. No cell.
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    let best = null;
    for (const t of document.querySelectorAll('table, [role="table"], [role="grid"]')) {
        const hdrs = Array.from(t.querySelectorAll('th, [role="columnheader"]')).map(e => txt(e).slice(0, 40));
        const rows = Array.from(t.querySelectorAll('tbody tr, [role="row"]')).filter(r => r.querySelectorAll('td, [role="cell"], [role="gridcell"]').length >= 2).length;
        if (!best || rows > best.rows) best = {hdrs, rows};
    }
    const body = (document.body && document.body.innerText) || '';
    const count = (body.match(/(showing|results?|records?|total)[^\n]{0,40}\d[\d,]*/i) || [''])[0].slice(0, 80);
    return {hdrs: best ? best.hdrs : [], rows: best ? best.rows : 0, count_line: count, says_none: /no (results|records|data|pra|remittance)/i.test(body)};
})"""


def _say(label, value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for i in range(0, max(len(text), 1), 900):
        logger.info(f"B10-UHC {label}{f' [{i // 900 + 1}]' if len(text) > 900 else ''}: {text[i:i + 900]}")


def describe(page):
    try:
        return page.evaluate(DESCRIBE_JS) or {}
    except Exception as e:
        return {'error': str(e)[:100]}


def _text(page):
    try:
        return page.inner_text('body')
    except Exception:
        return ''


def state_of(page):
    """'inside' | 'login' | 'verification' | 'other' — by what the page shows.
    A password box means the sign-in form whatever else is said; a page
    that talks of verifying and has no password box is a verification."""
    try:
        boxes = [b for b in page.query_selector_all('input') if b.is_visible()]
        kinds = [(b.get_attribute('type') or 'text').lower() for b in boxes]
        names = ' '.join((b.get_attribute('name') or '') + ' ' + (b.get_attribute('id') or '') for b in boxes).lower()
    except Exception:
        kinds, names = [], ''
    text = _text(page).lower()
    if 'password' in kinds or re.search(r'user ?name|one healthcare id|userid|email', names):
        return 'login'
    if re.search(VERIFY_RX, text):
        return 'verification'
    if re.search(INSIDE_RX, text) and 'uhc' in urlparse(page.url).netloc.lower() + text[:4000]:
        return 'inside'
    return 'other'


def shape(value):
    """A number by its shape, not its value: "AB123456789" → "2 letters + 9 digits"."""
    out, last, n = [], '', 0
    for ch in str(value or '').strip():
        kind = 'letter' if ch.isalpha() else 'digit' if ch.isdigit() else 'space' if ch.isspace() else 'symbol'
        if kind == last:
            n += 1
        else:
            if last:
                out.append(f"{n} {last}{'s' if n > 1 else ''}")
            last, n = kind, 1
    if last:
        out.append(f"{n} {last}{'s' if n > 1 else ''}")
    return ' + '.join(out)


def fields_in(text):
    """Which of the fields a posting needs the text of a PRA names, and the
    shape of the numbers beside the check and the transaction labels."""
    found = {name: bool(re.search(rx, text, re.I)) for name, rx in PRA_FIELDS.items()}
    shapes = {}
    for name, rx in (('check or payment number', PRA_FIELDS['check or payment number']), ('trace / transaction number', PRA_FIELDS['trace / transaction number'])):
        # The number beside the label: letters then digits, and further
        # groups of digits after a space (a transaction number has them).
        m = re.search(r'(?:' + rx + r')\s*[:#]?\s*((?:[A-Za-z]{0,6}\d[A-Za-z0-9\-]{2,30})(?: \d[\d\-]*)*)', text, re.I)
        if m:
            shapes[name] = shape(m.group(m.lastindex).strip()[:40])
    return {'present': found, 'shape of the numbers (never the value)': shapes,
            'amounts on it': len(re.findall(r'\$\s?\d[\d,]*\.\d{2}', text)), 'characters': len(text)}


def _click_words(page, words, kinds='a, button, [role="menuitem"], [role="tab"], [role="button"], li, span'):
    """Click the first visible thing whose text is one of `words` (exactly,
    whatever the case). Never one of NEVER_PRESS. → the word clicked or ''."""
    for w in words:
        if w in NEVER_PRESS:
            continue
        try:
            loc = page.locator(kinds).filter(has_text=re.compile(r'^\s*' + re.escape(w).replace(r'\ and\ ', r'\s*(and|&)\s*') + r'\s*$', re.I))
            for i in range(min(loc.count(), 6)):
                el = loc.nth(i)
                if el.is_visible():
                    el.click(timeout=5000)
                    return w
        except Exception:
            continue
    return ''


def _form_sig(page):
    try:
        return (urlparse(page.url).path, tuple(sorted((b.get_attribute('type') or 'text').lower() for b in page.query_selector_all('input') if b.is_visible())))
    except Exception:
        return None


def sign_in(page, creds):
    """Type the user and the password on the sign-in form, one step or two,
    and say where that led. EACH IS TYPED ONCE AT MOST: a form that comes
    back after the password is not tried again — a second wrong try counts
    against an account the office uses. Nothing is typed anywhere else, and
    nothing at all once the page asks for a verification."""
    steps, user_typed, pw_typed = [], False, False
    for _ in range(3):
        st = state_of(page)
        steps.append(st)
        if st != 'login':
            break
        try:
            boxes = [b for b in page.query_selector_all('input') if b.is_visible()]
            pw = next((b for b in boxes if (b.get_attribute('type') or '').lower() == 'password'), None)
            user = next((b for b in boxes if (b.get_attribute('type') or 'text').lower() in ('text', 'email')), None)
            if pw is not None and pw_typed:
                steps.append('the form came back after the password — not tried again')
                break
            did = False
            if user is not None and not user_typed:
                user.fill(str(creds.get('username') or ''))
                user_typed = did = True
            if pw is not None:
                pw.fill(str(creds.get('password') or ''))
                pw_typed = did = True
        except Exception as e:
            steps.append(f'error: {str(e)[:60]}')
            break
        if not did:
            steps.append('nothing to fill on the form')
            break
        before = _form_sig(page)
        if not _click_words(page, ['Continue', 'Next', 'Sign In', 'Sign in', 'Log In', 'Log in'], kinds='button, input[type="submit"], [role="button"]'):
            try:
                page.keyboard.press('Enter')
            except Exception:
                pass
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.0)
            if _form_sig(page) != before:
                break
        time.sleep(4.0)
    return steps


def look_for_pras(page, days=30):
    """Step 2: the menu, the search form, a search by payment date, the list."""
    _say('2. the home page offers (links and menus, by name)', describe(page).get('links'))
    for menu in (['Claims and Payments', 'Claims & Payments', 'Claims'],):
        hit = _click_words(page, menu)
        _say('2. menu opened', hit or 'no "Claims and Payments" on the page')
        time.sleep(2.0)
    _say('2. what the menu shows', [t for t in (describe(page).get('links') or []) if re.search(r'pra|remit|payment|claim|eob|835', t, re.I)])
    hit = _click_words(page, ['Search PRA', 'Search PRAs', 'Search Remittance', 'Search Remittance Advice', 'Remittance Advice', 'Remittance Advice Search', 'PRA'])
    _say('2. opened', hit or 'no "Search PRA" found — see the menu above')
    if not hit:
        return False
    time.sleep(6.0)
    tabs = [p for p in page.context.pages if p is not page]
    where = tabs[-1] if tabs else page                    # the search may open in a new tab
    form = describe(where)
    _say('2. the search page', {k: form.get(k) for k in ('title', 'host', 'path', 'headings', 'boxes', 'buttons')})
    # A search by PAYMENT date over the last `days` days — only where the
    # form has two date boxes; otherwise the form is described and left.
    try:
        boxes = [b for b in where.query_selector_all('input') if b.is_visible()]
        dated = [b for b in boxes if re.search(r'date|from|to\b|start|end', ' '.join(filter(None, [b.get_attribute('name'), b.get_attribute('id'), b.get_attribute('placeholder'), b.get_attribute('aria-label')])), re.I)]
        if len(dated) >= 2:
            today = date.today()
            dated[0].fill((today - timedelta(days=days)).strftime('%m/%d/%Y'))
            dated[1].fill(today.strftime('%m/%d/%Y'))
            _say('2. dates typed', f"{(today - timedelta(days=days)).strftime('%m/%d/%Y')} → {today.strftime('%m/%d/%Y')} in the first two date boxes")
            if not _click_words(where, ['Search', 'Search PRA', 'Find', 'Go'], kinds='button, input[type="submit"], [role="button"]'):
                _say('2. search', 'no Search button found — the form was left as it is')
        else:
            _say('2. search', f'{len(dated)} date box(es) recognised on the form — not searched; the boxes are named above')
    except Exception as e:
        _say('2. search', f'error: {str(e)[:120]}')
    time.sleep(8.0)
    try:
        table = where.evaluate(TABLE_JS) or {}
    except Exception:
        table = {}
    _say('2. the list', {'PRAs on the page': table.get('rows'), 'columns': table.get('hdrs'), 'count line': table.get('count_line'), 'the page says none': table.get('says_none')})
    return where if table.get('rows') else False


def open_one_pra(where):
    """Step 3: the first PRA of the list. A page is read where it opens; a
    file is read in memory and deleted."""
    got_file = {}
    try:
        with where.expect_download(timeout=15000) as dl:
            hit = _click_words(where, ['View PRA', 'View', 'PRA'])
            if not hit:
                _say('3. PRA', 'no "View PRA" on the list')
                return
        d = dl.value
        path = d.path()
        try:
            import io
            import pdfplumber
            with open(path, 'rb') as fh:
                raw = fh.read()
            with pdfplumber.open(io.BytesIO(raw)) as pdf:
                text = '\n'.join((pg.extract_text() or '') for pg in pdf.pages[:6])
                got_file = {'came as': 'a file', 'kind': os.path.splitext(d.suggested_filename or '')[1] or '?', 'pages': len(pdf.pages), 'bytes': len(raw)}
        finally:
            try:
                d.delete()
            except Exception:
                pass
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
        _say('3. the PRA', {**got_file, 'kept on the server': 'no — read in memory, the file deleted', **fields_in(text)})
        return
    except Exception:
        pass
    # No file came: the PRA opened as a page, here or in a new tab.
    time.sleep(5.0)
    pages = where.context.pages
    target = pages[-1]
    d = describe(target)
    _say('3. the PRA', {'came as': 'a page' + (' in a new tab' if target is not where else ''), 'title': d.get('title'), 'host': d.get('host'), 'path': d.get('path'),
                        'headings': d.get('headings'), **fields_in(_text(target))})
    if target is not where:
        try:
            target.close()
        except Exception:
            pass


def run_uhc_probe(aws_client, body, get_page):
    """The task. body: url (the portal's address), secret (the name of the
    credentials in Secrets Manager, default uhc_credentials), days (30),
    open_one (true)."""
    url = str(body.get('url') or START_URL)
    name = re.sub(r'[^A-Za-z0-9_\-]', '', str(body.get('secret') or SECRET))
    logger.info("B10-UHC — read-only; a verification step is never attempted")
    creds = None
    try:
        creds = aws_client.get_secret(name)
    except Exception as e:
        _say('0. credentials', f"no secret '{name}' could be read in Secrets Manager ({type(e).__name__}) — nothing will be typed")
    if creds is not None:
        have = sorted(k for k in creds if creds.get(k))
        _say('0. credentials', f"secret '{name}' exists; it has: {have} (values not shown)")
        if not creds.get('username') or not creds.get('password'):
            _say('0. credentials', "it needs 'username' and 'password' — nothing will be typed")
            creds = None
    page = get_page()
    try:
        page.goto(url, wait_until='domcontentloaded', timeout=60000)
    except Exception as e:
        _say('1. portal', f'the address did not open: {str(e)[:120]}')
        return {'ok': False, 'reason': 'portal did not open'}
    time.sleep(8.0)
    st = state_of(page)
    d = describe(page)
    _say('1. the page that opened', {'state': st, **{k: d.get(k) for k in ('title', 'host', 'path', 'headings', 'boxes', 'buttons')}})
    if st == 'login' and creds is None:
        _say('done', 'the sign-in form is up and there are no credentials: stopped without typing anything')
        return {'ok': True, 'state': 'login', 'credentials': False}
    if st == 'login':
        steps = sign_in(page, creds)
        st = state_of(page)
        d = describe(page)
        _say('1. after signing in', {'steps': steps, 'state': st, **{k: d.get(k) for k in ('title', 'host', 'path', 'headings', 'boxes', 'buttons')}})
    if st == 'verification':
        _say('1. STOPPED', 'the portal asks for a verification (see the headings and buttons above). It was NOT attempted: nothing on that page was clicked. '
                           'A person completes it once on the bot\'s screen (noVNC) in this profile; the portal then should not ask again for 30 days')
        return {'ok': True, 'state': 'verification'}
    if st != 'inside':
        _say('done', f"the portal is not open (state: {st}) — nothing more was done")
        return {'ok': True, 'state': st}
    _say('1. inside', 'signed in' + (' — the session of this profile was still open' if 'login' not in str(d) else ''))
    where = look_for_pras(page, int(body.get('days') or 30))
    if where and body.get('open_one', True):
        open_one_pra(where)
    _say('done', 'nothing was saved, submitted or changed in the portal')
    return {'ok': True, 'state': 'inside'}
