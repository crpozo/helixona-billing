"""B04 — Open Claim Surveillance (docs/b04).

The acceptance cases are the three claims of the call of 2026-11-10 with
the dates the spec gives (section 12) and the five of the probe of
2026-12-17. Where the probe's message gives a fact and not the hour, the
hour here is a stand-in and is said so. No patient's name is in this file.
"""
import os
import re
import unittest
from datetime import date
from unittest import mock

from src.claimlogs import run as reader
from src.ecw import follow_up_logs as follow
from src.submission import status_rules as base
from src.surveillance import rules as watch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = watch.load()


def claim(cid, status, dos, claim_date, notes=(), changes=(), balance='0.00', box=None, read=True, **more):
    """A claim as the ledger holds it after a whole reading."""
    rows = sorted(({'at': a, 'by': b, 'action': '', 'note_chars': 20} for a, b in notes), key=lambda r: r['at'])
    dg = base.digest([{'at': a, 'user': 'user', 'text': t} for a, t in changes], [])
    item = {'claim_id': cid, 'status': status, 'dos': dos, 'balance': balance, 'claim_date': claim_date, 'logs_read_at': '2026-12-17 10:00:00 UTC',
            'status_complete': True, **dg}
    if read:
        item.update({'follow_up_read_at': '2026-12-17 10:00:00 UTC', 'note_checked_at': '2026-12-17 10:00:00 UTC', 'follow_up_rows': len(rows),
                     'last_note_at': rows[-1]['at'] if rows else '', 'last_note_by': rows[-1]['by'] if rows else '',
                     'note_box_at': (box or (rows[-1]['at'] if rows else '')), 'note_box_by': rows[-1]['by'] if rows else ''})
    item.update(more)
    return item


# Claim 2524 as the call showed it. The hour of the note of 04-02 is a stand-in.
NOTES_2524 = [('2026-11-10 12:29:39', 'user c'), ('2026-04-13 12:49:40', 'user b'), ('2026-04-02 09:00:00', 'user a')]
CHANGES_2524 = [('11-10-2026 12:29:38', 'Changed from Claim sent via Symplisend to Ready to Submit to Symplisend (Source : Claim, Trigger Detail: User Action)'),
                ('07-01-2026 18:42:40', 'Changed From: Ready to Submit to Symplisend to Claim sent via Symplisend')]


class TheCallOfNovemberTenth(unittest.TestCase):
    """Section 12 of the spec, on the dates it gives."""

    def test_9349_never_followed_up(self):
        c = claim('9349', 'Pending', '10/31/2026', '2026-11-01', notes=[], changes=[('11-01-2026 21:00:08', 'Changed From: to Pending')], balance='2,882.50')
        r = watch.assess(c, date(2026, 11, 10), CFG)
        self.assertEqual((r['alert'], r['never_followed'], r['aging_dos'], r['aging_claim']), (watch.NEVER_FOLLOWED_UP, True, 10, 9))
        self.assertEqual((r['tat_text'], r['overdue']), ('30 Days', False), 'Pending has 30 days in the sheet: not overdue, and still an alert')
        self.assertEqual(r['last_note_at'], '')

    def test_2524_the_day_before_overdue(self):
        # Run on 11/09: Claim sent via Symplisend (30 days); last note 04-13
        # (210 days before), last status change 07-01 (131 days before).
        c = claim('2524', 'Claim sent via Symplisend', '01/20/2026', '2026-01-21', notes=NOTES_2524[1:], changes=CHANGES_2524[1:], balance='2,222.50')
        r = watch.assess(c, date(2026, 11, 9), CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['tat_limit'], r['days_over']), (watch.OVERDUE, 131, 30, 101))
        self.assertEqual((r['last_work_at'], r['last_work_is']), ('2026-07-01 18:42:40', 'status change'), 'the later of the note and the status change')
        self.assertEqual((date(2026, 11, 9) - date(2026, 4, 13)).days, 210)
        self.assertEqual((r['category'], r['notes']), ('Payer', 2))

    def test_2524_the_day_it_was_worked_no_alert(self):
        c = claim('2524', 'Ready to Submit to Symplisend', '01/20/2026', '2026-01-21', notes=NOTES_2524, changes=CHANGES_2524, balance='2,222.50')
        r = watch.assess(c, date(2026, 11, 10), CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['last_work_at'], r['last_work_is']), ('', 0, '2026-11-10 12:29:39', 'note'))
        self.assertEqual((r['category'], r['tat_text'], r['aging_dos'], r['aging_claim']), ('Practice', '3-5 business days', 294, 293))
        self.assertIn(watch.RETIRED_STATUS, [] + r['flags'] + [watch.RETIRED_STATUS])      # the status itself is not a red row
        self.assertNotIn(watch.RETIRED_STATUS, r['flags'])
        # And a week of nobody touching it: six business days against five.
        self.assertEqual(watch.assess(c, date(2026, 11, 17), CFG)['alert'], '', 'five business days: not yet over five')
        late = watch.assess(c, date(2026, 11, 18), CFG)
        self.assertEqual((late['alert'], late['days_counted'], late['days_over']), (watch.OVERDUE, 6, 1))

    def test_4886_changed_that_day_within_its_tat(self):
        c = claim('4886', 'Ready to Submit (Electronic)', '04/23/2026', '2026-04-30', notes=[('2026-11-10 12:24:50', 'user c')],
                  changes=[('11-10-2026 12:24:43', 'Changed from Claim sent via Symplisend to Ready to Submit (Electronic) (Source : Claim, Trigger Detail: User Action)')])
        r = watch.assess(c, date(2026, 11, 10), CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['category']), ('', 0, 'Billing Team'))
        self.assertEqual((r['aging_dos'], r['aging_claim']), (201, 194))


