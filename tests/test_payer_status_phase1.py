"""B06 — Payer Status Inquiry Assistant, phase A (docs/b06): what the bot
proposes for a claim, which claims it looks up, and what a person's
decision does — which is to be recorded, and nothing else.

The three claims are the ones of the probe of 2026-12-17: 136 (one line of
fourteen denied), 2524 and 4886 (every line denied, for one reason). The
amounts and the payer's words are the real ones; where the portal's line
by line split was not written down (2524, 4886) the lines here are
stand-ins that add up to the real totals. No patient's name, member ID or
address is in this file; the payer's claim numbers are stand-ins that end
as the real ones do.
"""
import json
import os
import re
import unittest
from datetime import date
from unittest import mock

from src.payerstatus import rules, run
from tests.test_payer_status import FIVE, DETAIL, lines as lines_136, row

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY = date(2026, 12, 17)
CFG = rules.load()
R_136 = 'THIS PROCEDURE IS INCLUDED WITH PAYMENT FOR ANOTHER PROCEDURE PERFORMED ON THE SAME DAY.'
R_2524 = 'BASIC OPTION BENEFITS ARE AVAILABLE ONLY FOR PREFERRED PROVIDERS. BECAUSE YOU ARE NOT A PREFERRED PROVIDER|BENEFITS ARE NOT AVAILABLE.'
R_4886 = 'SUBMITTED DOCUMENTATION DOES NOT SUPPORT SERVICE(S) BILLED'


def denied_claim(billed):
    """Lines that were all denied: nothing allowed, nothing paid."""
    c = lambda v: rules.cents(f'{v:.2f}')
    return [{'line': i, 'code': code, 'units': '1', 'billed': c(b), 'allowed': 0, 'deductible': 0, 'copay': 0, 'coinsurance': 0, 'paid': 0}
            for i, (code, b) in enumerate(billed, 1)]


LINES_2524 = denied_claim([('96365', 325.00), ('J3490', 900.00), ('J3490', 40.00), ('J0612', 27.50), ('96375', 575.00), ('J0640', 100.00), ('J3475', 20.00), ('J1955', 70.00), ('96368', 165.00)])
LINES_4886 = denied_claim([('96365', 325.00), ('J3490', 900.00), ('J3490', 40.00), ('J0612', 27.50), ('96375', 345.00), ('J0640', 100.00), ('J3475', 20.00), ('J1955', 70.00),
                           ('96368', 185.00), ('J3415', 110.00)])
ROWS_2524 = [row('Y00000326901', date(2026, 9, 29), ['adjusted'], '2,222.50', '0.00', '1,322.50', dos=date(2026, 1, 20)),
             row('Y00000326900', date(2026, 3, 2), ['denied'], '2,222.50', '0.00', '0.00', dos=date(2026, 1, 20)),
             row('Y00000111500', date(2026, 2, 11), ['denied', 'adjusted'], '2,222.50', '0.00', '0.00', dos=date(2026, 1, 20))]
ROWS_4886 = [row('Z00000010102', date(2026, 12, 1), ['adjusted'], '2,122.50', '0.00', '0.00', dos=date(2026, 4, 23)),
             row('Z00000884400', date(2026, 12, 1), ['denied'], '2,122.50', '0.00', '0.00', dos=date(2026, 4, 23)),
             row('Z00000010101', date(2026, 8, 3), ['adjusted'], '2,122.50', '0.00', '0.00', dos=date(2026, 4, 23)),
             row('Z00000010100', date(2026, 5, 20), ['denied'], '2,122.50', '0.00', '0.00', dos=date(2026, 4, 23))]


def detail(lines, notes, billed, allowed, paid, resp):
    return {'fields': {'billed': rules.cents(billed), 'allowed': rules.cents(allowed), 'paid': rules.cents(paid), 'resp': rules.cents(resp),
                       'received': date(2025, 11, 21), 'check_date': None}, 'lines': lines, 'notes': notes}


D_136 = detail(lines_136(), {14: R_136}, '2,882.50', '655.56', '60.29', '2,464.78')
D_2524 = detail(LINES_2524, {l['line']: R_2524 for l in LINES_2524}, '2,222.50', '0.00', '0.00', '1,322.50')
D_4886 = detail(LINES_4886, {l['line']: R_4886 for l in LINES_4886}, '2,122.50', '0.00', '0.00', '0.00')


