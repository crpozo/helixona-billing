"""B09 — Expected Reimbursement and Variance Engine, phase B09A (docs/b09):
the three rules, on the claims the B06 read on 2026-12-17 and on the
example of the meeting. No patient's name is in this file.
"""
import json
import os
import unittest
from unittest import mock

from src.payerstatus import rules as b06rules, run as b06
from src.reimbursement import check, rules
import tests.test_payer_status_phase1 as P

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = rules.load()


def stored(cid, rows, detail, dos):
    """The claim as the B06 stores it."""
    pick = b06rules.choose(rows, b06rules.mdy(b06.to_mdy(dos)))
    prop = b06rules.propose(pick['choice'], detail, P.CFG, P.TODAY)
    prop['payer'] = 'Blue Shield'
    return b06.record(cid, {'payer': 'Blue Shield of California', 'status': 'Insurance Accepted', 'service_date': dos}, 'Patient number', pick, rows, detail, prop, '2026-12-17T20:00:00Z', 17)


C136 = stored('136', P.FIVE, P.D_136, '2025-08-14')
C2524 = stored('2524', P.ROWS_2524, P.D_2524, '2026-01-20')
C4886 = stored('4886', P.ROWS_4886, P.D_4886, '2026-04-23')


def claim(lines, payer='Blue Shield of California', status='FINALIZED', **kw):
    """lines: (code, billed, allowed, paid) in dollars."""
    c = lambda v: rules.cents(f'{v:.2f}')
    ls = [{'line': i, 'code': code, 'billed': c(b), 'allowed': c(a), 'paid': c(p)} for i, (code, b, a, p) in enumerate(lines, 1)]
    return {'payer': payer, 'payer_claim': 'X1', 'payer_status': status, 'lines': ls, 'billed': sum(l['billed'] for l in ls),
            'allowed': sum(l['allowed'] for l in ls), 'paid': sum(l['paid'] for l in ls), **kw}


class TheThreeClaimsTheB06Read(unittest.TestCase):
    def test_136_should_fight_under_50(self):
        got = rules.evaluate(C136, CFG)
        self.assertEqual((got['result'], got['flags']), (rules.SHOULD_FIGHT, [rules.FLAG_UNDER_50]))
        self.assertEqual((got['pct_allowed'], got['pct_paid']), (22.7, 2.1))
        self.assertEqual(got['why'], 'allowed is 22.7 % of billed, under 50.0 %')
        # Vitamin C: J3490 billed $900.00, allowed $266.23 (29.6 %) — paid
        # $0.00 because it went to the deductible. Not denied, not flagged.
        vit = [j for j in got['j3490'] if j['is'] == rules.VITAMIN_C]
        self.assertEqual([(j['line'], j['billed'], j['allowed'], j['pct_allowed'], j['denied']) for j in vit], [(2, 90000, 26623, 29.6, False)])
        self.assertTrue(got['rule2']['pass'])
        self.assertEqual({j['line']: j['is'] for j in got['j3490']}, {2: 'vitamin C', 3: 'B complex', 9: 'methylcobalamin', 13: rules.J3490_UNKNOWN_AMOUNT})
        self.assertEqual(got['data'], [rules.J3490_UNKNOWN_AMOUNT], 'a datum, not an alert')
        # 96374 was denied, and it is not in the list of administration codes.
        self.assertEqual(got['rule3'], {'pass': True, 'present': ['96365', '96367', '96368', '96375'], 'denied': []})

    def test_136_with_96374_in_the_list(self):
        got = rules.evaluate(C136, {**CFG, 'admin_codes': CFG['admin_codes'] + ['96374']})
        self.assertEqual(got['flags'], [rules.FLAG_UNDER_50, rules.FLAG_ADMIN_DENIED])
        self.assertIn('administration code denied (96374)', got['why'])

    def test_2524_and_4886_are_denials_not_underpayments(self):
        for c, n in ((C2524, 9), (C4886, 10)):
            got = rules.evaluate(c, CFG)
            self.assertEqual((got['result'], got['flags']), (rules.FULL_DENIAL, []), 'not counted as should fight')
            self.assertIn(f'nothing allowed on any of the {n} line(s)', got['why'])
            self.assertIn('B06', got['why'])
            self.assertEqual(got['pct_allowed'], 0.0)

    def test_what_the_b06_stores_is_enough(self):
        for c in (C136, C2524, C4886):
            self.assertEqual(rules.lines_complete(c['lines']), '')
            self.assertEqual(check.stored_fields(c)['missing for the rules'], 'nothing')
        self.assertTrue(set(rules.LINE_NEEDS) <= set(C136['lines'][0]))