class TheFiveOfTheProbe(unittest.TestCase):
    """2026-12-17. Dates the probe gave; hours and the 9349's and 4886's
    last status change are stand-ins."""
    TODAY = date(2026, 12, 17)

    def test_9349_has_a_note_now(self):
        c = claim('9349', 'Insurance Accepted', '10/31/2026', '2026-11-01', notes=[('2026-12-04 10:00:00', 'user a')],
                  changes=[('12-04-2026 10:00:00', 'Changed From: Submitted to Insurance Accepted')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['tat_limit'], r['due_in'], r['due_soon'], r['aging_dos'], r['aging_claim']), ('', 13, 30, 17, False, 47, 46))

    def test_2524_three_notes_and_nothing_since(self):
        c = claim('2524', 'Ready to Submit to Symplisend', '01/20/2026', '2026-01-21', notes=NOTES_2524, changes=CHANGES_2524)
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['notes'], r['last_note_at'], r['last_note_by']), (watch.OVERDUE, 3, '2026-11-10 12:29:39', 'user c'))
        self.assertEqual((r['days_idle'], r['days_counted'], r['days_over']), (37, 27, 22))

    def test_4886_one_note(self):
        c = claim('4886', 'Insurance Accepted', '04/23/2026', '2026-04-30', notes=[('2026-11-12 09:00:00', 'user c')],
                  changes=[('11-12-2026 23:01:10', 'Changed From: Clearinghouse Accepted to Insurance Accepted')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['days_over']), (watch.OVERDUE, 35, 5))

    def test_claim_2_is_closed(self):
        c = claim('2', 'Settled', '07/01/2025', '2025-07-02', notes=[('2026-07-06 11:30:00', 'user a')],
                  changes=[('07-06-2026 11:32:23', 'Changed From: Rule Engine Error to Settled')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['open'], r['alert'], r['tat_text'], r['flags']), (False, '', 'closed', []))

    def test_claim_4_no_note_and_an_empty_box(self):
        c = claim('4', 'ERA PAYER DENIED', '07/15/2025', '2025-07-16', notes=[],
                  changes=[('10-01-2026 02:10:02', 'Changed from Patient to ERA PAYER DENIED'), ('07-16-2025 11:17:48', 'Changed From: to Pending')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['never_followed'], r['overdue'], r['days_idle'], r['days_counted']), (watch.NEVER_FOLLOWED_UP, True, True, 77, 55))
        self.assertEqual((r['last_note_at'], r['last_work_is'], r['category']), ('', 'status change', watch.UNASSIGNED))


