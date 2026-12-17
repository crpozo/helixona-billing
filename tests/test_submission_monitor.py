"""B02 — Submission and Payer-Acknowledgment Monitor (docs/b02).

The rules are tested with what the probes of 2026-12-16 read on claim 65;
the reader with a claim window that is not there (fakes), so that what is
held here is the order of things: a row is believed only under the radio
that was asked for, nothing is left open, one claim never stops a run.
No patient's name is in this file.
"""
import json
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

# Claim 65, Log Type = Claim Status: the fifteen rows the second probe read
# (docs/b02, section 14.3), newest first as eCW drew them.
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
    ('01-14-2026 03:02:45', 'Changed From: Print HCFA to Submitted'),
    ('01-07-2026 13:41:22', 'Changed From: Submitted to Print HCFA'),
    ('10-29-2025 12:41:44', 'Changed From: Pending With Errors to Submitted'),
    ('08-07-2025 21:00:30', 'Changed From: Pending to Pending With Errors'),
    ('08-07-2025 21:00:08', 'Changed From: to Pending'),
]
# Claim 65, Log Type = Claim Submission: the dates of the first probe, the
# wording of the second ("<Electronic|Paper> Submission to <payer>"). The
# payer's name is a stand-in.
CLAIM_65_SENT = [
    ('02-06-2026 13:22:34', 'Electronic Submission to PAYER A'),
    ('02-02-2026 11:03:03', 'Electronic Submission to PAYER A'),
    ('01-14-2026 03:02:22', 'Paper Submission to PAYER A'),
    ('11-25-2025 02:04:20', 'Paper Submission to PAYER A'),
]
# Claims 2, 4 and 7: their rows as the second probe read them (2026-12-16),
# newest first. Date/Time · who ("support" is eCW's own user) · description.
CLAIM_2 = [
    ('07-06-2026 11:32:23', 'user', 'Changed From: Rule Engine Error to Settled'),
    ('07-02-2025 10:32:46', 'user', 'Changed From: Patient to Rule Engine Error'),
    ('07-02-2025 10:32:45', 'user', 'Changed From: to Patient'),
]
CLAIM_4 = [
    ('10-01-2026 02:10:02', 'user', 'Changed from Patient to ERA PAYER DENIED'),
    ('08-08-2025 02:56:49', 'user', 'Changed From: Ready to Submit (Electronic) to Patient'),
    ('07-16-2025 11:20:29', 'user', 'Changed From: Pending With Errors to Ready to Submit (Electronic)'),
    ('07-16-2025 11:18:07', 'user', 'Changed From: Pending to Pending With Errors'),
    ('07-16-2025 11:17:48', 'user', 'Changed From: to Pending'),
]
CLAIM_7 = [
    ('12-29-2025 23:09:39', 'user', 'Changed From: In Process to Patient'),
    ('12-10-2025 12:09:56', 'user', 'Changed From: Submitted to In Process'),
    ('11-05-2025 01:32:47', 'user', 'Changed From: To Coding Team to Submitted'),
    ('10-30-2025 11:03:59', 'user', 'Changed From: Insurance Rejected to To Coding Team'),
    ('10-29-2025 23:03:28', 'support', 'Changed From: Clearinghouse Accepted to Insurance Rejected'),
    ('10-29-2025 23:03:18', 'support', 'Changed From: Submitted to Clearinghouse Accepted'),
    ('10-29-2025 11:00:56', 'user', 'Changed From: Ready to Submit (Electronic) to Submitted'),
    ('10-29-2025 00:43:26', 'user', 'Changed From: Clearinghouse Accepted to Ready to Submit (Electronic)'),
    ('09-23-2025 23:09:17', 'support', 'Changed From: Submitted to Clearinghouse Accepted'),
    ('09-23-2025 11:00:10', 'user', 'Changed From: Ready to Submit (Electronic) to Submitted'),
    ('09-23-2025 10:37:26', 'user', 'Changed From: Clearinghouse Accepted to Ready to Submit (Electronic)'),
    ('08-18-2025 23:06:40', 'support', 'Changed From: Submitted to Clearinghouse Accepted'),
    ('08-18-2025 11:02:18', 'user', 'Changed From: Ready to Submit (Electronic) to Submitted'),
    ('08-18-2025 00:48:49', 'user', 'Changed From: Pending With Errors to Ready to Submit (Electronic)'),
    ('08-08-2025 03:07:26', 'user', 'Changed From: Pending to Pending With Errors'),
    ('07-28-2025 03:39:34', 'user', 'Changed From: Pending With Errors to Pending'),
    ('07-22-2025 21:00:23', 'user', 'Changed From: Pending to Pending With Errors'),
    ('07-22-2025 21:00:08', 'user', 'Changed From: to Pending'),
]
CLAIM_7_SENT = [
    ('11-05-2025 01:32:50', 'user', 'Paper Submission to Blue Shield of California'),
    ('10-29-2025 11:00:56', 'user', 'Electronic Submission to Blue Cross California'),
    ('09-23-2025 11:00:10', 'user', 'Electronic Submission to Blue Cross California'),
    ('08-18-2025 11:02:19', 'user', 'Electronic Submission to Blue Cross California'),
]


def rows_of(pairs):
    return [{'at': p[0], 'user': 'someone (su)' if len(p) == 2 else p[1], 'text': p[-1]} for p in pairs]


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


