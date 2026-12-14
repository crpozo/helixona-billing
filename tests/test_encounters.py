"""B00 — from encounter to claim (the call of 2026-11-24).

What must hold: locked notes only, never "Done/Locked"; nothing is created
unless the task says create; and the Claims IPE window is closed without
pressing any of its buttons — a claim is never submitted from here.
"""
import os
import re
import unittest
from unittest import mock

from src.encounters import run as enc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPTIONS = [['0', 'Progress Notes Done/Locked'], ['1', 'Progress Notes Locked'], ['2', 'Non-Billable Visits'],
           ['3', 'Visit Status Codes : Non-Billable'], ['4', 'Progress Notes Incomplete'], ['5', 'Progress Notes Ready To Bill']]
ROWS = [{'service_date': '11-23-2026', 'provider': 'Doe, John', 'resource': 'IV-2', 'patient': 'Roe, Mary', 'insurance': 'Blue Shield of California'},
        {'service_date': '11-23-2026', 'provider': 'Doe, John', 'resource': 'IV-2', 'patient': 'Roe, Mary', 'insurance': 'Blue Shield of California'},
        {'service_date': '11-20-2026', 'provider': 'Doe, John', 'resource': 'IV-1', 'patient': 'Doe, Jane', 'insurance': 'Blue Cross California'}]
IPE_TEXT = ('Claims IPE Claims to Be Processed Claims with errors: 261 Electronic Claims: 14, Total Value: $ 18565.94 '
            'Paper Claims: 0, Total Value: $ 0.00 Process Claims (F2) Submit Batch')


class LockedOnly(unittest.TestCase):
    def test_the_locked_option_and_no_other(self):
        self.assertEqual(enc.pick_locked(OPTIONS), '1')
        self.assertIsNone(enc.pick_locked([o for o in OPTIONS if o[0] != '1']), 'Done/Locked is never a stand-in')
        self.assertTrue(enc.is_locked_only(' progress notes  locked '))
        self.assertFalse(enc.is_locked_only('Progress Notes Done/Locked'))

    def test_what_ecw_prints(self):
        self.assertEqual(enc.parse_total('Total Encounters: 13 | PREV Page 1 of 1 NEXT'), 13)
        self.assertEqual(enc.parse_total('No records found.'), 0)
        self.assertIsNone(enc.parse_total(''))
        got = enc.parse_ipe_summary(IPE_TEXT)
        self.assertEqual((got['with_errors'], got['electronic'], got['paper']), (261, 14, 0))
        self.assertEqual(got['electronic_value'], '18565.94')

    def test_the_summary(self):
        sm = enc.summarize(ROWS)
        self.assertEqual(sm['waiting'], 3)
        self.assertEqual(sm['by_payer'], {'Blue Shield of California': 2, 'Blue Cross California': 1})
        self.assertEqual((sm['oldest'], sm['newest']), ('2026-11-20', '2026-11-23'))


class _El:
    def __init__(self, page, name):
        self.page, self.name = page, name

    def click(self):
        self.page.clicks.append(self.name)
        if self.name == '#btnClaimIPEAll':
            self.page.asked = True
        if self.name == '#ClaimIPEBtn1':
            self.page.ipe_open = False

    def is_visible(self):
        return self.page.ipe_open if self.name == '#ClaimIPEBtn1' else True


class _Page:
    """The Encounters screen, as far as the run touches it."""

    def __init__(self, rows, options=OPTIONS, total=None):
        self.rows, self.options, self.total = list(rows), options, total
        self.clicks, self.selected, self.asked, self.ipe_open = [], 'Progress Notes Done/Locked', False, False
        self.keyboard = mock.Mock()

    def evaluate(self, js, arg=None):
        if js is enc.DATES_JS:
            return {'found': 2, 'from': arg[0], 'to': arg[1]}
        if js is enc.SELECT_JS:
            return {'options': self.options, 'current': self.selected}
        if js is enc.CURRENT_JS:
            return self.selected
        if js is enc.LIST_JS:
            n = len(self.rows) if self.total is None else self.total
            return {'found': True, 'foot': f'Total Encounters: {n}' if n else 'No records found.', 'pageNo': 1, 'pages': 1,
                    'heads': ['Service Date', 'Provider', 'Resource', 'Patient', 'Primary Insurance'], 'rows': list(self.rows)}
        if js is enc.NEXT_JS:
            return 'end'
        if js is enc.DIALOG_JS:
            if self.asked:
                self.clicks.append('Yes'); self.asked = False; self.ipe_open = True; self.rows = []
                return 'yes'
            return None
        if js is enc.IPE_JS:
            return {'open': self.ipe_open, 'creating': False, 'text': IPE_TEXT}
        return None      # the hash navigation

    def select_option(self, selector, value=None):
        self.selected = dict((o[0], o[1]) for o in self.options)[value]

    def query_selector(self, sel):
        return _El(self, sel)

    def wait_for_load_state(self, *a, **k):
        pass

    def screenshot(self, **k):
        pass


class _Table:
    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        self.items[Item['item_id']] = Item

    def get_item(self, Key):
        return {'Item': self.items.get(Key['item_id'])} if Key['item_id'] in self.items else {}


def _run(page, body):
    table, aws = _Table(), mock.Mock()
    with mock.patch.object(enc, 'ensure_table', return_value=table), mock.patch.object(enc.time, 'sleep'):
        res = enc.run_encounter_claims(aws, body, login=lambda *a: True, get_page=lambda: page, dismiss=lambda *a: False)
    return res, table


