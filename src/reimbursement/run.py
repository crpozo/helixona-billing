"""
B09, phase B09A — the reimbursement rules run over what the B06 stored, and
the result kept for the "Reimbursement" tab (docs/b09). Read-only and
without a browser: this task visits neither the portal nor eCW. A claim the
B06 has not looked up is NO_PAYER_DATA — the B09 does not go to the portal
on its own in this phase.

The bot says SHOULD_FIGHT or NO_FIGHT; a person looks at both for the first
months and may say otherwise. That decision is recorded beside the bot's
result, with who and when. Nothing is fought, appealed or written anywhere
but in the bot's own table, helixona-reimbursement.

No patient data: neither table read here has a name, and none is written.
"""
import json
import re
from datetime import datetime
from decimal import Decimal

from src.aws.clients import scan_all
from src.claimlogs import run as reader
from src.payerstatus import run as b06
from src.reimbursement import rules
from src.utils.logger import get_logger

logger = get_logger(__name__)

TABLE = 'helixona-reimbursement'
HUMAN = {'should_fight': rules.SHOULD_FIGHT, 'no_fight': rules.NO_FIGHT}
KEEP_HISTORY = 20
WRITES_TO_ECW = False
WRITES_TO_PORTAL = False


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


def load_checks(table):
    return {str(it['item_id'])[6:]: it for it in scan_all(table) if str(it.get('item_id', '')).startswith('claim#')}


def source_of(review):
    """What a check was made on: the payer's claim and when it was
    processed. Another claim of the payer, or the same one processed again,
    is another check."""
    review = review or {}
    return f"{review.get('payer_claim') or ''}|{review.get('processed') or ''}" if review.get('payer_claim') else ''


def is_finalized(review):
    return bool(review.get('payer_claim')) and bool(re.search(r'finali[sz]ed', str(review.get('payer_status') or ''), re.I))


def select(reviews, checks, cfg):
    """The claims a batch checks → (ids, why the rest were left). From the
    B06's reviews: a payer of this phase, its claim FINALIZED, and not
    checked yet — or checked on another claim of the payer."""
    left = {'another payer': 0, 'not finalized or not found by the B06': 0, 'already checked': 0}
    ids = []
    for cid, r in reviews.items():
        if b06.was_not_read(r):
            continue
        if rules.payer_scope(r.get('payer'), cfg):
            left['another payer'] += 1
        elif not is_finalized(r):
            left['not finalized or not found by the B06'] += 1
        elif str((checks.get(cid) or {}).get('source') or '') == source_of(r):
            left['already checked'] += 1
        else:
            ids.append(cid)
    ids.sort(key=lambda c: (str(reviews[c].get('dos') or '')[6:], str(reviews[c].get('dos') or '')[:5], int(c) if c.isdigit() else 0))
    return ids, left


def posted(status, cfg):
    """Is the payment already in eCW, by the claim's status there."""
    wanted = {re.sub(r'\W+', '', str(s)).lower() for s in cfg.get('posted_statuses') or []}
    return re.sub(r'\W+', '', str(status or '')).lower() in wanted


def record(cid, review, got, ledger_claim, cfg, when):
    """One check as it is stored."""
    review, ledger_claim = review or {}, ledger_claim or {}
    status = str(ledger_claim.get('status') or review.get('ecw_status') or '')
    item = {'claim_id': str(cid), 'checked_at': when, 'payer': str(review.get('payer') or ledger_claim.get('payer') or ''),
            'dos': str(review.get('dos') or b06.to_mdy(ledger_claim.get('service_date') or ledger_claim.get('dos')) or ''),
            'ecw_status': status, 'payment_in_ecw': posted(status, cfg),
            'payer_claim': str(review.get('payer_claim') or ''), 'payer_status': str(review.get('payer_status') or ''), 'processed': str(review.get('processed') or ''),
            'marks': list(review.get('marks') or []), 'source': source_of(review), 'b06_reviewed_at': str(review.get('reviewed_at') or ''),
            'b06_outcome': str(review.get('outcome') or ''),
            'result': got['result'], 'flags': got['flags'], 'why': got['why'], 'data': got['data'],
            'billed': got['billed'], 'allowed': got['allowed'], 'paid': got['paid'], 'pct_allowed': got['pct_allowed'], 'pct_paid': got['pct_paid'],
            'rule1': got['rule1'], 'rule2': got['rule2'], 'rule3': got['rule3'], 'j3490': got['j3490'], 'admin': got['admin'], 'not_worth': got['not_worth'],
            'threshold': cfg['threshold'], 'basis': cfg['basis']}
    # DynamoDB takes no float: the shares go in as decimals.
    return json.loads(json.dumps({k: v for k, v in item.items() if v is not None}, default=lambda v: int(v) if v == int(v) else float(v)), parse_float=Decimal)


