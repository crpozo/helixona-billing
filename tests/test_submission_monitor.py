"""B02 — Submission and Payer-Acknowledgment Monitor (docs/b02).

The rules are tested with what the probes of 2026-12-16 read on claim 65;
the reader with a claim window that is not there (fakes), so that what is
held here is the order of things: a row is believed only under the radio
that was asked for, nothing is left open, one claim never stops a run.
No patient's name is in this file.
"""
import os
import random
import re
import unittest
from datetime import date
from unittest import mock

from src.claimlogs import run as reader
from src.ecw import billing_logs as logs
from src.submission import status_rules as rules

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TAT = rules.load_tat()

# Claim 65, Log Type = Claim Status, page 1 as the first probe read it.
CLAIM_65 = [
    ('02-06-2026 23:01:45', 'Changed From: Clearinghouse Accepted to Insurance Accepted'),
    ('02-06-2026 23:01:33', 'Changed From: Submitted to Clearinghouse Accepted'),
    ('02-06-2026 13:22:34', 'Changed From: Ready to Submit (Electronic) to Submitted'),
    ('02-06-2026 12:49:42', 'Changed From: To Annex AR to Ready to Submit (Electronic)'),
    ('02-05-2026 20:01:07', 'Changed From: To Coding Team to To Annex AR'),
    ('02-05-2026 13:03:00', 'Changed From: Insurance Rejected to To Coding Team'),
    ('02-02-2026 23:09:49', 'Changed From: Clearinghouse Accepted to Insurance Rejected'),
    ('02-02-2026 23:09:40', 'Changed From: Submitted to Clearinghouse Accepted'),
    ('02-02-2026 11:03:01', 'Changed From: Ready to Submit (Electronic) to Submitted'),
    ('02-02-2026 02:46:39', 'Changed From: Submitted to Ready to Submit (Electronic)'),
]
# The earliest Submitted of the claim, as the second probe's page 2 gave it.
CLAIM_65_FIRST_SUBMITTED = ('10-29-2025 12:41:44', 'Changed From: Ready to Submit (Electronic) to Submitted')
# Claim 65, Log Type = Claim Submission (dates from the first probe; the
# wording from the second: "<Electronic|Paper> Submission to <payer>").
CLAIM_65_SENT = [
    ('02-06-2026 13:22:34', 'Electronic Submission to PAYER A'),
    ('02-02-2026 11:03:03', 'Electronic Submission to PAYER A'),
    ('01-14-2026 03:02:22', 'Paper Submission to PAYER A'),
    ('11-25-2025 02:04:20', 'Paper Submission to PAYER A'),
]


def rows_of(pairs):
    return [{'at': a, 'user': 'someone (su)', 'text': t} for a, t in pairs]


