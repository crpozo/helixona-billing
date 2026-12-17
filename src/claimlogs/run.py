"""
The claim-logs reader: eCW's claims and each claim's Billing Logs, kept in
one table for the tabs that need them (docs/b02, sections 2b, 7, 8, 14).

    1. Billing → Claims · Service Dt from 07/01/2025 · All Claims · Balance
       with its operator EMPTY (every claim: 9,928 on 2026-12-16; "> 0.0",
       the screen's own, leaves 2,787 out) · 50 a page, every page.
    2. Each claim that is new, or whose status changed since its logs were
       last read — and, during a full pass, every claim not read since the
       pass began — is opened: Billing Logs → Claim Status, then Claim
       Submission, every page. Closed with the window's ✕ and the claim's
       Cancel.
    3. helixona-claim-ledger: one item per claim (the list's fields, the
       two logs, what they come to), and _run, _summary, _history, _full.

One claim takes about 11 seconds, so 9,928 take about 30 hours: a run opens
at most `max_claims`, and the next run goes on where this one stopped —
what is left is worked out from the table, not from a list kept in memory.

Read-only in eCW. A run never stops for one claim: the error is written
on that claim and the next one is opened. It gives way when eCW sends it
back to the login page three times running.

The journal gets claim numbers, statuses and counts; never a name.
"""
import re
import time
from datetime import datetime

from src.aws.clients import scan_all
from src.denials import ecw as grid
from src.ecw import billing_logs as logs
from src.eob.post import _js
from src.submission import status_rules as rules
from src.utils.logger import get_logger

logger = get_logger(__name__)

LEDGER_TABLE = 'helixona-claim-ledger'
DEFAULT_SINCE = '07/01/2025'
ALL_CLAIMS = 'All Claims'
MAX_CLAIMS = 300          # claims opened in one run, unless the task says otherwise
MAX_LIST_PAGES = 400
KEEP_HISTORY = 60
LOGIN_BOUNCES = 3
RETRIES = 2
LIST_FIELDS = ('patient', 'payer', 'dos', 'status', 'charges', 'paid', 'adjustment', 'balance')
# What the Submission tab reads of a claim: everything but the two logs.
SNAPSHOT_FIELDS = ('claim_id',) + LIST_FIELDS + (
    'list_seen_at', 'logs_read_at', 'list_status_at_read', 'status_complete', 'submission_complete', 'submission_log_found',
    'last_change_at', 'last_change_from', 'last_change_to', 'last_change_user', 'submitted_first_at', 'submitted_last_at',
    'ch_accepted_first_at', 'ch_accepted_last_at', 'submit_cycles', 'sent_source', 'sent_first_at', 'sent_last_at',
    'sent_last_channel', 'sent_last_payer', 'sent_count', 'unparsed', 'unknown_statuses', 'read_error', 'status_rows', 'submission_rows')
KEEP_UNPARSED = 200

BALANCE_OPERATOR_JS = r"""([op]) => {
    // The Balance filter's operator. A search filter, not data. With the
    // operator empty the search takes every claim, whatever its balance.
    const lab = Array.from(document.querySelectorAll('label, span, td, div'))
        .find(el => el.children.length === 0 && /^\s*balance\s*$/i.test(el.textContent || '') && vis(el));
    if (!lab) return {found: false};
    let box = lab.closest('tr, .form-group, .row, div');
    for (let hop = 0; hop < 4 && box; hop++) {
        const sel = Array.from(box.querySelectorAll('select')).find(s => vis(s) && Array.from(s.options).some(o => /^\s*[<>=]+\s*$/.test(o.text)));
        if (sel) {
            const i = Array.from(sel.options).findIndex(o => o.text.trim() === op);
            if (i < 0) return {found: true, set: false, ops: Array.from(sel.options).map(o => o.text.trim())};
            sel.selectedIndex = i;
            for (const ev of ['input', 'change', 'blur']) sel.dispatchEvent(new Event(ev, {bubbles: true}));
            const ng = window.angular && window.angular.element(sel);
            if (ng && ng.scope && ng.scope()) { try { ng.scope().$apply(); } catch (e) {} }
            return {found: true, set: true, op: sel.options[sel.selectedIndex].text.trim()};
        }
        box = box.parentElement;
    }
    return {found: false};
}"""