class TheRules(unittest.TestCase):
    TODAY = date(2026, 12, 17)

    def test_a_claim_not_read_yet_is_not_an_alert(self):
        c = claim('7', 'Pending', '07/22/2025', '', read=False)
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['read'], r['never_followed']), ('', False, False), 'no note read is not "no note"')
        self.assertIn(watch.NOT_READ, r['flags'])

    def test_the_box_newer_than_the_ledgers_latest_note(self):
        # A second look found a note written since the Follow Up Logs were read.
        c = claim('8', 'Insurance Accepted', '01/05/2026', '2026-01-06', notes=[('2026-03-01 09:00:00', 'user a')],
                  changes=[('03-01-2026 09:00:00', 'Changed From: Submitted to Insurance Accepted')])
        self.assertEqual(watch.assess(c, self.TODAY, CFG)['alert'], watch.OVERDUE)
        c.update({'note_box_at': '2026-12-16 15:00:00', 'note_box_by': 'user b'})
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['last_note_at'], r['last_note_by'], r['days_idle']), ('', '2026-12-16 15:00:00', 'user b', 1))

    def test_a_status_with_no_tat_never_alerts_as_overdue(self):
        c = claim('9', 'Code Correct Error', '01/05/2026', '2026-01-06', notes=[('2026-02-01 09:00:00', 'user a')],
                  changes=[('02-01-2026 09:00:00', 'Changed From: Submitted to Code Correct Error')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['tat_text']), ('', 'no TAT'))
        self.assertEqual(sorted(r['flags']), [watch.NO_TAT, watch.RETIRED_STATUS])
        c = claim('9', 'Code Correct Error', '01/05/2026', '2026-01-06', notes=[])
        self.assertEqual(watch.assess(c, self.TODAY, CFG)['alert'], watch.NEVER_FOLLOWED_UP, 'never followed up alerts whatever the TAT')

    def test_the_sheet_first_then_the_sop_sheet(self):
        self.assertEqual(CFG['table'][base.norm('Pending')]['limit'], 30, 'the sheet of 12-01 wins where it has the status')
        rule = CFG['table'][base.norm('277 Finalized')]
        self.assertEqual((rule['limit'], rule['type'], rule['source']), (5, 'business', 'SOP sheet'))
        self.assertNotIn(base.norm('277 Finalized'), base.load_tat()['table'], 'the B02 keeps to its own sheet')
        self.assertNotIn(base.norm('Paid to Patient'), CFG['table'])

    def test_who_owns_a_status(self):
        for status, cat in (('Insurance Accepted', 'Payer'), ('Insurance Rejected', 'Billing Team'), ('Ready to Submit to Symplisend', 'Practice'),
                            ('READY TO SUBMIT (ELECTRONIC)', 'Billing Team'), ('Patient', watch.UNASSIGNED)):
            self.assertEqual(watch.assess(claim('1', status, '01/05/2026', ''), self.TODAY, CFG)['category'], cat, status)
        mine = dict(CFG, owner={base.norm('Ready to Submit to Symplisend'): 'Carlos'})
        self.assertEqual(watch.assess(claim('1', 'Ready to Submit to Symplisend', '01/05/2026', ''), self.TODAY, mine)['owner'], 'Carlos')

    def test_what_counts_as_work_is_configuration(self):
        c = claim('2524', 'Claim sent via Symplisend', '01/20/2026', '2026-01-21', notes=NOTES_2524[1:], changes=CHANGES_2524[1:])
        self.assertEqual(watch.assess(c, date(2026, 11, 9), dict(CFG, last_work='note'))['days_idle'], 210)
        self.assertEqual(watch.assess(c, date(2026, 11, 9), dict(CFG, last_work='status'))['days_idle'], 131)
        self.assertEqual(CFG['last_work'], 'latest')
        self.assertEqual(CFG['sort_by'], 'dos')

    def test_the_order_alerts_first_the_oldest_then_the_largest(self):
        old = claim('1', 'Insurance Accepted', '08/01/2025', '', notes=[], balance='10.00')
        big = claim('2', 'Insurance Accepted', '03/01/2026', '', notes=[], balance='9,000.00')
        small = claim('3', 'Insurance Accepted', '03/01/2026', '', notes=[], balance='50.00')
        fine = claim('4', 'Insurance Accepted', '07/01/2025', '', notes=[('2026-12-16 09:00:00', 'u')], balance='99,999.00')
        shut = claim('5', 'Paid in Full', '07/01/2025', '', notes=[], balance='0.00')
        unread = claim('6', 'Pending', '07/01/2025', '', read=False)
        rows = [watch.assess(c, self.TODAY, CFG) for c in (shut, fine, small, unread, big, old)]
        rows.sort(key=lambda r: watch.rank(r, 'dos'))
        self.assertEqual([r['claim_id'] for r in rows], ['1', '2', '3', '6', '4', '5'])
        sm = watch.summarize(rows)
        self.assertEqual((sm['open'], sm['closed'], sm['alerts'], sm['never_followed'], sm['within'], sm['not_read']), (5, 1, 3, 3, 1, 1))
        self.assertEqual(sm['by_category'], {'Payer': {'open': 4, 'alerts': 3}, watch.UNASSIGNED: {'open': 1, 'alerts': 0}})

    def test_about_to_pass_its_tat(self):
        c = claim('1', 'Insurance Accepted', '01/05/2026', '', notes=[('2026-11-18 09:00:00', 'u')])
        r = watch.assess(c, self.TODAY, CFG)
        self.assertEqual((r['alert'], r['days_idle'], r['due_in'], r['due_soon']), ('', 29, 1, True))


