"""B04, phase 0: the probe reads and never saves (docs/b04)."""
import os
import re
import unittest

from src.surveillance import probe

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(ROOT, 'src', 'surveillance', 'probe.py'), encoding='utf-8').read()
CODE = SRC.split('MAY_CLICK = ', 1)[1].split('\n', 1)[1]


class ItOnlyReads(unittest.TestCase):
    def test_what_is_never_pressed(self):
        for label in ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)', 'Print', 'Claims Logs'):
            self.assertIn(label, probe.NEVER_PRESS)
            self.assertNotIn(f"'{label}'", CODE, f'{label} must never be asked for')
        self.assertFalse(set(probe.NEVER_PRESS) & set(probe.MAY_CLICK))
        self.assertEqual(probe.MAY_CLICK, ('Logs', 'Close'))

    def test_the_logs_button_is_the_panels_own(self):
        # Exactly "Logs", inside the claim window, the one beside Billing Logs.
        self.assertIn("const cands = all.filter(e => said(e) === 'Logs');", probe.LOGS_BUTTON_JS)
        self.assertIn('const root = claimWindow();', probe.LOGS_BUTTON_JS)
        self.assertEqual(len(re.findall(r'\.click\(\)', probe.LOGS_BUTTON_JS)), 1)

    def test_close_is_looked_for_inside_the_follow_up_window_only(self):
        self.assertIn('const root = fuWindow();', probe.FU_CLOSE_JS)
        self.assertIn("=== 'Close'", probe.FU_CLOSE_JS)
        # Every click of the module is one of the two.
        for js in (probe.HEADER_JS, probe.BOX_JS, probe.FU_JS, probe.EXPORT_JS):
            self.assertNotIn('.click()', js)

    def test_the_export_is_named_and_not_pressed(self):
        self.assertNotIn('.click()', probe.EXPORT_JS)

    def test_the_claim_is_cancelled_whatever_happens(self):
        body = SRC.split('def probe_claim(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('close_claim(page)', body.split('finally:', 1)[1])

    def test_a_notes_words_are_not_written(self):
        self.assertIn('note_chars', probe.FU_JS)
        self.assertNotIn("cells[at + 3] || '')", probe.FU_JS.replace("(cells[at + 3] || '').length", ''))
        self.assertIn('note_chars: note.length', probe.BOX_JS)

    def test_two_stamps_of_the_same_minute(self):
        self.assertTrue(probe.same_moment('2026-11-10 12:29:39', '2026-11-10 12:29:39'))
        self.assertTrue(probe.same_moment('11/10/2026 12:29 PM', '2026-11-10 12:29:39'))
        self.assertTrue(probe.same_moment('11-10-2026 00:05:10', '2026-11-10 00:05:59'))
        self.assertFalse(probe.same_moment('2026-11-10 12:29:39', '2026-04-13 12:49:40'))
        self.assertFalse(probe.same_moment('', '2026-04-13 12:49:40'))

    def test_wiring(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn("elif task_type == 'surveillance_probe':", main)
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn('<option value="surveillance_probe" data-bot="claimlogs">', d)


if __name__ == '__main__':
    unittest.main()
