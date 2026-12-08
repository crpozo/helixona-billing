"""Remittance — capturing Explanations of Benefits from the Blue Shield portal.

This is the operator's own procedure (screen recording of 2026-09-07), step
for step, up to the point where money would be posted into eCW:

    1. Claims → Check claim status → Claim status = Finalized, Payment
       information = "Claim amount paid" from $0.01 → Search.
    2. Every Check/EFT number in the results → its Check/EFT details page:
       the transaction summary (check number, amount, date, status, cashed
       date, payee) and the claims that check paid.
    3. "Download EOB report" → the EOB PDF, which carries the PATIENT ACCOUNT
       NUMBER — the eCW claim number, our `claim_id` — and the CPT-level
       amounts a payment posting needs.

Read-only against the payer. Posting into eCW is a separate task with its
own gate, because it writes money into the practice's ledger.

Idempotent by check: a Check/EFT already stored with its PDF is skipped, so a
run can be repeated after a crash or a portal outage without re-downloading
anything. Every miss leaves a screenshot in /tmp and a log line naming it —
the selectors here were written from a recording, not from the live DOM, and
the first run is expected to teach us something.
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta

from src.aws.clients import scan_all
from src.blueshield.session import login_to_provider_portal, CLAIM_STATUS_URL
from src.eob.eob_pdf import read_eob_pdf
from src.eob.parse import (
    dos_start, index_claims, match_claim, money, norm_text,
    parse_check_summary, parse_eob_pdf_text, rows_by_header, rows_with_links,
)
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SINCE = '07/01/2025'
EOB_TABLE = 'helixona-eobs'
ADJUDICATIONS_TABLE = 'helixona-adjudications'
CLAIMS_TABLE = 'helixona-claims'
S3_PREFIX = 'eobs'
DIAG_DIR = '/tmp'

# Page text that means the results list is empty rather than unparsed.
# Seconds the portal gets to answer a search before it is pressed again.
RESULTS_TIMEOUT = 90

NO_RESULTS_MARKERS = ("couldn't find any claims", "couldn’t find any claims",
                      "we couldn't find", "we couldn’t find")

# One DOM read of the results table: header texts, then each row's cell
# texts and links. Parsed BY HEADER NAME in parse.rows_by_header, never by
# position. Headers are kept as they are, EMPTY ONES INCLUDED, so they line
# up with the cells; the table with the most rows is the results table, the
# rest of the page (filters, pagers) is left alone.
TABLE_JS = r"""(() => {
    const txt = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const read = c => {
        const hdrs = Array.from(c.querySelectorAll('th, [role="columnheader"], mat-header-cell')).map(txt);
        const rows = [];
        for (const r of c.querySelectorAll('tbody tr, tr[mat-row], mat-row, [role="row"]')) {
            const cells = Array.from(r.querySelectorAll('td, mat-cell, [role="cell"], [role="gridcell"]')).map(txt);
            if (cells.length < 3) continue;
            const links = Array.from(r.querySelectorAll('a, button')).map(a => ({ text: txt(a), href: a.href || '' }));
            rows.push({ cells, links });
        }
        return { hdrs, rows };
    };
    let best = null;
    for (const c of document.querySelectorAll('table, mat-table, [role="table"], [role="grid"]')) {
        const got = read(c);
        if (!got.rows.length) continue;
        if (!best || got.rows.length > best.rows.length
            || (got.rows.length === best.rows.length && got.hdrs.length < best.hdrs.length)) best = got;
    }
    return best || read(document);
})"""


def _wait_for(page, ready, timeout=15.0, poll=0.2):
    """Poll `ready()` until it is true or `timeout` seconds pass. Every fixed
    sleep in the walk used to be the worst case; the portal usually answers
    in well under a second, and a run over hundreds of checks paid the
    difference each time (2026-09-18: 18 s a check)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if ready():
                return True
        except Exception:
            pass
        time.sleep(poll)
    return False


def _row_count(page):
    try:
        return page.evaluate("() => document.querySelectorAll('table tbody tr, mat-row, [role=\"row\"]').length")
    except Exception:
        return 0


def _on_details(page):
    try:
        return 'Check/EFT details' in page.inner_text('body')
    except Exception:
        return False


def _shot(page, name):
    path = os.path.join(DIAG_DIR, f'eob_{name}.png')
    try:
        page.screenshot(path=path, full_page=True)
        logger.warning(f"     📸 screenshot: {path}")
    except Exception:
        pass
    return path


def _today():
    return datetime.now().strftime('%m/%d/%Y')


# ------------------------------------------------------------- the search
def _mat_select(page, label_contains, option_exact):
    """Open the mat-select whose text contains `label_contains` and pick the
    option whose text is exactly `option_exact`. Logs the options it saw."""
    idx = page.evaluate(r"""((label) => {
        const sels = document.querySelectorAll('mat-select, [role="combobox"]');
        for (let i = 0; i < sels.length; i++) {
            if ((sels[i].textContent || '').includes(label)) return i;
        }
        return -1;
    })""", label_contains)
    if idx < 0:
        logger.warning(f"  ⚠️ no mat-select containing {label_contains!r}")
        return False
    sels = page.query_selector_all('mat-select, [role="combobox"]')
    sels[idx].scroll_into_view_if_needed()
    sels[idx].click()
    time.sleep(1.5)
    seen = page.evaluate(r"""(() => Array.from(document.querySelectorAll(
        'mat-option, [role="option"]')).map(o => (o.textContent || '').trim()))""")
    logger.info(f"  {label_contains}: options {seen}")
    ok = page.evaluate(r"""((wanted) => {
        for (const o of document.querySelectorAll('mat-option, [role="option"]')) {
            if ((o.textContent || '').trim() === wanted) { o.click(); return true; }
        }
        return false;
    })""", option_exact)
    time.sleep(0.5)
    if not ok:
        page.keyboard.press('Escape')
        logger.warning(f"  ⚠️ option {option_exact!r} not offered under {label_contains!r}")
    else:
        logger.info(f"  ✅ {label_contains} = {option_exact}")
    return ok