class ASecondLookBeforeAnAlert(unittest.TestCase):
    TODAY = date(2026, 12, 17)

    def test_which_claims_and_in_what_order(self):
        seen_today = '2026-12-17 08:00:00 UTC'
        before = '2026-12-10 08:00:00 UTC'
        known = {
            '1': claim('1', 'Insurance Accepted', '08/01/2025', '', notes=[], follow_up_read_at=before, note_checked_at=before),
            '2': claim('2', 'Insurance Accepted', '03/01/2026', '', notes=[], balance='900.00', follow_up_read_at=before, note_checked_at=before),
            '3': claim('3', 'Insurance Accepted', '03/01/2026', '', notes=[('2026-11-18 09:00:00', 'u')], follow_up_read_at=before, note_checked_at=before),
            '4': claim('4', 'Insurance Accepted', '07/01/2025', '', notes=[], follow_up_read_at=before, note_checked_at=seen_today),
            '5': claim('5', 'Paid in Full', '07/01/2025', '', notes=[], follow_up_read_at=before, note_checked_at=before),
            '6': claim('6', 'Pending', '07/01/2025', '', read=False),
            '7': claim('7', 'Insurance Accepted', '07/01/2025', '', notes=[('2026-12-15 09:00:00', 'u')], follow_up_read_at=before, note_checked_at=before),
        }
        self.assertEqual(watch.to_verify(known, self.TODAY, CFG), [('1', 'verify'), ('2', 'verify'), ('3', 'due soon')],
                         'alerts by age, then those due; not the one looked at today, the closed, the unread, or the one in time')

    def test_only_the_box_is_read_and_a_newer_note_is_kept(self):
        old = {'last_note_at': '2026-04-13 12:49:40', 'last_note_by': 'user b'}
        up = reader.note_update(old, {'status': 'Insurance Accepted'}, {'found': True, 'at': '2026-12-16 15:00:00', 'by': 'user c'}, 'now')
        self.assertEqual((up['last_note_at'], up['last_note_by'], up['note_checked_at'], up['note_box_at']), ('2026-12-16 15:00:00', 'user c', 'now', '2026-12-16 15:00:00'))
        same = reader.note_update(old, {'status': 'x'}, {'found': True, 'at': '2026-04-13 12:49:40', 'by': 'user b'}, 'now')
        self.assertNotIn('last_note_at', same)
        self.assertEqual(same['note_checked_at'], 'now')
        src = open(os.path.join(ROOT, 'src', 'claimlogs', 'run.py'), encoding='utf-8').read()
        body = src.split('def check_note(', 1)[1].split('\ndef ', 1)[0]
        self.assertNotIn('read_follow_up', body)
        self.assertNotIn('read_claim_logs', body)
        self.assertIn('close_claim(page)', body.split('finally:', 1)[1])

    def test_no_box_is_a_claim_with_no_note(self):
        # Claim 4: eCW draws the box only once the claim has a note.
        page = mock.Mock()
        with mock.patch.object(follow, 'read_header', return_value={'status': 'ERA PAYER DENIED'}), \
                mock.patch.object(follow, 'read_box', return_value={'found': False, 'at': '', 'by': ''}):
            header, box = reader.check_note(page, '4', lambda p, c: True, lambda p: True)
        up = reader.note_update({'last_note_at': ''}, header, box, 'now')
        self.assertEqual((up['note_box_at'], up['note_checked_at']), ('', 'now'))
        self.assertNotIn('last_note_at', up)
        with mock.patch.object(follow, 'read_header', return_value=None), mock.patch.object(follow, 'read_box', return_value={'found': False}):
            with self.assertRaises(reader.NotRead):
                reader.check_note(page, '4', lambda p, c: True, lambda p: True)