TOTAL_JS = r"""() => {
    const body = (document.body && document.body.innerText) || '';
    return (body.match(/total\s*counts?\s*:?\s*([\d,]+)/i) || [])[1] || '';
}"""

LOGIN_JS = r"""() => {
    // Is the user or the password box of the login page on the screen —
    // and is the Claims screen or a claim NOT. The app's own page keeps an
    // element with the login page's id somewhere in it.
    const shown = el => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
    const field = [document.querySelector('#doctorID'), document.querySelector('#passwordField')].some(shown);
    const app = !!document.querySelector('input[id^="claimLookupIpt"]') || !!document.querySelector('tr[ng-repeat*="lstClaimReport"]');
    return {field, app};
}"""


def _now():
    return datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')


def claim_numbers(value):
    """["65", "2"] from a list or from "65, 2 4;7"."""
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        parts = re.split(r'[\s,;]+', str(value or ''))
    out = []
    for p in parts:
        p = p.strip()
        if re.fullmatch(r'\d{1,9}', p) and p not in out:
            out.append(p)
    return out


def key_of(claim_id):
    return f'claim#{claim_id}'


# ── The table ──

def ensure_table(aws_client):
    ddb = aws_client.dynamodb
    if LEDGER_TABLE in [t.name for t in ddb.tables.all()]:
        return ddb.Table(LEDGER_TABLE)
    logger.info(f"🆕 creating table {LEDGER_TABLE}")
    t = ddb.create_table(TableName=LEDGER_TABLE,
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


def _update(table, key, fields):
    names = {f'#f{i}': k for i, k in enumerate(fields)}
    table.update_item(Key={'item_id': key},
                      UpdateExpression='SET ' + ', '.join(f'#f{i} = :v{i}' for i in range(len(fields))),
                      ExpressionAttributeNames=names,
                      ExpressionAttributeValues={f':v{i}': v for i, v in enumerate(fields.values())})


def load_snapshots(table):
    """Every claim's snapshot (the logs themselves stay in the table)."""
    names = {f'#p{i}': f for i, f in enumerate(('item_id',) + SNAPSHOT_FIELDS)}
    items = scan_all(table, ProjectionExpression=', '.join(names), ExpressionAttributeNames=names)
    return {str(it['item_id'])[6:]: it for it in items if str(it.get('item_id', '')).startswith('claim#')}


def read_again_from_the_ledger(table, known):
    """Claims stored with a description that could not be cut are read
    again — from what the ledger holds of them, not from eCW — with the
    parser as it now is. Returns how many were set right.

    A claim's digest is worked out when its logs are read; when the parser
    learns a status, the claims read before it did would keep their
    UNPARSED_DESCRIPTION until eCW was opened for them again."""
    fixed = 0
    for cid, old in known.items():
        if not old.get('unparsed'):
            continue
        item = _get(table, key_of(cid))
        if not item.get('status_log'):
            continue
        dg = rules.digest([{'at': e.get('at'), 'user': e.get('user'), 'text': e.get('text')} for e in item.get('status_log') or []],
                          [{'at': e.get('at'), 'user': e.get('user'), 'text': e.get('text')} for e in item.get('submission_log') or []])
        if dg['unparsed'] == list(item.get('unparsed') or []) and dg['last_change_at'] == item.get('last_change_at'):
            continue
        _update(table, key_of(cid), dg)
        old.update({k: v for k, v in dg.items() if k in SNAPSHOT_FIELDS})
        fixed += 1
    return fixed


def what_cannot_be_cut(table, known, fresh=()):
    """Every description that could not be cut and every status name the
    code was never told of, each once with the number of claims it is on,
    to the journal and to the ledger (_unparsed). They are eCW's own status
    lines: names of statuses, nothing of a patient."""
    texts, names = {}, {}
    for old in list(known.values()) + list(fresh):
        for t in old.get('unparsed') or []:
            texts[str(t)] = texts.get(str(t), 0) + 1
        for n in old.get('unknown_statuses') or []:
            names[str(n)] = names.get(str(n), 0) + 1
    order = lambda d: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:KEEP_UNPARSED]
    for text, n in order(texts):
        logger.info(f"  UNPARSED ({n} claim(s)): {text}")
    for name, n in order(names):
        logger.info(f"  UNKNOWN STATUS in a log ({n} claim(s)): {name}")
    _put(table, '_unparsed', {'at': _now(), 'texts': [{'text': t, 'claims': n} for t, n in order(texts)],
                              'statuses': [{'status': s, 'claims': n} for s, n in order(names)]})
    return len(texts), len(names)