class WhatTheFirstBatchCouldNotCut(unittest.TestCase):
    """2026-12-16, 300 claims: UNPARSED_DESCRIPTION on 57 of the 261 read."""

    def test_the_suffix_of_the_b04_call(self):
        got = rules.parse_change('Changed from Claim sent via Symplisend to Ready to Submit to Symplisend (Source : Claim, Trigger Detail: User Action)')
        self.assertEqual((got['ok'], got['from'], got['to']), (True, 'Claim sent via Symplisend', 'Ready to Submit to Symplisend'))
        got = rules.parse_change('Changed from Claim sent via Symplisend to Ready to Submit (Electronic) (Source : Claim, Trigger Detail: User Action)')
        self.assertEqual(got['to'], 'Ready to Submit (Electronic)')

    def test_the_statuses_the_clinic_no_longer_works_in(self):
        for name in ('To Billing Team', 'To Credentialing', 'EV Pending', 'To Karina', 'To AM Team', 'Waiting for Denial', 'Submitted to Symplisend',
                     'Paid', 'Requires review - eligibility', 'Revision required - Symplisend'):
            self.assertEqual(rules.canonical(name.upper()), name)
            self.assertNotIn(rules.norm(name), TAT['table'], 'known, with no TAT')
        for text, frm, to in (('Changed From: To Billing Team to To Credentialing', 'To Billing Team', 'To Credentialing'),
                              ('Changed From: Submitted to Symplisend to Submitted', 'Submitted to Symplisend', 'Submitted'),
                              ('Changed From: Pending to Submitted to Symplisend', 'Pending', 'Submitted to Symplisend'),
                              ('Changed From: Paid to Paid to Patient', 'Paid', 'Paid to Patient'),
                              ('Changed From: EV Pending to Ready to Submit (Electronic)', 'EV Pending', 'Ready to Submit (Electronic)')):
            got = rules.parse_change(text)
            self.assertEqual((got['ok'], got['from'], got['to']), (True, frm, to), text)

    def test_another_spelling_of_a_retired_status(self):
        # The two claims left after the batch was read again from the ledger.
        got = rules.parse_change('Changed From: Ready to Submit to Symplisend to Revision Required SympliSend')
        self.assertEqual((got['ok'], got['from'], got['to']), (True, 'Ready to Submit to Symplisend', 'Revision required - Symplisend'))
        self.assertNotIn('unknown_from', got)
        self.assertEqual(rules.canonical('revision required symplisend'), 'Revision required - Symplisend')
        self.assertNotIn(rules.norm('Revision required - Symplisend'), TAT['table'], 'no TAT, like the other red rows')

    def test_an_old_name_it_came_from_does_not_lose_the_status_it_went_to(self):
        got = rules.parse_change('Changed From: Some Old Queue to Insurance Accepted')
        self.assertEqual((got['ok'], got['from'], got['to'], got['unknown_from']), (True, 'Some Old Queue', 'Insurance Accepted', 'Some Old Queue'))
        dg = rules.digest(rows_of([('03-01-2026 10:00:00', 'Changed From: Some Old Queue to Insurance Accepted')]), [])
        self.assertEqual((dg['unparsed'], dg['unknown_statuses'], dg['last_change_to']), ([], ['Some Old Queue'], 'Insurance Accepted'))
        # The status it went TO must be known: that one is never guessed.
        self.assertFalse(rules.parse_change('Changed From: Pending to Some New Queue')['ok'])
        self.assertFalse(rules.parse_change('Changed From: Somewhere to Paid to Patient')['ok'], 'two ways to cut it: not chosen')

    def test_claims_read_before_are_set_right_from_the_ledger(self):
        # Their logs are in the ledger: eCW is not opened again for them.
        table = _Table()
        pairs = [('06-01-2026 10:00:00', 'Changed From: To Billing Team to Insurance Accepted'),
                 ('05-01-2026 10:00:00', 'Changed From: Submitted to To Billing Team'),
                 ('04-01-2026 10:00:00', 'Changed From: Pending to Submitted')]
        # As the first batch stored it: the two lines with the name it did
        # not know were not cut, so the last change it saw was the oldest.
        dg = rules.digest(rows_of(pairs[2:]), [])
        dg['status_log'] = [{'at': rules.iso(rules.parse_dt(a)), 'user': 'someone (su)', 'text': t, 'from': '', 'to': '', 'ok': False} for a, t in pairs[:2]] + dg['status_log']
        dg['unparsed'] = [t for _a, t in pairs[:2]]
        self.assertEqual(dg['last_change_to'], 'Submitted')
        table.put_item({'item_id': 'claim#191', 'claim_id': '191', 'status': 'Insurance Accepted', 'logs_read_at': 'x', 'status_complete': True,
                        'list_status_at_read': 'Insurance Accepted', **dg})
        before = rules.assess(table.items['claim#191'], date(2026, 12, 16), TAT)
        self.assertEqual(sorted(before['exceptions']), [rules.STATUS_MISMATCH, rules.UNPARSED_DESCRIPTION], 'as claim 191 stood')
        known = reader.load_snapshots(table)
        self.assertEqual(reader.read_again_from_the_ledger(table, known), 1)
        after = rules.assess(table.items['claim#191'], date(2026, 12, 16), TAT)
        self.assertEqual((after['exceptions'], after['last_change_at'], after['submitted_at']), ([], '2026-06-01 10:00:00', '2026-04-01 10:00:00'))
        self.assertEqual(reader.read_again_from_the_ledger(table, reader.load_snapshots(table)), 0, 'nothing left to set right')

    def test_each_text_not_cut_is_written_once_with_its_count(self):
        table = _Table()
        known = {'1': {'unparsed': ['Changed From: A to B'], 'unknown_statuses': ['Old Queue']},
                 '2': {'unparsed': ['Changed From: A to B', 'Moved'], 'unknown_statuses': []}, '3': {}}
        with mock.patch.object(reader.logger, 'info') as info:
            self.assertEqual(reader.what_cannot_be_cut(table, known), (2, 1))
        said = '\n'.join(str(c.args[0]) for c in info.call_args_list)
        self.assertEqual(said.count('Changed From: A to B'), 1)
        self.assertIn('UNPARSED (2 claim(s)): Changed From: A to B', said)
        self.assertIn('UNKNOWN STATUS in a log (1 claim(s)): Old Queue', said)
        self.assertEqual(table.items['_unparsed']['texts'][0], {'text': 'Changed From: A to B', 'claims': 2})

    def test_a_status_can_be_set_apart_in_the_file(self):
        # "Patient": 2,872 open claims at 2 business days. Nothing changed
        # yet; the file can give it a group, or another limit, without code.
        self.assertEqual(TAT['table'][rules.norm('Patient')]['limit'], 2)
        mine = dict(TAT, table={**TAT['table'], rules.norm('Patient'): {'limit': 30, 'type': 'calendar', 'text': '30 Days', 'name': 'Patient', 'group': 'patient follow-up'}})
        dg = rules.digest(rows_of([('12-01-2026 10:00:00', 'Changed From: In Process to Patient')]), [])
        a = rules.assess({'claim_id': '7', 'status': 'Patient', 'logs_read_at': 'x', **dg}, date(2026, 12, 16), mine)
        self.assertEqual((a['group'], a['overdue'], a['tat_limit']), ('patient follow-up', False, 30))
        self.assertEqual(rules.summarize([a])['by_group'], {'patient follow-up': {'claims': 1, 'overdue': 0}})
        self.assertEqual(rules.assess({'claim_id': '7', 'status': 'Patient', 'logs_read_at': 'x', **dg}, date(2026, 12, 16), TAT)['group'], '')


