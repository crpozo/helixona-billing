"""
B06, phase A — the payer's portal asked about the claims nobody has worked
in time, and a proposal written for each (docs/b06). The bot proposes; a
person decides in the "Payer Status" tab. NOTHING IS WRITTEN IN eCW: this
task does not open eCW at all. What it knows of a claim it takes from
helixona-claim-ledger, which the claim-logs reader fills.

For each claim:
    1. find the payer's claims for it (portal.find);
    2. take one by the rule of section 3.4 (rules.choose);
    3. read its detail and its lines (portal.read_detail);
    4. propose (rules.propose): a note and "Payer Contact" when lines were
       denied; the summary and no action when finalized with nothing
       denied; "look again in N days" when the payer has not finished;
    5. store the review in helixona-payer-status.
A run never stops for a claim: what could not be read is stored with its
code and the run goes on.

Not in the table or the journal: a member's name, birth date, ID or
address. A patient's name goes from the ledger to the portal's search box
and nowhere else. In the journal a payer's claim number is its last six.
"""
import re
import time
from datetime import datetime

from src.blueshield.session import login_to_provider_portal
from src.claimlogs import run as reader
from src.eob.capture import _take_portal, _leave_portal
from src.payerstatus import portal, rules
from src.submission import status_rules as base
from src.aws.clients import scan_all
from src.utils.logger import get_logger

logger = get_logger(__name__)

TABLE = 'helixona-payer-status'
PENDING, APPROVED, REJECTED = 'pending', 'approved', 'rejected'
DECISIONS = (PENDING, APPROVED, REJECTED)
KEEP_HISTORY = 20
# This task does not touch eCW. In the portal, see portal.NEVER_PRESS.
WRITES_TO_ECW = False


def _now():
    return datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


def key_of(claim_id):
    return f'claim#{claim_id}'


def ensure_table(aws_client):
    ddb = aws_client.dynamodb
    if TABLE in [t.name for t in ddb.tables.all()]:
        return ddb.Table(TABLE)
    logger.info(f"🆕 creating table {TABLE}")
    t = ddb.create_table(TableName=TABLE, KeySchema=[{'AttributeName': 'item_id', 'KeyType': 'HASH'}],
                         AttributeDefinitions=[{'AttributeName': 'item_id', 'AttributeType': 'S'}], BillingMode='PAY_PER_REQUEST')
    t.wait_until_exists()
    return t


def load_reviews(table):
    return {str(it['item_id'])[6:]: it for it in scan_all(table) if str(it.get('item_id', '')).startswith('claim#')}


def was_not_read(item):
    """A row stored by the first build (2026-12-17) for a claim whose search
    never ran: it said NOT_FOUND_IN_PORTAL, and it was no review at all."""
    return item.get('outcome') == rules.NOT_FOUND_IN_PORTAL and str(item.get('why') or '').startswith('no search ran')


def drop_unread(table, reviews):
    """Take those rows out of the table → the reviews that are reviews."""
    for cid in [c for c, it in reviews.items() if was_not_read(it)]:
        try:
            table.delete_item(Key={'item_id': key_of(cid)})
            logger.info(f"  claim {cid}: a row stored for a search that never ran was taken out")
        except Exception as e:
            logger.warning(f"  claim {cid}: that row could not be taken out ({str(e)[:80]})")
        reviews.pop(cid, None)
    return reviews


def name_parts(patient):
    """"Last, First M" as eCW lists it → (last, first)."""
    last, _, rest = str(patient or '').partition(',')
    return last.strip(), (rest.strip().split() or [''])[0]


def to_mdy(iso_or_mdy):
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(iso_or_mdy or ''))
    if m:
        return f'{m.group(2)}/{m.group(3)}/{m.group(1)}'
    m = re.match(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{4})', str(iso_or_mdy or ''))
    return f'{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}' if m else ''


