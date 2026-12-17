"""Remittance — which checks are posted, which are not, and which we hold.

The operator's procedure (2026-09-16):

    1. SharePoint, Shared Documents / Insurance Checks: every file is the
       image of a check. Read its number and amount.
    2. Blue Shield: the check's Check/EFT status — Check Cashed or not.
       With blue_shield:true this run walks the portal itself (src/eob/
       capture.py); otherwise it takes what earlier captures stored in
       helixona-eobs.
    3. Every check we hold no copy of is flagged.
    4. eCW, Billing → Payments, the check number: on file means posted
       (or entered and left unposted).

Friday, Vignesh's team finishes entering the payments; the run after that
is the one that says what is left.

Two shapes of run. A full run reconciles every check known to the three
sources. A targeted run — limit_checks / check_eft, the "test of 1" — takes
one (or a few) check(s) from Blue Shield and compares just those: the
copies named after them are read first, eCW is asked for each by Check #,
and only their rows are written. Either way the dashboard's tiles are
recomputed over the whole table, so they agree with the rows under them.

Every file read is stored under its check number in helixona-checks, so
the next run only reads new files (by name + etag). The `_run` item is the
live trace of the current run — step by step, for the dashboard — and
`_summary` the counts. Nothing here writes to SharePoint, Blue Shield or
eCW.
"""
import os
import re
import tempfile
from datetime import datetime

from src.aws.clients import scan_all
from src.checks.ecw_payments import find_payments, list_payments, spellings_of
from src.checks.ecw_era import list_unposted
from src.checks.tracker import read_tracker, since_filter
from src.checks.read_check import read_check
from src.checks.reconcile import norm_check, reconcile, summarize
from src.checks import sharepoint as sp
from src.checks import sharepoint_browser as spb
from src.utils.logger import get_logger

logger = get_logger(__name__)

CHECKS_TABLE = 'helixona-checks'
EOB_TABLE = 'helixona-eobs'
DEFAULT_SINCE = '07/01/2025'
SNAPSHOT_KEY = '_ecw_payments'
SUMMARY_KEY = '_summary'
RUN_KEY = '_run'


def _now():
    return datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')


def ensure_table(aws_client):
    """helixona-checks, created on first use (setup_dynamodb.py is not
    deployed to the host)."""
    ddb = aws_client.dynamodb
    names = [t.name for t in ddb.tables.all()]
    if CHECKS_TABLE in names:
        return ddb.Table(CHECKS_TABLE)
    logger.info(f"🆕 creating table {CHECKS_TABLE}")
    t = ddb.create_table(TableName=CHECKS_TABLE,
                         KeySchema=[{'AttributeName': 'check_number', 'KeyType': 'HASH'}],
                         AttributeDefinitions=[{'AttributeName': 'check_number', 'AttributeType': 'S'}],
                         BillingMode='PAY_PER_REQUEST')
    t.wait_until_exists()
    return t


# ------------------------------------------------------------- the copies
def _sources(aws_client, body, get_page=None):
    """(files, download, source). SharePoint through Graph when the secret
    carries an app registration; else SharePoint through the bot's browser
    (a Helixona account signed in once on the live screen); the S3 inbox
    with source:'s3' or when there is no browser. `download(item, dest) -> path`."""
    bucket = os.environ.get('S3_BUCKET_NAME', '')
    source = body.get('source', 'auto')
    if source in ('auto', 'sharepoint'):
        # Quietly: the app-registration secret is optional (the browser
        # session is the usual way in), so its absence is not an error.
        try:
            raw = aws_client.secrets.get_secret_value(SecretId='prod/helixona/sharepoint_credentials').get('SecretString')
            import json
            creds = json.loads(raw) if raw else {}
        except Exception:
            creds = {}
        if creds.get('client_id'):
            token = sp.graph_token(creds)
            return sp.list_check_files(token, creds), (lambda it, d: sp.download(it, d)), 'sharepoint'
        if get_page is not None:
            page = get_page()
            # sharepoint_wait: how long a person has to finish Microsoft's sign-in
            # on the live screen (the one-time sign-in card gives ten minutes).
            wait = max(60, min(900, int(body.get('sharepoint_wait') or 240)))
            site, folder = spb.open_folder(page, link=body.get('share_link') or creds.get('share_link'), creds=creds,
                                           wait_for_person=wait)
            skip = tuple(body.get('skip_folders') or spb.SKIP_FOLDERS)
            return (spb.list_folder(page, site, folder, skip=skip),
                    (lambda it, d: spb.download(page, it, d)), 'sharepoint')
        if source == 'sharepoint':
            raise RuntimeError('SharePoint needs the browser or an app registration — see src/checks/sharepoint_browser.py')
        logger.info("  (no browser for SharePoint — reading the S3 inbox instead)")
    from src.config import settings
    bucket = bucket or settings.s3_bucket_name
    return (sp.list_s3_inbox(aws_client, bucket),
            (lambda it, d: sp.download_s3(aws_client, bucket, it, d)), 's3_inbox')