# ── What to open ──

def targets(listed, known, full_since=''):
    """The claims to open, in order, with the reason for each.

    new: never read whole. changed: the list's status is not the one the
    logs were read under. retry: read before, and the last try failed. full: a full pass is on and this claim was not read
    since it began. `listed` is the list in eCW's own order."""
    out = []
    for row in listed:
        cid = str(row['claim_id'])
        old = known.get(cid) or {}
        if not old.get('logs_read_at') or old.get('status_complete') is False:
            out.append((cid, 'new'))
        elif old.get('read_error'):
            out.append((cid, 'retry'))          # the last try at it failed
        elif str(old.get('list_status_at_read') or '') != str(row.get('status') or ''):
            out.append((cid, 'changed'))
        elif full_since and str(old.get('logs_read_at')) < full_since:
            out.append((cid, 'full'))
    order = {'changed': 0, 'retry': 1, 'new': 2, 'full': 3}
    out.sort(key=lambda t: order[t[1]])
    return out


def snapshot(row, read, when):
    """One claim's item: the list's fields, its two logs as read, and what
    they come to (src/submission/status_rules.digest)."""
    st = (read or {}).get(logs.CLAIM_STATUS) or {}
    sub = (read or {}).get(logs.CLAIM_SUBMISSION) or {}
    dg = rules.digest(st.get('rows') or [], sub.get('rows') or [])
    item = {'claim_id': str(row.get('claim_id') or ''), **{k: str(row.get(k) or '') for k in LIST_FIELDS},
            'list_seen_at': when, 'logs_read_at': when, 'list_status_at_read': str(row.get('status') or ''),
            'status_complete': bool(st.get('complete')), 'status_rows': len(dg['status_log']),
            'status_total': int(st['total']) if st.get('total') is not None else -1,
            'submission_log_found': bool(sub.get('found')), 'submission_complete': bool(sub.get('complete')) or not sub.get('found'),
            'submission_rows': len(dg['submission_log']), 'read_error': ''}
    item.update(dg)
    return item


# ── eCW ──

def is_login(url, field_shown, app_shown):
    """eCW is at its login page only when the address of the page itself is
    under /login/ (newLogin.jsp, the password step) AND the user or the
    password box is on the screen — never while the Claims screen is.

    The first run on eCW (2026-12-16) took the app for the login page
    right after "Claims screen is up", because an element with the login
    box's id exists in the app; each time cost a full sign-in and a
    captcha, on the eCW user every bot shares."""
    path = str(url or '').split('#', 1)[0].split('?', 1)[0].lower()
    return '/login/' in path and bool(field_shown) and not app_shown


def on_login_page(page):
    try:
        url = page.url or ''
        if '/login/' not in url.split('#', 1)[0].lower():
            return False
        got = page.evaluate(LOGIN_JS) or {}
        return is_login(url, got.get('field'), got.get('app'))
    except Exception:
        return False


def open_list(page, since):
    """The Claims screen set to every claim. False when it did not open."""
    if not grid.open_claims(page):
        return False
    grid.set_dates(page, since)
    if not grid.set_status(page, ALL_CLAIMS):
        return False
    got = page.evaluate(_js(BALANCE_OPERATOR_JS), ['']) or {}
    if not got.get('set'):
        logger.warning(f"  ⚠️ Balance operator not emptied ({got}) — the search may leave claims out")
    grid.set_page_size(page)
    return bool(got.get('set'))


