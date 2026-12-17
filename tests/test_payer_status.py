"""B06 — Payer Status Inquiry Assistant, phase 0 (docs/b06): the rules that
need no browser, and that the probe only reads.

The acceptance case is claim 136 as the call of 2026-12-09 showed it: five
claims of the payer for one visit, and the fourteen lines of the one taken.
No patient's name, member ID or address is in this file; the payer's claim
numbers are stand-ins that end as the real ones do.
"""
import os
import random
import re
import json
import unittest
from unittest import mock
from datetime import date

from src.payerstatus import portal, probe, rules

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOS = date(2025, 8, 14)


def row(number, modified, marks, billed, paid, resp, dos=DOS):
    return {'number': number, 'status': 'FINALIZED', 'modified': modified, 'marks': set(marks), 'dos': dos,
            'billed': rules.cents(billed), 'paid': rules.cents(paid), 'resp': rules.cents(resp)}


# Section 3.4: the five claims the portal lists for eCW claim 136.
FIVE = [
    row('X00000552400', date(2026, 11, 26), ['denied'], '2,882.50', '0.00', '0.00'),
    row('X00000577002', date(2026, 11, 26), ['adjusted'], '2,882.50', '60.29', '2,464.78'),
    row('X00000577001', date(2026, 11, 25), ['adjusted'], '1,250.00', '0.00', '950.00'),
    row('X00000773100', date(2026, 4, 18), ['denied'], '1,250.00', '0.00', '0.00'),
    row('X00000577000', date(2026, 4, 16), ['denied', 'adjusted'], '1,420.00', '0.00', '0.00'),
]
# Section 3.5: line · code · units · billed · allowed · deductible · copay · co-ins · paid.
LINES_136 = [(1, '96365', 1, 325.00, 67.81, 67.81, 0, 0, 0), (2, 'J3490', 1, 900.00, 266.23, 266.23, 0, 0, 0), (3, 'J3490', 1, 40.00, 16.00, 16.00, 0, 0, 0),
             (4, 'J0612', 1, 27.50, 0.04, 0.04, 0, 0, 0), (5, '96375', 5, 575.00, 107.70, 107.70, 0, 0, 0), (6, 'J0640', 1, 100.00, 5.77, 5.77, 0, 0, 0),
             (7, 'J3475', 1, 20.00, 0.73, 0.73, 0, 0, 0), (8, 'J1955', 1, 70.00, 24.75, 24.75, 0, 0, 0), (9, 'J3490', 1, 125.00, 50.00, 45.93, 0, 2.04, 2.03),
             (10, 'J3415', 2, 40.00, 27.78, 0, 0, 13.89, 13.89), (11, '96368', 1, 185.00, 17.79, 0, 0, 8.90, 8.89), (12, '96367', 1, 225.00, 30.96, 0, 0, 15.48, 15.48),
             (13, 'J3490', 1, 100.00, 40.00, 0, 0, 20.00, 20.00), (14, '96374', 1, 150.00, 0.00, 0, 0, 0, 0)]


def lines():
    c = lambda v: rules.cents(f'{v:.2f}')
    return [{'line': n, 'code': code, 'units': str(u), 'billed': c(b), 'allowed': c(a), 'deductible': c(d), 'copay': c(cp), 'coinsurance': c(ci), 'paid': c(p)}
            for n, code, u, b, a, d, cp, ci, p in LINES_136]


DETAIL = {'billed': rules.cents('2,882.50'), 'allowed': rules.cents('655.56'), 'resp': rules.cents('2,464.78'), 'paid': rules.cents('60.29')}