def carry_decision(new, old):
    """A person's decision stays with the check it was made on: the same
    claim of the payer, processed on the same date, and the same result of
    the bot. Otherwise the check is new and the old decision goes to its
    history."""
    old = old or {}
    same = bool(old.get('source')) and old.get('source') == new.get('source') and old.get('result') == new.get('result')
    history = list(old.get('history') or [])
    if old.get('checked_at') and not same:
        history.append({k: old.get(k) for k in ('checked_at', 'result', 'payer_claim', 'processed', 'human', 'decided_by', 'decided_at') if old.get(k)})
    new['history'] = history[-KEEP_HISTORY:]
    if same:
        for k in ('human', 'decided_by', 'decided_at', 'human_note'):
            if old.get(k):
                new[k] = old[k]
    return new


def run_reimbursement(aws_client, body):
    """The task. body: claims (only these), named_only (refuse to run
    without claims), redo (a batch checks again what it already checked —
    after the lists in data/reimbursement.json change)."""
    cfg = rules.load()
    named = reader.claim_numbers(body.get('claims'))
    if body.get('named_only') and not named:
        logger.error("❌ no claim number was given — nothing was checked")
        return {'ok': False, 'reason': 'no claim number was given'}
    logger.info("═══ B09 — reimbursement rules on what the B06 stored. No portal, no eCW, no browser ═══")
    reviews = b06.load_reviews(aws_client.dynamodb.Table(b06.TABLE))
    table = ensure_table(aws_client)
    checks = load_checks(table)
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
        claims, left = select(reviews, {} if body.get('redo') else checks, cfg)
        progress('claims', f"{len(claims)} to check of {len(reviews)} the B06 has looked up · left out: " + (', '.join(f'{n} {k}' for k, n in left.items() if n) or 'none'))
    if not claims:
        progress('done', 'no claim to check')
        return {'ok': True, 'claims': [], 'counts': {}}
    # The claim's status in eCW today, for "is the payment posted": from the
    # ledger, which the claim-logs reader fills. Not needed for the rules.
    try:
        ledger = reader.load_snapshots(aws_client.dynamodb.Table(reader.LEDGER_TABLE))
    except Exception as e:
        logger.warning(f"  the ledger could not be read ({str(e)[:80]}) — the eCW status is the one the B06 saw")
        ledger = {}
    counts = {}
    for cid in claims:
        try:
            review = reviews.get(cid) or {}
            if b06.was_not_read(review):
                review = {}
            got = rules.evaluate(review or {'payer': (ledger.get(cid) or {}).get('payer') or ''}, cfg) if (review or ledger.get(cid)) else \
                rules.evaluate({}, {**cfg, 'payers': []})
            if not review and got['result'] == rules.NO_PAYER_DATA:
                got['why'] = 'the B06 has not looked it up — run "B06 · Read only these claims" first'
            item = carry_decision(record(cid, review, got, ledger.get(cid), cfg, _now()), checks.get(cid))
            reader._put(table, key_of(cid), item)
            counts[got['result']] = counts.get(got['result'], 0) + 1
            logger.info(f"  claim {cid}: {got['result']}" + (f" {got['flags']}" if got['flags'] else '') + f" · {got['why']}")
        except Exception as e:
            # A run never stops for a claim.
            counts['error'] = counts.get('error', 0) + 1
            logger.error(f"  claim {cid}: error — {str(e)[:140]}")
    progress('done', f"{sum(counts.values())} claim(s) checked · " + ', '.join(f'{n} {k}' for k, n in sorted(counts.items())) + " · nothing was read from the portal or eCW")
    return {'ok': True, 'claims': claims, 'counts': counts}


def decide(table, claim_id, action, who, note=None):
    """A person's word on a check → the item as stored, or raises
    ValueError. should_fight / no_fight record it beside the bot's result;
    clear takes it back. That is ALL it does: nothing is fought, appealed,
    queued or written in eCW or in the portal."""
    item = reader._get(table, key_of(claim_id))
    if not item:
        raise ValueError('no check of this claim')
    if action in HUMAN:
        if item.get('result') not in (rules.SHOULD_FIGHT, rules.NO_FIGHT, rules.FULL_DENIAL):
            raise ValueError('there is nothing to decide for this claim yet: the bot has no data of the payer for it')
        fields = {'human': HUMAN[action], 'decided_by': who, 'decided_at': _now(), 'human_note': str(note or '')[:300]}
    elif action == 'clear':
        fields = {'human': '', 'decided_by': who, 'decided_at': _now(), 'human_note': ''}
    else:
        raise ValueError('unknown action')
    reader._update(table, key_of(claim_id), fields)
    return {**item, **fields}