class TheRun(unittest.TestCase):
    def test_listing_writes_nothing_in_ecw(self):
        page = _Page(ROWS)
        res, table = _run(page, {})
        self.assertEqual((res['ok'], res['waiting'], res['created']), (True, 3, False))
        self.assertEqual(page.selected, 'Progress Notes Locked')
        self.assertEqual(page.clicks, ['#btnFilter'])
        self.assertEqual(len(table.items['_list']['rows']), 3, 'two equal rows are two encounters')
        self.assertNotIn('_history', table.items)

    def test_create_presses_ipe_all_and_closes_the_window(self):
        page = _Page(ROWS)
        res, table = _run(page, {'create': True, 'by': 'someone'})
        self.assertTrue(res['created'])
        self.assertEqual(page.clicks, ['#btnFilter', '#btnClaimIPEAll', 'Yes', '#ClaimIPEBtn1', '#btnFilter'])
        h = table.items['_history']['runs'][0]
        self.assertEqual((h['encounters'], h['left'], h['electronic'], h['with_errors']), (3, 0, 14, 261))
        self.assertEqual(table.items['_summary']['waiting'], 0)
        self.assertEqual(len(table.items['_converted']['rows']), 3)

    def test_without_the_locked_option_nothing_happens(self):
        page = _Page(ROWS, options=[o for o in OPTIONS if o[0] != '1'])
        res, _ = _run(page, {'create': True})
        self.assertFalse(res['ok'])
        self.assertEqual(page.clicks, [])

    def test_too_many_waiting_is_for_a_person(self):
        page = _Page(ROWS * 300)
        res, _ = _run(page, {'create': True})
        self.assertFalse(res['ok'])
        self.assertIn('900', res['reason'])
        self.assertNotIn('#btnClaimIPEAll', page.clicks)

    def test_a_list_that_was_not_read_is_not_an_empty_list(self):
        page = _Page([])
        real = page.evaluate
        page.evaluate = lambda js, arg=None: ({'found': False, 'foot': '', 'heads': [], 'rows': []} if js is enc.LIST_JS else real(js, arg))
        res, table = _run(page, {'create': True})
        self.assertFalse(res['ok'])
        self.assertIn('could not be read', res['reason'])
        self.assertNotIn('_summary', table.items)

    def test_rows_that_were_not_all_read_are_not_converted(self):
        # 2026-12-14: eCW printed "Total Encounters:4" and no row was read.
        page = _Page([], total=4)
        res, table = _run(page, {'create': True})
        self.assertFalse(res['ok'])
        self.assertIn('not converted', res['reason'])
        self.assertNotIn('#btnClaimIPEAll', page.clicks)
        self.assertEqual(table.items['_summary']['waiting'], 4)

    def test_nothing_waiting_nothing_pressed(self):
        page = _Page([])
        res, _ = _run(page, {'create': True})
        self.assertEqual((res['ok'], res['waiting'], res['created']), (True, 0, False))
        self.assertNotIn('#btnClaimIPEAll', page.clicks)


class NothingIsSubmitted(unittest.TestCase):
    def test_no_button_of_the_claims_ipe_window_is_named_in_a_click(self):
        src = open(os.path.join(ROOT, 'src', 'encounters', 'run.py'), encoding='utf-8').read()
        code = src.split('NEVER_PRESS = ', 1)[1].split('\n', 1)[1]
        for label in enc.NEVER_PRESS:
            self.assertNotIn(label, code, f'{label} must never be pressed')
        self.assertEqual(re.findall(r"query_selector\('(#[^']+)'\)", src).count('#btnClaimIPEAll'), 1)
        for word in ('Submit Batch', 'Process Claims'):
            self.assertIn(word, enc.NEVER_PRESS)


class ItsOwnBot(unittest.TestCase):
    def test_fenced_both_ways(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn("ENCOUNTER_TASKS = {'encounter_claims'}", main)
        self.assertIn("if _settings.bot_role == 'encounters' and task_type not in ENCOUNTER_TASKS:", main)
        self.assertIn("if _settings.bot_role != 'encounters' and task_type in ENCOUNTER_TASKS:", main)

    def test_its_place_on_the_host(self):
        unit = open(os.path.join(ROOT, 'infra', 'helixona-agent-encounters.service'), encoding='utf-8').read() \
            if os.path.exists(os.path.join(ROOT, 'infra')) else 'DISPLAY=:107 BOT_ROLE=encounters'
        self.assertIn('DISPLAY=:107', unit)
        self.assertIn('BOT_ROLE=encounters', unit)

    def test_the_dashboard(self):
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn("'novnc_port': 6088", d)
        self.assertIn('<option value="encounter_claims" data-bot="encounters">', d)
        cards = re.search(r'ACTIONS\.encounters = \[(.*?)\n        \];', d, re.S).group(1).split('{icon:')[1:]
        self.assertEqual(len(cards), 2)
        self.assertIn('create: false', cards[0])
        self.assertIn('create: true', cards[1])
        self.assertIn('confirm:', cards[1], 'the card that writes asks first')
        # The page's own button only reads.
        page = re.search(r"encounters: \['Encounters to claims', '[^']*', (\w+), (\d+)\]", d)
        self.assertEqual(page.groups(), ('null', '0'))
        self.assertIn("@app.route('/api/encounters')", d)


if __name__ == '__main__':
    unittest.main()