class WhichOfThePayersClaims(unittest.TestCase):
    def test_claim_136_the_adjusted_one_of_the_latest_date(self):
        got = rules.choose(FIVE, DOS)
        self.assertEqual((got['code'], got['choice']['number']), ('', 'X00000577002'))
        self.assertIn('the adjusted one, not the denied', got['rule'])
        self.assertIn('11/26/2026', got['rule'])
        self.assertEqual(rules.short(got['choice']['number']), '…577002')

    def test_the_place_in_the_list_decides_nothing(self):
        # In one frame of the recording the adjusted row of 11/26 came first,
        # in another the denied one.
        for seed in range(12):
            rows = list(FIVE)
            random.Random(seed).shuffle(rows)
            self.assertEqual(rules.choose(rows, DOS)['choice']['number'], 'X00000577002')

    def test_only_a_denied_claim_on_the_latest_date(self):
        got = rules.choose([FIVE[3], FIVE[4]], DOS)
        self.assertEqual((got['choice']['number'], got['code']), ('X00000773100', ''))
        self.assertIn('denied', got['rule'])

    def test_different_dates_the_most_recent(self):
        self.assertEqual(rules.choose([FIVE[2], FIVE[3], FIVE[4]], DOS)['choice']['number'], 'X00000577001')

    def test_what_does_not_fit_is_for_a_person(self):
        two = [FIVE[1], dict(FIVE[1], number='X00000999002')]
        self.assertEqual(rules.choose(two, DOS)['code'], rules.AMBIGUOUS_PAYER_CLAIM)
        both_denied = [FIVE[0], dict(FIVE[0], number='X00000999400')]
        self.assertEqual(rules.choose(both_denied, DOS)['code'], rules.AMBIGUOUS_PAYER_CLAIM)
        self.assertIsNone(rules.choose(two, DOS)['choice'])

    def test_claims_of_another_visit_are_not_this_claims(self):
        other = [dict(r, dos=date(2025, 9, 1)) for r in FIVE]
        self.assertEqual(rules.choose(other, DOS)['code'], rules.NOT_FOUND_IN_PORTAL)
        self.assertEqual(rules.choose([], DOS)['code'], rules.NOT_FOUND_IN_PORTAL)
        mixed = other[:2] + [FIVE[3]]
        self.assertEqual(rules.choose(mixed, DOS)['choice']['number'], 'X00000773100')

    def test_the_marks_as_the_portal_writes_them(self):
        self.assertEqual(rules.marks_of('X577000 (denied)(adjusted)'), {'denied', 'adjusted'})
        self.assertEqual(rules.marks_of('X577002 (Adjusted)', 'FINALIZED 11/26/2026'), {'adjusted'})
        self.assertEqual(rules.marks_of('X1'), set())


class TheDetailIsReadWholeOrNotAtAll(unittest.TestCase):
    def test_the_fourteen_lines_add_up(self):
        tot = rules.totals(lines())
        self.assertEqual({k: rules.dollars(v) for k, v in tot.items()},
                         {'billed': '$2,882.50', 'allowed': '$655.56', 'deductible': '$534.96', 'copay': '$0.00', 'coinsurance': '$60.31', 'paid': '$60.29'})
        self.assertEqual(rules.read_whole(DETAIL, lines()), '')
        # Billed − paid − the contractual adjustment = the patient's share.
        self.assertEqual(DETAIL['billed'] - DETAIL['paid'] - rules.cents('357.43'), DETAIL['resp'])

    def test_a_line_missing_is_not_a_reading(self):
        why = rules.read_whole(DETAIL, lines()[:-2])
        self.assertIn('adds up to', why)
        self.assertEqual(rules.read_whole(DETAIL, []), 'no line of the claim was read')
        broken = lines()
        broken[3]['allowed'] = None
        self.assertIn('line 4', rules.read_whole(DETAIL, broken))
        self.assertIn('Amount paid was not read', rules.read_whole({**DETAIL, 'paid': None}, lines()))

    def test_allowed_zero_is_denied_and_four_cents_is_not(self):
        denied = rules.denied_lines(lines())
        self.assertEqual([(l['line'], l['code']) for l in denied], [(14, '96374')])
        self.assertEqual(lines()[3]['allowed'], 4, 'line 4, J0612: allowed $0.04')

    def test_money_is_counted_in_cents(self):
        self.assertEqual((rules.cents('$2,882.50'), rules.cents('0.04'), rules.cents('$ 0.00'), rules.cents(''), rules.cents('—')), (288250, 4, 0, None, None))
        self.assertEqual(rules.cents('($12.30)'), -1230)
        self.assertEqual((rules.dollars(6029), rules.dollars(0), rules.dollars(None)), ('$60.29', '$0.00', ''))


