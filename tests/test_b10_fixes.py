"""B10, 2026-12-18 — three things set right in Remittance and Posting, and
one thing nobody may ever press (docs/b10):

  * a payment with Unposted UNDER zero is not "posted and matching";
  * a payment that could not be read back after the commit is not "posted";
  * every unposted 835 is told apart by whether eCW already has the
    payment — E-post on one that has would enter the payment twice;
  * no code presses E-post or "Mark as Post".
"""
import ast
import os
import re
import unittest
from unittest import mock

from src.checks import reconcile as rec
from src.eob import post, ready

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BS = [{'check_eft': '31400001', 'check_amount': '30.77', 'check_status': 'Cashed', 'check_date': '10/20/2026', 'cashed_date': '11/02/2026'}]


class UnpostedUnderZero(unittest.TestCase):
    def one(self, unposted):
        rows, sm = rec.reconcile([], BS, [{'check_no': '31400001', 'amount': '30.77', 'posted': '770.13', 'unposted': unposted, 'payment_id': '9'}])
        return rows[0], sm

    def test_it_is_not_posted_and_matching(self):
        r, sm = self.one('-739.36')          # the adjusted payment of the B10d call: 30.77 − 770.13
        self.assertEqual(r['verdict'], 'unposted negative')
        self.assertIn('unposted negative: possible adjusted payment / overpayment', r['flags'])
        self.assertEqual((sm['posted'], sm['unposted'], sm['unposted_negative']), (0, 0, 1))

    def test_zero_is_posted_and_above_zero_is_unposted_as_before(self):
        self.assertEqual(self.one('0.00')[0]['verdict'], 'posted')
        self.assertEqual(self.one('')[0]['verdict'], 'posted')
        self.assertEqual(self.one('12.00')[0]['verdict'], 'unposted')
        self.assertEqual(self.one('0.00')[0]['flags'].count(rec.NEGATIVE_FLAG), 0)

    def test_it_needs_attention_everywhere(self):
        import dashboard
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn("const checkMismatch = r => ['not in eCW', 'unposted', 'unposted negative'].includes(r.verdict)", d)
        self.assertIn("r.get('verdict') in ('not in eCW', 'unposted', 'unposted negative')", d)
        self.assertIn("r.verdict === 'posted' && !(r.flags || []).some(f => f !== 'other payer')", d, '"posted & matching" is the verdict posted, and this is another')
        self.assertIn("tile('unposted under zero', sm.unposted_negative, 'unposted negative'", dashboard.DASHBOARD_HTML)
        # Posting's queue: a person, with the reason.
        r, _ = self.one('-739.36')
        stage, why = ready.stage_of({'check_amount': '30.77', 'check_status': 'Cashed'}, r)
        self.assertEqual(stage, 'needs a person')
        self.assertIn('under zero', why)
        # And the next run asks eCW again about it, as it does for "unposted".
        run = open(os.path.join(ROOT, 'src', 'checks', 'run.py'), encoding='utf-8').read()
        self.assertIn("if it.get('verdict') in ('posted', 'unposted', 'unposted negative', 'not in eCW')}", run)
        self.assertIn("settled = {ck: it for ck, it in known.items() if it.get('in_ecw') and it.get('verdict') == 'posted'}", run)

    def test_the_bank_does_not_take_it_for_posted(self):
        src = open(os.path.join(ROOT, 'src', 'checks', 'bank.py'), encoding='utf-8').read()
        self.assertIn("'posted': str(r.get('verdict') or '') == 'posted',", src)


class NotReadBackIsNotPosted(unittest.TestCase):
    def test_the_result_is_an_error_to_check_by_hand(self):
        body = open(os.path.join(ROOT, 'src', 'eob', 'post.py'), encoding='utf-8').read()
        tail = body[body.index('def post_check('):].split('\ndef ', 1)[0]
        self.assertIn("if unposted is None or _d(unposted) is None:", tail)
        self.assertIn("return {'status': UNVERIFIED,", tail)
        self.assertIn('posted? not read back — check by hand', tail)
        self.assertNotIn("' · not read back'", body)
        self.assertEqual(post.UNVERIFIED, 'unverified')
        # "posted" is said in one place, and only with Unposted read as 0.
        self.assertEqual(tail.count("'status': 'posted'"), 1)
        self.assertIn("· Unposted 0.00{tail}", tail)

    def test_it_counts_as_posted_nowhere(self):
        table = mock.Mock()
        post._record(table, '31400001', {'status': post.UNVERIFIED, 'reason': 'x'}, True)
        vals = table.update_item.call_args.kwargs['ExpressionAttributeValues']
        self.assertIs(vals[':p'], False, 'posted_in_ecw stays false')
        body = open(os.path.join(ROOT, 'src', 'eob', 'post.py'), encoding='utf-8').read()
        self.assertIn("if res['status'] in ('posted', 'existing'):", body, "the claim's own record is marked only then")
        eob = {'check_amount': '30.77', 'check_status': 'Cashed', 'posted_in_ecw': False, 'post_result': {'status': 'unverified', 'reason': 'posted? not read back — check by hand'}}
        stage, why = ready.stage_of(eob, {})
        self.assertEqual((stage, why), ('needs a person', 'posted? not read back — check by hand'))
        # Even if an older build had marked it posted_in_ecw, the status decides.
        self.assertEqual(ready.stage_of({**eob, 'posted_in_ecw': True}, {})[0], 'needs a person')