def _type_into(page, handle, value):
    handle.click()
    time.sleep(0.2)
    page.keyboard.press('Control+a')
    page.keyboard.press('Backspace')
    page.keyboard.type(value, delay=40)
    page.keyboard.press('Tab')
    time.sleep(0.4)


WINDOW_DAYS = 31     # the portal is asked a month at a time; 0 asks for everything at once


def date_windows(since, until, days=WINDOW_DAYS):
    """[(from, to)] as MM/DD/YYYY, newest first: calendar months from `since`
    to `until`. One search over seventeen months was what the portal twice
    failed to answer (2026-11-30, 2026-12-08) and what put a check on results
    page 19; a month answers fast and has a page or two."""
    try:
        a = datetime.strptime(str(since), '%m/%d/%Y').date()
        b = datetime.strptime(str(until), '%m/%d/%Y').date()
    except ValueError:
        return [(str(since), str(until))]
    if not days or days <= 0 or a >= b:
        return [(a.strftime('%m/%d/%Y'), b.strftime('%m/%d/%Y'))]
    out, start = [], a
    while start <= b:
        nxt = (start.replace(day=1) + timedelta(days=32)).replace(day=1)      # first day of the next month
        end = min(nxt - timedelta(days=1), b)
        out.append((start.strftime('%m/%d/%Y'), end.strftime('%m/%d/%Y')))
        start = nxt
    return out[::-1]


def _apply_filters(page, since, include_zero=False, until=None):
    """Finalized · Claim amount paid ≥ $0.01 · status/payment date from `since`.
    `include_zero` leaves the amount filter off, so the $0 EOBs (deductible,
    denial) are listed too — the B10 flow posts those as well."""
    logger.info("🔎 Applying EOB search filters" + (' ($0 EOBs included: no amount filter)' if include_zero else ''))
    _mat_select(page, 'Claim status', 'Finalized')
    time.sleep(0.8)
    if not include_zero and _mat_select(page, 'Payment information', 'Claim amount paid'):
        time.sleep(1.0)
        # The amount range appears once the option is chosen: two inputs,
        # minimum first. Anything that looks like a money field will do; the
        # log says which one was used.
        amount_inputs = page.evaluate(r"""(() => Array.from(document.querySelectorAll('input'))
            .map((el, i) => ({ i, ph: el.placeholder || '', aria: el.getAttribute('aria-label') || '',
                               fc: el.getAttribute('formcontrolname') || '', type: el.type || '' }))
            .filter(d => /amount|\$|0\.00|min|max|paid/i.test(d.ph + ' ' + d.aria + ' ' + d.fc)))""")
        logger.info(f"  amount-looking inputs: {amount_inputs}")
        if amount_inputs:
            handles = page.query_selector_all('input')
            _type_into(page, handles[amount_inputs[0]['i']], '0.01')
            logger.info("  ✅ Claim amount paid ≥ 0.01")
        else:
            logger.warning("  ⚠️ no amount input found after choosing 'Claim amount paid'")
            _shot(page, 'no_amount_input')

    # Date pairs on the form: dates of service first, status/payment second.
    date_inputs = page.evaluate(r"""(() => Array.from(document.querySelectorAll('input'))
        .map((el, i) => ({ i, ph: el.placeholder || '', aria: el.getAttribute('aria-label') || '',
                           fc: el.getAttribute('formcontrolname') || '' }))
        .filter(d => /start|end|date|from|to\b/i.test(d.ph + ' ' + d.aria + ' ' + d.fc)))""")
    logger.info(f"  date-looking inputs: {date_inputs}")
    handles = page.query_selector_all('input')
    if len(date_inputs) >= 4:
        si, ei = handles[date_inputs[2]['i']], handles[date_inputs[3]['i']]
        which = 'status/payment date (2nd pair)'
    elif len(date_inputs) >= 2:
        si, ei = handles[date_inputs[0]['i']], handles[date_inputs[1]['i']]
        which = 'first date pair'
    else:
        si = ei = None
        which = 'none'
    if si is not None:
        _type_into(page, si, since)
        _type_into(page, ei, until or _today())
        logger.info(f"  ✅ {which}: {since} → {until or _today()}")
    else:
        logger.warning("  ⚠️ no date inputs found; the portal's default range applies")

    try:
        page.click('button:has-text("Search")', timeout=5000)
    except Exception:
        page.click('button[type="submit"]', timeout=5000)
    logger.info("  ✅ Search")
    _wait_results(page)


def _no_results(page):
    try:
        return any(m in page.inner_text('body').lower() for m in NO_RESULTS_MARKERS)
    except Exception:
        return False


def _wait_results(page, timeout=RESULTS_TIMEOUT):
    """Wait for the search to answer: rows, or the portal's "no claims"
    message. A wide date range takes the portal well over 20 s (2026-11-30:
    the list was read empty while it was still loading)."""
    return _wait_for(page, lambda: _row_count(page) > 0 or _no_results(page), timeout=timeout, poll=0.5)


def _search_again(page):
    """One more press of Search when the first answer never came."""
    try:
        page.click('button:has-text("Search")', timeout=5000)
    except Exception:
        try:
            page.click('button[type="submit"]', timeout=5000)
        except Exception:
            return False
    return _wait_results(page)


def _read_table(page):
    data = page.evaluate(TABLE_JS)
    return data.get('hdrs', []), data.get('rows', [])


def _check_no(row):
    """The row's Check/EFT number, or '' when the cell is not one."""
    ck = norm_text(row.get('check_eft'))
    return ck if re.fullmatch(r'\d{5,}', ck) else ''


def _visible_results(page):
    """The rows on screen right now, with the check links they carry."""
    hdrs, raw = _read_table(page)
    return rows_with_links(hdrs, raw), hdrs, raw