def read_list(page, since):
    """Every claim of the list → (rows, total eCW prints, all balances in)."""
    wide = open_list(page, since)
    if not grid.lookup(page):
        return [], None, wide
    t = str(page.evaluate(TOTAL_JS) or '').replace(',', '')
    total = int(t) if t.isdigit() else None
    rows, _h = grid.read_rows(page)
    out, seen = [], set()

    def take(more):
        for r in more:
            cid = str(r.get('claim_id') or '').strip()
            if re.fullmatch(r'\d{1,9}', cid) and cid not in seen:
                seen.add(cid)
                out.append({**r, 'claim_id': cid})

    take(rows)
    for n in range(2, MAX_LIST_PAGES + 1):
        if total is not None and len(out) >= total:
            break
        if not grid.next_page(page):
            break
        more, _h = grid.read_rows(page)
        for _ in range(6):                 # a page read while it loads is empty: look again
            if more:
                break
            time.sleep(1.0)
            more, _h = grid.read_rows(page)
        if not more:
            logger.warning(f"  ⚠️ list page {n}: no rows — stopping here")
            break
        take(more)
        if n % 20 == 0:
            logger.info(f"  📄 list page {n} · {len(out)} claim(s) so far{f' of {total}' if total else ''}")
    return out, total, wide


def settle(page, close_claim):
    """BEFORE the next claim is opened — never between opening a claim and
    reading it — nothing of the last one may be on the screen: its logs
    window or the claim itself. Cancel closes both; if one is still there
    the Claims screen is opened afresh. True when the screen is clear."""
    for _ in range(3):
        state = logs.windows_open(page)
        if not state['logs'] and not state['claim']:
            return True
        try:
            close_claim(page)
        except Exception:
            pass
        time.sleep(0.7)
    logger.warning(f"     ⚠️ still on the screen after Cancel: {[k for k, v in logs.windows_open(page).items() if v]} — opening the Claims screen afresh")
    try:
        page.keyboard.press('Escape')          # a key, not a button: it saves nothing
        time.sleep(0.5)
        page.evaluate("() => { window.location.hash = '/mobiledoc/jsp/webemr/scheduling/resourceSchedule.jsp'; }")
        time.sleep(1.5)
    except Exception:
        pass
    grid.open_claims(page)
    state = logs.windows_open(page)
    return not state['logs'] and not state['claim']


class NotRead(RuntimeError):
    """The claim's logs were not read whole."""


def whole(read):
    """'' when the two logs were read whole, else why not.

    Claim Status: its radio was there and as many rows were read as the
    window counts — none only when the window says "Total Counts : 0".
    Claim Submission: the same, or the claim has no such Log Type."""
    st = (read or {}).get(logs.CLAIM_STATUS)
    sub = (read or {}).get(logs.CLAIM_SUBMISSION)
    if not st or not st.get('found'):
        return 'the Claim Status log was not reached'
    for name, got in ((logs.CLAIM_STATUS, st), (logs.CLAIM_SUBMISSION, sub or {})):
        if got.get('all_left_out'):
            seen = got.get('seen') or {}
            return (f"{name}: a reading error — all {got.get('other_type')} row(s) on the screen were taken for another Log Type "
                    f"(the row's cell says '{seen.get('type')}', its scope LogType '{seen.get('scope_type')}', LogCategory '{seen.get('category')}')")
    if not st.get('complete'):
        return f"Claim Status: {len(st.get('rows') or [])} row(s) read of {st.get('total') if st.get('total') is not None else 'an unknown number'}"
    if sub is None:
        return 'the Claim Submission log was not reached'
    if sub.get('found') and not sub.get('complete'):
        return f"Claim Submission: {len(sub.get('rows') or [])} row(s) read of {sub.get('total') if sub.get('total') is not None else 'an unknown number'}"
    return ''


def read_one(page, claim_id, open_claim, close_claim):
    """One claim: its row as the lookup lists it, and its two logs. Raises
    when the claim or its logs window does not open."""
    got = open_claim(page, claim_id)
    if not bool(got[0] if isinstance(got, tuple) else got):
        raise RuntimeError('the claim did not open')
    try:
        # The lookup leaves this one claim in the grid behind the window.
        rows, _h = grid.read_rows(page)
        row = next((r for r in rows if str(r.get('claim_id') or '').strip() == str(claim_id)), None)
        read = logs.read_claim_logs(page)
        if read is None:
            raise NotRead('Billing Logs did not open')
        why = whole(read)
        if why:
            # Zero only when eCW says so: a claim read in part is not read.
            raise NotRead(why)
        return row, read
    finally:
        try:
            close_claim(page)
        except Exception:
            pass