class TheDescriptionIsCutWhereBothSidesAreStatuses(unittest.TestCase):
    def test_names_that_hold_the_word_to(self):
        for text, frm, to in (
                ('Changed From: Ready to Submit (Electronic) to Submitted', 'Ready to Submit (Electronic)', 'Submitted'),
                ('Changed From: Submitted to Clearinghouse Accepted', 'Submitted', 'Clearinghouse Accepted'),
                ('Changed From: To Annex AR to Ready to Submit (Electronic)', 'To Annex AR', 'Ready to Submit (Electronic)'),
                ('Changed From: Insurance Rejected to To Coding Team', 'Insurance Rejected', 'To Coding Team'),
                ('Changed From: To Coding Team to To Annex AR', 'To Coding Team', 'To Annex AR'),
                ('Changed From: Ready to Submit to Symplisend to Claim sent via Symplisend', 'Ready to Submit to Symplisend', 'Claim sent via Symplisend'),
                ('Changed From: Insur Sent Check to Pt to Paid to Patient', 'Insur Sent Check to Pt', 'Paid to Patient'),
                ('Changed From: Paid to Provider - Not cleared to Paid in Full', 'Paid to Provider - Not cleared', 'Paid in Full')):
            got = rules.parse_change(text)
            self.assertEqual((got['ok'], got['from'], got['to']), (True, frm, to), text)

    def test_the_other_ways_ecw_writes_it(self):
        # Second probe: lower case and no colon; a "(Source : …)" tail; an
        # empty first status — the claim's first.
        got = rules.parse_change('Changed from Submitted to Clearinghouse Accepted (Source : 277CA)')
        self.assertEqual((got['from'], got['to']), ('Submitted', 'Clearinghouse Accepted'))
        got = rules.parse_change('Changed From: to Pending')
        self.assertEqual((got['ok'], got['from'], got['to']), (True, '', 'Pending'))
        got = rules.parse_change('Changed from  to Ready to Submit to Symplisend')
        self.assertEqual((got['ok'], got['from'], got['to']), (True, '', 'Ready to Submit to Symplisend'))
        got = rules.parse_change('changed from: ERA Payer Denied to In Appeal')
        self.assertEqual(got['from'], 'ERA PAYER DENIED', 'the name comes back as eCW writes it')

    def test_what_cannot_be_cut_is_said_so(self):
        for text in ('Changed From: Somewhere to Nowhere', 'Claim moved', '', 'Changed From: Submitted'):
            self.assertFalse(rules.parse_change(text)['ok'], text)
        dg = rules.digest(rows_of([('02-06-2026 10:00:00', 'Changed From: Somewhere to Nowhere')]), [])
        self.assertEqual(dg['unparsed'], ['Changed From: Somewhere to Nowhere'])
        self.assertEqual(dg['last_change_at'], '')
        a = rules.assess({'claim_id': '1', 'status': 'Pending', 'logs_read_at': 'x', **dg}, date(2026, 12, 16), TAT)
        self.assertIn(rules.UNPARSED_DESCRIPTION, a['exceptions'])

    def test_the_two_names_of_one_status(self):
        self.assertEqual(rules.norm('Ready to Submit - Electronic'), rules.norm('Ready to Submit (Electronic)'))
        self.assertEqual(TAT['table'][rules.norm('Ready to Submit (Electronic)')]['limit'], 1)
        self.assertEqual(TAT['table'][rules.norm('era payer denied')]['name'], 'ERA PAYER DENIED')
        self.assertEqual(rules.canonical('Insurance Acc…'), 'Insurance Accepted', 'a name the grid cut short')
        self.assertEqual(rules.canonical('Appeals sent via P…'), '', 'two statuses begin so: not guessed')

    def test_the_submission_log(self):
        self.assertEqual(rules.parse_submission('Electronic Submission to PAYER A'), {'channel': 'electronic', 'payer': 'PAYER A', 'ok': True})
        self.assertEqual(rules.parse_submission('Paper Submission to PAYER B OF CA')['channel'], 'paper')
        self.assertFalse(rules.parse_submission('Changed From: Submitted to Pending')['ok'])