# The results list pages two ways: a "Show more claims" button that appends
# rows, and a pager at the bottom (Angular's mat-paginator or a numbered
# pager) whose next control replaces them. The operator (2026-09-17): "there
# are more checks — use the pagination at the bottom".
NEXT_PAGE_SELECTORS = (
    'button:has-text("Show more claims")',
    'button[aria-label*="Next page" i]', 'button.mat-paginator-navigation-next', 'button.mat-mdc-paginator-navigation-next',
    'a[aria-label*="Next" i]', 'button[aria-label*="Next" i]', 'li.pagination-next a', 'a.page-link:has-text("Next")',
    'a:has-text("Next")', 'button:has-text("Next")', 'a:has-text("›")', 'button:has-text("›")', 'a:has-text("»")',
)


def _show_more(page):
    """Load the next page of results: the Show-more button, else the pager's
    next control at the bottom of the list. False when there is no more."""
    try:
        page.mouse.wheel(0, 20000)
        time.sleep(0.2)
    except Exception:
        pass
    before = (_row_count(page), _first_check_on_screen(page))
    for sel in NEXT_PAGE_SELECTORS:
        try:
            btn = page.query_selector(sel)
            if not (btn or btn is None) or not btn or not btn.is_visible() or btn.is_disabled():
                continue
            if (btn.get_attribute('aria-disabled') or '').lower() == 'true' or 'disabled' in (btn.get_attribute('class') or ''):
                continue
        except Exception:
            continue
        btn.scroll_into_view_if_needed()
        btn.click()
        if 'Show more' not in sel:
            logger.info(f"  ⏭ next page via {sel}")
        _wait_for(page, lambda: (_row_count(page), _first_check_on_screen(page)) != before, timeout=8)
        time.sleep(0.3)
        return True
    # A numbered pager with no next arrow: the page after the current one.
    try:
        clicked = page.evaluate(_js_next_number())
    except Exception:
        clicked = False
    if clicked:
        logger.info(f"  ⏭ next page via page number {clicked}")
        _wait_for(page, lambda: (_row_count(page), _first_check_on_screen(page)) != before, timeout=8)
        time.sleep(0.3)
        return True
    return False


def _first_check_on_screen(page):
    try:
        return page.evaluate("() => { const a = document.querySelector('table tbody tr a, mat-row a'); return a ? a.textContent.trim() : ''; }")
    except Exception:
        return ''


def _js_next_number():
    return r"""(() => {
        const cur = document.querySelector('[aria-current="page"], li.active a, .pagination .active, .mat-paginator-range-label');
        const items = Array.from(document.querySelectorAll('.pagination a, .pagination button, nav[aria-label*="agination" i] a, nav[aria-label*="agination" i] button'))
            .filter(el => /^\d+$/.test((el.textContent || '').trim()));
        if (!items.length) return false;
        const curN = cur ? parseInt((cur.textContent || '').trim(), 10) : NaN;
        const target = items.find(el => parseInt(el.textContent.trim(), 10) === (isNaN(curN) ? 2 : curN + 1));
        if (!target) return false;
        target.click();
        return parseInt(target.textContent.trim(), 10);
    })()"""


def _back_to_results(page):
    """Leave a Check/EFT details page for the results list, when on one."""
    try:
        back = page.query_selector('a:has-text("Back to search results"), button:has-text("Back to search results")')
        on_details = (back and back.is_visible()) or 'Check/EFT details' in page.inner_text('body')
    except Exception:
        return
    if not on_details:
        return
    if back and back.is_visible():
        back.click()
        logger.info("  ↩ Back to search results")
    else:
        page.go_back(wait_until='domcontentloaded', timeout=30000)
        logger.info("  ↩ browser back to the results")
    _wait_for(page, lambda: not _on_details(page) and _row_count(page) > 0, timeout=15)
    time.sleep(0.3)


# --------------------------------------------------------- per-check work
def _download_eob_pdf(page, check):
    path = os.path.join(DIAG_DIR, f'eob_{check}.pdf')
    try:
        with page.expect_download(timeout=30000) as dl:
            page.click('text=Download EOB report', timeout=8000)
        dl.value.save_as(path)
        return path
    except Exception as e:
        logger.warning(f"  ⚠️ EOB report download did not start: {str(e)[:100]}")
    # The report may have opened as a tab instead. Fetch it from inside that
    # page — the only download path Cloudflare lets through (see the HCFA
    # capture, which learned this the hard way).
    for pg in page.context.pages:
        if pg is page or '.pdf' not in (pg.url or '').lower():
            continue
        try:
            b64 = pg.evaluate(r"""(() => fetch(location.href, { credentials: 'include' })
                .then(r => r.arrayBuffer()).then(buf => {
                    const bytes = new Uint8Array(buf); let s = '';
                    for (let i = 0; i < bytes.length; i += 8192)
                        s += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
                    return btoa(s);
                }))""")
            import base64
            data = base64.b64decode(b64)
            if data[:5] == b'%PDF-':
                with open(path, 'wb') as fh:
                    fh.write(data)
                return path
        except Exception as e:
            logger.warning(f"  ⚠️ in-tab fetch failed: {str(e)[:80]}")
        finally:
            try:
                pg.close()
            except Exception:
                pass
    _shot(page, f'{check}_no_pdf')
    return ''


def _fits_in_item(claims, limit=300_000):
    """The parsed claims, lines and all, unless they would push the DynamoDB
    item past its 400 KB cap; then the claims without their lines (the PDF
    in S3 can always be re-read)."""
    if len(json.dumps(claims, default=str)) <= limit:
        return claims
    logger.warning(f"  ⚠️ {len(claims)} claims' lines are too large for the item — storing claims only")
    return [{k: v for k, v in c.items() if k != 'lines'} for c in claims]