class EveryUnposted835AgainstEcwsPayment(unittest.TestCase):
    ERAS = [{'check_no': '31400001', 'amount': '30.77', 'era_file': '664', 'payer': 'BLUE SHIELD OF CALIFORNIA', 'dated': '09/01/2026'},
            {'check_no': '31400002', 'amount': '55.00', 'era_file': '665', 'payer': 'BLUE SHIELD OF CALIFORNIA', 'dated': '09/02/2026'},
            {'check_no': '31400003', 'amount': '10.00', 'era_file': '666', 'payer': 'BLUE SHIELD OF CALIFORNIA', 'dated': '09/03/2026'}]

    def test_paid_in_ecw_or_not_or_not_looked_up(self):
        pay = [{'check_no': '31400001', 'amount': '30.77', 'posted': '30.77', 'unposted': '0.00'}]
        rows, sm = rec.reconcile([], [], pay, ecw_checked={'31400001', '31400002'}, eras=self.ERAS)
        by = {r['check_number']: r for r in rows}
        self.assertIn('ERA unposted, payment already in eCW', by['31400001']['flags'])
        self.assertIn('ERA unposted, no payment in eCW', by['31400002']['flags'])
        self.assertIn('ERA unposted, eCW not looked up for this check', by['31400003']['flags'])
        self.assertEqual((sm['era_paid_in_ecw'], sm['era_no_payment'], sm['era_not_looked']), (1, 1, 1))
        # The payment posted by hand: the 835 is no longer "not posted" money,
        # it is a duplicate waiting to happen.
        self.assertNotIn('835 in eCW, not posted', by['31400001']['flags'])
        self.assertIn('835 in eCW, not posted', by['31400002']['flags'])

    def test_the_835s_checks_are_looked_up_in_payments(self):
        run = open(os.path.join(ROOT, 'src', 'checks', 'run.py'), encoding='utf-8').read()
        self.assertIn("| {norm_check(it.get('check_number')) for it in scan_all(table) if it.get('in_era')})", run)

    def test_the_dashboard_says_do_not_e_post(self):
        import dashboard
        h = dashboard.DASHBOARD_HTML
        self.assertIn("tile('835 unposted, payment in eCW', sm.era_paid_in_ecw, '835 paid'", h)
        self.assertIn("tile('835 unposted, no payment in eCW', sm.era_no_payment, '835 not paid'", h)
        self.assertIn('<strong>Do not E-post it</strong>', h)


class NobodyPressesEPost(unittest.TestCase):
    """E-post and "Mark as Post" apply an 835's payments in eCW. Blue
    Shield's 835s sit unposted while the team posts the same payments by
    hand: pressing either would enter them twice. No code may."""
    RX = re.compile(r'\be-?post\b|mark\s*as\s*post(ed)?|markaspost|importera', re.I)

    def strings_that_could_be_pressed(self, path):
        tree = ast.parse(open(path, encoding='utf-8').read())
        skip = set()
        for node in ast.walk(tree):
            # A docstring says what is not done; a NEVER_PRESS list names it.
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body and isinstance(node.body[0], ast.Expr) \
                    and isinstance(getattr(node.body[0], 'value', None), ast.Constant):
                skip.add(id(node.body[0].value))
            if isinstance(node, ast.Assign) and any('NEVER' in getattr(t, 'id', '') for t in node.targets):
                skip.update(id(n) for n in ast.walk(node))
        return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip and self.RX.search(n.value)]

    def test_no_code_names_it_as_something_to_click(self):
        found = {}
        for folder, _, files in os.walk(os.path.join(ROOT, 'src')):
            for name in files:
                if name.endswith('.py'):
                    hits = self.strings_that_could_be_pressed(os.path.join(folder, name))
                    # Words to a person in a log or on a page are not a click.
                    hits = [h for h in hits if not re.search(r'not pressed|never|do not|is not|nothing', h, re.I)]
                    if hits:
                        found[name] = [h[:80] for h in hits]
        self.assertEqual(found, {})

    def test_it_is_on_the_list_of_what_is_never_pressed(self):
        from src.b10 import probe_era
        for label in ('E-Post', 'ePost', 'Mark as Post', 'Import ERA'):
            self.assertIn(label, probe_era.NEVER_PRESS)
        era = open(os.path.join(ROOT, 'src', 'checks', 'ecw_era.py'), encoding='utf-8').read()
        clicks = set(re.findall(r"_click_text\(page, ([^,]+),", era))
        self.assertEqual(clicks, {"['Billing']", "['ERA']", 'FILTER_LABELS', 'NEXT_LABELS'}, 'every click the ERA reader makes, named')
        self.assertNotIn('Post', ' '.join(era.split('NEXT_LABELS = ', 1)[1].split('\n', 1)[0:1]))


if __name__ == '__main__':
    unittest.main()
