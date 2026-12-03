"""Running / finished, per bot, without reading the log (src/run_status.py)."""
import json
import logging
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import run_status as rs


class Tracking(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def _file(self, role):
        with open(os.path.join(self.d, role + '.json'), encoding='utf-8') as fh:
            return json.load(fh)

    def test_running_then_done(self):
        with rs.tracking('posting', {'task_type': 'eob_post'}, self.d):
            mid = self._file('posting')
            self.assertEqual((mid['state'], mid['task'], mid['detail']), ('running', 'eob_post', 'dry run'))
            self.assertEqual(rs.read_all(['posting'], self.d)['posting']['state'], 'running')
        end = self._file('posting')
        self.assertEqual((end['state'], end['errors']), ('done', 0))
        self.assertTrue(end['finished_at'])

    def test_errors_in_the_log_are_counted(self):
        was = logging.root.manager.disable
        logging.disable(logging.NOTSET)     # another test may have silenced logging
        self.addCleanup(logging.disable, was)
        with rs.tracking('reminders', {'task_type': 'patient_check_reminders', 'send': True}, self.d):
            logging.getLogger('run_status_test').error('portal not read')
            logging.getLogger('run_status_test').warning('not an error')
        end = self._file('reminders')
        self.assertEqual((end['state'], end['errors'], end['detail']), ('done', 1, 'send'))

    def test_an_exception_is_failed_and_still_raised(self):
        with self.assertRaises(ValueError):
            with rs.tracking('eob', {'task_type': 'check_reconcile'}, self.d):
                raise ValueError('boom')
        self.assertEqual(self._file('eob')['state'], 'failed')

    def test_a_run_whose_process_is_gone_reads_as_stopped(self):
        rs.write('denials', {'state': 'running', 'task': 'claim_denials', 'started_at': '2026-12-03T10:00:00Z', 'pid': 2 ** 22 + 12345}, self.d)
        got = rs.read_all(['denials', 'priority'], self.d)
        self.assertEqual(got['denials']['state'], 'stopped')
        self.assertNotIn('pid', got['denials'])
        self.assertNotIn('priority', got)

    def test_no_patient_data_in_the_file(self):
        body = {'task_type': 'eob_post', 'post': True, 'check_eft': '123456789', 'patient': 'DOE, JANE'}
        with rs.tracking('posting', body, self.d):
            pass
        raw = json.dumps(self._file('posting'))
        self.assertNotIn('DOE', raw)
        self.assertNotIn('123456789', raw)
        self.assertIn('real post', raw)

    def test_a_status_file_that_cannot_be_written_does_not_stop_the_run(self):
        ran = []
        with rs.tracking('posting', {'task_type': 'b10_daily'}, '/proc/nope/never'):
            ran.append(1)
        self.assertEqual(ran, [1])


class Dashboard(unittest.TestCase):
    def test_the_route_the_dot_the_line_and_the_notice(self):
        import dashboard
        old = rs.DIR
        rs.DIR = tempfile.mkdtemp()
        try:
            rs.write('posting', {'state': 'done', 'task': 'b10_daily', 'started_at': '2026-12-03T10:00:00Z',
                                 'finished_at': '2026-12-03T10:20:00Z', 'seconds': 1200, 'errors': 0})
            r = dashboard.app.test_client().get('/api/run-status', environ_base={'REMOTE_ADDR': '127.0.0.1'})
            bots = r.get_json()['bots']
            self.assertEqual(bots['posting']['state'], 'done')
            self.assertEqual(list(bots), ['posting'])
        finally:
            rs.DIR = old
        h = dashboard.DASHBOARD_HTML
        for s in ('id="run-state"', 'id="run-toasts"', "fetch('/api/run-status')", 'setInterval(loadRunStatus, 5000)', '.run-dot.running'):
            self.assertIn(s, h)

    def test_the_agent_loop_tracks_every_task(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = open(os.path.join(here, 'src', 'main.py'), encoding='utf-8').read()
        self.assertIn('with _rs.tracking(_st.bot_role, _body):\n                        process_message(message, aws_client)', src)


if __name__ == '__main__':
    unittest.main()