class Claim65(unittest.TestCase):
    """The acceptance case: run on 12-16-2026."""

    def _assess(self, status_pairs, sent_pairs=CLAIM_65_SENT, today=date(2026, 12, 16)):
        dg = rules.digest(rows_of(status_pairs), rows_of(sent_pairs))
        return rules.assess({'claim_id': '65', 'status': 'Insurance Accepted', 'logs_read_at': 'x', 'status_complete': True, **dg}, today, TAT), dg

    def test_days_tat_and_the_dates(self):
        a, dg = self._assess(CLAIM_65)
        self.assertEqual((a['status'], a['last_change_at']), ('Insurance Accepted', '2026-02-06 23:01:45'))
        self.assertEqual((a['days_in_status'], a['tat_limit'], a['overdue'], a['days_over']), (313, 30, True, 283))
        self.assertEqual((a['submitted_at'], a['ch_accepted_at']), ('2026-02-06 13:22:34', '2026-02-06 23:01:33'), 'the LAST of each is shown')
        self.assertEqual(a['submitted_first_at'], '2025-10-29 12:41:44', 'and the first is kept')
        self.assertEqual(a['ch_accepted_first_at'], '2026-02-02 23:09:40')
        self.assertEqual(a['exceptions'], [])
        self.assertEqual(dg['submit_cycles'], 4, 'to Submitted four times: 10-29, 01-14 (paper, by Print HCFA), 02-02, 02-06')
        self.assertEqual(len([e for e in dg['status_log'] if e['to'] == 'Clearinghouse Accepted']), 2, 'paper does not pass the clearinghouse')
        self.assertEqual(len(dg['status_log']), 15)
        self.assertEqual((dg['status_log'][0]['from'], dg['status_log'][0]['to']), ('', 'Pending'), 'its first status')
        self.assertEqual(dg['unparsed'], [])

    def test_on_the_day_of_the_recording(self):
        a, _ = self._assess(CLAIM_65, today=date(2026, 11, 24))
        self.assertEqual((a['days_in_status'], a['days_over']), (291, 261))

    def test_the_order_of_the_rows_does_not_matter(self):
        want, _ = self._assess(CLAIM_65)
        for seed in range(5):
            pairs = list(CLAIM_65)
            random.Random(seed).shuffle(pairs)
            got, _ = self._assess(pairs)
            self.assertEqual(got, want)

    def test_a_row_read_twice_counts_once(self):
        a, dg = self._assess(CLAIM_65 + CLAIM_65[:1])
        self.assertEqual(len(dg['status_log']), 15)
        self.assertEqual(a['days_in_status'], 313)

    def test_the_date_it_was_sent(self):
        # The clinic, 2026-12-18: the date a claim was sent is the Claim
        # Submission log's — the last, the first kept — with its channel
        # and its payer. It also has the paper sendings, that change no
        # status.
        a, dg = self._assess(CLAIM_65)
        self.assertEqual((a['sent_at'], a['sent_first_at'], a['sent_channel'], a['sent_source'], a['sent_payer']),
                         ('2026-02-06 13:22:34', '2025-11-25 02:04:20', 'electronic', 'Claim Submission', 'PAYER A'))
        self.assertEqual((dg['sent_count'], dg['sent_last_payer'], dg['sent_first_channel'], dg['sent_first_payer']), (4, 'PAYER A', 'paper', 'PAYER A'))
        self.assertIs(a['no_submission_log'], False)

    def test_claim_65_sent_on_paper_the_date_is_the_submission_logs(self):
        # The claim as it stood after its paper sending of 01-14-2026: the
        # status log has it going to Submitted at 03:02:19 (by Print HCFA);
        # the Claim Submission log has the sending itself at 03:02:22. Sent
        # is the second — and "Submitted" keeps the first, in its own column.
        upto = [p for p in CLAIM_65 if rules.parse_dt(p[0]) <= rules.parse_dt('01-14-2026 23:59:59')]
        a, dg = self._assess(upto, sent_pairs=CLAIM_65_SENT[2:])
        self.assertEqual((a['sent_at'], a['sent_channel'], a['sent_payer'], a['sent_source']), ('2026-01-14 03:02:22', 'paper', 'PAYER A', 'Claim Submission'))
        self.assertEqual(a['sent_first_at'], '2025-11-25 02:04:20', 'the first sending, also on paper, is kept')
        self.assertTrue(a['submitted_at'].startswith('2026-01-14'))
        self.assertNotEqual(a['sent_at'], a['submitted_at'], 'the log of sendings, not the change of status')
        # A paper sending that changed no status at all (11-25-2025) is in
        # Sent and nowhere in the status log.
        self.assertNotIn('2025-11-25 02:04:20', [e['at'] for e in dg['status_log']])

    def test_no_submission_log_no_sent_date(self):
        # The change to Submitted is not put in its place.
        a, dg = self._assess(CLAIM_65, sent_pairs=[])
        self.assertEqual((a['sent_at'], a['sent_first_at'], a['sent_channel'], a['sent_payer'], a['sent_source']), ('', '', '', '', ''))
        self.assertIs(a['no_submission_log'], True)
        self.assertEqual((dg['sent_source'], dg['sent_first_at'], dg['sent_last_at']), ('', '', ''))
        self.assertEqual((a['submitted_at'], a['submitted_first_at']), ('2026-02-06 13:22:34', '2025-10-29 12:41:44'), 'the Submitted column is as it was')
        # A claim stored before this rule carries the status change in its
        # sent fields: it is not shown as its sent date.
        old = {'claim_id': '65', 'status': 'Insurance Accepted', 'logs_read_at': 'x', 'status_complete': True, **dg,
               'sent_source': 'Claim Status', 'sent_last_at': '2026-02-06 13:22:34', 'sent_first_at': '2025-10-29 12:41:44'}
        b = rules.assess(old, date(2026, 12, 16), TAT)
        self.assertEqual((b['sent_at'], b['sent_first_at'], b['sent_source'], b['no_submission_log']), ('', '', '', True))
        # Not read yet is not "no submission log".
        self.assertIs(rules.assess({'claim_id': '9', 'status': 'Patient'}, date(2026, 12, 16), TAT)['no_submission_log'], False)
        import dashboard
        self.assertIn("r.no_submission_log ? '<span style=\"color:var(--text-muted)\">no submission log</span>'", dashboard.DASHBOARD_HTML)
        self.assertNotIn('from the status log', dashboard.DASHBOARD_HTML)
        self.assertIn("'no_submission_log'", open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read().split("'ch_accepted_first_at', 'sent_at'", 1)[1][:200])

    def test_patient_keeps_two_business_days(self):
        # Decided 2026-12-18: no other limit, no group of its own.
        self.assertEqual(TAT['table'][rules.norm('Patient')]['limit'], 2)
        self.assertEqual(TAT['table'][rules.norm('Patient')]['type'], 'business')
        raw = json.load(open(os.path.join(ROOT, 'data', 'claim_tat.json'), encoding='utf-8'))
        self.assertNotIn('patient', raw['open_questions'])
        self.assertIn('2 business days', raw['decided']['patient'])
        a = rules.assess({'claim_id': '7', 'status': 'Patient', 'logs_read_at': 'x', 'status_complete': True, 'last_change_at': '2026-12-09 10:00:00',
                          'last_change_to': 'Patient', 'status_log': [{'ok': True}]}, date(2026, 12, 16), TAT)
        self.assertTrue(a['overdue'])