class TheNotesAreReadWholeOrNotAtAll(unittest.TestCase):
    GOOD = {'Claim Status': {'found': True, 'rows': [], 'total': 0, 'complete': True}, 'Claim Submission': {'found': False},
            'header': {'claim_date': '2026-01-21', 'service_date': '2026-01-20', 'status': 'Pending'}}

    def test_whole(self):
        read = {**self.GOOD, 'box': {'found': True, 'at': '', 'by': ''}, reader.FOLLOW_UP: {'ok': True, 'rows': []}}
        self.assertEqual(reader.whole(read), '')
        item = reader.snapshot({'claim_id': '4', 'status': 'Pending'}, read, 'now')
        self.assertEqual((item['follow_up_rows'], item['last_note_at'], item['follow_up_read_at'], item['claim_date'], item['note_box_differs']), (0, '', 'now', '2026-01-21', False))

    def test_not_read(self):
        for fu in ({'ok': False, 'rows': [], 'why': 'the Follow Up Logs window did not open'},
                   {'ok': False, 'rows': [], 'why': 'the Follow up panel shows a note and the Follow Up Logs window showed no row'}):
            why = reader.whole({**self.GOOD, 'box': {'found': True, 'at': '2026-11-10 12:29:39'}, reader.FOLLOW_UP: fu})
            self.assertTrue(why.startswith('Follow Up Logs: '), why)
        self.assertIn('header', reader.whole({**self.GOOD, 'header': None, 'box': {'found': True}, reader.FOLLOW_UP: {'ok': True, 'rows': []}}))

    def test_the_window_is_checked_against_the_box(self):
        # read_follow_up: a box with a note and a window with no row is a
        # window that was not read; no box to check against is not a pass.
        src = open(os.path.join(ROOT, 'src', 'ecw', 'follow_up_logs.py'), encoding='utf-8').read()
        self.assertIn("elif box and box.get('found') and box.get('at') and not rows:", src)
        self.assertIn("elif box is not None and not box.get('found') and rows:", src)

    def test_claim_4_no_box_and_no_row_is_never_followed_up(self):
        # 2026-12-17: the one true "never followed up" we have was refused
        # as not read, because its panel has no box at all.
        fake = mock.Mock()

        def first(page, script, want):
            if follow.OPEN_JS in script:
                return 'clicked', fake
            if follow.ROWS_JS in script:
                return {'open': True, 'rows': [], 'heads': ['datetime', 'entered by', 'action', 'notes'], 'has_columns': True}, fake
            return None, None
        fake.evaluate.return_value = 'no window'
        with mock.patch.object(follow, '_first', side_effect=first), mock.patch.object(follow.time, 'sleep'):
            none = follow.read_follow_up(mock.Mock(), {'found': False, 'at': '', 'by': ''})
            empty = follow.read_follow_up(mock.Mock(), {'found': True, 'at': '', 'by': ''})
            noted = follow.read_follow_up(mock.Mock(), {'found': True, 'at': '2026-11-10 12:29:39', 'by': 'user c'})
        self.assertEqual((none['ok'], none['rows'], none['why']), (True, [], ''))
        self.assertTrue(empty['ok'])
        self.assertEqual((noted['ok'], noted['why']), (False, 'the Follow up panel shows a note and the Follow Up Logs window showed no row'))
        read = {**self.GOOD, 'header': {'claim_date': '2025-07-16', 'service_date': '2025-07-15', 'status': 'ERA PAYER DENIED'},
                'box': {'found': False, 'at': '', 'by': ''}, reader.FOLLOW_UP: none}
        self.assertEqual(reader.whole(read), '')
        item = reader.snapshot({'claim_id': '4', 'status': 'ERA PAYER DENIED', 'dos': '07/15/2025'}, read, '2026-12-17 10:00:00 UTC')
        r = watch.assess(item, date(2026, 12, 17), CFG)
        self.assertEqual((r['read'], r['alert'], r['notes']), (True, watch.NEVER_FOLLOWED_UP, 0))

    def test_rows_under_a_panel_with_no_box_is_not_a_reading(self):
        fake = mock.Mock()
        rows = [{'at': '2026-11-10 12:29:39', 'by': 'user c', 'action': '', 'note_chars': 5}]

        def first(page, script, want):
            if follow.OPEN_JS in script:
                return 'clicked', fake
            return {'open': True, 'rows': rows, 'heads': [], 'has_columns': True}, fake
        fake.evaluate.return_value = 'no window'
        with mock.patch.object(follow, '_first', side_effect=first), mock.patch.object(follow.time, 'sleep'):
            got = follow.read_follow_up(mock.Mock(), {'found': False, 'at': '', 'by': ''})
        self.assertFalse(got['ok'])
        self.assertIn('no Last Updated By box', got['why'])

    def test_the_box_and_the_latest_row(self):
        rows = [{'at': '2026-04-13 12:49:40', 'by': 'user b', 'action': '', 'note_chars': 30}, {'at': '2026-11-10 12:29:39', 'by': 'user c', 'action': '', 'note_chars': 12}]
        read = {**self.GOOD, 'box': {'found': True, 'at': '2026-11-10 12:29:39', 'by': 'user c'}, reader.FOLLOW_UP: {'ok': True, 'rows': rows}}
        item = reader.snapshot({'claim_id': '2524', 'status': 'Pending'}, read, 'now')
        self.assertEqual((item['last_note_at'], item['last_note_by'], item['follow_up_rows'], item['note_box_differs']), ('2026-11-10 12:29:39', 'user c', 2, False))
        # A box that shows another moment than the latest row: written down, and the later of the two is the last note.
        read['box'] = {'found': True, 'at': '2026-12-01 08:00:00', 'by': 'user d'}
        item = reader.snapshot({'claim_id': '2524', 'status': 'Insurance Accepted', 'dos': '01/20/2026'}, read, '2026-12-17 10:00:00 UTC')
        self.assertTrue(item['note_box_differs'])
        r = watch.assess(item, date(2026, 12, 17), CFG)
        self.assertEqual((r['last_note_at'], r['last_note_by']), ('2026-12-01 08:00:00', 'user d'))

    def test_a_notes_words_are_not_kept(self):
        src = open(os.path.join(ROOT, 'src', 'ecw', 'follow_up_logs.py'), encoding='utf-8').read()
        self.assertIn("note_chars: cell('note').length", src)
        self.assertNotIn("note: cell('note')", src)