class TheRules(unittest.TestCase):
    def test_the_example_of_the_meeting_no_fight(self):
        # Billed $2,742.50, paid $2,000; every administration code paid; a
        # J3490 of $125 (methylcobalamin) denied — cents, not worth a fight.
        got = rules.evaluate(claim([('96365', 325, 300, 300), ('J3490', 900, 800, 800), ('96375', 575, 400, 400), ('96367', 225, 200, 200),
                                    ('96366', 592.50, 300, 300), ('J3490', 125, 0, 0)]), CFG)
        self.assertEqual(got['billed'], 274250)
        self.assertEqual(got['paid'], 200000)
        self.assertEqual((got['result'], got['flags']), (rules.NO_FIGHT, []))
        self.assertEqual(got['not_worth'], [{'line': 6, 'is': 'methylcobalamin', 'billed': 12500}])

    def test_rule_1_on_allowed_not_on_paid(self):
        # Allowed 60 %, paid 10 % (the rest went to the deductible).
        c = claim([('96365', 1000, 600, 100)])
        self.assertEqual(rules.evaluate(c, CFG)['result'], rules.NO_FIGHT)
        got = rules.evaluate(c, {**CFG, 'basis': 'paid'})
        self.assertEqual((got['result'], got['rule1']['pct']), (rules.SHOULD_FIGHT, 10.0))
        # Exactly 50 % passes; a cent under does not.
        self.assertEqual(rules.evaluate(claim([('99213', 1000, 500, 500)]), CFG)['result'], rules.NO_FIGHT)
        self.assertEqual(rules.evaluate(claim([('99213', 1000, 499.99, 499.99)]), CFG)['flags'], [rules.FLAG_UNDER_50])
        self.assertEqual(rules.evaluate(claim([('99213', 1000, 450, 450)]), {**CFG, 'threshold': 0.4})['result'], rules.NO_FIGHT, 'the threshold is configuration')

    def test_rule_2_vitamin_c_denied(self):
        got = rules.evaluate(claim([('96365', 2000, 1800, 1800), ('J3490', 900, 0, 0)]), CFG)
        self.assertEqual((got['result'], got['flags']), (rules.SHOULD_FIGHT, [rules.FLAG_VITC_DENIED]), 'even with the claim over 50 %')
        self.assertIn('vitamin C denied (line 2)', got['why'])
        # A J3490 of an amount nobody listed is shown and never an alert.
        got = rules.evaluate(claim([('96365', 2000, 1800, 1800), ('J3490', 650, 0, 0)]), CFG)
        self.assertEqual((got['result'], got['data']), (rules.NO_FIGHT, [rules.J3490_UNKNOWN_AMOUNT]))
        got = rules.evaluate(claim([('96365', 2000, 1800, 1800), ('J3490', 650, 0, 0)]), {**CFG, 'j3490': {**CFG['j3490'], 'vitamin_c_amounts': ['900.00', '650.00']}})
        self.assertEqual(got['flags'], [rules.FLAG_VITC_DENIED], 'until its amount is in the list')

    def test_rule_3_an_administration_code_denied(self):
        for code in ('96365', '96366', '96367', '96368', '96375'):
            got = rules.evaluate(claim([('J3490', 900, 800, 800), (code, 300, 0, 0)]), CFG)
            self.assertEqual((got['result'], got['flags']), (rules.SHOULD_FIGHT, [rules.FLAG_ADMIN_DENIED]), code)
        self.assertEqual(rules.evaluate(claim([('J3490', 900, 800, 800), ('96374', 150, 0, 0)]), CFG)['result'], rules.NO_FIGHT, '96374 is not in the list yet')

    def test_what_is_not_looked_at(self):
        one = [('96365', 1000, 100, 100)]
        self.assertEqual(rules.evaluate(claim(one, payer='Anthem Blue Cross of California'), CFG)['result'], rules.IN_NETWORK_SKIPPED)
        self.assertEqual(rules.evaluate(claim(one, payer='Medicare Part B'), CFG)['result'], rules.IN_NETWORK_SKIPPED)
        self.assertEqual(rules.evaluate(claim(one, payer='Cigna'), CFG)['result'], rules.CIGNA_SKIPPED)
        self.assertEqual(rules.evaluate(claim(one, payer='United Healthcare'), CFG)['result'], rules.OTHER_PAYER_SKIPPED, 'phase A: Blue Shield only')
        self.assertEqual(rules.payer_scope('Blue Shield of California', CFG), '', '"blue cross" does not take Blue Shield with it')
        self.assertEqual(rules.evaluate(claim(one, status='IN PROCESS'), CFG)['result'], rules.NOT_FINALIZED)
        self.assertEqual(rules.evaluate({'payer': 'Blue Shield', 'outcome': 'NOT_FOUND_IN_PORTAL'}, CFG)['result'], rules.NO_PAYER_DATA)
        self.assertEqual(rules.evaluate(None, {**CFG, 'payers': []})['result'], rules.NO_PAYER_DATA)
        short = claim(one)
        short['billed'] += 100
        self.assertEqual(rules.evaluate(short, CFG)['result'], rules.READ_INCOMPLETE)
        gap = claim(one)
        gap['lines'][0]['allowed'] = None
        self.assertEqual(rules.evaluate(gap, CFG)['result'], rules.READ_INCOMPLETE)

    def test_every_threshold_and_list_is_in_the_file(self):
        with open(os.path.join(ROOT, 'data', 'reimbursement.json'), encoding='utf-8') as fh:
            raw = json.load(fh)
        self.assertEqual((raw['threshold'], raw['basis'], raw['cigna_threshold'], raw['min_worth_fighting']), (0.50, 'allowed', 0.40, '2.00'))
        self.assertEqual(raw['admin_codes'], ['96365', '96366', '96367', '96368', '96375'])
        self.assertEqual((raw['j3490']['other_amounts'], raw['j3490']['vitamin_c_amounts']), ({'125.00': 'methylcobalamin', '40.00': 'B complex'}, ['900.00']))
        self.assertEqual((raw['in_network'], raw['excluded'], raw['payers']), (['anthem', 'blue cross', 'medicare'], ['cigna'], ['blue shield']))
        self.assertEqual(rules.load(os.devnull)['threshold'], 0.5)
        src = open(os.path.join(ROOT, 'src', 'reimbursement', 'rules.py'), encoding='utf-8').read().split('def payer_scope', 1)[1]
        for literal in ('0.5', '96365', "'900", 'cigna', 'anthem'):
            self.assertNotIn(literal, src, 'no threshold or list in the rules themselves')

    def test_money(self):
        self.assertEqual((rules.cents('900.00'), rules.cents('$2,882.50'), rules.cents('40'), rules.cents('x')), (90000, 288250, 4000, None))
        self.assertEqual((rules.pct(65556, 288250), rules.pct(0, 100), rules.pct(5, 0)), (22.7, 0.0, None))