class Claims2And4And7(unittest.TestCase):
    """The three other claims of the probe, on 12-16-2026 at the clinic."""

    def _a(self, status, pairs, sent=None, found=True):
        read = {'Claim Status': {'found': True, 'rows': rows_of(pairs), 'total': len(pairs), 'complete': True},
                'Claim Submission': {'found': found, 'rows': rows_of(sent or []), 'total': len(sent or []) if found else None, 'complete': found}}
        self.assertEqual(reader.whole(read), '')
        item = reader.snapshot({'claim_id': '0', 'status': status}, read, 'now')
        return rules.assess(item, date(2026, 12, 16), TAT), item

    def test_claim_2_settled_closed_and_never_sent(self):
        a, item = self._a('Settled', CLAIM_2, found=False)
        self.assertEqual((a['status'], a['closed'], a['overdue'], a['days_over'], a['tat_text']), ('Settled', True, False, 0, 'closed'))
        self.assertEqual((a['last_change_at'], a['last_change_from']), ('2026-07-06 11:32:23', 'Rule Engine Error'))
        self.assertEqual((item['status_rows'], item['submission_log_found'], item['submission_rows']), (3, False, 0))
        self.assertEqual((a['submitted_at'], a['ch_accepted_at'], a['sent_at'], a['sent_channel']), ('', '', '', ''), 'it never went to Submitted')
        self.assertEqual((item['status_log'][0]['from'], item['status_log'][0]['to']), ('', 'Patient'), 'its first status')
        self.assertEqual(a['exceptions'], [])

    def test_claim_4_lower_case_business_days_and_never_sent(self):
        a, item = self._a('ERA PAYER DENIED', CLAIM_4, found=False)
        self.assertEqual(item['unparsed'], [])
        self.assertEqual((item['last_change_from'], item['last_change_to'], a['last_change_at']), ('Patient', 'ERA PAYER DENIED', '2026-10-01 02:10:02'),
                         '"Changed from", lower case and no colon')
        self.assertEqual((a['days_in_status'], a['tat_text'], a['tat_limit'], a['tat_type']), (76, '3-5 business days', 5, 'business'))
        self.assertEqual((a['days_counted'], a['overdue'], a['days_over']), (54, True, 49), 'fifty-four business days against five')
        self.assertEqual((a['submitted_at'], a['ch_accepted_at'], a['sent_at']), ('', '', ''))
        self.assertEqual(a['exceptions'], [])

    def test_claim_7_sent_four_times_the_last_on_paper(self):
        a, item = self._a('Patient', CLAIM_7, CLAIM_7_SENT)
        self.assertEqual((item['status_rows'], item['submission_rows'], item['unparsed']), (18, 4, []))
        self.assertEqual((a['status'], a['last_change_at'], a['days_in_status']), ('Patient', '2025-12-29 23:09:39', 352))
        self.assertEqual((a['tat_text'], a['overdue']), ('2 Business Days', True))
        self.assertEqual((a['submitted_at'], a['submitted_first_at'], a['submit_cycles']), ('2025-11-05 01:32:47', '2025-08-18 11:02:18', 4))
        self.assertEqual((a['ch_accepted_at'], a['ch_accepted_first_at']), ('2025-10-29 23:03:18', '2025-08-18 23:06:40'))
        self.assertEqual((a['sent_at'], a['sent_channel'], a['sent_source'], a['sent_payer']),
                         ('2025-11-05 01:32:50', 'paper', 'Claim Submission', 'Blue Shield of California'))
        sent = item['submission_log']
        self.assertEqual([e['channel'] for e in sent], ['electronic', 'electronic', 'electronic', 'paper'])
        self.assertEqual({e['payer'] for e in sent if e['channel'] == 'electronic'}, {'Blue Cross California'})
        self.assertEqual(item['last_change_user'], 'user')
        self.assertEqual(a['exceptions'], [])
        shuffled = list(CLAIM_7)
        random.Random(7).shuffle(shuffled)
        self.assertEqual(self._a('Patient', shuffled, CLAIM_7_SENT)[0], a)