class AlertedHowManyTimes(unittest.TestCase):
    def test_once_a_day_and_cleared_when_it_stops(self):
        from tests.test_submission_monitor import _Table
        table = _Table()
        alerting = claim('1', 'Insurance Accepted', '08/01/2025', '', notes=[])
        quiet = claim('2', 'Insurance Accepted', '08/01/2025', '', notes=[('2026-12-16 09:00:00', 'u')], times_alerted=4, first_alert_at='2026-12-01')
        known = {'1': alerting, '2': quiet}
        self.assertEqual(reader.count_alerts(table, known, date(2026, 12, 17), CFG), 1)
        self.assertEqual((table.items['claim#1']['times_alerted'], table.items['claim#1']['first_alert_at']), (1, '2026-12-17'))
        self.assertEqual((table.items['claim#2']['times_alerted'], table.items['claim#2']['first_alert_at']), (0, ''))
        known['1'].update(table.items['claim#1'])
        reader.count_alerts(table, known, date(2026, 12, 17), CFG)
        self.assertEqual(table.items['claim#1']['times_alerted'], 1, 'a second run the same day does not count twice')
        reader.count_alerts(table, known, date(2026, 12, 18), CFG)
        self.assertEqual((table.items['claim#1']['times_alerted'], table.items['claim#1']['first_alert_at']), (2, '2026-12-17'))
        known['1'].update(table.items['claim#1'])
        r = watch.assess(known['1'], date(2026, 12, 18), CFG)
        self.assertEqual((r['times_alerted'], r['first_alert_at']), (2, '2026-12-17'))