class FakeTable:
    """helixona-payer-status as far as the code goes."""
    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        self.items[Item['item_id']] = json.loads(json.dumps(Item, default=str))

    def get_item(self, Key):
        it = self.items.get(Key['item_id'])
        return {'Item': dict(it)} if it else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        it = self.items.setdefault(Key['item_id'], {'item_id': Key['item_id']})
        for part in UpdateExpression[4:].split(', '):
            name, value = part.split(' = ')
            it[ExpressionAttributeNames[name]] = ExpressionAttributeValues[value]

    def scan(self, **kw):
        return {'Items': [dict(v) for v in self.items.values()]}


class TheThreeClaimsOfTheProbe(unittest.TestCase):
    def test_136_one_line_of_fourteen(self):
        pick = rules.choose(FIVE, date(2025, 8, 14))
        got = rules.propose(pick['choice'], D_136, CFG, TODAY)
        self.assertEqual((got['outcome'], got['status']), (rules.DENIED, 'Payer Contact'))
        self.assertEqual(got['groups'], [{'reason': R_136, 'lines': [14], 'codes': ['96374']}])
        self.assertEqual(got['note'].split('\n'), [
            '[B06 · Blue Shield · claim X00000577002 · processed 11/26/2026]',
            'Allowed $655.56 · Paid $60.29 · Deductible $534.96 · Copay $0.00 · Coinsurance $60.31 · Patient responsibility $2,464.78',
            f'Denied: line 14 · 96374 · "{R_136}"',
            'Please look into it — billing team. (B06 bot, 12/17/2026)'])

    def test_2524_the_whole_claim_for_one_reason_said_once(self):
        pick = rules.choose(ROWS_2524, date(2026, 1, 20))
        self.assertEqual((pick['choice']['number'], pick['code']), ('Y00000326901', ''))
        got = rules.propose(pick['choice'], D_2524, CFG, TODAY)
        self.assertEqual((got['outcome'], got['status']), (rules.DENIED, 'Payer Contact'))
        self.assertEqual(len(got['groups']), 1, 'one reason, not nine')
        self.assertEqual(got['groups'][0]['lines'], list(range(1, 10)))
        self.assertIn('the whole claim', got['why'])
        note = got['note'].split('\n')
        self.assertEqual(len(note), 4)
        self.assertEqual(note[0], '[B06 · Blue Shield · claim Y00000326901 · processed 09/29/2026]')
        self.assertEqual(note[1], 'Allowed $0.00 · Paid $0.00 · Deductible $0.00 · Copay $0.00 · Coinsurance $0.00 · Patient responsibility $1,322.50')
        # The portal breaks the reason with "|": a space in the note.
        said = 'BASIC OPTION BENEFITS ARE AVAILABLE ONLY FOR PREFERRED PROVIDERS. BECAUSE YOU ARE NOT A PREFERRED PROVIDER BENEFITS ARE NOT AVAILABLE.'
        self.assertEqual(note[2], f'Denied: all 9 lines · 96365, J3490 ×2, J0612, 96375, J0640, J3475, J1955, 96368 · "{said}"')
        self.assertEqual(got['note'].count('BASIC OPTION'), 1)
        self.assertNotIn('|', got['note'])
        self.assertEqual(got['groups'][0]['reason'], said)

    def test_4886_two_claims_on_the_latest_date_the_adjusted_one(self):
        pick = rules.choose(ROWS_4886, date(2026, 4, 23))
        self.assertEqual(pick['choice']['number'], 'Z00000010102')
        self.assertIn('2 claims on the most recent date (12/01/2026): the adjusted one', pick['rule'])
        got = rules.propose(pick['choice'], D_4886, CFG, TODAY)
        self.assertEqual((got['outcome'], got['status'], len(got['groups'])), (rules.DENIED, 'Payer Contact', 1))
        self.assertIn(f'Denied: all 10 lines · ', got['note'])
        self.assertEqual(got['note'].count(R_4886), 1)

    def test_two_reasons_are_two_lines_of_the_note(self):
        ls = lines_136()
        ls[0] = dict(ls[0], allowed=0, deductible=0)
        ls[1] = dict(ls[1], allowed=0, deductible=0)
        d = {'fields': dict(D_136['fields']), 'lines': ls, 'notes': {1: R_4886, 2: R_4886, 14: R_136}}
        got = rules.propose(FIVE[1], d, CFG, TODAY)
        self.assertEqual([g['lines'] for g in got['groups']], [[1, 2], [14]])
        self.assertIn(f'Denied: 2 lines (1–2) · 96365, J3490 · "{R_4886}"', got['note'])
        self.assertIn(f'Denied: line 14 · 96374 · "{R_136}"', got['note'])

    def test_a_denied_line_the_portal_says_nothing_of(self):
        got = rules.propose(FIVE[1], {**D_136, 'notes': {}}, CFG, TODAY)
        self.assertEqual(got['groups'][0]['reason'], rules.NO_REASON)
        self.assertEqual(got['outcome'], rules.DENIED)