class TheCheckOnlyReads(unittest.TestCase):
    def test_from_the_b06s_table_and_nothing_else(self):
        table = mock.Mock()
        table.get_item.side_effect = lambda Key: {'Item': {'claim#136': C136, 'claim#2524': C2524, 'claim#4886': C4886}.get(Key['item_id'])} if Key['item_id'] != 'claim#9' else {}
        aws = mock.Mock()
        aws.dynamodb.Table.return_value = table
        said = []
        with mock.patch.object(check, '_say', side_effect=lambda label, value: said.append((label, value))):
            out = check.run_reimbursement_check(aws, {'claims': ['136', '2524', '4886', '9']})
        self.assertEqual(out['results'], {'136': rules.SHOULD_FIGHT, '2524': rules.FULL_DENIAL, '4886': rules.FULL_DENIAL, '9': rules.NO_PAYER_DATA})
        aws.dynamodb.Table.assert_called_once_with('helixona-payer-status')
        for method in ('put_item', 'update_item', 'delete_item'):
            getattr(table, method).assert_not_called()
        text = json.dumps(said, default=str, ensure_ascii=False)
        self.assertIn('…577002', text)
        self.assertNotIn('X00000577002', text, "the payer's claim number by its last six")
        self.assertNotIn('patient', text.lower().replace('patient responsibility', ''))

    def test_no_browser_no_portal_no_ecw(self):
        src = open(os.path.join(ROOT, 'src', 'reimbursement', 'check.py'), encoding='utf-8').read().split('"""', 2)[2]
        for word in ('get_page', 'login', 'portal.', 'import portal', 'BrowserManager', 'ecw_credentials', 'put_item', 'update_item', '_put('):
            self.assertNotIn(word, src)
        self.assertIs(check.WRITES, False)
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        branch = main.split("elif task_type == 'reimbursement_check':", 1)[1].split('\n    elif task_type', 1)[0]
        self.assertIn('run_reimbursement_check(aws_client, body)', branch)
        self.assertNotIn('BrowserManager', branch)
        import dashboard
        self.assertIn('<option value="reimbursement_check" data-bot="payerstatus">', dashboard.DASHBOARD_HTML)
        self.assertIn("task: 'reimbursement_check'", dashboard.DASHBOARD_HTML)

    def test_the_spec_is_in_the_repo(self):
        self.assertTrue(os.path.exists(os.path.join(ROOT, 'docs', 'b09', 'B09 - Implementation Spec.md')))