def _named_after(path, numbers):
    """A file whose name carries one of the check numbers (a scan is often
    saved as 'Check 30912971.pdf')."""
    digits = re.sub(r'\D', '', os.path.basename(str(path)))
    return any(n and n in digits for n in numbers)


def _zeros_in_name(path, key):
    """The number as the file name spells it, when it is the key with
    leading zeros ('Check 0231282015.pdf' for key 231282015) — the files
    read before copy_check_raw was kept still tell how the check is printed."""
    digits = re.sub(r'\D', '', os.path.basename(str(path or '')))
    if key and digits.endswith(key) and set(digits[:-len(key)]) <= {'0'} and len(digits) > len(key):
        return digits
    return ''


MAX_READ_ATTEMPTS = 2   # a file that gave no check twice is a letter or an EOB page, not a check


def _where(f):
    """The fields that say where a file is — all that changes when the team
    moves a scan to another folder."""
    path = f['path']
    return {'copy_file': path,
            'copy_folder': path.rsplit('/', 1)[0] if '/' in path else '',
            'copy_status': ('posted' if path.lower().startswith('posted')
                            else 'unposted' if path.lower().startswith('unposted') else ''),
            'copy_etag': f.get('etag') or '', 'copy_url': f.get('web_url', ''),
            'copy_file_id': str(f.get('id') or ''), 'copy_size': int(f.get('size') or 0)}


def _move_rows(table, rows, old_path, f):
    """A scan the team moved (same SharePoint id, same size): its rows follow
    it to the new folder. Nothing is downloaded and no model is asked — the
    image is the one already read. Returns the rows' new keys."""
    where = _where(f)
    keys = []
    for it in rows:
        key = str(it.get('check_number'))
        if key.startswith(('deposit:', 'unreadable:')):
            # The key carries the path: the row is written under the new one.
            new_key = key.split(':', 1)[0] + ':' + f['path']
            item = {k: v for k, v in it.items() if k != 'check_number'}
            item.update(where)
            _write_item(table, new_key, item)
            if hasattr(table, 'delete_item') and new_key != key:
                table.delete_item(Key={'check_number': key})
            keys.append(new_key)
        else:
            item = dict(where)
            if it.get('deposit_file'):
                item['deposit_file'] = f['path']
            _write_item(table, key, item)
            keys.append(key)
    return keys


def _write_item(table, key, item):
    table.update_item(
        Key={'check_number': key},
        UpdateExpression='SET ' + ', '.join(f'#{k} = :{k}' for k in item),
        ExpressionAttributeNames={f'#{k}': k for k in item},
        ExpressionAttributeValues={f':{k}': v for k, v in item.items()})


def _file_item(f, source, got, prev_attempts):
    """What every row read from a file carries: where the file is, how it
    was read, the team's folder."""
    return {
        'copy_file': f['path'],
        # Where the department filed it — 'Posted Checks/2026/07-2026'
        # — the team's own word on the check, shown on the dashboard.
        'copy_folder': f['path'].rsplit('/', 1)[0] if '/' in f['path'] else '',
        'copy_status': ('posted' if f['path'].lower().startswith('posted')
                        else 'unposted' if f['path'].lower().startswith('unposted') else ''),
        'copy_etag': f.get('etag') or '',
        # SharePoint's own id for the file and its size: a scan moved from
        # Unposted Checks to Posted Checks keeps both, and is not read again.
        'copy_file_id': str(f.get('id') or ''),
        'copy_size': int(f.get('size') or 0),
        'copy_url': f.get('web_url', ''),
        'copy_source': source,
        'copy_read_by': got.get('read_by', ''),
        'copy_pages': int(got.get('pages') or 1),
        # Since 2026-09-23 every page of a file is looked at; rows without
        # this are from the reader that stopped at the first check.
        'copy_read_mode': 'all_pages',
        'copy_attempts': prev_attempts + 1,
        'copy_read_at': _now(),
    }