class WithNothingDenied(unittest.TestCase):
    def paid(self):
        ls = [l for l in lines_136() if l['line'] != 14]
        f = dict(D_136['fields'], billed=rules.totals(ls)['billed'])
        return {'fields': f, 'lines': ls, 'notes': {}}

    def test_finalized_and_nothing_denied_no_action(self):
        got = rules.propose(FIVE[1], self.paid(), CFG, TODAY)
        self.assertEqual((got['outcome'], got['status']), (rules.NO_ACTION, ''), 'never Payer Contact')
        self.assertIn('Allowed $655.56 · Paid $60.29', got['note'])
        self.assertIn('No action proposed', got['note'])
        self.assertNotIn('Denied', got['note'])

    def test_still_in_process_look_again_in_n_days(self):
        waiting = dict(row('W00000000001', date(2026, 12, 10), [], '500.00', '0.00', '0.00'), status='IN PROCESS')
        got = rules.propose(waiting, {'fields': {}, 'lines': [], 'notes': {}}, CFG, TODAY)
        self.assertEqual((got['outcome'], got['status'], got['recheck_on']), (rules.RECHECK, '', date(2026, 12, 24)))
        self.assertIn('to be looked up again on 12/24/2026', got['note'])
        got = rules.propose(waiting, {'fields': {}, 'lines': [], 'notes': {}}, {**CFG, 'recheck_days': 14}, TODAY)
        self.assertEqual(got['recheck_on'], date(2026, 12, 31), 'the days are configurable')

    def test_a_detail_that_does_not_add_up_proposes_nothing(self):
        got = rules.propose(FIVE[1], {**D_136, 'lines': lines_136()[:13]}, CFG, TODAY)
        self.assertEqual((got['outcome'], got['note'], got['status']), (rules.READ_INCOMPLETE, '', ''))

    def test_the_note_has_nothing_of_the_member(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'rules.py'), encoding='utf-8').read()
        note = src.split('def note_text(', 1)[1].split('\ndef ', 1)[0].split('"""', 2)[2]
        self.assertNotRegex(note.lower(), r'member|patient name|birth|address|subscriber')
        self.assertNotIn('Roe', json.dumps([rules.propose(FIVE[1], D_136, CFG, TODAY)['note']]))


class WhichClaimsABatchLooksUp(unittest.TestCase):
    def ledger(self):
        old = {'follow_up_read_at': '2026-12-01T00:00:00Z', 'last_change_at': '2026-03-01 10:00:00', 'follow_up_rows': 1, 'last_note_at': '2026-03-01 10:00:00',
               'status': 'Insurance Accepted', 'balance': '100.00', 'patient': 'Roe, Mary'}
        return {'10': {**old, 'payer': 'Blue Shield of California', 'dos': '08/14/2025', 'service_date': '2025-08-14'},
                '11': {**old, 'payer': 'Blue Shield of California', 'dos': '01/05/2025', 'service_date': '2025-01-05'},
                '12': {**old, 'payer': 'Aetna', 'dos': '01/01/2025', 'service_date': '2025-01-01'},
                '13': {**old, 'payer': 'Blue Shield of California', 'dos': '02/01/2025', 'service_date': '2025-02-01', 'follow_up_read_at': ''}}

    def test_blue_shield_overdue_oldest_first(self):
        from src.surveillance import rules as watch
        fake = lambda c, today, cfg, table: {'claim_id': c['claim_id'], 'open': True, 'read': bool(c.get('follow_up_read_at')), 'status': c['status'],
                                             'alert': watch.OVERDUE, 'dos': c['dos'], 'service_date': c['service_date']}
        with mock.patch.object(watch, 'assess', side_effect=fake), mock.patch.object(watch, 'rank', side_effect=lambda r, by: r['service_date']):
            ids, left = run.select(self.ledger(), {}, CFG, TODAY)
            self.assertEqual(ids, ['11', '10'], 'the oldest first; Aetna and the claim not read whole are left')
            self.assertEqual((left['another payer'], left['not read whole yet']), (1, 1))
            ids, left = run.select(self.ledger(), {'11': {'reviewed_at': '2026-12-15T10:00:00Z'}}, CFG, TODAY)
            self.assertEqual((ids, left['looked up lately']), (['10'], 1))
            ids, _ = run.select(self.ledger(), {'11': {'reviewed_at': '2026-12-01T10:00:00Z'}}, CFG, TODAY)
            self.assertEqual(ids, ['11', '10'], 'looked up more than 7 days ago: again')
            ids, left = run.select(self.ledger(), {}, {**CFG, 'statuses': ['Crossover']}, TODAY)
            self.assertEqual((ids, left['another status']), ([], 3))

    def test_the_budget_and_the_named_claims(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'run.py'), encoding='utf-8').read()
        self.assertIn("cap = int(body.get('max_claims') or cfg.get('max_claims') or 50)", src)
        self.assertIn('claims = every[:cap]', src)
        self.assertEqual(CFG['max_claims'], 50)
        self.assertEqual(run.run_payer_status(mock.Mock(), {'named_only': True, 'claims': ''}, get_page=None), {'ok': False, 'reason': 'no claim number was given'})