class Claim65(unittest.TestCase):
    """The acceptance case: run on 12-16-2026."""

    def _assess(self, status_pairs, sent_pairs=CLAIM_65_SENT, today=date(2026, 12, 16)):
        dg = rules.digest(rows_of(status_pairs), rows_of(sent_pairs))
        return rules.assess({'claim_id': '65', 'status': 'Insurance Accepted', 'logs_read_at': 'x', 'status_complete': True, **dg}, today, TAT), dg

    def test_days_tat_and_the_dates(self):
        a, dg = self._assess(CLAIM_65 + [CLAIM_65_FIRST_SUBMITTED])
        self.assertEqual((a['status'], a['last_change_at']), ('Insurance Accepted', '2026-02-06 23:01:45'))
        self.assertEqual((a['days_in_status'], a['tat_limit'], a['overdue'], a['days_over']), (313, 30, True, 283))
        self.assertEqual((a['submitted_at'], a['ch_accepted_at']), ('2026-02-06 13:22:34', '2026-02-06 23:01:33'), 'the LAST of each is shown')
        self.assertEqual(a['submitted_first_at'], '2025-10-29 12:41:44', 'and the first is kept')
        self.assertEqual(a['ch_accepted_first_at'], '2026-02-02 23:09:40')
        self.assertEqual(a['exceptions'], [])
        self.assertEqual(dg['submit_cycles'], 3)

    def test_on_the_day_of_the_recording(self):
        a, _ = self._assess(CLAIM_65, today=date(2026, 11, 24))
        self.assertEqual((a['days_in_status'], a['days_over']), (291, 261))

    def test_the_order_of_the_rows_does_not_matter(self):
        want, _ = self._assess(CLAIM_65 + [CLAIM_65_FIRST_SUBMITTED])
        for seed in range(5):
            pairs = CLAIM_65 + [CLAIM_65_FIRST_SUBMITTED]
            random.Random(seed).shuffle(pairs)
            got, _ = self._assess(pairs)
            self.assertEqual(got, want)

    def test_a_row_read_twice_counts_once(self):
        a, dg = self._assess(CLAIM_65 + CLAIM_65[:1] + [CLAIM_65_FIRST_SUBMITTED])
        self.assertEqual(len(dg['status_log']), 11)
        self.assertEqual(a['days_in_status'], 313)

    def test_the_date_it_was_sent(self):
        # From Claim Submission — which also has the paper sendings, that
        # change no status — and, without that log, from the status log.
        a, dg = self._assess(CLAIM_65)
        self.assertEqual((a['sent_at'], a['sent_first_at'], a['sent_channel'], a['sent_source']),
                         ('2026-02-06 13:22:34', '2025-11-25 02:04:20', 'electronic', 'Claim Submission'))
        self.assertEqual((dg['sent_count'], dg['sent_last_payer']), (4, 'PAYER A'))
        a, _ = self._assess(CLAIM_65, sent_pairs=[])
        self.assertEqual((a['sent_at'], a['sent_first_at'], a['sent_channel'], a['sent_source']),
                         ('2026-02-06 13:22:34', '2026-02-02 11:03:01', '', 'Claim Status'))


