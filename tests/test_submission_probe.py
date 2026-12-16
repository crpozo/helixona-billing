"""B02, phase 0: the probe reads and never saves (docs/b02, rule 1)."""
import os
import re
import unittest

from src.submission import probe

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(ROOT, 'src', 'submission', 'probe.py'), encoding='utf-8').read()


class ItOnlyReads(unittest.TestCase):
    def test_the_buttons_that_save_are_named_and_never_clicked(self):
        for label in ('OK', 'Ready to Submit (F6)', 'Set Status to HCFA (F7)', 'Set Claim to Electronic (F8)'):
            self.assertIn(label, probe.NEVER_PRESS)
        self.assertFalse(set(probe.NEVER_PRESS) & set(probe.MAY_CLICK))
        code = SRC.split('MAY_CLICK = ', 1)[1].split('\n', 1)[1]
        for label in probe.NEVER_PRESS:
            self.assertNotIn(f"'{label}'", code, f'{label} must never be asked for')

    def test_every_label_it_clicks_is_on_the_list(self):
        asked = re.findall(r"_logs_js\((?:CLICK_JS|RADIO_JS)\), \['([^']+)'", SRC) + re.findall(r"view\('([^']+)'\)", SRC)
        self.assertTrue(asked)
        for label in asked:
            self.assertIn(label, probe.MAY_CLICK)
        # A tab is clicked by the name the window itself gave, and only Claim / Account are read as tabs.
        self.assertIn("/^(claim|account)$/i", SRC)

    def test_the_claim_is_closed_with_cancel_whatever_happens(self):
        body = SRC.split('def probe_claim(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('finally:', body)
        self.assertIn('close_claim(page)', body.split('finally:', 1)[1])

    def test_free_text_is_masked_and_status_changes_are_not(self):
        self.assertIn("const safe = t => /^\\s*changed\\s+from\\s*:/i.test(t || '') ? String(t).trim() : mask(t);", SRC)
        self.assertIn("user: at >= 0 && cells[at + 1] ? 'yes' : 'no'", SRC, "the user's name is not written")


class Wiring(unittest.TestCase):
    def test_the_task_and_its_place_in_the_run_panel(self):
        main = open(os.path.join(ROOT, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn("elif task_type == 'submission_probe':", main)
        self.assertIn('open_claim=_open_claim_popup_via_lookup, close_claim=_close_claim_popup)', main)
        d = open(os.path.join(ROOT, 'dashboard.py'), encoding='utf-8').read()
        self.assertIn('<option value="submission_probe" data-bot="priority">', d)
        self.assertNotIn("task: 'submission_probe'", d, 'not a card: it is run from the Run panel')

    def test_denials_prints_every_status_option(self):
        den = open(os.path.join(ROOT, 'src', 'denials', 'ecw.py'), encoding='utf-8').read()
        self.assertNotIn('{options[:40]}', den)
        self.assertIn('options[i:i + 40]', den)


if __name__ == '__main__':
    unittest.main()