class WhatIsStored(unittest.TestCase):
    def item(self, rows=FIVE, d=D_136, dos='2025-08-14'):
        pick = rules.choose(rows, rules.mdy(run.to_mdy(dos)))
        prop = rules.propose(pick['choice'], d, CFG, TODAY)
        prop['payer'] = 'Blue Shield'
        claim = {'payer': 'Blue Shield of California', 'status': 'Insurance Accepted', 'service_date': dos, 'balance': '2,882.50', 'patient': 'Roe, Mary J'}
        return run.record('136', claim, 'last name + first name + the date of service', pick, rows, d, prop, '2026-12-17T20:00:00Z', 17.4)

    def test_the_review_of_claim_136(self):
        it = self.item()
        self.assertEqual((it['payer_claim'], it['processed'], it['marks'], it['outcome'], it['proposed_status']),
                         ('X00000577002', '2026-11-26', ['adjusted'], rules.DENIED, 'Payer Contact'))
        self.assertEqual((it['billed'], it['allowed'], it['paid'], it['resp'], it['deductible'], it['copay'], it['coinsurance']), (288250, 65556, 6029, 246478, 53496, 0, 6031))
        self.assertEqual((it['line_count'], it['denied_count'], len(it['portal_rows']), it['received']), (14, 1, 5, '2025-11-21'))
        self.assertEqual(it['mark'], '[B06 · Blue Shield · claim X00000577002 · processed 11/26/2026]')
        self.assertTrue(it['note'].startswith(it['mark']))

    def test_no_name_goes_into_the_table(self):
        text = json.dumps(self.item(), default=str)
        self.assertNotIn('Roe', text)
        self.assertNotIn('patient"', text)
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'run.py'), encoding='utf-8').read()
        rec = src.split('def record(', 1)[1].split('\ndef ', 1)[0]
        self.assertNotIn("claim.get('patient')", rec)
        self.assertEqual(src.count("claim.get('patient')"), 1, 'the name is read once: to be typed into the portal')
        for line in re.findall(r'logger\.\w+\((.*)', src):
            self.assertNotIn('patient', line)

    def test_a_decision_stays_with_its_proposal_and_only_with_it(self):
        old = {**self.item(), 'decision': 'approved', 'decided_by': 'user a', 'decided_at': 'x', 'note_edited': 'mine'}
        same = run.carry_decision(self.item(), old)
        self.assertEqual((same['decision'], same['decided_by'], same['note_edited'], same['history']), ('approved', 'user a', 'mine', []))
        # The payer finalized another claim since: a new proposal, pending again.
        newer = [dict(FIVE[1], number='X00000577003', modified=date(2026, 12, 10))] + FIVE
        fresh = run.carry_decision(self.item(rows=newer), old)
        self.assertEqual(fresh['decision'], 'pending')
        self.assertNotIn('note_edited', fresh)
        self.assertEqual(fresh['history'][0]['decision'], 'approved')