def run_claim_logs_sync(aws_client, body, login, get_page, open_claim, close_claim):
    """The task. body: since; claims (only these — a list or "65, 2, 4");
    full (begin a full pass); max_claims (claims opened in this run);
    pause_s (between claims); named_only (refuse to run without
    claims)."""
    since = str(body.get('since') or DEFAULT_SINCE)
    named = claim_numbers(body.get('claims'))
    cap = int(body.get('max_claims') or MAX_CLAIMS)
    pause = float(body.get('pause_s') if body.get('pause_s') is not None else 0.3)
    if body.get('named_only') and not named:
        # The "only these claims" card sent with its box empty must not turn
        # into a run over the whole list.
        logger.error("❌ no claim number was given — nothing was read")
        return {'ok': False, 'reason': 'no claim number was given'}
    table = ensure_table(aws_client)
    started = _now()
    run = {'started_at': started, 'steps': {}, 'order': [], 'mode': 'named' if named else ('full' if body.get('full') else 'incremental')}
    logger.info(f"Claim logs — {run['mode']}; since {since}; at most {cap} claim(s)" + (f"; only {named}" if named else ''))

    def progress(step, text):
        run['steps'][step] = text
        if step not in run['order']:
            run['order'].append(step)
        run['updated_at'] = _now()
        _put(table, '_run', run)
        logger.info(f"▶ {step}: {text}")

    creds = aws_client.get_secret('ecw_credentials')
    page = get_page()
    if not login(page, creds, aws_client):
        progress('ecw', 'login failed')
        return {'ok': False, 'reason': 'eCW login failed'}

    listed_by_id, list_total, list_complete, wide = {}, None, True, True
    full = _get(table, '_full')
    if named:
        if not grid.open_claims(page):
            progress('ecw', 'the Claims screen did not open')
            return {'ok': False, 'reason': 'the Claims screen did not open'}
        todo = [(c, 'named') for c in named]
        progress('list', f"not read: only the {len(named)} claim(s) named")
        known = load_snapshots(table)
        fixed = read_again_from_the_ledger(table, known)
    else:
        progress('list', 'reading every claim of the list…')
        listed, list_total, wide = read_list(page, since)
        list_complete = list_total is not None and len(listed) == list_total
        listed_by_id = {r['claim_id']: r for r in listed}
        known = load_snapshots(table)
        fixed = read_again_from_the_ledger(table, known)
        when = _now()
        wrote = 0
        for r in listed:
            old = known.get(r['claim_id'])
            fields = {k: str(r.get(k) or '') for k in LIST_FIELDS}
            if old is None or any(str(old.get(k) or '') != v for k, v in fields.items()):
                _update(table, key_of(r['claim_id']), {'claim_id': r['claim_id'], **fields, 'list_seen_at': when})
                wrote += 1
        if body.get('full') and not (full.get('started_at') and not full.get('done_at')):
            full = {'started_at': started, 'done_at': ''}
            _put(table, '_full', full)
        full_since = full.get('started_at') if full.get('started_at') and not full.get('done_at') else ''
        todo = targets(listed, known, full_since)
        why = {}
        for _c, reason in todo:
            why[reason] = why.get(reason, 0) + 1
        progress('list', f"{len(listed)} claim(s) read of {list_total if list_total is not None else '?'}"
                         + ('' if list_complete else ' · ⚠️ NOT the whole list')
                         + ('' if wide else ' · ⚠️ Balance filter not lifted')
                         + f" · {wrote} new or changed · to open: {len(todo)} {why or ''}")
    left_after = max(len(todo) - cap, 0)
    todo = todo[:cap]

    if fixed:
        logger.info(f"  {fixed} claim(s) read before were set right from the ledger with the parser as it now is")
    done, errors, bounces, seconds = 0, 0, 0, []
    read_now = {}
    stopped = ''
    for i, (cid, reason) in enumerate(todo, 1):
        t0 = time.time()
        item, err = None, ''
        signed_in_again = False
        for attempt in range(1 + RETRIES):
            try:
                # Before a claim is opened, and only then: the last one closed.
                settle(page, close_claim)
                if on_login_page(page):
                    signed_in_again = True
                    bounces += 1
                    if bounces >= LOGIN_BOUNCES:
                        stopped = f'eCW sent the run back to the login page {bounces} times running'
                        break
                    logger.info("  🔑 eCW is at the login page — signing in again")
                    if not login(page, creds, aws_client) or not grid.open_claims(page):
                        raise RuntimeError('could not sign in again')
                row, read = read_one(page, cid, open_claim, close_claim)
                if not signed_in_again:
                    # Only a claim read without having to sign in again says
                    # the session holds: signing in over and over, each time
                    # with success, is eCW putting this session out.
                    bounces = 0
                row = row or listed_by_id.get(cid) or {'claim_id': cid}
                item = snapshot({**(listed_by_id.get(cid) or {}), **{k: v for k, v in row.items() if v}, 'claim_id': cid}, read, _now())
                err = ''
                break
            except Exception as e:
                err = str(e)[:200]
                logger.warning(f"  ⚠️ claim {cid} (try {attempt + 1}/{1 + RETRIES}): {err}")
                time.sleep(1.5 * (attempt + 1))
        if stopped:
            break
        try:
            if item is not None:
                _put(table, key_of(cid), item)
                read_now[cid] = item
                done += 1
                logger.info(f"  ✓ claim {cid} ({reason}): {item['status_rows']} status row(s)"
                            f"{'' if item['status_complete'] else ' — NOT all of them'}, {item['submission_rows']} submission row(s)"
                            f"{'' if item['submission_log_found'] else ' (no Claim Submission log)'} · {item.get('last_change_to') or 'no status log'}")
            else:
                # Not read: what the ledger held of this claim stays as it
                # was — only the error is written — and the claim is still
                # "to open" for the next run.
                errors += 1
                _update(table, key_of(cid), {'claim_id': cid, 'read_error': err or 'not read', 'read_error_at': _now()})
                logger.error(f"  ✗ claim {cid} ({reason}): NOT read — {err or 'not read'}")
        except Exception as e:
            errors += 1
            logger.error(f"  ❌ claim {cid}: could not be stored: {str(e)[:160]}")
        seconds.append(time.time() - t0)
        if i % 10 == 0 or i == len(todo):
            avg = sum(seconds) / len(seconds)
            progress('claims', f"{i}/{len(todo)} · read {done} · errors {errors} · {avg:.1f} s a claim")
        time.sleep(pause)

    try:
        settle(page, close_claim)
    except Exception:
        pass
    left = left_after + (len(todo) - done - errors if stopped else 0)
    if stopped:
        errors += 1           # the run itself did not end well
    if not named and full.get('started_at') and not full.get('done_at') and not left and not stopped and list_complete:
        full['done_at'] = _now()
        _put(table, '_full', full)
    avg = round(sum(seconds) / len(seconds), 1) if seconds else 0
    try:
        n_texts, n_names = what_cannot_be_cut(table, {**known, **read_now})
        if n_texts or n_names:
            progress('parser', f"{n_texts} description(s) could not be cut · {n_names} status name(s) not known — each is in the log, once")
    except Exception as e:
        logger.warning(f"  ⚠️ the list of descriptions not cut was not written: {str(e)[:120]}")
    result = {'run_at': started, 'finished_at': _now(), 'mode': run['mode'], 'list_total': list_total if list_total is not None else -1,
              'list_read': len(listed_by_id), 'list_complete': bool(list_complete), 'all_balances': bool(wide),
              'opened': done, 'errors': errors, 'left': left, 'seconds_per_claim': str(avg), 'stopped': stopped,
              'full_pass': 'on' if (full.get('started_at') and not full.get('done_at')) else ('done ' + full['done_at'] if full.get('done_at') else '')}
    if not named:
        _put(table, '_summary', result)
    hist = (_get(table, '_history').get('runs') or [])
    _put(table, '_history', {'runs': ([result] + list(hist))[:KEEP_HISTORY]})
    if stopped:
        progress('stopped', stopped + f' — {left} claim(s) left for the next run')
        logger.error(f"❌ {stopped}")
    progress('done', f"read {done} claim(s) whole · errors {errors} · {left} left for the next run"
                     + ('' if list_complete or named else ' · the list was not read whole'))
    return {'ok': not stopped and not errors, **result}
