"""The dashboard's layout per tab, and how fast it gets its data.

Adding the Remittance tab broke the page: `.main` is a two-column grid, and
with the EOB table, the claims table and the rail all visible, the claims
table was pushed into the 360px rail column and the rail wrapped below. The
same screenshot showed the Intake tab's claims under the Remittance tab,
because a tab switch waited for the next 3.2 MB fetch — uncompressed, ~50 s
over the network — instead of re-rendering what was already loaded.
"""
import gzip
import json
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _dash():
    os.environ.setdefault('AWS_ACCESS_KEY_ID', 'test')
    os.environ.setdefault('AWS_SECRET_ACCESS_KEY', 'test')
    os.environ.setdefault('SQS_QUEUE_URL', 'https://sqs.test/q')
    import dashboard
    return dashboard


def _src():
    with open(os.path.join(REPO, 'dashboard.py'), encoding='utf-8') as fh:
        return fh.read()


def _fn(name):
    src = _src()
    i = src.index(f'function {name}(')
    return src[i:src.index('\n        }\n', i)]


class EachTabShowsOneMainPanel(unittest.TestCase):
    def test_remittance_hides_the_claims_table(self):
        self.assertIn("claimsSec.hidden = (bot === 'eob' || bot === 'denials' || bot === 'priority' || bot === 'reminders' || bot === 'posting' || bot === 'encounters' || bot === 'claimlogs' || bot === 'surveillance' || bot === 'payerstatus' || bot === 'reimbursement')", _fn('setActiveBot'))

    def test_the_other_tabs_hide_the_checks_table(self):
        self.assertIn("chkSec.hidden = (bot !== 'eob')", _fn('setActiveBot'))

    def test_the_panels_are_pinned_to_their_columns(self):
        # Defense in depth: even with both panels visible, the rail keeps its column.
        src = _src()
        self.assertIn('.main > #checks-section, .main > #post-section, .main > #bank-section, .main > #folders-section, .main > #denials-section, .main > #priority-section, .main > #encounters-section, .main > #submission-section, .main > #surveillance-section, .main > #payerstatus-section, .main > #reimbursement-section, .main > #reminders-section, .main > #claims-section-submissions{grid-column:1}', src)
        self.assertIn('.main > .task-panel{grid-column:2;grid-row:1}', src)

    def test_single_column_screens_release_the_pin(self):
        # Otherwise grid-column:2 would conjure a second column on a laptop.
        src = _src()
        i = src.index('@media(max-width:1320px)')   # 2026-09-20: no sidebar any more; the rail drops under the table only on narrow screens
        block = src[i:src.index('}\n@media', i)]
        self.assertIn('.main > .task-panel{grid-column:1;grid-row:auto}', block)


class ATabSwitchRendersAtOnce(unittest.TestCase):
    def test_it_renders_the_cached_claims_before_refetching(self):
        fn = _fn('setActiveBot')
        cached = fn.index('applyDateFilter(claimsForActiveBot(window._allClaims))')
        refetch = fn.index('loadData()')
        self.assertLess(cached, refetch)
        self.assertIn('renderClaims(cached)', fn)


class TheHeadlineSpeaksEachTabsLanguage(unittest.TestCase):
    def test_the_labels_are_addressable(self):
        src = _src()
        self.assertIn('id="hero-pct-label"', src)
        self.assertIn('id="hero-remaining-label"', src)

    def test_remittance_counts_matches_not_completions(self):
        fn = _fn('setActiveBot')
        self.assertIn("'posted & matching' : 'ready to upload'", fn)
        self.assertIn("'eCW not checked yet' : 'still missing documents'", fn)
        # 2026-09-20: the claims headline is the claims still to send and how many are ready — the table's rows.
        src = _src()
        self.assertIn("function paintClaimsHero(pending, ready) {", src)
        self.assertIn("set('hero-submitted', nf(pending));", src)
        self.assertIn("paintClaimsHero(c.pending ?? (c.total - c.submitted), c.ready ?? 0);", src)
        self.assertIn("paintClaimsHero(pending.length, pending.filter(c => !needsWork(c)).length);", src)
        self.assertIn('id="hero-of"', src)
        # 2026-09-21: a claim eCW no longer lists is kept but not counted as one to send.
        self.assertIn('const isArchived = c => c.ecw_visible === false;', src)
        self.assertIn("claims = claims.filter(c => !isSent(c) && !isArchived(c));", src)
        self.assertIn('id="hero-archived"', src)
        # 2026-09-20: HCFA + IV Note + subscriber ID is ready; the Progress Note never blocks.
        self.assertIn('const needsWork = c => missingFor(c).length > 0;', src)
        self.assertIn("return bool(evaluate_claim(c).get('blockers'))", src)
        self.assertNotIn('encounter_file_s3_path && (isOffice', src)