class FakeTable(P.FakeTable):
    def delete_item(self, Key):
        self.items.pop(Key['item_id'], None)


def aws_with(reviews, checks=None, ledger=None):
    """An AWS client whose tables are fakes: the B06's, the B09's, the ledger."""
    from src.reimbursement import run
    b06t, mine, led = FakeTable(), checks or FakeTable(), FakeTable()
    for cid, r in reviews.items():
        b06t.put_item(Item={'item_id': f'claim#{cid}', **r})
    for cid, c in (ledger or {}).items():
        led.put_item(Item={'item_id': f'claim#{cid}', 'claim_id': cid, **c})
    aws = mock.Mock()
    aws.dynamodb.Table.side_effect = lambda name: {b06.TABLE: b06t, run.TABLE: mine, 'helixona-claim-ledger': led}[name]
    aws.dynamodb.tables.all.return_value = [mock.Mock(**{'name': run.TABLE})]
    aws.dynamodb.tables.all.return_value[0].name = run.TABLE
    return aws, b06t, mine


class TheRun(unittest.TestCase):
    def setUp(self):
        from src.reimbursement import run
        self.run = run
        self.reviews = {'136': C136, '2524': C2524, '4886': C4886}

    def test_the_three_claims_named(self):
        aws, b06t, mine = aws_with(self.reviews, ledger={'136': {'status': 'Partial Payment', 'payer': 'Blue Shield of California'}})
        out = self.run.run_reimbursement(aws, {'claims': ['136', '2524', '4886', '77'], 'named_only': True})
        self.assertEqual(out['counts'], {rules.SHOULD_FIGHT: 1, rules.FULL_DENIAL: 2, rules.NO_PAYER_DATA: 1})
        it = mine.items['claim#136']
        self.assertEqual((it['result'], it['flags'], it['pct_allowed'], it['pct_paid'], it['payer_claim']), (rules.SHOULD_FIGHT, [rules.FLAG_UNDER_50], '22.7', '2.1', 'X00000577002'))
        self.assertEqual((it['billed'], it['allowed'], it['paid'], it['payment_in_ecw'], it['ecw_status']), (288250, 65556, 6029, True, 'Partial Payment'))
        self.assertEqual(mine.items['claim#77']['result'], rules.NO_PAYER_DATA, 'not looked up by the B06: no data — the B09 does not go to the portal')
        self.assertIn('B06 · Read only these claims', mine.items['claim#77']['why'])
        self.assertEqual(b06t.items['claim#136']['outcome'], 'DENIED_LINES', "the B06's own rows are not touched")
        self.assertNotIn('Roe', json.dumps(mine.items, default=str))
        self.assertEqual(self.run.run_reimbursement(aws, {'named_only': True}), {'ok': False, 'reason': 'no claim number was given'})

    def test_a_batch_takes_what_is_finalized_and_not_checked_yet(self):
        waiting = {**C136, 'payer_status': 'IN PROCESS'}
        other = {**C136, 'payer': 'Aetna'}
        gone = {'payer': 'Blue Shield of California', 'outcome': 'NOT_FOUND_IN_PORTAL', 'why': 'none found'}
        reviews = {**self.reviews, '50': waiting, '51': other, '52': gone}
        aws, _, mine = aws_with(reviews)
        out = self.run.run_reimbursement(aws, {})
        self.assertEqual(sorted(out['claims']), ['136', '2524', '4886'])
        self.assertIn('1 another payer', mine.items['_run']['steps']['claims'])
        self.assertIn('2 not finalized or not found by the B06', mine.items['_run']['steps']['claims'])
        # Again: nothing new to check.
        self.assertEqual(self.run.run_reimbursement(aws, {})['claims'], [])
        # The payer finalized another claim for 136 since: checked again.
        aws2, b06t, _ = aws_with({**self.reviews, '136': {**C136, 'payer_claim': 'X00000577003', 'processed': '2026-12-10'}}, checks=mine)
        self.assertEqual(self.run.run_reimbursement(aws2, {})['claims'], ['136'])
        self.assertEqual(sorted(self.run.run_reimbursement(aws2, {'redo': True})['claims']), ['136', '2524', '4886'], 'redo: all of them, after the lists change')

    def test_a_persons_word_stays_with_the_check_it_was_given_on(self):
        aws, _, mine = aws_with(self.reviews)
        self.run.run_reimbursement(aws, {'claims': ['136']})
        self.run.decide(mine, '136', 'no_fight', 'user a')
        self.run.run_reimbursement(aws, {'claims': ['136']})
        self.assertEqual((mine.items['claim#136']['human'], mine.items['claim#136']['decided_by']), (rules.NO_FIGHT, 'user a'))
        aws2, _, _ = aws_with({'136': {**C136, 'payer_claim': 'X00000577003', 'processed': '2026-12-10'}}, checks=mine)
        self.run.run_reimbursement(aws2, {'claims': ['136']})
        self.assertNotIn('human', mine.items['claim#136'])
        self.assertEqual(mine.items['claim#136']['history'][0]['human'], rules.NO_FIGHT)

    def test_deciding_only_records(self):
        aws, _, mine = aws_with(self.reviews)
        self.run.run_reimbursement(aws, {'claims': ['136', '2524', '77']})
        got = self.run.decide(mine, '136', 'should_fight', 'user a')
        self.assertEqual((got['human'], mine.items['claim#136']['result']), (rules.SHOULD_FIGHT, rules.SHOULD_FIGHT), "the bot's result stays beside it")
        self.assertEqual(self.run.decide(mine, '2524', 'should_fight', 'user a')['human'], rules.SHOULD_FIGHT, 'a person may send a full denial to the fight list')
        self.assertEqual(self.run.decide(mine, '136', 'clear', 'user a')['human'], '')
        for cid, act in (('77', 'no_fight'), ('999', 'no_fight'), ('136', 'appeal')):
            with self.assertRaises(ValueError):
                self.run.decide(mine, cid, act, 'user a')
        src = open(os.path.join(ROOT, 'src', 'reimbursement', 'run.py'), encoding='utf-8').read().split('"""', 2)[2]
        for word in ('get_page', 'BrowserManager', 'login', 'portal.find', 'portal.search', 'import portal', 'ecw_credentials', 'sqs', 'send_message', 'open_claim'):
            self.assertNotIn(word, src)
        self.assertIs(self.run.WRITES_TO_ECW, False)
        self.assertIs(self.run.WRITES_TO_PORTAL, False)
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        branch = main.split("elif task_type == 'reimbursement_review':", 1)[1].split('\n    elif task_type', 1)[0]
        self.assertIn('run_reimbursement(aws_client, body)', branch)
        self.assertNotIn('BrowserManager', branch)


