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
        asked = (re.findall(r"_logs_js\((?:CLICK_JS|RADIO_JS)\), \['([^']+)'", SRC)
                 + re.findall(r"read_all_log_pages\(ctx, '([^']+)'\)", SRC)
                 + re.findall(r"=== '(View Status Log)'", SRC))
        self.assertGreaterEqual(len(set(asked)), 5)
        for label in asked:
            self.assertIn(label, probe.MAY_CLICK)
        # Next and the two closes are found inside their own window only.
        for js in (probe.LOGS_NEXT_JS, probe.LOGS_CLOSE_JS, probe.VSL_OPEN_JS):
            self.assertIn('const root = logsWindow();', js)
        self.assertIn("document.querySelector('[data-hx-fresh=\"1\"]')", probe.VSL_CLOSE_JS)

    def test_the_logs_window_is_never_taken_to_include_the_claim(self):
        # First probe: the window's body was taken for the window, so its
        # pager and its close were not seen. Growing it must stop short of
        # the claim window (its F6 button) and of the claims list.
        self.assertIn("if (!up || up === document.body || up === document.documentElement || foreign(up)) break;", probe.LOGS_COMMON)
        self.assertIn("tr[ng-repeat*=\"lstClaimReport\"]", probe.LOGS_COMMON)

    def test_a_row_drawn_twice_is_read_once(self):
        self.assertIn("if (seen.has(key)) {", probe.LOGS_COMMON)
        body = SRC.split('def read_all_log_pages(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('if key not in seen:', body)
        self.assertIn("'all_read': bool(first.get('total')) and str(len(rows)) == str(first.get('total')).replace(',', '')", body)

    def test_the_list_is_never_read_after_an_empty_search(self):
        body = SRC.split('def probe_claims_screen(', 1)[1].split('\ndef ', 1)[0]
        self.assertNotIn("(None, '')", body, 'the amount is not emptied: that search returns nothing')
        self.assertLess(body.index('best = max(totals)'), body.index('read_rows(page)'))

    def test_the_claim_is_closed_with_cancel_whatever_happens(self):
        body = SRC.split('def probe_claim(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('finally:', body)
        self.assertIn('close_claim(page)', body.split('finally:', 1)[1])

    def test_patient_words_are_taken_out_and_status_changes_are_left_whole(self):
        self.assertIn("if (/^\\s*changed\\s+from\\s*:?/i.test(s)) return s.trim();", probe.LOGS_COMMON)
        self.assertIn("text: scrub(r.text, words)", probe.LOGS_JS)
        self.assertIn("by: /support/i.test(r.user) ? 'support' : (r.user ? 'user' : '')", probe.LOGS_JS, "the user's name is not written")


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
