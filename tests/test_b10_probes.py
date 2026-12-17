"""B10 probes (docs/b10): UHC's portal and eCW's unposted ERAs — looked at,
never written. No patient's name and no real number is in this file.
"""
import json
import os
import re
import unittest
from datetime import date
from unittest import mock

from src.b10 import probe_era, probe_uhc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def src_of(name):
    return open(os.path.join(ROOT, 'src', 'b10', name), encoding='utf-8').read()


class FakePage:
    """A page by its visible boxes and its text."""
    def __init__(self, kinds=(), text='', url='https://identity.example/login', names=''):
        self.kinds, self.text, self.url, self.names = list(kinds), text, url, names
        self.filled, self.clicked = [], []
        self.keyboard = mock.Mock()
        self.context = mock.Mock(pages=[self])

    def query_selector_all(self, sel):
        page = self

        class Box:
            def __init__(self, kind): self.kind = kind
            def is_visible(self): return True
            def get_attribute(self, k): return self.kind if k == 'type' else (page.names if k in ('name', 'id') else None)
            def input_value(self): return ''
            def fill(self, v): page.filled.append(self.kind)
        return [Box(k) for k in self.kinds]

    def inner_text(self, sel):
        return self.text

    def locator(self, *a, **kw):
        loc = mock.Mock()
        loc.filter.return_value.count.return_value = 0
        return loc

    def goto(self, url, **kw):
        pass

    def evaluate(self, js, *a):
        return {}