def select(known, reviews, cfg, today, watch_cfg=None):
    """The claims a batch looks up, the oldest first → (ids, why the rest
    were left). From the ledger alone: the payer, an eCW status of the
    list (any, when the list is empty), shown OVERDUE by the Surveillance
    rules, and not looked up in the last `skip_reviewed_days`."""
    from src.surveillance import rules as watch
    watch_cfg = watch_cfg or watch.load()
    table = base.known_statuses(watch_cfg)
    payer_rx = re.compile(cfg.get('payer_pattern') or r'blue\s*shield', re.I)
    wanted = {base.norm(s) for s in cfg.get('statuses') or []}
    skip_days = int(cfg.get('skip_reviewed_days') or 0)
    left = {'another payer': 0, 'another status': 0, 'not overdue': 0, 'not read whole yet': 0, 'looked up lately': 0}
    rows = []
    for cid, c in known.items():
        if not payer_rx.search(str(c.get('payer') or '')):
            left['another payer'] += 1
            continue
        r = watch.assess({**c, 'claim_id': cid}, today, watch_cfg, table)
        if not r.get('open'):
            continue
        if wanted and base.norm(r.get('status')) not in wanted:
            left['another status'] += 1
            continue
        if not r.get('read'):
            left['not read whole yet'] += 1
            continue
        if cfg.get('only_overdue', True) and r.get('alert') != watch.OVERDUE:
            left['not overdue'] += 1
            continue
        seen = str((reviews.get(cid) or {}).get('reviewed_at') or '')[:10]
        if skip_days and seen:
            try:
                if (today - datetime.strptime(seen, '%Y-%m-%d').date()).days < skip_days:
                    left['looked up lately'] += 1
                    continue
            except ValueError:
                pass
        rows.append(r)
    rows.sort(key=lambda r: watch.rank(r, watch_cfg.get('sort_by')))
    return [r['claim_id'] for r in rows], left


def _iso(d):
    return d.isoformat() if d else ''