class AFinishedClaimIsNeverOverdue(unittest.TestCase):
    def test_paid_in_full_and_settled(self):
        for status in ('Paid in Full', 'Settled'):
            dg = rules.digest(rows_of([('01-05-2026 10:00:00', f'Changed From: Payment Posting to {status}')]), [])
            a = rules.assess({'claim_id': '1', 'status': status, 'logs_read_at': 'x', 'status_complete': True, **dg}, date(2026, 12, 16), TAT)
            self.assertEqual((a['closed'], a['overdue'], a['days_over'], a['tat_text']), (True, False, 0, 'closed'), status)
            self.assertEqual(a['last_change_at'], '2026-01-05 10:00:00')
            self.assertGreater(a['days_in_status'], 200)
        sm = rules.summarize([a])
        self.assertEqual((sm['closed'], sm['overdue'], sm['within'], sm['no_tat']), (1, 0, 0, 0))

    def test_the_list_of_finished_statuses_is_configuration(self):
        import json
        cfg = json.load(open(rules.TAT_FILE, encoding='utf-8'))
        self.assertEqual(cfg['closed'], ['Paid in Full', 'Settled'])
        mine = dict(TAT, closed={rules.norm('Insurance Accepted')})
        dg = rules.digest(rows_of(CLAIM_65), [])
        a = rules.assess({'claim_id': '65', 'status': 'Insurance Accepted', 'logs_read_at': 'x', **dg}, date(2026, 12, 16), mine)
        self.assertEqual((a['closed'], a['overdue']), (True, False))


class TodayIsTheClinicsDay(unittest.TestCase):
    def test_five_in_the_afternoon_in_california_is_not_tomorrow(self):
        # The first run: 2026-12-17 00:01 UTC, and the table said "as of 2026-12-17".
        from datetime import datetime, timezone
        self.assertEqual(TAT['timezone'], 'America/Los_Angeles')
        self.assertEqual(rules.today_at(TAT, datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)), date(2026, 12, 16))
        self.assertEqual(rules.today_at(TAT, datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)), date(2026, 12, 17))
        self.assertEqual(rules.today_at(dict(TAT, timezone='UTC'), datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)), date(2026, 12, 17))
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn('today = _rules.today_at(tat)', d)


class TheLoginPageIsToldFromTheApp(unittest.TestCase):
    """2026-12-16: right after "Claims screen is up" the run took the app
    for the login page and signed in again — twice, a captcha each."""
    APP = 'https://host.ecwcloud.com/mobiledoc/jsp/webemr/index.jsp#/mobiledoc/jsp/webemr/webpm/claimLookup.jsp'
    LOGIN = 'https://host.ecwcloud.com/mobiledoc/jsp/webemr/login/newLogin.jsp'

    def test_the_app_on_the_claims_screen_is_not_the_login_page(self):
        # Even with the login box's id present in the page.
        self.assertFalse(reader.is_login(self.APP, True, True))
        self.assertFalse(reader.is_login(self.APP, True, False))
        page = mock.Mock()
        page.url = self.APP
        page.evaluate.return_value = {'field': True, 'app': False}
        self.assertFalse(reader.on_login_page(page))
        page.evaluate.assert_not_called()

    def test_the_login_page_is(self):
        self.assertTrue(reader.is_login(self.LOGIN, True, False))
        self.assertTrue(reader.is_login('https://host/mobiledoc/jsp/webemr/login/authenticate.jsp?x=1', True, False))
        self.assertFalse(reader.is_login(self.LOGIN, False, False), 'the box must be on the screen')
        self.assertFalse(reader.is_login(self.LOGIN, True, True), 'never while the Claims screen is')
        self.assertFalse(reader.is_login(self.APP + '?next=/login/x', True, False), 'the word after # or ? does not count')

    def test_what_counts_as_a_window_left_open(self):
        # Not every element of class "modal": the logs window and the claim.
        self.assertIn("{logs: !!logsWindow(), claim}", logs.OPEN_WINDOWS_JS)
        self.assertNotIn("querySelectorAll('.modal')", logs.OPEN_WINDOWS_JS)
        src = open(os.path.join(ROOT, 'src', 'claimlogs', 'run.py'), encoding='utf-8').read()
        one = src.split('def read_one(', 1)[1].split('\ndef ', 1)[0]
        self.assertNotIn('settle(', one, 'never between opening the claim and reading its logs')
        loop = src.split('def run_claim_logs_sync(', 1)[1]
        self.assertLess(loop.index('settle(page, close_claim)'), loop.index('read_one(page, cid, open_claim, close_claim)'))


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
        self.assertEqual((a['days_in_status'], a['days_counted'], a['tat_type'], a['overdue']), (5, 3, 'business', False),
                         'five days by the calendar, three of them business days')
        a = self._a('Insurance Rejected', [('12-01-2026 10:00:00', 'Changed From: Submitted to Insurance Rejected')])
        self.assertEqual((a['days_in_status'], a['days_counted'], a['overdue'], a['days_over']), (15, 11, True, 6))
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
            shown = self.stuck_on or self.chosen
            rows = [] if shown == 'All' else self.data.get(shown, [])
            n = self.total.get(shown, len(rows))
            return {'open': self.open, 'scoped': True, 'rows': [dict(r) for r in rows], 'total': str(n), 'page': '1', 'pages': '1', 'next': False}
        if logs.STATE_JS in script:
            return {'open': self.open, 'types': [[t, t == (self.stuck_on or self.chosen)] for t in ['All'] + list(self.data)]}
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
    return [{'type': kind, 'at': p[0], 'user': 'someone (su)', 'text': p[-1], 'total': '', 'from_scope': True} for p in pairs]