def read_new_copies(aws_client, table, body, prefer=(), get_page=None):
    """Read every check image not yet on file. Returns (read, skipped, failed).

    `prefer`: check numbers this run is about — files named after them are
    read first, so a capped test run reaches them before anything else.
    A file that gave no check is tried again once (the model may have been
    down), then left alone unless it changes; a targeted run never re-tries.

    A file may hold many checks — a bank deposit (slip + the checks, one
    per page) or a batch scanned together with no slip (2026-09-23: 25 EOBs
    with their checks in one 100-page PDF): it is stored as a
    'deposit:<file>' row with the total (deposit_slip says which), and each
    check in it as its own row carrying deposit_file — each is compared with
    Blue Shield and looked up in eCW on its own. A multi-page PDF read
    before every page was looked at (no copy_read_mode on its rows) is read
    once more, page by page."""
    files, download, source = _sources(aws_client, body, get_page)
    limit = int(body.get('limit_files') or 0)
    want = {norm_check(p) for p in prefer if norm_check(p)}
    targeted = bool(want)
    if want:
        files = sorted(files, key=lambda f: 0 if _named_after(f['path'], want) else 1)
    # Files already looked at, by name + etag: the ones that read (skip while
    # unchanged) and the ones that did not (skip after MAX_READ_ATTEMPTS, or
    # always on a targeted run). by_path: every row a file produced.
    known, tried, by_path, paged, whole = {}, {}, {}, {}, set()
    known_at, items_at, by_id, no_id = {}, {}, {}, set()
    for it in scan_all(table):
        path = str(it.get('copy_file') or '')
        if not path:
            continue
        by_path.setdefault(path, []).append(str(it.get('check_number')))
        items_at.setdefault(path, []).append(it)
        if it.get('copy_file_id'):
            by_id[str(it['copy_file_id'])] = (path, int(it.get('copy_size') or 0))
        else:
            no_id.add(path)
        if it.get('copy_pages'):
            paged[path] = int(it.get('copy_pages'))
        # Every page of the file was looked at: a deposit's rows always were;
        # a check's row says so since 2026-09-23.
        if it.get('kind') == 'deposit' or it.get('deposit_file') or it.get('copy_read_mode') == 'all_pages':
            whole.add(path)
        if it.get('has_copy') or it.get('kind') == 'deposit':
            # Two rows may name one file (it changed and read differently):
            # the latest reading says which version is on file. Whichever
            # row the scan returned last used to decide, and a file could
            # look changed, and be read again, on every run.
            stamp = str(it.get('copy_read_at') or '')
            if path not in known or stamp >= known_at.get(path, ''):
                known[path], known_at[path] = str(it.get('copy_etag') or ''), stamp
        else:
            tried[path] = (str(it.get('copy_etag') or ''), int(it.get('copy_attempts') or 1))
    read = skipped = failed = deposits = relooked = moved = 0
    api_errors = 0
    listed = {f['path'] for f in files}
    logger.info(f"📁 {len(files)} file(s) in {source}" + (f", {len(known)} already read" if known else '')
                + (f", {len(tried)} gave no check before" if tried else ''))
    with tempfile.TemporaryDirectory() as tmp:
        for f in files:
            if limit and read + failed >= limit:
                break
            etag = f.get('etag') or ''
            # Moved by the team — Unposted Checks → Posted Checks/<year>/<month>:
            # the same file under a new path. Its rows follow it; it is not
            # read again (a 100-page batch was a hundred model calls per move).
            fid, size = str(f.get('id') or ''), int(f.get('size') or 0)
            if fid and size and f['path'] not in by_path and fid in by_id:
                old_path, old_size = by_id[fid]
                if old_path != f['path'] and old_path not in listed and old_size == size:
                    keys = _move_rows(table, items_at.get(old_path, []), old_path, f)
                    by_path[f['path']] = keys
                    by_path.pop(old_path, None)
                    by_id[fid] = (f['path'], size)
                    moved += 1
                    skipped += 1
                    logger.info(f"  📦 {old_path} → {f['path']}: moved, not read again ({len(keys)} row(s))")
                    continue
            prev = tried.get(f['path'])
            seen_before = (f['path'] in known and known[f['path']] == etag) or (prev and prev[0] == etag)
            # A multi-page PDF read before every page was looked at: count
            # its pages once if never counted (a download, no model); two or
            # more and it is read again, page by page.
            is_pdf = f['path'].lower().endswith('.pdf')
            relook = (seen_before and not targeted and is_pdf
                      and (f['path'] not in paged or (paged[f['path']] >= 2 and f['path'] not in whole)))
            if relook:
                n = paged.get(f['path'])
                if n is None:
                    try:
                        from src.checks.read_check import pdf_page_count
                        n = pdf_page_count(download(f, tmp))
                    except Exception as e:
                        logger.warning(f"  ⚠️ {f['path']}: could not be downloaded again: {str(e)[:120]}")
                        n = 1
                    for key in by_path.get(f['path'], []):
                        table.update_item(Key={'check_number': key}, UpdateExpression='SET copy_pages = :n',
                                          ExpressionAttributeValues={':n': int(n)})
                    paged[f['path']] = n
                if n < 2:
                    skipped += 1
                    continue
                relooked += 1
                logger.info(f"  📄 {f['path']}: {n} pages, not every page read before — read again page by page")
            elif f['path'] in known and known[f['path']] == etag:
                # Rows read before the id was kept learn it now, so the
                # file's next move is recognised.
                if fid and f['path'] in no_id:
                    for key in by_path.get(f['path'], []):
                        _write_item(table, key, {'copy_file_id': fid, 'copy_size': size})
                    no_id.discard(f['path'])
                skipped += 1
                continue
            elif prev and prev[0] == etag and (targeted or prev[1] >= MAX_READ_ATTEMPTS):
                skipped += 1
                continue
            try:
                path = download(f, tmp)
                got = read_check(aws_client, path)
            except Exception as e:
                got = {'check_number': '', 'amount': '', 'problem': f'download or read failed: {str(e)[:160]}'}
            if got.get('error_kind') == 'api':
                # Not the file's fault: nothing is written for it, so it is
                # read on the next run as if never seen. Three in a row and
                # the reading stops — the account needs a person, not retries.
                api_errors += 1
                if api_errors >= 3:
                    raise RuntimeError(f"the Anthropic API refused three files in a row — stopping the image reading. "
                                       f"{got.get('problem', '')}")
                continue
            api_errors = 0
            prev_attempts = prev[1] if prev and prev[0] == etag else 0
            base = _file_item(f, source, got, prev_attempts)
            if got.get('kind') == 'deposit':
                # The deposit (or slipless batch) and each check in it. Rows
                # the file produced under the one-check reading go, unless
                # they are its checks.
                members = [c for c in got.get('checks', []) if norm_check(c.get('check_number'))]
                keys = {norm_check(c['check_number']) for c in members}
                dep_key = f"deposit:{f['path']}"
                slip = bool(got.get('slip', True))
                _write_item(table, dep_key, {**base, 'kind': 'deposit', 'has_copy': False, 'deposit_slip': slip,
                                             'deposit_date': got.get('deposit_date', ''), 'deposit_total': got.get('deposit_total', ''),
                                             'deposit_count': len(members), 'deposit_checks': sorted(keys),
                                             'copy_confidence': got.get('confidence', ''), 'copy_problem': got.get('problem', '')})
                for c in members:
                    _write_item(table, norm_check(c['check_number']), {
                        **base, 'kind': 'check', 'has_copy': True,
                        'copy_check_raw': re.sub(r'\D', '', str(c.get('check_number') or '')),
                        'copy_amount': c.get('amount', ''), 'copy_date': c.get('check_date', '') or got.get('deposit_date', ''),
                        'copy_payer': c.get('payer', ''), 'copy_claim': c.get('claim_number', ''),
                        'copy_page': int(c.get('page') or 1), 'copy_from_slip': bool(c.get('from_slip')),
                        'copy_slip_wrote': str(c.get('slip_wrote') or ''),
                        'deposit_file': f['path'], 'deposit_slip': slip, 'deposit_total': got.get('deposit_total', ''),
                        'deposit_date': got.get('deposit_date', ''),
                        'copy_confidence': got.get('confidence', ''), 'copy_problem': ''})
                for old in by_path.get(f['path'], []):
                    if old != dep_key and norm_check(old) not in keys and hasattr(table, 'delete_item'):
                        table.delete_item(Key={'check_number': old})
                        logger.info(f"  🗑 {old}: was the one-check reading of this deposit — removed")
                deposits += 1
                read += len(members)
                logger.info(f"  {'🏦' if slip else '📎'} {f['path']}: {'deposit' if slip else 'batch (no slip)'} of {len(members)} check(s)"
                            f" · ${got.get('deposit_total') or '?'} · "
                            + ', '.join(c['check_number'] for c in members[:8]) + (' …' if len(members) > 8 else ''))
                continue
            key = norm_check(got.get('check_number')) or f"unreadable:{f['path']}"
            item = {
                **base,
                'kind': 'check',
                'has_copy': bool(norm_check(got.get('check_number'))),
                # As printed on the check, leading zeros included — the way
                # the team types it into eCW (0231282015). The key is the
                # bare number so the three systems meet on it.
                'copy_check_raw': re.sub(r'\D', '', str(got.get('check_number') or '')),
                'copy_amount': got.get('amount', ''),
                'copy_date': got.get('check_date', ''),
                'copy_payer': got.get('payer', ''),
                'copy_claim': got.get('claim_number', ''),
                'copy_page': int(got.get('page') or 0),
                'copy_confidence': got.get('confidence', ''),
                'copy_problem': got.get('problem', ''),
            }
            _write_item(table, key, item)
            # Whatever this file gave on an earlier reading — another number
            # (a digit misread then, or the file replaced), an "unreadable"
            # row — is not what the file says now.
            for old in by_path.get(f['path'], []):
                if old != key and hasattr(table, 'delete_item'):
                    table.delete_item(Key={'check_number': old})
                    logger.info(f"  🗑 {old}: an earlier reading of {f['path']} — removed")
            by_path[f['path']] = [key]
            if item['has_copy']:
                read += 1
                logger.info(f"  🖼 {f['path']}: check {key} ${item['copy_amount'] or '?'} ({item['copy_read_by']})")
            else:
                failed += 1
                logger.warning(f"  ⚠️ {f['path']}: {item['copy_problem']}")
    logger.info(f"📁 copies: {read} read · {skipped} already on file · {failed} unreadable ({source})"
                + (f" · {deposits} file(s) holding several checks" if deposits else '')
                + (f" · {relooked} PDF(s) read again page by page" if relooked else '')
                + (f" · {moved} moved by the team, not read again" if moved else ''))
    return read, skipped, failed