def _pdf_text(path):
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return '\n'.join((p.extract_text() or '') for p in pdf.pages)
    except Exception as e:
        logger.warning(f"  ⚠️ could not read PDF text: {e}")
        return ''


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _open_check_link(page, check):
    """Click the check's link in the search results.

    Rows are read off the screen page by page, and the portal's check link
    is not always a plain href — so the link is clicked. If a details page is
    still up from the previous check, back to the results first; then "Show
    more claims" until this check's link is on the page (the portal may
    reset to the first page after a back).
    """
    link = f'a:has-text("{check}"), button:has-text("{check}")'

    def visible():
        try:
            el = page.query_selector(link)
            return bool(el and el.is_visible())
        except Exception:
            return False

    def page_through():
        for _ in range(80):
            if visible():
                return True
            if not _show_more(page):
                break
        return visible()

    if not visible():
        _back_to_results(page)
    if not page_through():
        # 2026-12-07: on results page 19, after a dozen checks, the link of
        # the next one was not there and there was no "Show more" either —
        # five in a row, and the asking stopped. What the page held is said
        # here, and the search is run again once before giving the check up.
        try:
            where = f"{_row_count(page)} row(s) on screen · {page.url.split('?')[0][-60:]}"
        except Exception:
            where = 'page not read'
        logger.warning(f"  ⚠️ check {check}: its link is not on the page ({where})")
        _shot(page, f'{check}_link_missing')
        if not (_recover_results and _recover_results() and page_through()):
            raise RuntimeError(f'the link for check {check} is not on the results page')
        logger.info(f"  ✅ check {check}: found after searching again")
    _click_through(page, link, check)


# Set by the walk for its own page: runs the search again when the results
# list is lost (the portal dropped it, or signed the session out).
_recover_results = None


# What stands between the pointer and a link, for the log.
BLOCKER_JS = """(check) => {
    // A plain search by text: the link's selector is Playwright's own
    // (:has-text) and means nothing to the page (2026-12-07: "not read").
    const el = Array.from(document.querySelectorAll('a, button')).find(e => (e.innerText || e.textContent || '').includes(check));
    if (!el) return 'the link is gone';
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return 'the link has no size (hidden)';
    const inView = r.top >= 0 && r.bottom <= window.innerHeight;
    const top = document.elementFromPoint(r.left + r.width / 2, Math.min(Math.max(r.top + r.height / 2, 1), window.innerHeight - 1));
    if (!top) return 'nothing at the link' + (inView ? '' : ' (off screen)');
    if (top === el || el.contains(top)) return 'nothing — the link itself is on top' + (inView ? '' : ' (off screen)');
    const txt = (top.innerText || top.textContent || '').replace(/[ \\t\\n]+/g, ' ').trim().slice(0, 80);
    const cls = typeof top.className === 'string' ? '.' + top.className.split(' ').slice(0, 3).join('.') : '';
    return top.tagName.toLowerCase() + (top.id ? '#' + top.id : '') + cls + ' "' + txt + '"';
}"""
OVERLAY_CLOSERS = (
    '[role="dialog"] button[aria-label*="close" i]', 'mat-dialog-container button[aria-label*="close" i]',
    '.cdk-overlay-container button[aria-label*="close" i]', 'button[aria-label*="close survey" i]',
    '[role="dialog"] button:has-text("No thanks")', '[role="dialog"] button:has-text("Not now")',
    '[role="dialog"] button:has-text("Stay signed in")', '[role="dialog"] button:has-text("Continue session")',
    '[role="dialog"] button:has-text("Keep me signed in")', '[role="dialog"] button:has-text("Close")',
    '[role="dialog"] button:has-text("Got it")', '[role="dialog"] button:has-text("OK")',
)
_blocked_shots = set()


def _dismiss_overlays(page):
    """Close whatever the portal put over the page: a survey, a notice, the
    "still there?" question. Escape first, then the usual buttons."""
    closed = []
    try:
        page.keyboard.press('Escape')
    except Exception:
        pass
    for sel in OVERLAY_CLOSERS:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click(timeout=2000)
                closed.append(sel)
        except Exception:
            continue
    return closed


def _click_through(page, link, check):
    """Click a check's link even when something lies over it. 2026-12-07:
    after four checks every click timed out at 10 s with the link on screen —
    twelve in a row, with 600 more to go. Now: a short try; then say what is
    in the way, photograph it once, close it and try again; last, the link's
    own click handler, which needs no pointer."""
    try:
        page.click(link, timeout=4000)
        return
    except Exception as e:
        first = str(e)[:80]
    try:
        blocker = page.evaluate(BLOCKER_JS, str(check))
    except Exception as e:
        blocker = f'not read ({str(e)[:60]})'
    logger.warning(f"  ⚠️ check {check}: the click did not land ({first}) — over the link: {blocker}")
    if 'blocked' not in _blocked_shots:
        _blocked_shots.add('blocked')
        _shot(page, f'{check}_click_blocked')
    closed = _dismiss_overlays(page)
    if closed:
        logger.info(f"  closed {len(closed)} overlay(s): {closed[:3]}")
    try:
        page.click(link, timeout=4000)
        return
    except Exception:
        pass
    el = page.query_selector(link)
    if not el:
        raise RuntimeError(f'the link for check {check} went away')
    el.evaluate('e => e.click()')
    logger.info(f"  check {check}: opened through the link's own click")


# A check Blue Shield showed as issued is cashed (or voided) later. The walk
# used to skip every check already on file, so one read before it was cashed
# said "not cashed" for ever: `in transit`, `missing, ask Blue Shield to
# reissue` and `sent to patient, not cashed` never moved (found 2026-11-16).
# A full walk now re-opens the checks whose status is not final and updates
# the status alone; a check asked about within REFRESH_AFTER_HOURS is left.
FINAL_STATUS_RX = re.compile(r'cashed|void|stop', re.I)
REFRESH_AFTER_HOURS = 20
REFRESH_GIVE_UP = 5
RECOVER_MAX = 4      # times a run searches again after losing the results list