class TheLogsAreReadUnderTheRadioAskedFor(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(logs.time, 'sleep')
        p.start()
        self.addCleanup(p.stop)

    def test_both_logs(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65), 'Claim Submission': _log_rows('Claim Submission', CLAIM_65_SENT)})
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((st['found'], len(st['rows']), st['total'], st['complete']), (True, 15, 15, True))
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
        self.assertEqual((item['submission_rows'], item['submission_log_found'], item['submission_complete'], item['sent_source']), (0, False, True, ''))

    def test_rows_of_another_log_type_are_left_out(self):
        mixed = _log_rows('Claim Submission', CLAIM_65_SENT[:2]) + _log_rows('Claim Status', CLAIM_65[:3])
        ctx = _Ctx({'Claim Status': [], 'Claim Submission': mixed})
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((len(sub['rows']), sub['other_type'], sub['complete']), (2, 3, False))

    def test_the_radio_must_be_the_one_that_is_on(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65), 'Claim Submission': []}, stuck_on='Claim Status')
        sub = logs.read_log(ctx, 'Claim Submission')
        self.assertEqual((sub['found'], sub['rows'], sub['other_type'], sub['complete'], sub['radio_on']), (True, [], 15, False, False),
                         'the click did not take: the rows on the screen say Claim Status, and none is believed')

    def test_the_rows_own_cell_says_its_log_type_not_the_scope(self):
        # Second run on eCW: 15 rows of 15 were on the screen and every one
        # was left out — the scope's LogType is not the words of the cell.
        rows = _log_rows('Claim Status', CLAIM_65)
        for r in rows:
            r.update(scope_type='ClaimStatus_7', category='Billing', action='U')
        st = logs.read_log(_Ctx({'Claim Status': rows}), 'Claim Status')
        self.assertEqual((len(st['rows']), st['other_type'], st['complete'], st['all_left_out']), (15, 0, True, False))
        self.assertEqual(st['seen'], {'type': 'Claim Status', 'scope_type': 'ClaimStatus_7', 'category': 'Billing', 'action': 'U'})
        self.assertTrue(logs.row_is({'type': ' claim  status '}, 'Claim Status'), 'case and spaces do not matter')
        self.assertTrue(logs.row_is({'type': '', 'scope_type': 'CLAIMSTATUS'}, 'Claim Status'), 'no cell: the scope is asked')
        self.assertTrue(logs.row_is({'type': '', 'scope_type': '5', 'category': 'Claim Status'}, 'Claim Status'))
        self.assertFalse(logs.row_is({'type': 'Claim Submission', 'scope_type': 'Claim Status'}, 'Claim Status'), 'the cell is what the screen shows')
        self.assertFalse(logs.row_is({'type': '', 'scope_type': ''}, 'Claim Status'), 'a row that says nothing is not taken')

    def test_every_row_left_out_is_a_reading_error_and_says_what_it_saw(self):
        rows = _log_rows('Claim Status', CLAIM_65)
        for r in rows:
            r.update(type='Estado', scope_type='CS', category='X')
        st = logs.read_log(_Ctx({'Claim Status': rows}), 'Claim Status')
        self.assertEqual((st['rows'], st['other_type'], st['all_left_out'], st['complete']), ([], 15, True, False))
        why = reader.whole({'Claim Status': st, 'Claim Submission': {'found': False}})
        self.assertIn('a reading error', why)
        self.assertIn("all 15 row(s)", why)
        self.assertIn("'Estado'", why)
        self.assertIn("'CS'", why)

    def test_two_rows_that_say_the_same_are_two_rows(self):
        # The batch of 2026-12-16: "Claim Submission: 2 row(s) read of 4" on
        # nine claims, the same number at each of the three tries. Claim 65
        # has two sendings at 02-06-2026 13:22:34 with the same words.
        sent = [CLAIM_65_SENT[0], CLAIM_65_SENT[0], CLAIM_65_SENT[1], CLAIM_65_SENT[1]]
        rows = _log_rows('Claim Submission', sent)
        sub = logs.read_log(_Ctx({'Claim Status': [], 'Claim Submission': rows}), 'Claim Submission')
        self.assertEqual((len(sub['rows']), sub['total'], sub['complete']), (4, 4, True), 'told apart by where they stand')
        for i, r in enumerate(rows):
            r['id'] = f'object:{90 + i}'
        sub = logs.read_log(_Ctx({'Claim Status': [], 'Claim Submission': rows}), 'Claim Submission')
        self.assertEqual((len(sub['rows']), sub['complete']), (4, True), 'and by their id in the scope')
        item = reader.snapshot({'claim_id': '65', 'status': 'Insurance Accepted'},
                               {'Claim Status': {'found': True, 'rows': rows_of(CLAIM_65), 'total': 15, 'complete': True}, 'Claim Submission': sub}, 'now')
        self.assertEqual((item['submission_rows'], item['sent_count']), (4, 4))
        # The same row met again on a later page (a Next that did not turn) is still one.
        self.assertIn("key = ('id', r['id']) if r.get('id') else ('at', n, idx)", open(os.path.join(ROOT, 'src', 'ecw', 'billing_logs.py'), encoding='utf-8').read())

    def test_a_radio_that_does_not_look_checked_does_not_empty_a_good_read(self):
        # The first run on eCW: the rows were there, each saying its own Log
        # Type, and all were thrown away because the radio did not show as on.
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65)})
        real = ctx.evaluate
        ctx.evaluate = lambda script, arg=None: ({'open': True, 'types': [['All', True], ['Claim Status', False]]} if logs.STATE_JS in script else real(script, arg))
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((len(st['rows']), st['complete'], st['radio_on']), (15, True, False))

    def test_zero_only_when_ecw_says_zero(self):
        ctx = _Ctx({'Claim Status': []})
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((st['rows'], st['total'], st['complete']), ([], 0, True), '"Total Counts : 0" under the radio asked for')
        self.assertEqual(reader.whole({'Claim Status': st, 'Claim Submission': {'found': False}}), '')
        real = ctx.evaluate
        ctx.evaluate = lambda script, arg=None: ({'open': True, 'rows': [], 'total': ''} if logs.ROWS_JS in script else real(script, arg))
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((st['total'], st['complete']), (None, False), 'no count on the screen is not a count of zero')
        self.assertIn('unknown number', reader.whole({'Claim Status': st, 'Claim Submission': {'found': False}}))

    def test_fewer_rows_than_the_window_counts_is_not_complete(self):
        ctx = _Ctx({'Claim Status': _log_rows('Claim Status', CLAIM_65[:10])}, total={'Claim Status': 15})
        st = logs.read_log(ctx, 'Claim Status')
        self.assertEqual((len(st['rows']), st['total'], st['complete']), (10, 15, False))
        self.assertIn('10 row(s) read of 15', reader.whole({'Claim Status': st, 'Claim Submission': {'found': False}}))

    def test_fifteen_entries_over_two_pages(self):
        pages = [_log_rows('Claim Status', CLAIM_65[:10]), _log_rows('Claim Status', CLAIM_65[10:])]
        state = {'page': 0, 'chosen': 'All'}

        class Paged:
            def evaluate(self, script, arg=None):
                if logs.RADIO_JS in script:
                    state['chosen'] = arg[0]
                    return 'clicked'
                if logs.STATE_JS in script:
                    return {'open': True, 'types': [[state['chosen'], True]]}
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
        # The ✕ is looked for from the top of the dialog, not of the overlay.
        self.assertIn("const dialog = root.querySelector('.modal-content') || root.querySelector('.modal-dialog') || root;", logs.CLOSE_JS)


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