def record(cid, claim, found_by, pick, rows, detail, proposal, when, seconds):
    """One review as it is stored: the eCW claim as the ledger has it (no
    name), the payer's claims found, the one taken, its detail in cents and
    the proposal."""
    choice = pick.get('choice') or {}
    f = (detail or {}).get('fields') or {}
    lines = (detail or {}).get('lines') or []
    tot = rules.totals(lines) if lines else {}
    item = {
        'claim_id': str(cid), 'reviewed_at': when, 'seconds': int(round(seconds)),
        'payer': str(claim.get('payer') or ''), 'ecw_status': str(claim.get('status') or ''),
        'dos': to_mdy(claim.get('service_date') or claim.get('dos')), 'balance': str(claim.get('balance') or ''),
        'found_by': found_by or '', 'rule': pick.get('rule') or '',
        'portal_rows': [{'number': r['number'], 'status': r.get('status') or '', 'modified': _iso(r.get('modified')), 'marks': sorted(r.get('marks') or []),
                         'billed': r.get('billed'), 'paid': r.get('paid'), 'resp': r.get('resp')} for r in rows or []][:20],
        'payer_claim': choice.get('number') or '', 'payer_status': choice.get('status') or '', 'processed': _iso(choice.get('modified')),
        'marks': sorted(choice.get('marks') or []),
        'received': _iso(f.get('received')), 'billed': f.get('billed') if f.get('billed') is not None else choice.get('billed'),
        'allowed': f.get('allowed'), 'paid': f.get('paid') if f.get('paid') is not None else choice.get('paid'),
        'resp': f.get('resp') if f.get('resp') is not None else choice.get('resp'),
        'deductible': tot.get('deductible'), 'copay': tot.get('copay'), 'coinsurance': tot.get('coinsurance'),
        'check_date': _iso(f.get('check_date')), 'check_status': f.get('check_status') or '',
        'lines': [{k: l.get(k) for k in ('line', 'code', 'modifier', 'units', 'billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'paid')} for l in lines][:80],
        'line_count': len(lines), 'denied_count': len(rules.denied_lines(lines)),
        'denied': proposal.get('groups') or [],
        'outcome': proposal.get('outcome') or '', 'why': proposal.get('why') or '',
        'note': proposal.get('note') or '', 'proposed_status': proposal.get('status') or '', 'recheck_on': _iso(proposal.get('recheck_on')),
        'mark': rules.mark(proposal.get('payer') or 'Blue Shield', choice['number'], choice.get('modified')) if choice.get('number') else '',
    }
    return {k: v for k, v in item.items() if v is not None}


def carry_decision(new, old):
    """A person's decision stays with the proposal it was made on. The same
    payer claim, the same processed date and the same outcome: the decision
    (and an edited note) is kept. Anything else is a new proposal — pending
    again, the earlier one in its history."""
    old = old or {}
    same = bool(old.get('mark')) and old.get('mark') == new.get('mark') and old.get('outcome') == new.get('outcome')
    history = list(old.get('history') or [])
    if old.get('reviewed_at') and not same:
        history.append({k: old.get(k) for k in ('reviewed_at', 'outcome', 'payer_claim', 'processed', 'decision', 'decided_by', 'decided_at') if old.get(k)})
    new['history'] = history[-KEEP_HISTORY:]
    if same:
        for k in ('decision', 'decided_by', 'decided_at', 'note_edited', 'note_edited_by', 'note_edited_at', 'reject_reason'):
            if old.get(k):
                new[k] = old[k]
    new.setdefault('decision', PENDING)
    return new


def review_one(page, cid, claim, cfg, today):
    """One claim → (the item to store, a line for the journal, did any
    search run). The item is None when the portal could not be read for the
    claim (READ_ERROR): nothing is stored, what was stored before stays, and
    the claim is tried again by the next run."""
    t0 = time.time()
    when = _now()
    dos = to_mdy(claim.get('service_date') or claim.get('dos'))
    if not dos:
        why = 'its date of service is not in the ledger — read it once with "B04 · Read only these claims"'
        return record(cid, claim, '', {}, [], None, {'outcome': rules.NEEDS_HUMAN, 'why': why}, when, 0), f'{rules.NEEDS_HUMAN}: {why}', True
    last, first = name_parts(claim.get('patient'))
    found, tried = portal.find(page, cid, dos, last, first)
    ran = any(t.get('ran') for t in tried)
    if not found and not ran:
        # No search ran: the portal was not read. That is not "not found".
        return None, f"{rules.READ_ERROR}: no search ran — " + '; '.join(str(t.get('result')) for t in tried)[:300], False
    if not found:
        why = 'none of the searches found a claim of this date of service (' + ', '.join(t['way'].split(' + ')[0].split(',')[0] for t in tried if t.get('ran')) + ')'
        return (record(cid, claim, '', {}, [], None, {'outcome': rules.NOT_FOUND_IN_PORTAL, 'why': why}, when, time.time() - t0),
                f'{rules.NOT_FOUND_IN_PORTAL}: {why}', ran)
    how, got = found
    pick = rules.choose(got['rows'], rules.mdy(dos))
    if not pick['choice']:
        return (record(cid, claim, how, pick, got['rows'], None, {'outcome': pick['code'], 'why': pick['rule']}, when, time.time() - t0),
                f"{pick['code']}: {pick['rule']}", True)
    choice = pick['choice']
    where, opened, _ = portal.open_detail(page, choice['number'])
    if where is None:
        return None, f"{rules.READ_ERROR}: the detail of payer claim {rules.short(choice['number'])} did not open ({opened})", True
    try:
        detail = portal.read_detail(where)
    finally:
        if where is not page:
            try:
                where.close()
            except Exception:
                pass
    proposal = rules.propose(choice, detail, cfg, today)
    proposal['payer'] = cfg.get('payer') or 'Blue Shield'
    item = record(cid, claim, how, pick, got['rows'], detail, proposal, when, time.time() - t0)
    said = f"{proposal['outcome']} · payer claim {rules.short(choice['number'])} ({'+'.join(sorted(choice['marks'])) or 'no mark'}, {choice['status']} {_iso(choice.get('modified'))}) · " \
           f"{item['line_count']} line(s), {item['denied_count']} denied · {proposal['why']}" + (f" → {proposal['status']}" if proposal.get('status') else '')
    return item, said, True


def run_payer_status(aws_client, body, get_page):
    """The task. body: claims (only these — a list or "136, 2524"),
    named_only (refuse to run without claims), max_claims (a batch's
    budget; default from data/payer_status.json)."""
    from src.surveillance import rules as watch
    cfg = rules.load()
    watch_cfg = watch.load()
    today = base.today_at(watch_cfg)
    named = reader.claim_numbers(body.get('claims'))
    if body.get('named_only') and not named:
        logger.error("❌ no claim number was given — nothing was looked up")
        return {'ok': False, 'reason': 'no claim number was given'}
    cap = int(body.get('max_claims') or cfg.get('max_claims') or 50)
    ledger = reader.ensure_table(aws_client)
    known = reader.load_snapshots(ledger)
    table = ensure_table(aws_client)
    reviews = drop_unread(table, load_reviews(table))
    run = {'started_at': _now(), 'steps': {}, 'order': [], 'mode': 'named' if named else 'batch'}

    def progress(step, text):
        run['steps'][step] = text
        if step not in run['order']:
            run['order'].append(step)
        run['updated_at'] = _now()
        reader._put(table, '_run', run)
        logger.info(f"▶ {step}: {text}")

    if named:
        claims = named
        progress('claims', f"{len(claims)} named")
    else:
        every, left = select(known, reviews, cfg, today, watch_cfg)
        claims = every[:cap]
        progress('claims', f"{len(claims)} to look up of {len(every)} that qualify (at most {cap} a run), the oldest first · left out: "
                           + ', '.join(f'{n} {k}' for k, n in left.items() if n))
    if not claims:
        progress('done', 'no claim to look up')
        return {'ok': True, 'claims': []}
    logger.info("═══ B06 — the payer's portal, read-only. Nothing is written in eCW; eCW is not opened ═══")
    page = get_page()
    seat = _take_portal('the B06 review', wait_seconds=1800)
    if seat is None:
        progress('portal', "Blue Shield's portal stayed in use by another bot for 30 minutes — nothing was looked up")
        return {'ok': False, 'reason': 'portal busy'}
    counts, unread, t0, stopped = {}, [], time.time(), ''

    def enter():
        """Signed in is said only when the search form is on the screen."""
        return bool(login_to_provider_portal(page, aws_client)) and portal.open_search(page)

    try:
        if not enter():
            progress('portal', f'{rules.PORTAL_LOGIN_FAILED}: the search form of "Check claim status" did not come up — nothing was looked up '
                               '(if the log says it waits for a code, type it in the Blue Shield code box)')
            return {'ok': False, 'reason': rules.PORTAL_LOGIN_FAILED}
        progress('portal', 'signed in — the search form is on the screen')
        for i, cid in enumerate(claims, 1):
            claim = known.get(cid) or {}
            if not claim:
                item, said, ran = record(cid, {}, '', {}, [], None, {'outcome': rules.NEEDS_HUMAN, 'why': 'the claim is not in the ledger — read it once with "B04 · Read only these claims"'}, _now(), 0), \
                    f'{rules.NEEDS_HUMAN}: not in the ledger', True
            else:
                for attempt in (1, 2):
                    try:
                        item, said, ran = review_one(page, cid, claim, cfg, today)
                    except Exception as e:
                        # A run never stops for a claim.
                        item, said, ran = None, f'{rules.READ_ERROR}: {str(e)[:120]}', True
                    if ran or attempt == 2:
                        break
                    # No search ran at all: the portal's session, not the claim.
                    # One more sign-in, and the claim once more.
                    logger.warning(f"  ↻ claim {cid}: {said} — signing in to the portal again")
                    if not enter():
                        break
            if item is None:
                unread.append(cid)
                counts[rules.READ_ERROR] = counts.get(rules.READ_ERROR, 0) + 1
            else:
                reader._put(table, key_of(cid), carry_decision(item, reviews.get(cid)))
                counts[item['outcome']] = counts.get(item['outcome'], 0) + 1
            logger.info(f"  [{i}/{len(claims)}] claim {cid}: {said}")
            if not ran:
                # The form did not open even after signing in again: the
                # rest would fare the same. Stop; nothing of them is stored.
                stopped = f"stopped at claim {cid} ({i} of {len(claims)}): the portal's search form does not open — {len(claims) - i} claim(s) not tried"
                break
            if i % 5 == 0 or i == len(claims):
                progress('looked up', f"{i} of {len(claims)} · " + ', '.join(f'{n} {k}' for k, n in sorted(counts.items())))
    finally:
        _leave_portal(seat)
    if unread:
        progress('not read', f"{len(unread)} claim(s) could not be read and are tried again by the next run: {', '.join(unread[:30])}")
    if stopped:
        progress('portal', f'{rules.PORTAL_LOGIN_FAILED}: {stopped}')
    done = sum(n for k, n in counts.items() if k != rules.READ_ERROR)
    progress('done', f"{done} claim(s) looked up in {int(time.time() - t0)} s" + (f" — {(time.time() - t0) / done:.0f} s a claim" if done else '')
             + (f" · {len(unread)} not read" if unread else '') + " · nothing was changed in the portal; eCW was not opened")
    if unread or stopped:
        logger.error(f"❌ B06: {len(unread)} claim(s) not read" + (f" — {stopped}" if stopped else ''))
    return {'ok': not stopped, 'claims': claims, 'counts': counts, 'not_read': unread}


def decide(table, claim_id, action, who, note=None, reason=None, cfg=None):
    """A person's decision on a proposal → the item as stored, or raises
    ValueError. approve / reject / reopen set the decision; edit keeps an
    edited note beside the bot's own. In phase A this is ALL approving
    does: it records. Nothing is written in eCW."""
    item = reader._get(table, key_of(claim_id))
    if not item:
        raise ValueError('no review of this claim')
    when = _now()
    if action == 'edit':
        text = str(note or '').strip()
        if not text:
            raise ValueError('the note is empty')
        if len(text) > 2000:
            raise ValueError('the note is longer than 2,000 characters')
        mark = str(item.get('mark') or '')
        if mark and not text.startswith(mark):
            raise ValueError('the first line of the note is its mark and stays as it is')
        fields = {'note_edited': text, 'note_edited_by': who, 'note_edited_at': when}
    elif action in ('approve', 'reject', 'reopen'):
        if action == 'approve' and not (item.get('note') or item.get('note_edited')):
            raise ValueError('there is no proposal to approve for this claim')
        fields = {'decision': {'approve': APPROVED, 'reject': REJECTED, 'reopen': PENDING}[action], 'decided_by': who, 'decided_at': when,
                  'reject_reason': str(reason or '')[:300] if action == 'reject' else ''}
    else:
        raise ValueError('unknown action')
    reader._update(table, key_of(claim_id), fields)
    return {**item, **fields}