class TheChecksTableIsTheRemittancePanel(unittest.TestCase):
    """The old per-claim EOB table and its posting plan are gone (2026-09-17):
    the bot compares checks, it does not enter payments."""
    def test_one_row_per_check_with_the_three_sources(self):
        fn = _fn('renderChecks')
        for col in ('copy_amount', 'bs_amount', 'bs_status', 'ecw_posted', 'ecw_unposted', 'verdict'):
            self.assertIn(col, fn)

    def test_the_old_eob_table_is_gone(self):
        src = _src()
        for gone in ('id="eob-section"', 'loadEobs', 'toggleEob', 'loadPlan', 'postCell', '/api/eobs',
                     'eob_capture', 'with an EOB captured', 'Explanations of Benefits'):
            self.assertNotIn(gone, src, gone)

    def test_the_checks_stay_live_on_their_tab(self):
        self.assertIn("if (window.activeBot === 'eob') loadChecks();", _src())

    def test_the_empty_state_says_what_to_do(self):
        src = _src()
        # 2026-09-19: the page tells the operator where to click, in words, not which JSON to send.
        self.assertIn('Use <strong>▶ Run → Reconcile all checks</strong> (or <strong>Test one check</strong>) on the right.', src)
        self.assertIn('Blue Shield code</strong> box', src)
        self.assertIn('Use <strong>▶ Run → Get documentation from eCW</strong> on the right.', src)

    def test_the_run_panel_speaks_plainly_and_the_raw_task_is_under_advanced(self):
        src = _src()
        i = src.index('<h3>▶ Run</h3>')
        adv = src.index('<details class="advanced" id="advanced">')
        self.assertLess(i, adv)
        self.assertIn('<div id="actions"></div>', src[i:adv])
        self.assertIn('id="task-payload"', src[adv:])
        self.assertIn('Delete All Claims', src[adv:])
        for want in ("title: 'Get documentation from eCW', task: 'bs_missing_docs'", "input: {key: 'claim_ids', list: true",
                     "title: 'Upload to Blue Shield', task: 'blueshield_submissions'", "title: 'Mark sent claims in eCW', task: 'ecw_status_update'",
                     "title: 'Reconcile all checks', task: 'check_reconcile'", "title: 'Test one check', task: 'check_reconcile'",
                     "input: {key: 'check_eft'", 'ACTIONS.resubmissions = ACTIONS.submissions;', 'async function postTask(payload, what)',
                     "renderActions(bot);"):
            self.assertIn(want, src)
        # The checks tab: the headline is what needs attention, the tiles are the only filter, seven columns.
        self.assertIn("if (window.activeBot === 'eob' || window.activeBot === 'denials' || window.activeBot === 'priority' || window.activeBot === 'reminders' || window.activeBot === 'posting' || window.activeBot === 'encounters' || window.activeBot === 'claimlogs' || window.activeBot === 'surveillance' || window.activeBot === 'payerstatus' || window.activeBot === 'reimbursement') return;   // those tabs write their own headline", src)
        self.assertIn("set('hero-pct-label', 'posted & matching');", src)
        self.assertNotIn('id="checks-filters"', src)
        self.assertIn("tile('need attention', mism, 'mismatch', 'var(--bad)', 'a person must act')", src)
        self.assertIn('<td class="todo">${todo(r)}</td>', src)
        self.assertIn('<th>Documents</th><th>Submission</th><th>Stage</th>', src)
        # 2026-09-20: room to breathe, and the finished claims out of the way.
        for want in ('td.nowrap,th.nowrap{white-space:nowrap}', '.docs .doc{white-space:nowrap;',
                     "claims = claims.filter(c => !isSent(c) && !isArchived(c));",
                     "const isSent = c => (PIPELINE_STAGES.submitted.states || []).includes(parseInt(c.state || c.current_state || 0)) || !!c.symplisend_submitted;"):
            self.assertIn(want, src)
        self.assertNotIn('submitted-toggle', src)   # the sent ones are the audit log's business
        self.assertIn('<div id="folders-body" hidden>', src)