class UHCIsLookedAtAndNothingMore(unittest.TestCase):
    def test_the_state_of_the_page(self):
        st = probe_uhc.state_of
        self.assertEqual(st(FakePage(['text', 'password'], 'Sign in with your One Healthcare ID')), 'login')
        self.assertEqual(st(FakePage(['text'], 'One Healthcare ID', names='username')), 'login')
        for words in ("We'll call the phone number on file to verify it's you", 'Enter the security code we sent', 'Choose how to confirm your identity',
                      'Two-step verification', 'Answer your security question'):
            self.assertEqual(st(FakePage([], words)), 'verification', words)
        self.assertEqual(st(FakePage([], 'UnitedHealthcare Provider Portal  Claims & Payments  Eligibility  Sign Out', url='https://secure.uhcprovider.com/home')), 'inside')
        self.assertEqual(st(FakePage([], 'We are down for maintenance')), 'other')

    def test_without_credentials_nothing_is_typed(self):
        aws = mock.Mock()
        aws.get_secret.side_effect = RuntimeError('ResourceNotFoundException')
        page = FakePage(['text', 'password'], 'Sign in')
        said = []
        with mock.patch.object(probe_uhc, '_say', side_effect=lambda l, v: said.append((l, v))), mock.patch.object(probe_uhc.time, 'sleep'):
            out = probe_uhc.run_uhc_probe(aws, {}, get_page=lambda: page)
        self.assertEqual(out, {'ok': True, 'state': 'login', 'credentials': False})
        self.assertEqual(page.filled, [])
        aws.get_secret.assert_called_once_with('uhc_credentials')
        self.assertIn('nothing will be typed', json.dumps(said))

    def test_a_verification_is_not_attempted(self):
        aws = mock.Mock()
        aws.get_secret.return_value = {'username': 'u', 'password': 'p'}
        page = FakePage([], "For your security we'll call you to verify. Call me  Text me")
        said = []
        with mock.patch.object(probe_uhc, '_say', side_effect=lambda l, v: said.append((l, v))), mock.patch.object(probe_uhc.time, 'sleep'), \
                mock.patch.object(probe_uhc, '_click_words') as click:
            out = probe_uhc.run_uhc_probe(aws, {}, get_page=lambda: page)
        self.assertEqual(out, {'ok': True, 'state': 'verification'})
        click.assert_not_called()
        self.assertEqual(page.filled, [])
        self.assertIn('NOT attempted', json.dumps(said))
        for word in ('Call me', 'Text me', 'Send code', 'Verify'):
            self.assertIn(word, probe_uhc.NEVER_PRESS)
        code = src_of('probe_uhc.py')
        self.assertIn('if w in NEVER_PRESS:', code.split('def _click_words', 1)[1].split('\ndef ', 1)[0])

    def test_each_field_is_typed_once_at_most(self):
        # The form comes back after the password (wrong, or the page is
        # slow): it is not tried again — a second wrong try counts against
        # an account the office uses.
        page = FakePage(['text', 'password'], 'Sign in')
        with mock.patch.object(probe_uhc.time, 'sleep'), mock.patch.object(probe_uhc.time, 'time', side_effect=iter(range(0, 100000, 40))):
            steps = probe_uhc.sign_in(page, {'username': 'u', 'password': 'p'})
        self.assertEqual(page.filled, ['text', 'password'])
        self.assertIn('the form came back after the password — not tried again', steps)

    def test_a_number_is_said_by_its_shape(self):
        self.assertEqual(probe_uhc.shape('AB123456789'), '2 letters + 9 digits')
        got = probe_uhc.fields_in('Check Number: QK12345678  Payment Amount $120.50  Transaction Number 1TR99887766 0012  Patient Control Number 77  '
                                  'Procedure 96365 Allowed Deductible PR-2 CO45')
        self.assertEqual(got['shape of the numbers (never the value)'], {'check or payment number': '2 letters + 8 digits', 'trace / transaction number': '1 digit + 2 letters + 8 digits + 1 space + 4 digits'})
        self.assertTrue(all(got['present'][k] for k in ('check or payment number', 'payment amount', 'patient control number', 'allowed', 'reason codes (PR / CO / PI)')))
        text = json.dumps(got)
        for value in ('QK12345678', '1TR99887766', '120.50'):
            self.assertNotIn(value, text)

    def test_nothing_is_kept_and_nothing_is_written(self):
        code = src_of('probe_uhc.py').split('"""', 2)[2]
        self.assertIn('d.delete()', code)
        self.assertIn('os.remove(path)', code)
        for word in ('upload_to_s3', 'put_item', 'save_as(', 'put_object', "open(path, 'w"):
            self.assertNotIn(word, code)
        # The page is described by its labels; no value of a box is read.
        self.assertNotIn('.value', probe_uhc.DESCRIBE_JS.replace('el.value || ', '').replace("e.value", ''))
        self.assertNotIn('td', probe_uhc.TABLE_JS.split('return {')[1], 'of the list: headers and a count, no cell')
        for line in re.findall(r"_say\((.*)", code):
            self.assertNotIn("creds.get('password')", line)
            self.assertNotIn("creds.get('username')", line)

    def test_a_profile_of_its_own(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        branch = main.split("elif task_type == 'b10_probe_uhc':", 1)[1].split('\n    elif task_type', 1)[0]
        self.assertIn('_browser.PROFILE_DIR = _browser.profile_dir_for(PROFILE)', branch)
        self.assertGreaterEqual(branch.count('_browser.PROFILE_DIR = own'), 2, "the bot's own profile is put back")
        self.assertNotIn('_perform_ecw_login', branch, 'eCW is not opened')
        from src.ecw import browser
        self.assertTrue(browser.profile_dir_for('uhc').endswith('browser-profile-uhc'))


class TheERAsAreCountedNotPosted(unittest.TestCase):
    def test_by_payer_age_and_method(self):
        eras = [{'payer': 'Anthem Blue Cross', 'amount': '120.50', 'dated': '12/01/2026', 'method': 'ACH'},
                {'payer': 'Anthem Blue Cross', 'amount': '10.00', 'dated': '08/01/2026', 'method': 'ACH'},
                {'payer': 'Medicare Part B', 'amount': '55', 'dated': '12/15/2026', 'method': 'CHK'}, {'payer': '', 'amount': '', 'dated': ''}]
        got = probe_era.summarize(eras, date(2026, 12, 17))
        self.assertEqual((got['unposted'], got['total'], got['undated']), (4, '$185.50', 1))
        self.assertEqual(got['by_age'], {'0–7 days': 1, '8–30 days': 1, '31–60 days': 0, '61–90 days': 0, 'over 90 days': 1})
        self.assertEqual(got['by_payer'][0], {'payer': 'Anthem Blue Cross', 'eras': 2, 'amount': '$130.50', 'oldest (days)': 138, 'newest (days)': 16})
        self.assertEqual(got['by_method'], {'ACH': 2, 'CHK': 1, '(none shown)': 1})

    def test_e_post_is_never_pressed(self):
        code = src_of('probe_era.py').split('"""', 2)[2]
        self.assertIn('E-Post', probe_era.NEVER_PRESS)
        for word in ('_click_text', '.click(', 'importEra', 'ePost('):
            self.assertNotIn(word, code)
        self.assertIn('ecw_era.list_unposted(page, navigate=False', code, 'the reader Remittance already uses')
        for word in ('put_item', 'update_item', '_put('):
            self.assertNotIn(word, code)

    def test_a_list_that_was_not_read_concludes_nothing(self):
        aws = mock.Mock()
        said = []
        with mock.patch.object(probe_era, '_say', side_effect=lambda l, v: said.append((l, v))), mock.patch.object(probe_era.ecw_era, 'open_era', return_value=True), \
                mock.patch.object(probe_era, '_read_grid', return_value=(['STATUS', 'FILE', 'TRACE#', 'AMOUNT'], [], True)), \
                mock.patch.object(probe_era.ecw_era, 'list_unposted', return_value=None):
            out = probe_era.run_era_probe(aws, {}, login=lambda *a: True, get_page=lambda: mock.Mock(evaluate=lambda js: ['Filter']))
        self.assertEqual(out, {'ok': False, 'reason': 'list not read'})
        self.assertIn('nothing is concluded', json.dumps(said))


class Wiring(unittest.TestCase):
    def test_the_probes_are_offered_and_the_spec_is_kept(self):
        import dashboard
        h = dashboard.DASHBOARD_HTML
        for task in ('b10_probe_era', 'b10_probe_uhc'):
            self.assertIn(f'<option value="{task}" data-bot="reimbursement">', h)
            self.assertIn(f"task: '{task}'", h)
        self.assertIn("the bot stops without attempting it. Continue?'", h)
        self.assertTrue(os.path.exists(os.path.join(ROOT, 'docs', 'b10', 'B10 - Implementation Spec (gaps).md')))
        names = os.listdir(os.path.join(ROOT, 'infra')) if os.path.isdir(os.path.join(ROOT, 'infra')) else os.listdir(ROOT)
        self.assertFalse([n for n in names if 'uhc' in n.lower() or 'b10_probe' in n], 'no service, no schedule')


if __name__ == '__main__':
    unittest.main()