def status_is_final(item):
    """Cashed, voided or stopped: Blue Shield will not change it again."""
    return bool(item.get('cashed_date') or FINAL_STATUS_RX.search(str(item.get('check_status') or '')))


def needs_refresh(item, now=None, after_hours=REFRESH_AFTER_HOURS):
    """An item on file whose status may have changed since it was read."""
    if status_is_final(item):
        return False
    last = str(item.get('status_checked_at') or item.get('captured_at') or '')
    try:
        seen = datetime.strptime(last[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return True
    return ((now or datetime.utcnow()) - seen).total_seconds() >= after_hours * 3600


def _refresh_status(page, aws_client, check):
    """Re-open a check already on file and update its status, cashed date
    and payee — nothing else on the item is touched. Returns the new status
    ('' when the page could not be read; the stored answer then stands)."""
    _open_check_link(page, check)
    _wait_for(page, lambda: _on_details(page) and bool(parse_check_summary(page.inner_text('body')).get('check_amount')), timeout=15)
    time.sleep(0.3)
    summary = parse_check_summary(page.inner_text('body'))
    got = norm_check_no(summary.get('check_eft'))
    if got and got != norm_check_no(check):
        raise RuntimeError(f'the page shows check {summary.get("check_eft")}, not {check}')
    if not summary.get('check_status') and not summary.get('cashed_date'):
        logger.warning(f"  ⚠️ check {check}: status not recognised on its page — the earlier answer stands")
        return ''
    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    item = {'check_status': summary.get('check_status', ''), 'cashed_date': summary.get('cashed_date', ''),
            'status_checked_at': now}
    if summary.get('payee_name'):
        item['payee_name'] = summary['payee_name']
    aws_client.dynamodb.Table(EOB_TABLE).update_item(
        Key={'check_eft': check},
        UpdateExpression='SET ' + ', '.join(f'#{k} = :{k}' for k in item),
        ExpressionAttributeNames={f'#{k}': k for k in item},
        ExpressionAttributeValues={f':{k}': v for k, v in item.items()})
    return item['check_status'] or ('Check Cashed' if item['cashed_date'] else '')


def norm_check_no(s):
    digits = ''.join(ch for ch in str(s or '') if ch.isdigit())
    return digits.lstrip('0')


def _capture_check(page, aws_client, check, href, result_rows, claim_idx, known_pdfs, download_eob=False):
    logger.info(f"═══ Check/EFT {check} — {len(result_rows)} result row(s) ═══")
    # Always the click, never the href: every check's link points at the same
    # /claims/checkeftDetails (the portal's markup, 2026-09-15) and the app
    # decides which check to show from the click itself.
    _open_check_link(page, check)
    # The details page is up when its heading and the transaction summary
    # are on screen; the summary's amount is what says the data has loaded.
    _wait_for(page, lambda: _on_details(page) and bool(parse_check_summary(page.inner_text('body')).get('check_amount')), timeout=15)
    time.sleep(0.3)

    body = page.inner_text('body')
    summary = parse_check_summary(body)
    if not summary.get('check_eft'):
        summary['check_eft'] = check
    if not summary.get('check_amount') and not summary.get('check_date'):
        logger.warning("  ⚠️ transaction summary not recognised on this page")
        _shot(page, f'{check}_summary')

    hdrs, raw = _read_table(page)
    detail_rows = rows_by_header(hdrs, [r['cells'] for r in raw])
    logger.info(f"  summary: {summary} · claims table: {len(detail_rows)} row(s)")

    # The EOB report is optional (2026-09-16): the reconciliation compares
    # checks — number, amount, status, cashed date — not the report's lines.
    pdf_path = _download_eob_pdf(page, check) if download_eob else ''
    s3_path, parsed, sha = '', {}, ''
    if not download_eob:
        logger.info("  (EOB report not downloaded — check data only)")
    if pdf_path:
        # The operator's step 2: the same report downloaded twice is one
        # report. Identical bytes are stored once and shared.
        sha = _sha256(pdf_path)
        dup = known_pdfs.get(sha)
        if dup and dup[0] != check and dup[1]:
            s3_path = dup[1]
            logger.info(f"  ♻️ EOB report is byte-identical to check {dup[0]}'s — "
                        f"reusing it, not storing a second copy")
        else:
            s3_path = aws_client.upload_to_s3(pdf_path, f'{S3_PREFIX}/{check}.pdf') or ''
        known_pdfs[sha] = (check, s3_path)
        try:
            parsed = read_eob_pdf(pdf_path)
        except Exception as e:
            logger.warning(f"  ⚠️ EOB report could not be read by position: {e}")
            parsed = {}
        if not parsed.get('parsed_ok'):
            # The text reading still yields the account numbers that pin
            # each payer claim to ours; the lines are left unknown.
            problems = (parsed.get('problems') or []) + [
                'the report was not read by position — its lines are unknown']
            parsed = {**parse_eob_pdf_text(_pdf_text(pdf_path)), 'problems': problems}
        logger.info(f"  PDF: {os.path.getsize(pdf_path)} bytes · EOB {parsed.get('eob_number') or '?'} "
                    f"· {len(parsed.get('claims', []))} claim(s) · parsed_ok={parsed.get('parsed_ok')} "
                    f"· {len(parsed.get('problems') or [])} problem(s)")
        for prob in (parsed.get('problems') or [])[:10]:
            logger.warning(f"    ⚠️ {prob}")

    # Pin each claim the check paid to one of ours. The PDF's account number
    # is definitive when its claim number matches; otherwise subscriber+DOS.
    acct_by_bsc = {c['bsc_claim_number']: c['patient_account_number']
                   for c in parsed.get('claims', []) if c.get('bsc_claim_number')}
    claims_out, matched = [], 0
    source_rows = detail_rows or result_rows
    for r in source_rows:
        bsc = r.get('bsc_claim_number', '')
        # The portal's export names our claim outright ("Patient account
        # number", 2026-09-15); the PDF's account number and subscriber+DOS
        # are the fallbacks for rows read off the screen.
        exported = norm_text(r.get('patient_account_number'))
        exported = exported if re.fullmatch(r'\d{1,7}', exported) else ''
        cid = acct_by_bsc.get(bsc) or exported or match_claim(r, claim_idx)
        if cid:
            matched += 1
        claims_out.append({
            'bsc_claim_number': bsc,
            'subscriber_id': r.get('subscriber_id', ''),
            'member_name': r.get('member_name', ''),
            'dos': dos_start(r.get('dos')),
            'date_finalized': r.get('date_finalized', ''),
            'amount_billed': money(r.get('amount_billed')),
            'amount_paid': money(r.get('amount_paid')),
            'patient_resp': money(r.get('patient_resp')),
            'claim_id': cid,
            'match_source': ('pdf_account_number' if acct_by_bsc.get(bsc)
                             else 'export_account_number' if exported
                             else 'subscriber_dos' if cid else ''),
        })

    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    item = {
        'check_eft': check,
        'check_amount': summary.get('check_amount', ''),
        'check_date': summary.get('check_date', ''),
        'check_status': summary.get('check_status', ''),
        'cashed_date': summary.get('cashed_date', ''),
        'payee_name': summary.get('payee_name', ''),
        'num_claims': summary.get('num_claims', '') or str(len(claims_out)),
        'eob_number': parsed.get('eob_number', ''),
        'eob_issue_date': parsed.get('issue_date', ''),
        'approve_to_pay': parsed.get('approve_to_pay', ''),
        'eob_interest': parsed.get('interest', ''),
        'eob_offsets': parsed.get('offsets', ''),
        'eob_check_amount': parsed.get('check_amount', ''),
        'paid_to_member': bool(parsed.get('payment_issued_to')),
        'eob_adjusted_claim': bool(parsed.get('adjusted_claim')),
        'eob_problems': (parsed.get('problems') or [])[:50],
        'eob_pdf_s3_path': s3_path,
        'eob_pdf_sha256': sha,
        'eob_pdf_parsed_ok': bool(parsed.get('parsed_ok')),
        'eob_claims': _fits_in_item(parsed.get('claims', [])),
        'claims': claims_out,
        'claims_matched': matched,
        'details_url': page.url,
        'captured_at': now,
        'posted_in_ecw': False,
    }
    aws_client.dynamodb.Table(EOB_TABLE).put_item(Item=item)

    adj = aws_client.dynamodb.Table(ADJUDICATIONS_TABLE)
    for c in claims_out:
        if not c['claim_id']:
            continue
        adj.put_item(Item={
            'claim_id': c['claim_id'],
            'check_eft': check,
            'check_date': item['check_date'],
            'cashed_date': item['cashed_date'],
            'bsc_claim_number': c['bsc_claim_number'],
            'dos': c['dos'],
            'amount_billed': c['amount_billed'],
            'amount_paid': c['amount_paid'],
            'patient_resp': c['patient_resp'],
            'date_finalized': c['date_finalized'],
            'outcome': 'Paid' if money(c['amount_paid']) not in ('', '0.00') else 'Denied',
            'eob_pdf_s3_path': s3_path,
            'match_source': c['match_source'],
            'captured_at': now,
        })
        aws_client.update_claim_status(c['claim_id'], {
            'eob_status': 'paid' if money(c['amount_paid']) not in ('', '0.00') else 'denied',
            'eob_paid_amount': c['amount_paid'],
            'eob_check_eft': check,
            'eob_check_date': item['check_date'],
            'eob_captured_at': now,
        })

    logger.info(f"  💰 Check {check} · ${item['check_amount'] or '?'} · {item['check_date'] or '?'} "
                f"· {item['check_status'] or '?'} · cashed {item['cashed_date'] or '?'} "
                f"· {len(claims_out)} claim(s), matched {matched} · "
                f"{'PDF ok' if s3_path else ('PDF MISSING' if download_eob else 'check data only')}")
    return item


# ------------------------------------------------------------------- run
PORTAL_LOCK = os.environ.get('BLUE_SHIELD_LOCK') or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'data', 'blue_shield.lock')
PORTAL_WAIT_SECONDS = 4 * 3600


def _take_portal(who, wait_seconds=None, poll=20, sleep=time.sleep):
    """The one seat at Blue Shield's portal. Three bots sign in there with
    the same account (Remittance, Reminders, Posting), and two at once is
    when a check's link stopped taking the click (2026-12-07, twice: both
    times a second bot was in the portal). Returns the open file that holds
    the lock, or None when the wait ran out. The lock goes with the process:
    a bot that dies leaves the seat free."""
    import fcntl
    wait_seconds = PORTAL_WAIT_SECONDS if wait_seconds is None else wait_seconds
    try:
        os.makedirs(os.path.dirname(PORTAL_LOCK), exist_ok=True)
        fh = open(PORTAL_LOCK, 'a+')
    except OSError as e:
        logger.warning(f"  (portal lock not available: {e} — going in without it)")
        return False
    waited, told = 0, False
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if waited >= wait_seconds:
                fh.close()
                return None
            if not told or waited % 600 == 0:
                try:
                    fh.seek(0)
                    holder = fh.read().strip() or 'another bot'
                except OSError:
                    holder = 'another bot'
                logger.info(f"⏳ Blue Shield is in use by {holder} — waiting for it to finish ({waited // 60} min so far)")
                told = True
            sleep(poll)
            waited += poll
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{who} since {datetime.utcnow().strftime('%H:%M UTC')}")
        fh.flush()
    except OSError:
        pass
    return fh


def _leave_portal(fh):
    if not fh:
        return
    try:
        import fcntl
        fh.seek(0)
        fh.truncate()
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
    except OSError:
        pass


def run_eob_capture(page, aws_client, body):
    try:
        from src.config import settings as _settings
        who = _settings.bot_role
    except Exception:
        who = 'a bot'
    seat = _take_portal(who)
    if seat is None:
        logger.error("❌ Blue Shield was in use by another bot for hours — this run did not go in. Run it again later.")
        return {'ok': False, 'reason': 'Blue Shield is in use by another bot — run again later',
                'captured': 0, 'skipped': 0, 'failed': 0, 'refreshed': 0, 'status_changed': [],
                'checks': 0, 'rows': 0, 'captured_checks': [], 'failed_checks': []}
    global _recover_results
    try:
        return _run_eob_capture(page, aws_client, body)
    finally:
        _recover_results = None
        _leave_portal(seat)


def _run_eob_capture(page, aws_client, body):
    since = str(body.get('since') or DEFAULT_SINCE)
    limit = int(body.get('limit_checks') or 0)
    only = str(body.get('check_eft') or '').strip()
    force = bool(body.get('force'))
    download_eob = bool(body.get('download_eob', False))
    # Re-open the checks on file that were not cashed when last read. On by
    # default for a full walk; a capped or one-check run does new work only.
    refresh = bool(body.get('refresh', not limit and not only))
    logger.info(f"Remittance: since={since} limit={limit or 'none'} only={only or 'all'} force={force} "
                f"download_eob={download_eob} refresh={refresh}")

    if not login_to_provider_portal(page, aws_client):
        logger.error("❌ Blue Shield login failed — nothing captured")
        return {'ok': False, 'reason': 'login'}
    page.goto(CLAIM_STATUS_URL, wait_until='domcontentloaded', timeout=60000)
    _wait_for(page, lambda: page.query_selector('mat-select, [role="combobox"]') is not None, timeout=20)
    time.sleep(0.5)

    windows = date_windows(since, _today(), int(body.get('window_days', WINDOW_DAYS)))
    window = {'now': windows[0]}
    _apply_filters(page, windows[0][0], include_zero=bool(body.get('include_zero')), until=windows[0][1])

    def open_window(w):
        """The search form again, for another month."""
        window['now'] = w
        page.goto(CLAIM_STATUS_URL, wait_until='domcontentloaded', timeout=60000)
        _wait_for(page, lambda: page.query_selector('mat-select, [role="combobox"]') is not None, timeout=20)
        time.sleep(0.5)
        _apply_filters(page, w[0], include_zero=bool(body.get('include_zero')), until=w[1])

    global _recover_results
    recoveries = [0]

    def search_again():
        if recoveries[0] >= RECOVER_MAX:
            return False
        recoveries[0] += 1
        logger.info(f"  ↻ the results list was lost — signing in if needed and searching again ({recoveries[0]} of {RECOVER_MAX})")
        try:
            if not login_to_provider_portal(page, aws_client):
                return False
            open_window(window['now'])
            return _row_count(page) > 0
        except Exception as e:
            logger.warning(f"  ⚠️ searching again failed: {str(e)[:120]}")
            return False
    _recover_results = search_again
    # Checks on file whose EOB report is wanted (deposited per the tracker,
    # the file not saved): re-opened for the report even though captured.
    from src.checks.reconcile import norm_check as _norm
    eob_for = {_norm(c) for c in (body.get('eob_for') or []) if _norm(c)}

    # What is already on file, so a run can be repeated and only does new work.
    claim_idx = index_claims(scan_all(
        aws_client.dynamodb.Table(CLAIMS_TABLE),
        ProjectionExpression='claim_id, subscriber_id, service_date, dos, charges'))
    done, known_pdfs, stale = {}, {}, set()
    for it in scan_all(aws_client.dynamodb.Table(EOB_TABLE),
                       ProjectionExpression='check_eft, eob_pdf_s3_path, eob_pdf_sha256, captured_at, '
                                            'check_status, cashed_date, status_checked_at'):
        if refresh and (it.get('captured_at') or it.get('eob_pdf_s3_path')) and needs_refresh(it):
            stale.add(str(it.get('check_eft')))
        # On file = captured, with or without the report PDF. (captured_at
        # was missing from the projection, so once the PDFs were skipped
        # every check looked new and a test of 1 re-opened the same one.)
        done[str(it.get('check_eft'))] = bool(it.get('eob_pdf_s3_path') or it.get('captured_at'))
        if download_eob and not it.get('eob_pdf_s3_path') and _norm(it.get('check_eft')) in eob_for:
            done[str(it.get('check_eft'))] = False
        if it.get('eob_pdf_sha256'):
            known_pdfs[str(it['eob_pdf_sha256'])] = (str(it.get('check_eft')),
                                                     str(it.get('eob_pdf_s3_path') or ''))
    logger.info(f"💾 {len(done)} check(s) already on file"
                + (f" · {len(stale)} not cashed when last read — their status is asked again" if stale else ''))

    # Page by page through the results on screen. Every check is saved the
    # moment it is captured, so a crash or a portal hiccup loses nothing and
    # the next run picks up where this one stopped. No export: the portal's
    # file did not line up with the screen.
    seen, pages = set(), 0
    captured, skipped, failed, rows_seen = 0, 0, 0, 0
    refreshed, changed = 0, []
    captured_checks, failed_checks = [], []
    stop = False
    refresh_failed, refresh_off = 0, False   # stop asking after 5 failures in a row
    unread_windows, read_windows, total_pages = [], 0, 0
    for wi, w in enumerate(windows):
        if stop:
            break
        if wi:
            try:
                open_window(w)
            except Exception as e:
                logger.warning(f"  ⚠️ {w[0]} → {w[1]}: the search could not be opened ({str(e)[:100]})")
                unread_windows.append(w)
                continue
        if len(windows) > 1:
            logger.info(f"🗓  {w[0]} → {w[1]} ({wi + 1} of {len(windows)})")
        pages = 0
        unread = False  # this month's search never answered
        while not stop:
            _back_to_results(page)
            rows, hdrs, raw = _visible_results(page)
            if not rows and pages == 0 and not _no_results(page):
                logger.warning("  ⚠️ the results list did not load — pressing Search once more")
                _search_again(page)
                rows, hdrs, raw = _visible_results(page)
            if not rows and pages == 0:
                if _no_results(page):
                    logger.info("  portal reports no claims for these filters")
                else:
                    try:
                        said = re.sub(r'\s+', ' ', page.inner_text('body'))[-400:]
                    except Exception:
                        said = ''
                    logger.warning(f"  ⚠️ no rows parsed. headers seen: {hdrs[:20]}; "
                                   f"raw rows: {len(raw)}; first raw: {raw[0]['cells'][:12] if raw else None}")
                    logger.warning(f"  the page ends with: {said!r}")
                    _shot(page, 'results_unparsed')
                    unread = True
                break
            rows_seen = max(rows_seen, len(rows))
            if pages == 0:
                # The layout, once per run, so a change in the portal is visible
                # in the log rather than guessed at.
                if wi == 0:
                    logger.info(f"  columns: {hdrs}")
                if raw and wi == 0:
                    logger.info(f"  first row: {raw[0]['cells'][:14]}")
                    logger.info(f"  first row links: {[l['text'] for l in raw[0]['links']][:8]}")
                if rows and not any(_check_no(r) for r in rows):
                    logger.warning("  ⚠️ rows were read but none carries a check number — the results "
                                   "table is not laid out as expected; not paging further")
                    _shot(page, 'results_no_checks')
                    break

            checks = {}
            for r in rows:
                ck = _check_no(r)
                if not ck:
                    continue
                checks.setdefault(ck, {'href': '', 'rows': []})
                checks[ck]['rows'].append(r)
                if r.get('check_href') and not checks[ck]['href']:
                    checks[ck]['href'] = r['check_href']
            new = [ck for ck in checks if ck not in seen]
            logger.info(f"📄 results page {pages + 1}: {len(rows)} row(s) on screen, {len(new)} check(s) not yet looked at")

            for ck in new:
                seen.add(ck)
                info = checks[ck]
                if only and ck != only:
                    continue
                if done.get(ck) and not force and ck in stale and not refresh_off:
                    # On file, not cashed when last read: its status today.
                    try:
                        status = _refresh_status(page, aws_client, ck)
                        stale.discard(ck)
                        refreshed += 1
                        refresh_failed = 0
                        if status and FINAL_STATUS_RX.search(status):
                            changed.append(ck)
                            logger.info(f"  🔄 check {ck}: now {status}")
                    except Exception as e:
                        refresh_failed += 1
                        logger.warning(f"  ⚠️ check {ck}: status not refreshed ({str(e)[:120]}) — the earlier answer stands")
                        if refresh_failed >= REFRESH_GIVE_UP:
                            refresh_off = True
                            logger.error(f"❌ {refresh_failed} status checks failed in a row — not asking the rest this run "
                                         f"(their earlier status stands). See the screenshot *_click_blocked.png.")
                    skipped += 1
                    continue
                if done.get(ck) and not force:
                    skipped += 1
                    if only:
                        logger.info(f"  check {only} is already on file (force:true re-opens it)")
                        stop = True
                        break
                    continue
                if limit and captured + failed >= limit:
                    stop = True
                    break
                try:
                    _capture_check(page, aws_client, ck, info['href'], info['rows'], claim_idx, known_pdfs,
                                   download_eob=download_eob)
                    captured += 1
                    captured_checks.append(ck)
                    done[ck] = True
                except Exception as e:
                    failed += 1
                    failed_checks.append(ck)
                    logger.error(f"  ❌ Check {ck} failed: {e}")
                    _shot(page, f'{ck}_error')
                logger.info(f"  progress: {captured} captured · {skipped} on file · {failed} failed")
                if only:
                    # The one check asked for has been looked at; no need to
                    # page through the rest of the results.
                    stop = True
                    break
            if stop:
                break

            # Next page of results. After a back the portal may be at the first
            # page again, so keep loading until something unseen appears.
            _back_to_results(page)
            found_new = False
            for _ in range(200):
                if not _show_more(page):
                    break
                pages += 1
                rows, _h, _r = _visible_results(page)
                if any(_check_no(r) and _check_no(r) not in seen for r in rows):
                    found_new = True
                    break
            if not found_new:
                break
        total_pages += pages + 1
        if unread:
            unread_windows.append(w)
        else:
            read_windows += 1

    unread = bool(unread_windows) and not read_windows
    if unread_windows and read_windows:
        logger.error(f"❌ Blue Shield did not answer for {len(unread_windows)} of {len(windows)} month(s): "
                     + ', '.join(f"{a}→{b}" for a, b in unread_windows[:6]) + " — the next run asks them again")
    if unread:
        logger.error("❌ Blue Shield: logged in, but the results list never loaded — no check was read "
                     "or refreshed this run; what is on file stands. Run it again.")
        return {'ok': False, 'reason': 'logged in, but the results list did not load — run it again',
                'captured': 0, 'skipped': 0, 'failed': 0, 'refreshed': 0, 'status_changed': [],
                'checks': 0, 'rows': 0, 'captured_checks': [], 'failed_checks': []}
    logger.info(f"═══ Remittance complete: {captured} captured · {skipped} already on file · {failed} failed "
                f"· {len(seen)} check(s) seen over {total_pages} page(s)"
                + (f" · {refreshed} status(es) asked again, {len(changed)} now cashed or voided" if refresh else '')
                + (f" · {len(stale)} uncashed check(s) not asked again (not listed, or the asking failed)" if refresh and stale else '') + " ═══")
    return {'ok': True, 'captured': captured, 'skipped': skipped, 'failed': failed,
            'refreshed': refreshed, 'status_changed': changed,
            'checks': len(seen), 'rows': rows_seen,
            'captured_checks': captured_checks, 'failed_checks': failed_checks}