class ThePageSaysWhichCodeItIsRunning(unittest.TestCase):
    """2026-09-21: a shipped change looked like it had never landed three
    times over, because nothing on the page said which commit was up."""

    def test_the_footer_carries_the_version(self):
        src = _src()
        self.assertIn('{{ deployed }}', src)
        self.assertIn('deployed=DEPLOYED,', src)

    def test_the_deploy_writes_the_marker(self):
        with open(os.path.join(REPO, 'deploy_code.sh'), encoding='utf-8') as fh:
            sh = fh.read()
        self.assertIn('> DEPLOYED', sh)
        self.assertIn('git rev-parse --short HEAD', sh)
        # .git never ships, so the marker is the only way to know.
        self.assertIn("--exclude='.git'", sh)

    def test_it_falls_back_to_this_files_own_timestamp(self):
        d = _dash()
        self.assertTrue(d._deployed())
        self.assertIn("os.path.getmtime(os.path.join(here, 'dashboard.py'))", _src())


class BigResponsesAreCompressed(unittest.TestCase):
    def _run(self, body, mimetype='application/json', accept='gzip, deflate'):
        d = _dash()
        headers = {'Accept-Encoding': accept} if accept else {}
        with d.app.test_request_context(headers=headers):
            resp = d.app.response_class(body, mimetype=mimetype)
            return d._gzip_large_responses(resp)

    def test_a_large_json_payload_is_gzipped_and_round_trips(self):
        body = json.dumps({'claims': [{'claim_id': str(i), 'patient_name': 'Doe, Jane'} for i in range(2000)]})
        out = self._run(body)
        self.assertEqual(out.headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(gzip.decompress(out.get_data()).decode(), body)
        self.assertLess(len(out.get_data()), len(body) / 5)

    def test_a_client_that_did_not_ask_gets_it_plain(self):
        out = self._run(json.dumps({'x': 'y' * 5000}), accept='')
        self.assertNotIn('Content-Encoding', out.headers)

    def test_small_responses_are_left_alone(self):
        out = self._run(json.dumps({'ok': True}))
        self.assertNotIn('Content-Encoding', out.headers)

    def test_other_types_are_left_alone(self):
        out = self._run('a,b\n' * 5000, mimetype='text/csv')
        self.assertNotIn('Content-Encoding', out.headers)



class EveryTableSortsAndSearches(unittest.TestCase):
    """2026-12-15: "the columns must be clickable and sort asc and desc …
    add a search too". One piece of code for all the tables, working on the
    rows as drawn, put back after each refresh."""

    def test_each_table_is_named_and_reminders_keeps_its_own(self):
        src = _src()
        names = re.search(r"const SMART_TABLES = \[(.*?)\];", src).group(1)
        for body in ('claims-body', 'checks-body', 'post-body', 'bank-body', 'denials-body', 'priority-body', 'encounters-body'):
            self.assertIn(f"'{body}'", names)
            self.assertIn(f'<tbody id="{body}">', src)
        self.assertNotIn('reminders-body', names)
        self.assertIn("st.dir = st.col === i ? -st.dir : 1;", src, 'a second click turns the order round')
        self.assertIn("st.watch = new MutationObserver(", src, 'the order survives a redraw')
        self.assertIn("box.placeholder = 'Search this table…';", src)
        self.assertIn('tbody tr[hidden]{display:none}', src)


if __name__ == '__main__':
    unittest.main()