class FakeForm:
    """The portal's search form as far as portal.search goes: seven boxes
    that keep their values from one search to the next, as the portal's do.
    sticky: a date box that holds a date ignores typing (only the page's own
    setter moves it). deaf: it ignores that too."""
    NAMES = ['Member ID/Subscriber ID/Patient number', 'Last name', 'First name', 'Start date | MM/DD/YYYY', 'End date | MM/DD/YYYY',
             'Start date | Status/payment', 'End date | Status/payment']

    def __init__(self, sticky=False, deaf=False, note=False):
        self.values = [''] * 7
        self.sticky, self.deaf, self.deaf_now, self.note = sticky, deaf, False, note
        self.pressed, self.searched, self.focus = [], False, None
        self.keyboard = mock.Mock()
        self.keyboard.type.side_effect = lambda text, delay=0: self._key(self.focus, text)
        self.keyboard.press.side_effect = lambda k: self._key(self.focus, '') if k == 'Backspace' else None
        self.url = ''

    def _key(self, i, text, clear=False):
        if i is None:
            return
        if self.sticky and 3 <= i <= 4 and (self.values[i] or self.deaf_now) and not clear:
            return
        if self.sticky and 3 <= i <= 4 and self.values[i] and clear:
            return
        self.values[i] = text if (clear or not text) else self.values[i] + text

    def goto(self, url, **kw):
        self.url, self.searched = url, False

    def query_selector(self, sel):
        return object()

    def query_selector_all(self, sel):
        form = self

        class Box:
            def __init__(self, i): self.i = i
            def fill(self, v): form._key(self.i, v, clear=True)
            def type(self, v, delay=0): form._key(self.i, v)
            def click(self, **kw): form.focus = self.i
        return [Box(i) for i in range(7)]

    def inner_text(self, sel):
        return 'To get more information about missing claims or claims that are more than 5 years old, contact us.' if (self.note and self.searched) else ''

    def locator(self, *a, **kw):
        form = self
        btn = mock.Mock()
        def click(**kw):
            form.pressed.append(list(form.values)); form.searched = True
        btn.first.click.side_effect = click
        return btn

    def evaluate(self, js, arg=None):
        if js is portal.FIELDS_JS:
            return [{'i': i, 'shown': True, 'type': 'text', 'name': n} for i, n in enumerate(self.NAMES)]
        if js is portal.SELECTS_JS:
            return [{'i': 0, 'shown': True, 'name': 'Status/payment date', 'value': ''}]
        if js is portal.BOX_VALUES_JS:
            return [self.values[i] for i in arg]
        if js is portal.VALUES_JS:
            return {name: self.values[i].lower() == str(v).lower() for name, i, v in arg}
        if js is portal.SET_BOX_JS:
            if not (self.deaf and self.deaf_now and 3 <= arg[0] <= 4):
                self.values[arg[0]] = arg[1]
            return self.values[arg[0]] == arg[1]
        if js is portal.RESULTS_JS:
            if not self.searched:
                return {'hdrs': ['Claim number'], 'rows': [['IN PROCESS', 'Z1', 'Medical', '12/01/2026']] * 50, 'showing': 'Showing 1–50 of 7,099 claims', 'errors': [], 'loading': False}
            if self.note:
                return {'hdrs': ['Claim number'], 'rows': [], 'showing': '', 'errors': [], 'loading': False}
            return {'hdrs': ['Claim number'], 'rows': [['FINALIZED', 'X1', 'Medical', self.values[3]]] * 3, 'showing': 'Showing 1–3 of 3 claims', 'errors': [], 'loading': False}
        return []