class APersonDecides(unittest.TestCase):
    def setUp(self):
        self.t = FakeTable()
        self.t.put_item(Item={'item_id': 'claim#136', **WhatIsStored().item(), 'decision': 'pending'})

    def test_approve_reject_reopen(self):
        got = run.decide(self.t, '136', 'approve', 'user a')
        self.assertEqual((got['decision'], self.t.items['claim#136']['decided_by']), ('approved', 'user a'))
        got = run.decide(self.t, '136', 'reject', 'user a', reason='wrong claim taken')
        self.assertEqual((got['decision'], self.t.items['claim#136']['reject_reason']), ('rejected', 'wrong claim taken'))
        self.assertEqual(run.decide(self.t, '136', 'reopen', 'user a')['decision'], 'pending')
        with self.assertRaises(ValueError):
            run.decide(self.t, '999', 'approve', 'user a')
        with self.assertRaises(ValueError):
            run.decide(self.t, '136', 'write', 'user a')

    def test_an_edited_note_keeps_its_mark_and_the_bots_own_note(self):
        mark = self.t.items['claim#136']['mark']
        run.decide(self.t, '136', 'edit', 'user a', note=mark + '\nAllowed $655.56. Call the payer about line 14.')
        it = self.t.items['claim#136']
        self.assertTrue(it['note_edited'].endswith('line 14.'))
        self.assertIn('Please look into it', it['note'], "the bot's own note is kept beside it")
        for bad in ('', 'no mark here', 'x' * 2001):
            with self.assertRaises(ValueError):
                run.decide(self.t, '136', 'edit', 'user a', note=bad)

    def test_nothing_to_approve_where_nothing_was_proposed(self):
        self.t.put_item(Item={'item_id': 'claim#7', 'claim_id': '7', 'outcome': rules.NOT_FOUND_IN_PORTAL, 'note': ''})
        with self.assertRaises(ValueError):
            run.decide(self.t, '7', 'approve', 'user a')

    def test_approving_only_records(self):
        # Phase A. Approving writes one item in the bot's own table: no
        # queue, no browser, no eCW.
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'run.py'), encoding='utf-8').read()
        dec = src.split('def decide(', 1)[1]
        for word in ('sqs', 'send_message', 'get_page', 'login', 'open_claim', 'saveAllData', 'page.'):
            self.assertNotIn(word, dec)
        self.assertIs(run.WRITES_TO_ECW, False)
        self.assertIs(CFG['writing'], False, 'the phase B switch is off')
        self.assertIs(rules.load(os.devnull)['writing'], False, 'and off when the file cannot be read')
        import tempfile
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as fh:
            fh.write('{"writing": "yes"}')
        self.assertIs(rules.load(fh.name)['writing'], False, 'only a strict true would turn it on')
        os.unlink(fh.name)

    def test_the_task_does_not_open_ecw(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'run.py'), encoding='utf-8').read()
        code = src.split('"""', 2)[2]
        for word in ('ecw_credentials', 'open_claim', 'close_claim', 'billing_logs', 'follow_up_logs', 'denials'):
            self.assertNotIn(word, code)
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        branch = main.split("elif task_type == 'payer_status_review':", 1)[1].split('\n    elif task_type', 1)[0]
        self.assertIn('run_payer_status(aws_client, body, get_page=get_page)', branch)
        self.assertNotIn('_perform_ecw_login', branch)
        self.assertNotIn('_open_claim_popup', branch)