class TheOtherCases(unittest.TestCase):
    def _a(self, status, pairs, today=date(2026, 12, 16), **more):
        dg = rules.digest(rows_of(pairs), [])
        return rules.assess({'claim_id': '9', 'status': status, 'logs_read_at': 'x', 'status_complete': True, **dg, **more}, today, TAT)

    def test_a_first_status_and_lower_case(self):
        a = self._a('Submitted', [('12-01-2026 09:00:00', 'Changed From: to Pending'),
                                  ('12-02-2026 09:00:00', 'Changed from Pending to Ready to Submit (Electronic)'),
                                  ('12-03-2026 09:00:00', 'Changed from Ready to Submit (Electronic) to Submitted (Source : Batch)')])
        self.assertEqual((a['days_in_status'], a['overdue'], a['submitted_at'], a['exceptions']), (13, False, '2026-12-03 09:00:00', []))

    def test_business_days(self):
        # Friday 12-11 → Wednesday 12-16: three business days; the limit is 5.
        a = self._a('Insurance Rejected', [('12-11-2026 10:00:00', 'Changed From: Submitted to Insurance Rejected')])
        self.assertEqual((a['days_in_status'], a['tat_type'], a['overdue']), (3, 'business', False))
        a = self._a('Insurance Rejected', [('12-01-2026 10:00:00', 'Changed From: Submitted to Insurance Rejected')])
        self.assertEqual((a['days_in_status'], a['overdue'], a['days_over']), (11, True, 6))
        self.assertEqual(rules.business_days(date(2026, 12, 11), date(2026, 12, 14), {date(2026, 12, 14)}), 0, 'a holiday is not counted')

    def test_no_tat_is_said_not_guessed(self):
        a = self._a('Code Correct Error', [('12-01-2026 10:00:00', 'Changed From: Submitted to Code Correct Error')])
        self.assertEqual((a['tat_limit'], a['tat_text'], a['overdue'], a['days_in_status'], a['exceptions']), (None, 'no TAT', False, 15, []))

    def test_the_exceptions(self):
        self.assertEqual(self._a('Pending', [])['exceptions'], [rules.NO_STATUS_LOG])
        a = self._a('In Appeal', [('12-01-2026 10:00:00', 'Changed From: Submitted to Insurance Accepted')])
        self.assertEqual(a['exceptions'], [rules.STATUS_MISMATCH])
        a = self._a('Something New', [('12-01-2026 10:00:00', 'Changed From: Submitted to Pending')])
        self.assertIn(rules.UNKNOWN_STATUS, a['exceptions'])
        a = self._a('Pending', [('12-01-2026 10:00:00', 'Changed From: to Pending')], status_complete=False)
        self.assertEqual(a['exceptions'], [rules.INCOMPLETE_LOG], 'a log not read whole is not a full answer')
        a = rules.assess({'claim_id': '3', 'status': 'Pending'}, date(2026, 12, 16), TAT)
        self.assertEqual((a['logs_read'], a['days_in_status'], a['exceptions']), (False, None, []), 'a claim not opened yet is not an exception')

    def test_a_status_the_grid_cut_is_completed_from_the_log(self):
        a = self._a('Appeals sent via P…', [('12-01-2026 10:00:00', 'Changed From: Insurance Rejected to Appeals sent via Portal')])
        self.assertEqual((a['status'], a['tat_limit'], a['exceptions']), ('Appeals sent via Portal', 30, []))

    def test_the_order_of_the_table(self):
        rows = [self._a('Pending', [('12-10-2026 10:00:00', 'Changed From: to Pending')]),
                self._a('Insurance Accepted', [('02-06-2026 10:00:00', 'Changed From: Submitted to Insurance Accepted')]),
                self._a('Insurance Accepted', [('06-06-2026 10:00:00', 'Changed From: Submitted to Insurance Accepted')]),
                rules.assess({'claim_id': '3', 'status': 'Pending'}, date(2026, 12, 16), TAT)]
        rows.sort(key=rules.rank)
        self.assertEqual([r['days_over'] for r in rows], [283, 163, 0, 0])
        self.assertFalse(rows[-1]['logs_read'])
        sm = rules.summarize(rows)
        self.assertEqual((sm['claims'], sm['read'], sm['overdue'], sm['within']), (4, 3, 2, 1))

    def test_every_status_of_the_sheet_has_its_tat(self):
        self.assertEqual(len(TAT['table']), 33, 'thirty-three statuses; the other spellings fall on the same names')
        for name in ('Paper Claim Mailed', 'Provider Assistance', 'Ready to Bill - Symplisend CC', 'Settled', 'Submitted'):
            self.assertIn(rules.norm(name), TAT['table'])
        for name in ('To Coding Team', 'To Annex AR', '277 Finalized', 'Print HCFA', 'Underpayment'):
            self.assertNotIn(rules.norm(name), TAT['table'])
            self.assertTrue(rules.canonical(name), f'{name} is known, with no TAT')


class _Ctx:
    """A logs window: which radios it has, and the rows under each."""

    def __init__(self, data, total=None, stuck_on=None):
        self.data, self.total, self.stuck_on = data, total or {}, stuck_on
        self.chosen, self.open, self.clicks = 'All', True, []

    def evaluate(self, script, arg=None):
        if logs.RADIO_JS in script:
            label = arg[0]
            if label not in self.data:
                return 'not found'
            self.clicks.append(label)
            if self.stuck_on is None:
                self.chosen = label
            return 'clicked'
        if logs.ROWS_JS in script:
            rows = [] if self.chosen == 'All' else self.data.get(self.stuck_on or self.chosen, [])
            n = self.total.get(self.chosen, len(rows))
            return {'open': self.open, 'scoped': True, 'rows': [dict(r) for r in rows], 'total': str(n), 'page': '1', 'pages': '1', 'next': False}
        if logs.STATE_JS in script:
            return {'open': self.open, 'types': [[t, t == self.chosen] for t in ['All'] + list(self.data)], 'chosen': self.stuck_on and 'Claim Status' or self.chosen}
        if logs.SIZE_JS in script:
            return ''
        if logs.NEXT_JS in script:
            return 'end'
        if logs.CLOSE_JS in script:
            self.clicks.append('✕')
            self.open = False
            return 'clicked'
        return None