class NothingIsSaved(unittest.TestCase):
    def test_what_is_never_pressed(self):
        src = open(os.path.join(ROOT, 'src', 'ecw', 'follow_up_logs.py'), encoding='utf-8').read()
        code = src.split('MAY_CLICK = ', 1)[1].split('\n', 1)[1]
        for label in ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)', 'Print', 'Claims Logs'):
            self.assertIn(label, follow.NEVER_PRESS)
            self.assertNotIn(f"'{label}'", code, f'{label} must never be asked for')
        self.assertEqual(follow.MAY_CLICK, ('Logs', 'Close'))
        clicks = {name: len(re.findall(r'\.click\(\)', js)) for name, js in (('open', follow.OPEN_JS), ('close', follow.CLOSE_JS), ('header', follow.HEADER_JS),
                                                                              ('box', follow.BOX_JS), ('rows', follow.ROWS_JS))}
        self.assertEqual(clicks, {'open': 1, 'close': 1, 'header': 0, 'box': 0, 'rows': 0})
        self.assertIn("said(el) !== 'Logs'", follow.OPEN_JS)
        self.assertIn("said(e) === 'Close'", follow.CLOSE_JS)
        self.assertIn('const root = fuWindow();', follow.CLOSE_JS)
        self.assertNotIn('View Status Log', code)

    def test_dates_as_ecw_writes_them(self):
        self.assertEqual(follow.mdy_iso('04/30/2026'), '2026-04-30')
        self.assertEqual(follow.mdy_iso(''), '')
        self.assertEqual(follow.stamp('2026-11-10 12:29:39'), '2026-11-10 12:29:39')
        self.assertTrue(follow.same_minute('2026-11-10 12:29:39', '2026-11-10 12:29:02'))
        self.assertFalse(follow.same_minute('', ''))


class ItsPlace(unittest.TestCase):
    def test_the_tab_reads_the_ledger_and_its_tasks_go_to_the_reader(self):
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        for piece in ("@app.route('/api/surveillance')", "@app.route('/api/surveillance.csv')", 'id="surveillance-section"', "'name': 'Surveillance'",
                      '<option value="claim_logs_sync" data-bot="surveillance">', "request.args.get('category')"):
            self.assertIn(piece, d)
        cards = re.search(r'ACTIONS\.surveillance = \[(.*?)\n        \];', d, re.S).group(1).split('{icon:')[1:]
        self.assertIn("title: 'B04 · Read only these claims'", cards[0])
        self.assertIn('named_only: true', cards[0])
        self.assertIn('confirm:', cards[1])
        for card in cards:
            self.assertNotIn('create', card, 'nothing here creates a claim')
        api = d.split('def _surveillance_data(', 1)[1].split('\n@app.route', 1)[0]
        self.assertNotIn('sqs', api)
        self.assertNotIn('BrowserManager', api)

    def test_the_b02_tab_is_as_it_was(self):
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn('def _submission_data(', d)
        self.assertNotIn('_watch', d.split('def _submission_data(', 1)[1].split('\n_surveillance_cache', 1)[0], 'its numbers come from its own sheet only')


if __name__ == '__main__':
    unittest.main()