class ARunNeverStopsForAClaim(unittest.TestCase):
    def test_three_claims_one_of_them_breaks(self):
        t = FakeTable()
        known = {c: {'payer': 'Blue Shield of California', 'service_date': '2025-08-14', 'patient': 'Roe, Mary', 'status': 'Insurance Accepted'} for c in ('136', '2524')}

        def one(page, cid, claim, cfg, today):
            if cid == '2524':
                raise RuntimeError('the page went away')
            return WhatIsStored().item(), 'ok', True
        aws = mock.Mock()
        with mock.patch.object(run.reader, 'ensure_table'), mock.patch.object(run.reader, 'load_snapshots', return_value=known), \
                mock.patch.object(run, 'ensure_table', return_value=t), mock.patch.object(run, 'login_to_provider_portal', return_value=True), \
                mock.patch.object(run, '_take_portal', return_value='seat'), mock.patch.object(run, '_leave_portal') as leave, \
                mock.patch.object(run, 'review_one', side_effect=one):
            out = run.run_payer_status(aws, {'claims': ['136', '2524', '4886'], 'named_only': True}, get_page=mock.Mock())
        self.assertEqual(out['counts'], {rules.DENIED: 1, rules.READ_ERROR: 1, rules.NEEDS_HUMAN: 1})
        self.assertNotIn('claim#2524', t.items, 'a claim that could not be read is not stored as reviewed')
        self.assertEqual(out['not_read'], ['2524'])
        self.assertIn('2524', t.items['_run']['steps']['not read'])
        self.assertIn('not in the ledger', t.items['claim#4886']['why'])
        self.assertEqual(t.items['claim#136']['decision'], 'pending')
        leave.assert_called_once_with('seat')
        self.assertIn('eCW was not opened', t.items['_run']['steps']['done'])

    def patched(self, t, known, one, login=True, form=True):
        from contextlib import ExitStack
        st = ExitStack()
        for target, name, kw in ((run.reader, 'ensure_table', {}), (run.reader, 'load_snapshots', {'return_value': known}), (run, 'ensure_table', {'return_value': t}),
                                 (run, 'login_to_provider_portal', {'return_value': login}), (run, '_take_portal', {'return_value': 'seat'}), (run, '_leave_portal', {}),
                                 (run, 'review_one', {'side_effect': one}), (run.portal, 'open_search', {'side_effect': form if callable(form) else (lambda page: form)})):
            st.enter_context(mock.patch.object(target, name, **kw))
        return st

    KNOWN = {c: {'payer': 'Blue Shield of California', 'service_date': '2025-08-14', 'patient': 'Roe, Mary', 'status': 'Insurance Accepted'} for c in ('136', '2524', '4886')}

    def test_signed_in_only_with_the_search_form_on_the_screen(self):
        # 2026-12-17: the sign-in "succeeded" by its address, the run wrote
        # "signed in", and no search form opened for any claim.
        t = FakeTable()
        one = mock.Mock()
        with self.patched(t, self.KNOWN, one, login=True, form=False):
            out = run.run_payer_status(mock.Mock(), {'claims': ['136', '2524', '4886']}, get_page=mock.Mock())
        self.assertEqual(out, {'ok': False, 'reason': rules.PORTAL_LOGIN_FAILED})
        one.assert_not_called()
        self.assertNotIn('signed in', t.items['_run']['steps']['portal'].split(':')[0])
        self.assertIn(rules.PORTAL_LOGIN_FAILED, t.items['_run']['steps']['portal'])
        self.assertEqual([k for k in t.items if k.startswith('claim#')], [])

    def test_no_search_ran_is_not_not_found_and_the_run_stops(self):
        # The form stops opening at the first claim: one more sign-in, the
        # claim once more, and then the run stops — the other two are not tried.
        t = FakeTable()
        t.put_item(Item={'item_id': 'claim#136', **WhatIsStored().item(), 'decision': 'approved', 'decided_by': 'user a'})
        calls = []

        def one(page, cid, claim, cfg, today):
            calls.append(cid)
            return None, f'{rules.READ_ERROR}: no search ran — not run: the search form did not open', False
        with self.patched(t, self.KNOWN, one):
            out = run.run_payer_status(mock.Mock(), {'claims': ['136', '2524', '4886']}, get_page=mock.Mock())
        self.assertEqual(calls, ['136', '136'], 'tried twice, and nothing after it')
        self.assertEqual((out['ok'], out['not_read'], out['counts']), (False, ['136'], {rules.READ_ERROR: 1}))
        self.assertEqual((t.items['claim#136']['outcome'], t.items['claim#136']['decision']), (rules.DENIED, 'approved'), 'what was stored before stays as it was')
        self.assertIn('2 claim(s) not tried', t.items['_run']['steps']['portal'])
        self.assertNotIn('claim#2524', t.items)

    def test_the_second_try_after_signing_in_again_can_succeed(self):
        t = FakeTable()
        seen = []

        def one(page, cid, claim, cfg, today):
            seen.append(cid)
            if seen == ['136']:
                return None, f'{rules.READ_ERROR}: no search ran', False
            return WhatIsStored().item(), 'ok', True
        with self.patched(t, self.KNOWN, one):
            out = run.run_payer_status(mock.Mock(), {'claims': ['136', '2524']}, get_page=mock.Mock())
        self.assertEqual((seen, out['ok'], out['counts']), (['136', '136', '2524'], True, {rules.DENIED: 2}))

    def test_review_one_says_read_error_when_no_search_ran(self):
        tried = [{'way': 'Patient number = eCW claim number + the date of service', 'result': 'not run: the search form did not open', 'ran': False}]
        with mock.patch.object(run.portal, 'find', return_value=(None, tried)):
            item, said, ran = run.review_one(None, '2524', self.KNOWN['2524'], CFG, TODAY)
        self.assertEqual((item, ran), (None, False))
        self.assertTrue(said.startswith(rules.READ_ERROR))
        tried[0].update(ran=True, result='the portal found none')
        with mock.patch.object(run.portal, 'find', return_value=(None, tried)):
            item, said, ran = run.review_one(None, '2524', self.KNOWN['2524'], CFG, TODAY)
        self.assertEqual((item['outcome'], ran), (rules.NOT_FOUND_IN_PORTAL, True), 'searched and none found: that is not found')

    def test_the_rows_of_searches_that_never_ran_are_taken_out(self):
        t = FakeTable()
        t.delete_item = lambda Key: t.items.pop(Key['item_id'], None)
        bad = {'outcome': rules.NOT_FOUND_IN_PORTAL, 'why': 'no search ran: not run: the search form did not open', 'note': ''}
        t.put_item(Item={'item_id': 'claim#136', 'claim_id': '136', **bad})
        t.put_item(Item={'item_id': 'claim#9', 'claim_id': '9', 'outcome': rules.NOT_FOUND_IN_PORTAL, 'why': 'none of the searches found a claim of this date of service'})
        left = run.drop_unread(t, run.load_reviews(t))
        self.assertEqual((sorted(left), sorted(t.items)), (['9'], ['claim#9']))
        self.assertTrue(run.was_not_read(bad))

    def test_the_portal_seat_is_given_back_and_a_failed_sign_in_is_said(self):
        t = FakeTable()
        with mock.patch.object(run.reader, 'ensure_table'), mock.patch.object(run.reader, 'load_snapshots', return_value={}), \
                mock.patch.object(run, 'ensure_table', return_value=t), mock.patch.object(run, 'login_to_provider_portal', return_value=False), \
                mock.patch.object(run, '_take_portal', return_value='seat'), mock.patch.object(run, '_leave_portal') as leave:
            out = run.run_payer_status(mock.Mock(), {'claims': ['136']}, get_page=mock.Mock())
        self.assertEqual(out, {'ok': False, 'reason': rules.PORTAL_LOGIN_FAILED})
        leave.assert_called_once_with('seat')