class OnlyRead(unittest.TestCase):
    def test_what_is_never_pressed_in_the_portal(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'portal.py'), encoding='utf-8').read()
        code = src.split('NEVER_PRESS = ', 1)[1].split('\n', 1)[1]
        for label in ('Export', 'Print', 'View EOB', 'Attach supporting documents', 'Resolve claim issue or dispute'):
            self.assertTrue(any(label in n for n in portal.NEVER_PRESS))
            self.assertNotIn(f'has-text("{label}', code)
            self.assertNotIn(f"'{label}'", code)
        # What is clicked: Search (two ways to find the button) and, in the
        # claim's own row, the claim number. No drop-down is opened.
        self.assertEqual(len(re.findall(r'\.click\(', code)), 3)
        self.assertNotIn('mat-option', code)
        self.assertIn("page.locator('button', has_text=re.compile(r'^\\s*Search\\s*$'))", code)
        opener = code.split('def open_detail(', 1)[1].split('\nLINE_COLS', 1)[0]
        self.assertEqual(len(re.findall(r'\.click\(', opener)), 1)
        self.assertIn("row = page.locator('[data-hx-row=\"1\"]').first", opener, 'only inside the row of the claim')
        self.assertIn('exact = re.compile(', opener, 'the claim number — never "View EOB" beside it')
        self.assertNotIn('download', code.lower())

    def test_nothing_of_the_member_is_kept(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'portal.py'), encoding='utf-8').read()
        reading = src.split('def read_results', 1)[1].split('\ndef ', 1)[0]
        # The member's cell is only asked "is this the claim's patient": a
        # yes or a no stays on the row, the name does not.
        self.assertIn("'mine': same_person(cells[who + shift]", reading)
        self.assertEqual(len(re.findall(r'cells\[who', reading)), 1)
        for label in portal.DETAIL_LABELS:
            self.assertNotRegex(label.lower(), r'member|name|address|birth|payee|subscriber')
        self.assertIn("for m in re.finditer(r'LINE\\s*(\\d+)", src, 'of the notes, only what is said of a line')
        self.assertNotIn('Claim message', src.split('"""', 2)[2], 'the claim message names the patient: not read')

    def test_the_same_person_however_the_name_is_written(self):
        same = portal.same_person
        self.assertTrue(same('ROE MARY', 'Roe', 'Mary'))
        self.assertTrue(same('Mary J. Roe-Smith', 'Roe Smith', 'Mary'))
        self.assertTrue(same('ROE, MARY JANE', 'Roe', 'Mary'))
        self.assertFalse(same('DOE JANE', 'Roe', 'Mary'))
        self.assertFalse(same('ROE JOHN', 'Roe', 'Mary'), 'the same family is not the same person')
        self.assertFalse(same('', 'Roe', 'Mary'))

    def test_a_list_of_everything_is_not_an_answer(self):
        # 2026-12-17, claim 136: "Showing 1–50 of 7,099 claims", none of its
        # date of service — the portal's own list, the search had not run.
        everything = {'rows': [row('X1', date(2026, 12, 17), [], '100.00', '0.00', '0.00', dos=date(2026, 12, 1)) for _ in range(50)], 'showing': 'Showing 1–50 of 7,099 claims'}
        self.assertEqual(portal.for_this_visit(everything, DOS), [])
        self.assertEqual(len(portal.for_this_visit({'rows': FIVE}, DOS)), 5)
        self.assertEqual(portal.total_of('Showing 1–50 of 7,099 claims'), 7099)
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'portal.py'), encoding='utf-8').read()
        self.assertIn("if not (said_none or sig(now) != before):", src, 'the search has run when the opening list is no longer the one on the screen')
        # 2026-12-17, claims 2524 and 4886: "none" on every way. A table
        # emptied while the portal fetches is not an answer — the same
        # answer three reads running is.
        self.assertIn("answered = (bool(now.get('rows')) or none) and not now.get('loading')", src)
        # A note that is on the page before any search says nothing; then
        # "none" is a list that stays empty for a while, not for an instant.
        self.assertIn("said_none = _no_results(page) or (not note_fixed and no_claims(page, now.get('rows')))", src)
        self.assertEqual(portal.EMPTY_IS_NONE_S, 8)
        self.assertIn('if still >= 2:', src)
        # "Enter 4 or more characters": refused by the form, nothing to wait for.
        self.assertIn("out['why'] = f\"the form refuses it: {out['form_errors']}\"", src)
        self.assertIn("out['arrived'] = page.evaluate(VALUES_JS, typed) or {}", src)
        self.assertNotIn('value: ', portal.VALUES_JS, 'whether a value arrived is said, not the value')

    def test_the_ways_to_find_a_claim_and_their_order(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'portal.py'), encoding='utf-8').read()
        ways = src.split('    ways = [', 1)[1].split(']\n    found, tried', 1)[0]
        # 2026-12-17, probe 4: Patient number = the eCW claim number found
        # 4886 where the names did not, and types no name into the portal.
        order = [ways.index(w) for w in ("'Patient number = eCW claim number + the date of service'", "'last name + first name + the date of service'",
                                         "'the date of service only", "days either side'", "no dates")]
        self.assertEqual(order, sorted(order), 'Patient number first; the wider looks last')
        self.assertEqual((portal.PATIENT_NUMBER_MIN, portal.WIDER_DAYS), (4, 7))
        self.assertIn("{'member': cid} if len(cid) >= PATIENT_NUMBER_MIN else 'short'", ways)
        # Whatever the way, a row counts only if its date of service is the visit's.
        self.assertIn('mine = for_this_visit(got, want)', src)
        self.assertIn("'date boxes when Search was pressed': ran.get('date boxes')", src)
        self.assertIn("'kind of date': ran.get('date kind')", src)

    def test_which_way_finds_each_of_the_three_claims(self):
        # 136 is too short for the Patient number box and is found by name;
        # 2524 and 4886 by their own number, no name typed.
        calls = []

        def fake_search(page, start, end, **kw):
            calls.append((start, end, sorted(kw)))
            return {'ran': True, 'filled': [], 'arrived': {}, 'dates': '', 'why': ''}
        rows = [row('X1', date(2026, 9, 29), ['adjusted'], '2222.50', '0.00', '1322.50', dos=date(2026, 1, 20))]
        with mock.patch.object(portal, 'search', side_effect=fake_search), mock.patch.object(portal, 'read_results', return_value={'rows': rows, 'showing': 'Showing 1–1 of 1 claims', 'none': False}):
            found, tried = portal.find(None, '2524', '01/20/2026', 'Roe', 'Mary')
            self.assertEqual((found[0], calls), ('Patient number = eCW claim number + the date of service', [('01/20/2026', '01/20/2026', ['member'])]))
            calls.clear()
            found, tried = portal.find(None, '136', '01/20/2026', 'Roe', 'Mary')
            self.assertEqual(calls, [('01/20/2026', '01/20/2026', ['first', 'last'])])
            self.assertIn('not tried', tried[0]['result'])
            self.assertNotIn('Roe', json.dumps(tried))
        with mock.patch.object(portal, 'search', side_effect=fake_search), mock.patch.object(portal, 'read_results', return_value={'rows': [], 'showing': '', 'none': True}):
            calls.clear()
            found, tried = portal.find(None, '4886', '04/23/2026', 'Roe', 'Mary')
            self.assertIsNone(found)
            self.assertEqual([c[:2] for c in calls], [('04/23/2026', '04/23/2026')] * 3 + [('04/16/2026', '04/30/2026'), ('', '')])

    def test_the_dates_on_a_list_that_is_not_for_the_visit(self):
        got = {'rows': [row('X1', date(2026, 12, 17), [], '1.00', '0.00', '0.00', dos=date(2026, 1, 21)), row('X2', date(2026, 12, 17), [], '1.00', '0.00', '0.00', dos=date(2026, 1, 21)),
                        row('X3', date(2026, 12, 17), [], '1.00', '0.00', '0.00', dos=date(2026, 1, 19))]}
        self.assertEqual(portal.dates_seen(got), {'01/19/2026': 1, '01/21/2026': 2})

    def test_the_detail_is_waited_for_and_what_came_is_said(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'portal.py'), encoding='utf-8').read()
        opener = src.split('def open_detail(', 1)[1].split('\nLINE_COLS', 1)[0]
        self.assertEqual(portal.DETAIL_WAIT_S, 15)
        self.assertIn("st.get('labels') or st.get('at')", opener, 'the address says claimDetails, or the labels show')
        self.assertIn("'path': at.get('path', ''), 'title': at.get('title', '')", opener)
        self.assertIn('location.pathname', portal.AFTER_CLICK_JS)
        self.assertNotIn('location.href', portal.AFTER_CLICK_JS, 'the path only: the query may carry the claim')
        self.assertNotIn('href', opener.split('tries.append(', 1)[1].split(')', 1)[0])

    def test_a_note_of_the_page_is_not_a_refusal(self):
        # 2026-12-17, claims 2524 and 4886: every search "not run: the form
        # refuses it: ['To get more information about missing claims or
        # claims that are more than 5 years old, contact us.']".
        self.assertNotIn('[role="alert"]', portal.RESULTS_JS.split('const form = ', 1)[1].split(';', 1)[0])
        self.assertIn('mat-form-field mat-error', portal.RESULTS_JS)
        self.assertIn(portal.NOTHING_NOTE, 'To get more information about missing claims or claims that are more than 5 years old, contact us.'.lower())
        form = FakeForm(note=True)
        with mock.patch.object(portal.time, 'sleep'):
            ran = portal.search(form, '01/20/2026', '01/20/2026', last='Roe', first='Mary')
            self.assertTrue(ran['ran'], ran)
            self.assertEqual(ran['form_errors'], [])
            self.assertTrue(portal.read_results(form)['none'], 'no row and the note: the portal found none')

    def test_two_claims_running_with_different_dates_of_service(self):
        # 2026-12-17: claim 2524 was searched with claim 136's date — the
        # date boxes kept 08/14/2025 and the typing did not take.
        for sticky in (False, True):
            form = FakeForm(sticky=sticky)
            with mock.patch.object(portal.time, 'sleep'):
                one = portal.search(form, '08/14/2025', '08/14/2025', last='Roe', first='Mary')
                two = portal.search(form, '01/20/2026', '01/20/2026', member='2524')
            self.assertEqual(form.pressed[0][3:5], ['08/14/2025', '08/14/2025'])
            self.assertEqual(form.pressed[1], ['2524', '', '', '01/20/2026', '01/20/2026', '', ''], 'the second claim with its own dates, and no name left from the first')
            self.assertEqual(set(two['arrived'].values()), {True})
            self.assertEqual(list(two['date boxes'].values()), ['01/20/2026', '01/20/2026', '', ''])
            self.assertTrue(one['ran'] and two['ran'])
            self.assertEqual(len(two['boxes emptied first']), 2)
            self.assertNotIn('Roe', json.dumps(two))

    def test_search_is_not_pressed_with_a_box_that_holds_something_else(self):
        form = FakeForm(sticky=True, deaf=True)
        with mock.patch.object(portal.time, 'sleep'):
            portal.search(form, '08/14/2025', '08/14/2025')
            form.deaf_now = True
            two = portal.search(form, '01/20/2026', '01/20/2026')
        self.assertEqual(len(form.pressed), 1, 'only the first search was pressed')
        self.assertFalse(two['ran'])
        self.assertEqual(two['attempts'], 2, 'the form was loaded again once')
        self.assertIn('did not take its value', two['why'])

    def test_a_test_run_leaves_no_key_behind(self):
        # The deploy tests the new code in a staging folder and copies it
        # over the live one: a key made by a test run signed everyone out.
        src = open(os.path.join(ROOT, 'run_tests.py'), encoding='utf-8').read()
        self.assertIn("os.environ.setdefault('DASHBOARD_ADMIN_KEY',", src)
        sh = open(os.path.join(ROOT, 'infra', 'auto_deploy.sh'), encoding='utf-8').read() if os.path.exists(os.path.join(ROOT, 'infra', 'auto_deploy.sh')) \
            else open(os.path.join(ROOT, 'auto_deploy.sh'), encoding='utf-8').read()
        self.assertIn('ls-tree -r --name-only -z FETCH_HEAD', sh, 'only what the commit holds is copied to the live folder')
        self.assertIn('tar -c --null -T .deploy_files', sh)
        self.assertNotIn('tar -c --exclude=tests.log .', sh)

    def test_the_code_of_the_two_step_is_not_written_to_the_journal(self):
        for name in (('utils', 'gmail_mfa.py'), ('blueshield', 'session.py'), ('main.py',)):
            src = open(os.path.join(ROOT, 'src', *name), encoding='utf-8').read()
            for line in re.findall(r'logger\.\w+\((.*)', src):
                self.assertNotRegex(line, r'\{(mfa_)?code\}', f'{name[-1]}: {line[:80]}')

    def test_what_the_probe_writes_down(self):
        r = FIVE[1]
        self.assertEqual(probe.row_line(r), ['FINALIZED', '11/26/2026', '…577002', 'adjusted', '$2,882.50', '$60.29', '$2,464.78'])
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'probe.py'), encoding='utf-8').read()
        for line in re.findall(r'_say\((.*)', src):
            for word in ("claim.get('patient')", 'last,', 'first_name'):
                self.assertNotIn(word, line)
        self.assertEqual(probe.name_parts('Roe, Mary J'), ('Roe', 'Mary'))
        self.assertEqual(probe.to_mdy('2025-08-14'), '08/14/2025')
        self.assertEqual(probe.to_mdy('8/14/2025'), '08/14/2025')

    def test_in_ecw_it_looks_and_cancels(self):
        self.assertNotIn('.click()', probe.ECW_LOOK_JS)
        self.assertNotIn('.value =', probe.ECW_LOOK_JS)
        self.assertNotIn('dispatchEvent', probe.ECW_LOOK_JS)
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'probe.py'), encoding='utf-8').read()
        body = src.split('def look_at_ecw(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('close_claim(page)', body.split('finally:', 1)[1])
        for label in ('OK', 'Add Notes', 'Ready to Submit (F6)'):
            self.assertIn(label, probe.NEVER_PRESS)

    def test_one_bot_at_a_time_in_the_portal(self):
        src = open(os.path.join(ROOT, 'src', 'payerstatus', 'probe.py'), encoding='utf-8').read()
        run = src.split('def run_payer_status_probe(', 1)[1]
        self.assertIn("seat = _take_portal('the B06 probe'", run)
        self.assertIn('_leave_portal(seat)', run.split('finally:', 1)[1])

    def test_wiring(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn("elif task_type == 'payer_status_probe':", main)
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn('<option value="payer_status_probe" data-bot="claimlogs">', d)


if __name__ == '__main__':
    unittest.main()