def _log_rows(kind, pairs):
    return [{'type': kind, 'at': a, 'user': 'someone (su)', 'text': t, 'total': '', 'from_scope': True} for a, t in pairs]


class TheLogsAreReadUnderTheRadioAskedFor(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(logs.time, 'sleep')
        p.start()
        self.addCleanup(p.stop)

    def test_both_logs(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65), 'Claim Submission': _log_rows('Claim Submission', CLAIM_65_SENT)})
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((st['found'], len(st['rows']), st['total'], st['complete']), (True, 10, 10, True))
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((sub['found'], len(sub['rows']), sub['complete']), (True, 4, True))

    def test_a_claim_without_the_claim_submission_radio(self):
        # F6 (claims 2 and 4): the status rows still on the screen were read
        # again as if they were sendings.
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65)})
        logs.read_log(ctx, 'Claim Status')
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((sub['found'], sub['rows'], sub['complete']), (False, [], False))
        item = reader.snapshot({'claim_id': '2', 'status': 'Insurance Accepted'}, {'Claim Status': logs.read_log(ctx, 'Claim Status'), 'Claim Submission': sub}, 'now')
        self.assertEqual((item['submission_rows'], item['submission_log_found'], item['submission_complete'], item['sent_source']), (0, False, True, 'Claim Status'))

    def test_rows_of_another_log_type_are_left_out(self):
        mixed = _log_rows('Claim Submission', CLAIM_65_SENT[:2]) + _log_rows('Claim Status', CLAIM_65[:3])
        ctx = _Ctx({'Claim Status': [], 'Claim Submission': mixed})
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((len(sub['rows']), sub['other_type'], sub['complete']), (2, 3, False))

    def test_the_radio_must_be_the_one_that_is_on(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65), 'Claim Submission': []}, stuck_on='Claim Status')
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((sub['found'], sub['rows']), (True, []), 'the click did not take: nothing is believed')

    def test_fewer_rows_than_the_window_counts_is_not_complete(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65)}, total={'Claim Status': 15})
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((len(st['rows']), st['total'], st['complete']), (10, 15, False))

    def test_fifteen_entries_over_two_pages(self):
        pages = [_log_rows('Claim Status', CLAIM_65), _log_rows('Claim Status', [(f'10-{d:02d}-2025 12:00:00', 'Changed From: Pending to Submitted') for d in range(1, 6)])]
        state = {'page': 0, 'chosen': 'All'}

        class Paged:
            def evaluate(self, script, arg=None):
                if logs.RADIO_JS in script:
                    state['chosen'] = arg[0]
                    return 'clicked'
                if logs.STATE_JS in script:
                    return {'open': True, 'types': [], 'chosen': state['chosen']}
                if logs.ROWS_JS in script:
                    rows = pages[state['page']] if state['chosen'] == 'Claim Status' else []
                    return {'open': True, 'rows': [dict(r) for r in rows], 'total': '15', 'page': str(state['page'] + 1), 'pages': '2'}
                if logs.NEXT_JS in script:
                    if state['page'] == 0:
                        state['page'] = 1
                        return 'clicked'
                    return 'end'
                return ''

        st = logs.read_log(Paged(), 'Claim Status')
        self.assertEqual((len(st['rows']), st['total'], st['complete'], st['pages']), (15, 15, True, 2))