# ------------------------------------------------------------ blue shield
def collect_blue_shield(page, aws_client, body, since, limit_checks, only):
    """Walk the portal for this run's checks (src/eob/capture.py, check
    data only). Returns the check numbers captured. A named check is
    re-opened even when it is on file — the point is its status today; an
    unnamed test of 1 takes the next check not yet on file, so each test
    tries a different one."""
    from src.eob.capture import run_eob_capture
    got = run_eob_capture(page, aws_client, {
        'since': since, 'limit_checks': limit_checks, 'check_eft': only,
        'force': bool(body.get('force', bool(only))),
        # B10: the EOB report is saved when the run asks for it (download_eob),
        # and asked again for the deposited checks that have none (eob_for).
        'download_eob': bool(body.get('download_eob')), 'eob_for': list(body.get('eob_for') or []),
        'include_zero': bool(body.get('include_zero')), **({'refresh': body['refresh']} if 'refresh' in body else {})}) or {}
    if not got.get('ok'):
        logger.error(f"❌ Blue Shield: {got.get('reason') or 'the portal could not be walked'}")
    return [norm_check(c) for c in got.get('captured_checks', []) if norm_check(c)]


# ------------------------------------------------------------------- run
def run_check_reconcile(aws_client, body, login, get_page):
    """`get_page()` opens the (one, shared) browser on demand; `login` is the
    shared eCW login from src.main.

    body: since · copies · ecw · limit_files · source · blue_shield ·
    limit_checks · check_eft · force. blue_shield:true with limit_checks:1
    is the test of 1: one check from the portal, compared with the copies
    and with eCW, its row on the dashboard.
    """
    since = str(body.get('since') or DEFAULT_SINCE)

    do_copies = body.get('copies', True)
    do_ecw = body.get('ecw', True)
    # Billing → ERA, Posting Status UnPosted: the 835s eCW holds that nobody
    # posted. Forty pages, so a targeted run skips it unless asked.
    do_era = bool(body.get('era', do_ecw and not (body.get('check_eft') or body.get('limit_checks'))))
    # The team's Insurance Check Tracker: one small file, no model, so it is
    # read on every run that reads the copies.
    do_tracker = bool(body.get('tracker', body.get('copies', True)))
    blue_shield = bool(body.get('blue_shield'))
    limit_checks = int(body.get('limit_checks') or 0)
    only = norm_check(body.get('check_eft'))
    logger.info(f"Remittance — check reconciliation: since={since} blue_shield={blue_shield} "
                f"limit_checks={limit_checks or 'none'} check_eft={only or 'any'} copies={do_copies} tracker={do_tracker} "
                f"ecw={do_ecw}{' (pending only)' if body.get('ecw_pending') else ''} era={do_era}")
    table = ensure_table(aws_client)

    run = {'mode': 'full', 'since': since, 'started_at': _now(), 'targets': [], 'steps': {}, 'order': []}

    def progress(step, text):
        """The live trace the dashboard shows while the run is going."""
        if step not in run['order']:
            run['order'].append(step)
        run['steps'][step] = text
        run['updated_at'] = _now()
        try:
            table.put_item(Item={'check_number': RUN_KEY, **run})
        except Exception as e:
            logger.warning(f"  (run trace not written: {e})")

    # 1. Blue Shield — this run's checks.
    targets = set()
    if blue_shield:
        progress('blue_shield', 'walking the portal…')
        if body.get('download_eob') and 'eob_for' not in body:
            # B10: the deposited checks whose EOB file is not saved get it now.
            try:
                from src.eob.ready import eob_wanted, load_policy, ready_queue
                body = {**body, 'eob_for': eob_wanted(ready_queue(scan_all(aws_client.dynamodb.Table(EOB_TABLE)),
                                                                   scan_all(table), load_policy()))}
                if body['eob_for']:
                    logger.info(f"📥 {len(body['eob_for'])} deposited check(s) have no EOB file — asked again from the portal")
            except Exception as e:
                logger.warning(f"  (EOBs to download again not worked out: {str(e)[:100]})")
        try:
            caught = collect_blue_shield(get_page(), aws_client, body, since, limit_checks, only)
        except Exception as e:
            logger.error(f"❌ Blue Shield step failed: {e}")
            caught = []
        if limit_checks or only:
            targets = set(caught) or ({only} if only else set())
            if not caught and not only:
                progress('blue_shield', 'no check captured — nothing to compare')
                progress('done', 'stopped')
                return {'ok': False, 'reason': 'no check captured'}
        progress('blue_shield', f"{len(caught)} check(s) collected"
                 + (f": {', '.join(caught)}" if caught and len(caught) <= 6 else ''))
    elif only:
        targets = {only}
    run['mode'] = 'test of 1' if len(targets) == 1 else ('targeted' if targets else 'full')
    run['targets'] = sorted(targets)
    if targets:
        logger.info(f"🎯 {run['mode']}: {', '.join(run['targets'])}")

    # 2. The copies. A targeted run whose checks already have a copy on
    # file has nothing to read: the folder is not walked again.
    on_file = {}
    if targets:
        for it in scan_all(table, ProjectionExpression='check_number, has_copy, copy_file'):
            if it.get('has_copy') and norm_check(it.get('check_number')) in targets:
                on_file[norm_check(it.get('check_number'))] = str(it.get('copy_file') or '')
    if do_copies and targets and set(on_file) >= targets:
        for ck, path in on_file.items():
            logger.info(f"📁 copy of {ck} already on file: {path}")
        progress('copies', 'already on file: ' + ' · '.join(f"{ck} → {path.rsplit('/', 1)[0]}" for ck, path in on_file.items()))
    elif do_copies:
        progress('copies', 'reading the check images…')
        try:
            read, skipped, failed = read_new_copies(aws_client, table, body, prefer=targets, get_page=get_page)
            progress('copies', f"{read} read · {skipped} on file · {failed} unreadable")
        except Exception as e:
            logger.error(f"❌ check images could not be read: {e}")
            progress('copies', f"not read: {str(e)[:120]}")
    else:
        progress('copies', 'skipped (copies:false)')

    # payee_name, paid_to_member and the claims' member names decide who
    # has Blue Shield's money (bs_bucket); left out of this projection, every
    # payee read as blank (2026-09-28: 0 "cashed by patient", 32 "not on file").
    checks = scan_all(aws_client.dynamodb.Table(EOB_TABLE),
                       ProjectionExpression='check_eft, check_amount, check_status, check_date, cashed_date, '
                                            'payee_name, paid_to_member, claims')
    if targets:
        checks = [q for q in checks if norm_check(q.get('check_eft')) in targets]
    logger.info(f"🧾 Blue Shield: {len(checks)} check(s)" + ('' if blue_shield else ' on file from earlier captures'))
    if not blue_shield:
        progress('blue_shield', f"{len(checks)} check(s) on file from earlier captures")

    # 2b. The team's tracker — the checks Helixona logged as received. Read
    # fresh each run (the team edits it); when it cannot be read, what an
    # earlier run found stands.
    tracker_rows, tracker_read = [], False
    if do_tracker:
        progress('tracker', 'reading the Insurance Check Tracker…')
        try:
            with tempfile.TemporaryDirectory() as tdir:
                tracker_rows = read_tracker(get_page(), tdir, link=body.get('tracker_link'),
                                            folder=body.get('tracker_folder'), local=body.get('tracker_file'))
            tracker_read = True
            logged = len(tracker_rows)
            tracker_rows = since_filter(tracker_rows, since)
            progress('tracker', f"{len(tracker_rows)} check(s) logged as received since {since}"
                                + (f" ({logged - len(tracker_rows)} older left out)" if logged > len(tracker_rows) else ''))
        except Exception as e:
            logger.error(f"❌ the tracker could not be read: {e}")
            progress('tracker', f"not read — the earlier answer stands ({str(e)[:80]})")
    if not tracker_read:
        tracker_rows = [{'check_no': norm_check(it.get('check_number')), 'amount': it.get('tracker_amount', ''),
                         'received': it.get('tracker_received', ''), 'deposit_date': it.get('tracker_deposit', ''),
                         'payer': it.get('tracker_payer', ''), 'posted': it.get('tracker_posted', ''),
                         'sheet': it.get('tracker_sheet', '')}
                        for it in scan_all(table) if it.get('in_tracker')]
        if tracker_rows and do_tracker:
            logger.info(f"🗂️ tracker: {len(tracker_rows)} check(s) kept from an earlier run")
    if targets:
        tracker_rows = [t for t in tracker_rows if norm_check(t.get('check_no')) in targets]

    # 3. eCW — one lookup per check, the operator's own step (2026-09-18):
    # Check # = the number, Rcvd Pmt Dts from `since` to today, Lookup. The
    # full Payments list is thousands of card payments and pages; a lookup
    # is one row. Checks already posted are settled and not asked again;
    # their stored answer is reused. Any other answer eCW gave on an earlier
    # run (unposted, not in eCW) is kept when this run's lookup fails or
    # never happens — a failed lookup is not a new answer.
    copies = [it for it in scan_all(table) if it.get('has_copy')
              and (not targets or norm_check(it.get('check_number')) in targets)]
    known = {norm_check(it.get('check_number')): it for it in scan_all(table)
             if it.get('verdict') in ('posted', 'unposted', 'unposted negative', 'not in eCW')}
    settled = {ck: it for ck, it in known.items() if it.get('in_ecw') and it.get('verdict') == 'posted'}
    to_check = targets or ({norm_check(q.get('check_eft')) for q in checks} | {norm_check(c.get('check_number')) for c in copies}
                           | {norm_check(t.get('check_no')) for t in tracker_rows}
                           # The checks of the 835s eCW holds unposted (as the last run
                           # read them): each is looked up in Payments too, so an 835
                           # whose payment is already in eCW is told from one without.
                           | {norm_check(it.get('check_number')) for it in scan_all(table) if it.get('in_era')})
    to_check = {k for k in to_check if k}
    payments, checked = [], set()
    ecw_in = False   # signed in to eCW this run

    def keep_earlier(ck):
        it = known[ck]
        if it.get('in_ecw'):
            payments.append({'check_no': ck, 'amount': it.get('ecw_amount', ''), 'posted': it.get('ecw_posted', ''),
                             'unposted': it.get('ecw_unposted', ''), 'payment_id': it.get('ecw_payment_id', '')})
        checked.add(ck)

    for ck in sorted(to_check & set(settled)):
        if not targets:   # a targeted run asks again; a full run trusts the settled answer
            keep_earlier(ck)
    ask = sorted(to_check - checked)
    # ecw_pending:true — only the checks eCW has never answered for; every
    # earlier answer (posted, unposted, not in eCW) stands. The 254 checks
    # the batch scans and the 835s brought in (2026-09-25) get looked up
    # without the thousand lookups a full pass would repeat.
    if body.get('ecw_pending'):
        ask = [ck for ck in ask if ck not in known]
        logger.info(f"🔎 eCW: only the {len(ask)} check(s) never looked up (ecw_pending)")
    # Every way the number is written across the sources — the copy as
    # printed (zeros kept), the file name, Blue Shield — so eCW, which
    # matches Check # exactly, is asked the way the team typed it.
    forms = {}
    for c in copies:
        ck = norm_check(c.get('check_number'))
        forms.setdefault(ck, []).extend([c.get('copy_check_raw') or '', _zeros_in_name(c.get('copy_file'), ck)])
    for q in checks:
        forms.setdefault(norm_check(q.get('check_eft')), []).append(str(q.get('check_eft') or ''))
    spellings = {ck: spellings_of(*[f for f in fs if f], ck) for ck, fs in forms.items() if ck}
    if do_ecw and ask:
        progress('ecw', f"looking up {len(ask)} check(s)" + (f" ({len(checked)} already posted, kept)" if checked else '') + '…')
        page = get_page()
        creds = aws_client.get_secret('ecw_credentials')
        if login(page, creds, aws_client):
            ecw_in = True
            failures, first = 0, True
            for i, ck in enumerate(ask, 1):
                got = find_payments(page, ck, since, navigate=first, shot=bool(targets), spellings=spellings.get(ck))
                first = False
                if got is None:
                    failures += 1
                    if failures >= 3:
                        logger.error("❌ eCW: the Payments screen could not be read three times in a row — stopping the lookups")
                        break
                    first = True   # re-open the screen and try the next one
                    continue
                failures = 0
                payments.extend(got)
                checked.add(ck)
                if i % 25 == 0 or i == len(ask):
                    progress('ecw', f"{i}/{len(ask)} looked up · {sum(1 for p in payments if norm_check(p.get('check_no')) in checked)} on file")
            if targets:
                progress('ecw', ' · '.join(
                    f"{ck} {'on file' if any(norm_check(p['check_no']) == ck for p in payments) else ('not found' if ck in checked else 'not read')}"
                    for ck in sorted(targets)))
            else:
                progress('ecw', f"{len(checked)} check(s) looked up · {len({norm_check(p['check_no']) for p in payments})} on file"
                         + (f" · {len(ask) - (len(checked) - len(set(settled) & to_check))} not read" if len(checked) < len(to_check) else ''))
        else:
            logger.error("❌ eCW login failed — payments not read this run")
            progress('ecw', 'login failed')
    elif do_ecw:
        progress('ecw', f"nothing to look up ({len(checked)} already posted, kept)")
    else:
        progress('ecw', 'skipped (ecw:false)')
    # 3b. The 835s eCW holds and nobody posted. Read once per run, not per
    # check; when it is not read, what an earlier run found still stands.
    eras = []
    if do_era:
        progress('era', 'reading Billing → ERA, unposted…')
        try:
            page = get_page()
            # An ERA-only run (ecw:false), or one with nothing to look up,
            # reaches this step on a blank page: the hash routes led to
            # about:blank#/mobiledoc/... (2026-09-24). Sign in first.
            if not ecw_in:
                if not login(page, aws_client.get_secret('ecw_credentials'), aws_client):
                    raise RuntimeError('eCW login failed')
                ecw_in = True
            got = list_unposted(page)
        except Exception as e:
            logger.error(f"❌ the ERA screen could not be read: {e}")
            got = None
        if got is None:
            progress('era', 'not read — the earlier answer stands')
        else:
            eras = got
            progress('era', f"{len(eras)} unposted 835(s) in eCW")
    if not eras:
        eras = [{'check_no': norm_check(it.get('check_number')), 'amount': it.get('era_amount', ''),
                 'era_file': it.get('era_file', ''), 'payer': it.get('era_payer', ''), 'dated': it.get('era_dated', '')}
                for it in scan_all(table) if it.get('in_era')]
        if eras and do_era:
            logger.info(f"🗂️ ERA: {len(eras)} unposted 835(s) kept from an earlier run")
        elif eras:
            progress('era', f"{len(eras)} on file from an earlier run (era:false)")
    if targets:
        eras = [e for e in eras if norm_check(e.get('check_no')) in targets]

    # Whatever eCW said on an earlier run stands until eCW says otherwise.
    kept = sorted((to_check - checked) & set(known))
    for ck in kept:
        keep_earlier(ck)
    if kept:
        logger.info(f"🗂️ eCW: {len(kept)} check(s) not looked up this run keep their earlier eCW answer")
        progress('ecw', (run['steps'].get('ecw') or '') + f" · {len(kept)} kept from earlier runs")
    ecw_checked = checked

    # 4. The verdicts.
    rows, _ = reconcile(
        [{'check_number': c['check_number'], 'amount': c.get('copy_amount', ''), 'file': c.get('copy_file', ''),
          'url': c.get('copy_url', ''), 'check_date': c.get('copy_date', '')} for c in copies],
        checks, payments, ecw_checked=ecw_checked, eras=eras, tracker=tracker_rows)
    ecw_checked = bool(ecw_checked)   # for the summary: was eCW consulted at all
    if targets:
        rows = [r for r in rows if r['check_number'] in targets]

    now = _now()
    for r in rows:
        table.update_item(
            Key={'check_number': r['check_number']},
            UpdateExpression='SET verdict = :v, flags = :f, in_blue_shield = :b, bs_amount = :ba, bs_status = :bs, '
                             'bs_date = :bd, cashed_date = :cd, in_ecw = :e, ecw_amount = :ea, ecw_posted = :ep, '
                             'ecw_unposted = :eu, ecw_payment_id = :ei, has_copy = :hc, reconciled_at = :t, '
                             'in_era = :ir, era_amount = :ira, era_file = :irf, era_dated = :ird, era_payer = :irp, '
                             'in_tracker = :it, tracker_received = :itr, tracker_deposit = :itd, '
                             'tracker_amount = :ita, tracker_payer = :itp, tracker_posted = :itpo, tracker_sheet = :its, tracker_claim = :itc, '
                             'bs_payee = :bp, bs_paid_to_member = :bpm, bs_patients = :bpa, bs_bucket = :bb, bs_payee_kind = :bpk',
            ExpressionAttributeValues={
                ':v': r['verdict'], ':f': r['flags'], ':b': r['in_blue_shield'], ':ba': r['bs_amount'],
                ':bs': r['bs_status'], ':bd': r['bs_date'], ':cd': r['cashed_date'], ':e': r['in_ecw'],
                ':ea': r['ecw_amount'], ':ep': r['ecw_posted'], ':eu': r['ecw_unposted'],
                ':ei': r['ecw_payment_id'], ':hc': r['has_copy'], ':t': now,
                ':ir': r['in_era'], ':ira': r['era_amount'], ':irf': r['era_file'],
                ':ird': r['era_dated'], ':irp': r['era_payer'],
                ':it': r['in_tracker'], ':itr': r['tracker_received'], ':itd': r['tracker_deposit'],
                ':ita': r['tracker_amount'], ':itp': r['tracker_payer'], ':itpo': r['tracker_posted'],
                ':its': r['tracker_sheet'], ':itc': r['tracker_claim'],
                ':bp': r['bs_payee'], ':bpm': r['bs_paid_to_member'], ':bpa': r['bs_patients'], ':bb': r['bs_bucket'],
                ':bpk': r['bs_payee_kind']})
        if targets or len(rows) <= 25:
            logger.info(f"  ✅ {r['check_number']}: copy {'yes' if r['has_copy'] else 'NO'}"
                        f"{' $' + r['copy_amount'] if r['copy_amount'] else ''} · Blue Shield "
                        f"{r['bs_status'] or ('—' if not r['in_blue_shield'] else '?')}"
                        f"{' $' + r['bs_amount'] if r['bs_amount'] else ''} · eCW "
                        f"{'on file' if r['in_ecw'] else 'not found'} → {r['verdict']}"
                        + (f" · {' · '.join(r['flags'])}" if r['flags'] else ''))

    # The counts over the whole table, so the tiles agree with the rows.
    everything = [it for it in scan_all(table) if not str(it.get('check_number', '')).startswith(('_', 'unreadable:', 'deposit:'))]
    summary = summarize(everything)
    table.put_item(Item={'check_number': SUMMARY_KEY, **summary, 'ecw_checked': ecw_checked,
                         'since': since, 'reconciled_at': now, 'run_rows': len(rows)})
    progress('verdict', ' · '.join(f"{r['check_number']}: {r['verdict']}" + (f" ({', '.join(r['flags'])})" if r['flags'] else '')
                                   for r in rows[:6]) if targets else f"{len(rows)} check(s) reconciled")
    progress('done', now)
    logger.info(f"═══ Reconciliation ({run['mode']}): {len(rows)} row(s) this run · table {summary} ═══")
    return {'ok': True, **summary, 'ecw_checked': ecw_checked, 'run_rows': len(rows), 'targets': run['targets']}
