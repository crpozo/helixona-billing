"""
B09, phase 0 — the three rules worked out on what the B06 ALREADY stored
(helixona-payer-status), with no visit to the portal and none to eCW. No
browser is opened. Nothing is written anywhere: the answers go to the log
on lines that begin B09-CHECK.

Per claim: billed, allowed, paid and their shares; the J3490 lines with
their billed and allowed amounts; the administration codes on the claim
and whether one was denied; each rule's result and the claim's. And
whether the stored lines carry what the rules need.

No patient data: the table has none.
"""
import json

from src.payerstatus import run as b06
from src.reimbursement import rules
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_CLAIMS = ['136', '2524', '4886']
WRITES = False


def _say(label, value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for i in range(0, max(len(text), 1), 900):
        logger.info(f"B09-CHECK {label}{f' [{i // 900 + 1}]' if len(text) > 900 else ''}: {text[i:i + 900]}")


def stored_fields(review):
    """What the B06 keeps of each line, and what the rules would miss."""
    lines = review.get('lines') or []
    have = sorted({k for l in lines for k, v in l.items() if v is not None and v != ''})
    return {'lines stored': len(lines), 'line count the B06 read': int(review.get('line_count') or 0), 'fields on a line': have,
            'missing for the rules': rules.lines_complete(lines) or 'nothing',
            'denial reasons': 'by group of lines' if review.get('denied') else 'none stored'}


def check_one(cid, review, cfg):
    got = rules.evaluate(review, cfg)
    d = rules.dollars
    _say(f'claim {cid} · amounts', {'payer claim': '…' + str(review.get('payer_claim') or '')[-6:] if review.get('payer_claim') else None,
                                    'payer status': f"{review.get('payer_status') or ''} {review.get('processed') or ''}".strip(), 'marks': review.get('marks'),
                                    'billed': d(got['billed']), 'allowed': d(got['allowed']), 'paid': d(got['paid']),
                                    '% allowed': got['pct_allowed'], '% paid': got['pct_paid']})
    _say(f'claim {cid} · J3490 lines (line · what it is, by its billed amount · billed · allowed · % · denied)',
         [[j['line'], j['is'], d(j['billed']), d(j['allowed']), j['pct_allowed'], j['denied']] for j in got['j3490']] or 'none')
    _say(f'claim {cid} · administration codes (line · code · billed · allowed · denied)',
         [[a['line'], a['code'], d(a['billed']), d(a['allowed']), a['denied']] for a in got['admin']] or 'none on the claim')
    others = [[l.get('line'), l.get('code'), d(l.get('billed'))] for l in review.get('lines') or []
              if l.get('allowed') == 0 and str(l.get('code')) not in cfg['admin_codes'] and str(l.get('code')).upper() != 'J3490']
    if others:
        _say(f'claim {cid} · other lines with nothing allowed (not in any list)', others)
    _say(f'claim {cid} · rules', {'1 · allowed ≥ 50 % of billed': got['rule1'], '2 · vitamin C not denied': got['rule2'], '3 · no administration code denied': got['rule3'],
                                  'data': got['data'] or None, 'denied but not worth a fight': got['not_worth'] or None})
    _say(f'claim {cid} · RESULT', {'result': got['result'], 'flags': got['flags'], 'why': got['why']})
    _say(f'claim {cid} · what the B06 stored', stored_fields(review))
    return got


def run_reimbursement_check(aws_client, body):
    """The task. body: claims (default 136, 2524, 4886)."""
    from src.claimlogs.run import claim_numbers
    claims = claim_numbers(body.get('claims')) or list(DEFAULT_CLAIMS)
    cfg = rules.load()
    logger.info(f"B09-CHECK — read-only, from what the B06 stored; no portal, no eCW, nothing written; claims {claims}")
    _say('configuration', {'threshold': cfg['threshold'], 'basis': cfg['basis'], 'vitamin C amounts': cfg['j3490'].get('vitamin_c_amounts'),
                           'other J3490 amounts': cfg['j3490'].get('other_amounts'), 'administration codes': cfg['admin_codes']})
    table = aws_client.dynamodb.Table(b06.TABLE)
    results = {}
    for cid in claims:
        try:
            review = table.get_item(Key={'item_id': b06.key_of(cid)}).get('Item') or {}
            if not review:
                _say(f'claim {cid} · RESULT', {'result': rules.NO_PAYER_DATA, 'why': 'the B06 has not looked it up — run "B06 · Read only these claims" first'})
                results[cid] = rules.NO_PAYER_DATA
                continue
            results[cid] = check_one(cid, review, cfg)['result']
        except Exception as e:
            _say(f'claim {cid}', f'error: {str(e)[:160]}')
            results[cid] = 'error'
    _say('done', {'results': results, 'note': 'nothing was read from the portal or eCW and nothing was written'})
    return {'ok': True, 'results': results}