class NothingIsSaved(unittest.TestCase):
    def test_the_buttons_that_save_are_named_and_never_asked_for(self):
        for label in ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)'):
            self.assertIn(label, logs.NEVER_PRESS)
        self.assertFalse(set(logs.NEVER_PRESS) & set(logs.MAY_CLICK))
        for name in ('ecw/billing_logs.py', 'claimlogs/run.py', 'submission/status_rules.py'):
            src = open(os.path.join(ROOT, 'src', *name.split('/')), encoding='utf-8').read()
            code = src.split('MAY_CLICK = ', 1)[1].split('\n', 1)[1] if 'MAY_CLICK = ' in src else src.split('"""', 2)[2]
            for label in logs.NEVER_PRESS:
                self.assertNotIn(f"'{label}'", code, f'{name}: {label} must never be asked for')
                self.assertNotIn(f'"{label}"', code)
            self.assertNotIn('View Status Log', code, 'it closed the logs window in the probe: not used')

    def test_what_it_clicks_it_looks_for_inside_its_own_window(self):
        for js in (logs.RADIO_JS, logs.NEXT_JS, logs.CLOSE_JS, logs.SIZE_JS):
            self.assertIn('const root = logsWindow();', js)
        self.assertIn("=== 'Billing Logs'", logs.OPEN_JS)
        # The ✕ is a control that says nothing or ✕ — never one that says a word.
        self.assertIn("if (t && !/^(×|x|✕|✖)$/i.test(t)) return false;", logs.CLOSE_JS)
        # The window is never grown to include the claim or the list.
        self.assertIn("foreign(up)) break;", logs.COMMON)

    def test_the_claim_is_always_cancelled_and_nothing_stays_open(self):
        src = open(os.path.join(ROOT, 'src', 'claimlogs', 'run.py'), encoding='utf-8').read()
        one = src.split('def read_one(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('close_claim(page)', one.split('finally:', 1)[1])
        loop = src.split('def run_claim_logs_sync(', 1)[1]
        self.assertIn('settle(page, close_claim)', loop)


class _Table:
    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        self.items[Item['item_id']] = dict(Item)

    def get_item(self, Key):
        return {'Item': self.items[Key['item_id']]} if Key['item_id'] in self.items else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        it = self.items.setdefault(Key['item_id'], {'item_id': Key['item_id']})
        for part in UpdateExpression[4:].split(', '):
            n, v = part.split(' = ')
            it[ExpressionAttributeNames[n]] = ExpressionAttributeValues[v]

    def scan(self, **kw):
        return {'Items': [dict(i) for i in self.items.values()]}


def _run(body, listed, table=None, fail=(), bounce=False):
    """A run with eCW replaced: `listed` is the list; every claim's logs are
    claim 65's; claims in `fail` do not open."""
    table = table or _Table()
    page = mock.Mock()
    page.url = 'https://ecw/index.jsp'
    opened = []

    def read_one(page, cid, open_claim, close_claim):
        opened.append(cid)
        if cid in fail:
            raise RuntimeError('the claim did not open')
        row = next((r for r in listed if r['claim_id'] == cid), {'claim_id': cid, 'status': 'Insurance Accepted'})
        return row, {'Claim Status': {'found': True, 'rows': rows_of(CLAIM_65), 'total': 10, 'complete': True},
                     'Claim Submission': {'found': False, 'rows': [], 'total': None, 'complete': False}}

    with mock.patch.object(reader, 'ensure_table', return_value=table), mock.patch.object(reader.time, 'sleep'), \
            mock.patch.object(reader, 'read_list', return_value=(listed, len(listed), True)), \
            mock.patch.object(reader, 'read_one', side_effect=read_one), mock.patch.object(reader, 'settle', return_value=True), \
            mock.patch.object(reader, 'on_login_page', return_value=bounce), mock.patch.object(reader.grid, 'open_claims', return_value=True):
        res = reader.run_claim_logs_sync(mock.Mock(), body, login=lambda *a: not bounce or True, get_page=lambda: page,
                                         open_claim=None, close_claim=lambda p: True)
    return res, table, opened


def _listed(n, status='Insurance Accepted'):
    return [{'claim_id': str(i), 'patient': '', 'payer': 'PAYER A', 'dos': '08/04/2025', 'status': status, 'balance': '0.00'} for i in range(1, n + 1)]


class TheRun(unittest.TestCase):
    def test_only_the_claims_named(self):
        res, table, opened = _run({'claims': '65, 2 4;7', 'named_only': True}, [])
        self.assertEqual(opened, ['65', '2', '4', '7'])
        self.assertEqual((res['ok'], res['opened'], res['errors']), (True, 4, 0))
        it = table.items['claim#65']
        self.assertEqual((it['last_change_to'], it['submitted_last_at'], it['status_rows'], it['list_status_at_read']),
                         ('Insurance Accepted', '2026-02-06 13:22:34', 10, 'Insurance Accepted'))
        self.assertNotIn('_summary', table.items, 'a handful of claims is not the state of the whole list')

    def test_an_empty_box_is_not_a_run_over_everything(self):
        res, table, opened = _run({'named_only': True, 'claims': []}, _listed(5))
        self.assertEqual((res['ok'], opened, table.items), (False, [], {}))

    def test_one_claim_never_stops_the_run(self):
        res, table, opened = _run({'claims': ['1', '2', '3']}, [], fail={'2'})
        self.assertEqual((res['opened'], res['errors']), (2, 1))
        self.assertEqual(opened.count('2'), 1 + reader.RETRIES, 'two more tries, then on to the next')
        self.assertIn('did not open', table.items['claim#2']['read_error'])
        self.assertIn('claim#3', table.items)
        a = rules.assess(table.items['claim#2'], date(2026, 12, 16), TAT)
        self.assertEqual(a['exceptions'], [rules.READ_ERROR])

    def test_the_first_run_opens_what_the_batch_allows_and_the_next_goes_on(self):
        listed = _listed(7)
        res, table, opened = _run({'max_claims': 3}, listed)
        self.assertEqual((len(opened), res['opened'], res['left'], res['list_read']), (3, 3, 4, 7))
        self.assertEqual(len([k for k in table.items if k.startswith('claim#')]), 7, 'every claim of the list is in the ledger')
        res, table, opened2 = _run({'max_claims': 10}, listed, table)
        self.assertEqual((len(opened2), res['left']), (4, 0))
        self.assertFalse(set(opened) & set(opened2))
        res, table, opened3 = _run({}, listed, table)
        self.assertEqual(opened3, [], 'nothing new, nothing changed: nothing is opened')

    def test_a_changed_status_is_opened_again_first(self):
        listed = _listed(4)
        _, table, _ = _run({}, listed)
        listed[2]['status'] = 'Paid in Full'
        listed.append({'claim_id': '9', 'status': 'Pending'})
        res, table, opened = _run({}, listed, table)
        self.assertEqual(opened, ['3', '9'])

    def test_a_full_pass_goes_on_over_several_runs_and_ends(self):
        listed = _listed(5)
        _, table, _ = _run({}, listed)
        with mock.patch.object(reader, '_now', return_value='2099-01-01 00:00:00 UTC'):
            res, table, opened = _run({'full': True, 'max_claims': 2}, listed, table)
            self.assertEqual((len(opened), res['left'], res['full_pass']), (2, 3, 'on'))
        with mock.patch.object(reader, '_now', return_value='2099-01-02 00:00:00 UTC'):
            res, table, opened = _run({'max_claims': 2}, listed, table)
            self.assertEqual((len(opened), res['left']), (2, 1), 'a later run goes on with the pass')
            res, table, opened = _run({'max_claims': 2}, listed, table)
            self.assertEqual((len(opened), res['left']), (1, 0))
            self.assertTrue(res['full_pass'].startswith('done'))
            res, table, opened = _run({}, listed, table)
            self.assertEqual(opened, [])

    def test_a_list_not_read_whole_is_said_so(self):
        listed = _listed(4)
        table = _Table()
        page = mock.Mock(); page.url = 'x'
        with mock.patch.object(reader, 'ensure_table', return_value=table), mock.patch.object(reader.time, 'sleep'), \
                mock.patch.object(reader, 'read_list', return_value=(listed, 9, True)), mock.patch.object(reader, 'settle', return_value=True), \
                mock.patch.object(reader, 'read_one', side_effect=RuntimeError('x')), mock.patch.object(reader, 'on_login_page', return_value=False):
            res = reader.run_claim_logs_sync(mock.Mock(), {'max_claims': 1}, login=lambda *a: True, get_page=lambda: page, open_claim=None, close_claim=lambda p: True)
        self.assertFalse(res['list_complete'])
        self.assertIn('NOT the whole list', table.items['_run']['steps']['list'])

    def test_it_gives_way_when_ecw_keeps_sending_it_to_the_login_page(self):
        res, table, opened = _run({'claims': ['1', '2', '3', '4']}, [], bounce=True)
        self.assertFalse(res['ok'])
        self.assertIn('login page', res['stopped'])
        self.assertEqual(opened, ['1', '2'], 'two claims read after signing in again; the third time it gives way')
        self.assertEqual(res['left'], 2)

    def test_what_is_to_be_opened(self):
        known = {'1': {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending'}, '2': {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending'},
                 '3': {}}
        listed = [{'claim_id': '1', 'status': 'Pending'}, {'claim_id': '2', 'status': 'Submitted'}, {'claim_id': '3', 'status': 'Pending'}, {'claim_id': '4', 'status': 'Pending'}]
        self.assertEqual(reader.targets(listed, known), [('2', 'changed'), ('3', 'new'), ('4', 'new')])
        self.assertEqual(reader.targets(listed, known, full_since='2026-12-15'), [('2', 'changed'), ('3', 'new'), ('4', 'new'), ('1', 'full')])


class NoNameInTheJournal(unittest.TestCase):
    def test_the_reader_logs_numbers_and_statuses(self):
        src = open(os.path.join(ROOT, 'src', 'claimlogs', 'run.py'), encoding='utf-8').read()
        for line in re.findall(r'logger\.\w+\((.*)', src):
            self.assertNotIn('patient', line.lower())
            self.assertNotIn("['user']", line)
        den = open(os.path.join(ROOT, 'src', 'denials', 'ecw.py'), encoding='utf-8').read()
        self.assertNotIn('first row: {rows[0]}', den, 'the whole row held the name (F8)')


class ItsPlace(unittest.TestCase):
    def test_the_task_the_tab_and_the_table(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn("elif task_type == 'claim_logs_sync':", main)
        self.assertIn("if _settings.bot_role == 'claimlogs' and task_type not in CLAIMLOGS_TASKS:", main)
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        for piece in ("@app.route('/api/submission')", "@app.route('/api/submission.csv')", 'id="submission-section"',
                      '<option value="claim_logs_sync" data-bot="claimlogs">', "'name': 'Submission'"):
            self.assertIn(piece, d)
        cards = re.search(r'ACTIONS\.claimlogs = \[(.*?)\n        \];', d, re.S).group(1).split('{icon:')[1:]
        self.assertIn("title: 'B02 · Read only these claims'", cards[0])
        self.assertIn('named_only: true', cards[0])
        self.assertIn("input: {key: 'claims', list: true", cards[0])
        for card in cards[1:]:
            self.assertIn('confirm:', card, 'a batch takes an hour of the bot: it asks first')
        self.assertEqual(reader.LEDGER_TABLE, 'helixona-claim-ledger')

    def test_its_own_bot_is_prepared_and_not_installed(self):
        infra = os.path.join(ROOT, 'infra')
        if not os.path.isdir(infra):
            self.skipTest('infra/ is not on the host')
        unit = open(os.path.join(infra, 'helixona-agent-claimlogs.service'), encoding='utf-8').read()
        self.assertIn('BOT_ROLE=claimlogs', unit)
        self.assertIn('DISPLAY=:108', unit)
        for name in ('auto_deploy.sh',):
            self.assertNotIn('claimlogs', open(os.path.join(infra, name), encoding='utf-8').read(), 'the deploy does not install or start it')
        self.assertNotIn('claimlogs', open(os.path.join(ROOT, 'deploy_code.sh'), encoding='utf-8').read())
        sched = open(os.path.join(infra, 'setup_claimlogs_schedule.sh'), encoding='utf-8').read()
        self.assertIn('if [ "${APPLY:-}" = 1 ]', sched, 'it only says what it would do unless told to apply')


if __name__ == '__main__':
    unittest.main()