def _run(body, listed, table=None, fail=(), bounce=False, partial=()):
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
        if cid in partial:
            raise reader.NotRead('Claim Status: 0 row(s) read of an unknown number')
        return row, {'Claim Status': {'found': True, 'rows': rows_of(CLAIM_65), 'total': 15, 'complete': True},
                     'Claim Submission': {'found': False, 'rows': [], 'total': None, 'complete': False},
                     # A note of today: nothing for the B04's second look to come back for.
                     'header': {'claim_date': '2025-08-05', 'service_date': '2025-08-04', 'status': row.get('status') or ''},
                     'box': {'found': True, 'by': 'someone', 'at': NOTE_NOW, 'note_chars': 9},
                     'Follow Up Logs': {'ok': True, 'rows': [{'at': NOTE_NOW, 'by': 'someone', 'action': '', 'note_chars': 9}]}}

    with mock.patch.object(reader, 'ensure_table', return_value=table), mock.patch.object(reader.time, 'sleep'), \
            mock.patch.object(reader, 'read_list', return_value=(listed, len(listed), True)), \
            mock.patch.object(reader, 'read_one', side_effect=read_one), mock.patch.object(reader, 'settle', return_value=True), \
            mock.patch.object(reader, 'on_login_page', return_value=bounce), mock.patch.object(reader.grid, 'open_claims', return_value=True):
        res = reader.run_claim_logs_sync(mock.Mock(), body, login=lambda *a: not bounce or True, get_page=lambda: page,
                                         open_claim=None, close_claim=lambda p: True)
    return res, table, opened


# A stamp no run of these tests will find old.
NOTE_NOW = '2099-01-01 09:00:00'


def _listed(n, status='Insurance Accepted'):
    return [{'claim_id': str(i), 'patient': '', 'payer': 'PAYER A', 'dos': '08/04/2025', 'status': status, 'balance': '0.00'} for i in range(1, n + 1)]