class TheTab(unittest.TestCase):
    def setUp(self):
        import dashboard
        self.d = dashboard
        self.t = FakeTable()
        self.t.put_item(Item={'item_id': 'claim#136', **WhatIsStored().item(), 'decision': 'pending'})
        self.t.put_item(Item={'item_id': 'claim#7', 'claim_id': '7', 'outcome': rules.NOT_FOUND_IN_PORTAL, 'why': 'none', 'note': '', 'reviewed_at': '2026-12-17T20:00:00Z'})
        p = mock.patch.object(dashboard, 'dynamodb', mock.Mock(Table=lambda name: self.t))
        p.start()
        self.addCleanup(p.stop)
        dashboard._payerstatus_cache['data'] = None
        self.c = dashboard.app.test_client()
        self.here = {'REMOTE_ADDR': '127.0.0.1'}

    def test_the_api_in_dollars_and_without_a_name(self):
        data = self.c.get('/api/payerstatus?fresh=1', environ_base=self.here).get_json()
        r = next(x for x in data['rows'] if x['claim_id'] == '136')
        self.assertEqual((r['allowed'], r['paid'], r['deductible'], r['coinsurance'], r['resp']), ('655.56', '60.29', '534.96', '60.31', '2464.78'))
        self.assertEqual((r['proposed_status'], r['decision'], r['denied'][0]['codes']), ('Payer Contact', 'pending', ['96374']))
        self.assertEqual(data['summary'], {'reviewed': 2, 'to_review': 1, 'denied': 1, 'no_action': 0, 'recheck': 0, 'needs_human': 1, 'approved': 0, 'rejected': 0, 'written': 0})
        self.assertIs(data['writing'], False)
        self.assertNotIn('patient', json.dumps(data))
        self.assertEqual(data['rows'][0]['claim_id'], '136', 'what waits for a decision comes first')

    def test_a_decision_through_the_api(self):
        r = self.c.post('/api/payerstatus/decision', json={'claim_id': '136', 'action': 'approve'}, environ_base=self.here)
        self.assertEqual(r.get_json(), {'ok': True, 'claim_id': '136', 'decision': 'approved', 'written_to_ecw': False})
        self.assertEqual(self.c.get('/api/payerstatus', environ_base=self.here).get_json()['summary']['approved'], 1, 'the page sees it at once')
        self.assertEqual(self.c.post('/api/payerstatus/decision', json={'claim_id': '7', 'action': 'approve'}, environ_base=self.here).status_code, 400)
        self.assertEqual(self.c.post('/api/payerstatus/decision', json={'claim_id': '136', 'action': 'write'}, environ_base=self.here).status_code, 400)
        self.assertEqual(self.c.post('/api/payerstatus/decision', json={'claim_id': '1; drop', 'action': 'approve'}, environ_base=self.here).status_code, 400)
        fn = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read().split('def api_payerstatus_decision():', 1)[1].split('\n@app.route', 1)[0]
        self.assertNotIn('send_message', fn, 'approving queues nothing')

    def test_whoever_only_looks_cannot_decide(self):
        d = self.d
        with mock.patch.object(d, 'VIEWER_PIN', '4321'), mock.patch.object(d, 'admin_key', return_value='k'):
            c = d.app.test_client()
            out = {'REMOTE_ADDR': '203.0.113.9'}
            c.post('/pin', data={'pin': '4321'}, environ_base=out)
            self.assertEqual(c.get('/api/payerstatus', environ_base=out).status_code, 200)
            self.assertEqual(c.post('/api/payerstatus/decision', json={'claim_id': '136', 'action': 'approve'}, environ_base=out).status_code, 403)
        self.assertEqual(self.t.items['claim#136']['decision'], 'pending')

    def test_a_bar_in_a_reason_stored_before_is_shown_as_a_space(self):
        it = self.t.items['claim#136']
        it['note'] = it['note'].replace('INCLUDED WITH', 'INCLUDED|WITH')
        it['denied'][0]['reason'] = 'A PREFERRED PROVIDER|BENEFITS ARE NOT AVAILABLE.'
        r = next(x for x in self.c.get('/api/payerstatus?fresh=1', environ_base=self.here).get_json()['rows'] if x['claim_id'] == '136')
        self.assertIn('INCLUDED WITH', r['note'])
        self.assertEqual(r['denied'][0]['reason'], 'A PREFERRED PROVIDER BENEFITS ARE NOT AVAILABLE.')
        self.assertNotIn('|', r['note'] + r['denied_reasons'])

    def test_the_csv(self):
        text = self.c.get('/api/payerstatus.csv', environ_base=self.here).get_data(as_text=True)
        self.assertEqual(text.splitlines()[0].split(',')[:4], ['claim_id', 'payer', 'ecw_status', 'dos'])
        self.assertIn('X00000577002', text)
        self.assertEqual(len(self.c.get('/api/payerstatus.csv?show=needs_human', environ_base=self.here).get_data(as_text=True).strip().splitlines()), 2)

    def test_the_tab_is_in_the_claims_area_and_says_what_approve_does(self):
        h = self.d.DASHBOARD_HTML
        self.assertIn("['Claims', ['submissions', 'resubmissions', 'denials', 'priority', 'claimlogs', 'surveillance', 'payerstatus']]", h)
        self.assertEqual(self.d.BOT_ROUTING['payerstatus']['name'], 'Payer Status')
        self.assertIn("title: 'B06 · Read only these claims', task: 'payer_status_review'", h)
        self.assertIn("input: {key: 'claims', list: true, placeholder: 'Claim numbers: 136, 2524, 4886'}", h)
        self.assertIn('<strong>Approve only records the decision — nothing is written in eCW</strong>', h)
        self.assertIn("sub('recorded only — not written in eCW')", h)
        self.assertIn('<option value="payer_status_review" data-bot="payerstatus">', h)
        for act in ('approve', 'reject', 'edit', 'reopen'):
            self.assertIn(f"btn('{act}', ", h)

    def test_no_service_and_no_schedule(self):
        names = os.listdir(os.path.join(ROOT, 'infra')) if os.path.isdir(os.path.join(ROOT, 'infra')) else os.listdir(ROOT)
        self.assertFalse([n for n in names if 'payerstatus' in n or 'payer_status' in n or 'payer-status' in n])


if __name__ == '__main__':
    unittest.main()