class TheTab(unittest.TestCase):
    def setUp(self):
        import dashboard
        from src.reimbursement import run
        self.d = dashboard
        aws, _, self.t = aws_with({'136': C136, '2524': C2524, '4886': C4886, '60': {**C136, 'payer': 'United Healthcare'}})
        run.run_reimbursement(aws, {'claims': ['136', '2524', '4886', '60', '77']})
        p = mock.patch.object(dashboard, 'dynamodb', mock.Mock(Table=lambda name: self.t))
        p.start()
        self.addCleanup(p.stop)
        dashboard._reimbursement_cache['data'] = None
        self.c = dashboard.app.test_client()
        self.here = {'REMOTE_ADDR': '127.0.0.1'}

    def test_the_api(self):
        data = self.c.get('/api/reimbursement?fresh=1', environ_base=self.here).get_json()
        self.assertEqual(data['summary'], {'checked': 5, 'should_fight': 1, 'no_fight': 0, 'full_denial': 2, 'no_data': 1, 'other_payer': 1, 'to_look': 1, 'decided': 0, 'disagree': 0})
        r = data['rows'][0]
        self.assertEqual((r['claim_id'], r['billed'], r['allowed'], r['paid'], r['pct_allowed'], r['pct_paid'], r['processed']), ('136', '2882.50', '655.56', '60.29', 22.7, 2.1, '11/26/2026'))
        self.assertEqual(r['j3490'][0], {'line': 2, 'is': 'vitamin C', 'billed': '900.00', 'allowed': '266.23', 'paid': '0.00', 'pct_allowed': 29.6, 'denied': False})
        self.assertEqual((r['rule1']['pass'], r['rule2']['pass'], r['rule3']['pass'], r['admin_present']), (False, True, True, '96365 96367 96368 96375'))
        self.assertEqual((data['threshold'], data['basis']), (0.5, 'allowed'))
        self.assertNotIn('patient', json.dumps(data).lower())

    def test_a_persons_decision_through_the_api(self):
        r = self.c.post('/api/reimbursement/decision', json={'claim_id': '136', 'action': 'no_fight'}, environ_base=self.here)
        self.assertEqual(r.get_json(), {'ok': True, 'claim_id': '136', 'human': rules.NO_FIGHT, 'written_anywhere_else': False})
        sm = self.c.get('/api/reimbursement', environ_base=self.here).get_json()['summary']
        self.assertEqual((sm['should_fight'], sm['no_fight'], sm['decided'], sm['disagree']), (0, 1, 1, 1), "the person's word counts, and the page sees it at once")
        self.assertEqual(self.t.items['claim#136']['decided_by'], 'dashboard (PIN)')
        self.assertTrue(self.t.items['claim#136']['decided_at'])
        for bad in ({'claim_id': '77', 'action': 'no_fight'}, {'claim_id': '136', 'action': 'appeal'}, {'claim_id': 'x', 'action': 'no_fight'}):
            self.assertEqual(self.c.post('/api/reimbursement/decision', json=bad, environ_base=self.here).status_code, 400)
        fn = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read().split('def api_reimbursement_decision():', 1)[1].split('\n@app.route', 1)[0]
        self.assertNotIn('send_message', fn)

    def test_whoever_only_looks_cannot_decide(self):
        d = self.d
        with mock.patch.object(d, 'VIEWER_PIN', '4321'), mock.patch.object(d, 'admin_key', return_value='k'):
            c = d.app.test_client()
            out = {'REMOTE_ADDR': '203.0.113.9'}
            c.post('/pin', data={'pin': '4321'}, environ_base=out)
            self.assertEqual(c.get('/api/reimbursement', environ_base=out).status_code, 200)
            self.assertEqual(c.post('/api/reimbursement/decision', json={'claim_id': '136', 'action': 'no_fight'}, environ_base=out).status_code, 403)

    def test_the_csv(self):
        text = self.c.get('/api/reimbursement.csv', environ_base=self.here).get_data(as_text=True)
        self.assertEqual(len(text.strip().splitlines()), 6)
        one = self.c.get('/api/reimbursement.csv?show=should_fight', environ_base=self.here).get_data(as_text=True).strip().splitlines()
        self.assertEqual(len(one), 2)
        self.assertIn('FLAG_UNDER_50', one[1])
        self.assertEqual(len(self.c.get('/api/reimbursement.csv?show=full_denial', environ_base=self.here).get_data(as_text=True).strip().splitlines()), 3)

    def test_the_tab_is_in_payments(self):
        h = self.d.DASHBOARD_HTML
        self.assertIn("['Payments', ['eob', 'posting', 'reimbursement']]", h)
        self.assertEqual(self.d.BOT_ROUTING['reimbursement']['name'], 'Reimbursement')
        self.assertIn("title: 'B09 · Check these claims', task: 'reimbursement_review'", h)
        self.assertIn('<option value="reimbursement_review" data-bot="reimbursement">', h)
        for label in ("tile('should fight'", "tile('no fight'", "tile('full denial'", "tile('no data'", "tile('other payer'"):
            self.assertIn(label, h)
        self.assertIn("btn('should_fight', 'Should fight') + btn('no_fight', 'No fight')", h)
        self.assertIn('only record a person\'s decision</strong> — nothing is written in eCW or in the portal', h)
        names = os.listdir(os.path.join(ROOT, 'infra')) if os.path.isdir(os.path.join(ROOT, 'infra')) else os.listdir(ROOT)
        self.assertFalse([n for n in names if 'reimbursement' in n], 'no service, no schedule')


if __name__ == '__main__':
    unittest.main()