class TheRun(unittest.TestCase):
    def test_only_the_claims_named(self):
        res, table, opened = _run({'claims': '65, 2 4;7', 'named_only': True}, [])
        self.assertEqual(opened, ['65', '2', '4', '7'])
        self.assertEqual((res['ok'], res['opened'], res['errors']), (True, 4, 0))
        it = table.items['claim#65']
        self.assertEqual((it['last_change_to'], it['submitted_last_at'], it['status_rows'], it['list_status_at_read']),
                         ('Insurance Accepted', '2026-02-06 13:22:34', 15, 'Insurance Accepted'))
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

    def test_a_claim_read_in_part_is_not_read(self):
        # 2026-12-16: claim 65 was stored with 0 rows — "1 of 1 claims read",
        # "errors 0" — over whatever the ledger held of it.
        _, table, _ = _run({'claims': ['65']}, [])
        before = dict(table.items['claim#65'])
        self.assertEqual(before['status_rows'], 15)
        res, table, opened = _run({'claims': ['65', '2']}, [], table, partial={'65'})
        self.assertEqual((res['ok'], res['opened'], res['errors']), (False, 1, 1))
        after = table.items['claim#65']
        self.assertIn('0 row(s) read', after['read_error'])
        for k in ('status_rows', 'status_log', 'logs_read_at', 'last_change_at', 'submitted_last_at'):
            self.assertEqual(after[k], before[k], f'{k}: what was read before is not written over')
        self.assertIn(rules.READ_ERROR, rules.assess(after, date(2026, 12, 16), TAT)['exceptions'])
        # A claim never read before, read in part: not "read".
        res, table, _ = _run({'claims': ['9']}, [], table, partial={'9'})
        self.assertNotIn('logs_read_at', table.items['claim#9'])
        self.assertFalse(rules.assess(table.items['claim#9'], date(2026, 12, 16), TAT)['logs_read'])
        # And both are opened again by the next batch.
        listed = [{'claim_id': '65', 'status': 'Insurance Accepted'}, {'claim_id': '9', 'status': 'Pending'}, {'claim_id': '2', 'status': 'Insurance Accepted'}]
        res, table, opened = _run({}, listed, table)
        self.assertEqual(sorted(opened), ['65', '9'])
        self.assertEqual(table.items['claim#65']['read_error'], '')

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
        self.assertGreaterEqual(res['errors'], 1, 'a run that gave way did not end well: it is counted')
        self.assertIn('login page', res['stopped'])
        self.assertEqual(opened, ['1', '2'], 'two claims read after signing in again; the third time it gives way')
        self.assertEqual(res['left'], 2)

    def test_what_is_to_be_opened(self):
        known = {'1': {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending', 'follow_up_read_at': '2026-12-10'},
                 '2': {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending', 'follow_up_read_at': '2026-12-10'}, '3': {}}
        listed = [{'claim_id': '1', 'status': 'Pending'}, {'claim_id': '2', 'status': 'Submitted'}, {'claim_id': '3', 'status': 'Pending'}, {'claim_id': '4', 'status': 'Pending'}]
        self.assertEqual(reader.targets(listed, known), [('2', 'changed'), ('3', 'new'), ('4', 'new')])
        known['1']['read_error'] = 'x'
        self.assertEqual(reader.targets(listed, known)[1], ('1', 'retry'))
        known['1'] = {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending', 'status_complete': False}
        self.assertIn(('1', 'new'), reader.targets(listed, known), 'stored before this rule, with a log not read whole')
        known['1'] = {'logs_read_at': '2026-12-10', 'list_status_at_read': 'Pending'}
        self.assertIn(('1', 'notes'), reader.targets(listed, known), 'read before its notes were: opened once more, for the B04')
        self.assertNotIn(('1', 'notes'), reader.targets(listed, known, closed={rules.norm('Pending')}), 'not when its status is a closed one')
        known['1']['follow_up_read_at'] = '2026-12-10'
        self.assertEqual(reader.targets(listed, known, full_since='2026-12-15'), [('2', 'changed'), ('3', 'new'), ('4', 'new'), ('1', 'full')])


class TheListIsReadToItsEnd(unittest.TestCase):
    """2026-12-17: "1850 claim(s) read of 9928 · NOT the whole list" — the
    list stopped at page 37 of 199 and was given up at once."""

    def _read(self, pages, fail_at=(), total=None, dead_from=None):
        """A list of `pages` pages of 2 claims. `fail_at`: page numbers whose
        Next does nothing the first time it is asked. `dead_from`: a page
        that never comes."""
        state = {'page': 1, 'asked': {}}
        total = pages * 2 if total is None else total

        def rows():
            n = state['page']
            return [{'claim_id': str(n * 10 + i), 'status': 'Pending'} for i in (1, 2)], []

        def next_page(page):
            want = state['page'] + 1
            state['asked'][want] = state['asked'].get(want, 0) + 1
            if want > pages or (dead_from and want >= dead_from) or (want in fail_at and state['asked'][want] == 1):
                return False
            state['page'] = want
            return True

        def evaluate(script, arg=None):
            if reader.TOTAL_JS in script:
                return str(total)
            if reader.GOTO_PAGE_JS in script:
                return 'no page box'
            return {'page': state['page'], 'pages': pages, 'next': state['page'] < pages, 'pager': f"Page {state['page']} of {pages}"}

        page = mock.Mock()
        page.evaluate.side_effect = evaluate
        with mock.patch.object(reader, 'open_list', return_value=True), mock.patch.object(reader.grid, 'lookup', return_value=True), \
                mock.patch.object(reader.grid, 'read_rows', side_effect=lambda p: rows()), mock.patch.object(reader.grid, 'next_page', side_effect=next_page), \
                mock.patch.object(reader, 'on_login_page', return_value=False), mock.patch.object(reader, 'dismiss_notice', return_value=False), \
                mock.patch.object(reader.logs, 'windows_open', return_value={'logs': False, 'claim': False}), mock.patch.object(reader.time, 'sleep'):
            out, tot, wide = reader.read_list(page, '07/01/2025')
        return out, tot, state

    def test_every_page(self):
        out, total, _ = self._read(6)
        self.assertEqual((len(out), total), (12, 12))

    def test_a_page_that_does_not_come_is_asked_for_again(self):
        out, total, state = self._read(8, fail_at={4, 7})
        self.assertEqual((len(out), total), (16, 16), 'the whole list, the two stumbles over')
        self.assertEqual((state['asked'][4], state['asked'][7]), (2, 2))

    def test_a_page_that_never_comes_ends_it_after_its_tries_and_what_was_read_is_kept(self):
        out, total, state = self._read(8, dead_from=5)
        self.assertEqual((len(out), total), (8, 16))
        self.assertEqual(state['asked'][5], reader.LIST_PAGE_TRIES)

    def test_the_notice_is_put_aside_only_when_no_claim_is_open(self):
        page = mock.Mock()
        page.evaluate.return_value = True
        with mock.patch.object(reader.logs, 'windows_open', return_value={'logs': False, 'claim': True}):
            self.assertFalse(reader.dismiss_notice(page))
            page.evaluate.assert_not_called()
        with mock.patch.object(reader.logs, 'windows_open', return_value={'logs': False, 'claim': False}):
            self.assertTrue(reader.dismiss_notice(page))
        self.assertIn('data\\s+loading\\s+error', reader.NOTICE_JS)
        self.assertIn("/\\(F6\\)|claim\\s*no/i.test(box.innerText || '')", reader.NOTICE_JS, 'never a box that holds a claim')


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
