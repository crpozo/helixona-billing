"""The dashboard's door: a PIN before any page or API (the operator,
2026-11-25). The host's own calls pass; five wrong tries lock an address."""
import os
import unittest
from unittest import mock

os.environ.setdefault('AWS_ACCESS_KEY_ID', 'test')
os.environ.setdefault('AWS_SECRET_ACCESS_KEY', 'test')
os.environ.setdefault('SQS_QUEUE_URL', 'https://sqs.test/q')
import dashboard

OUTSIDE = {'REMOTE_ADDR': '203.0.113.7'}


class TheDoor(unittest.TestCase):
    def setUp(self):
        dashboard._pin_tries.clear()
        p = mock.patch.object(dashboard, 'admin_key', return_value='test-admin-key')
        p.start()
        self.addCleanup(p.stop)
        self.c = dashboard.app.test_client()

    def test_a_page_goes_to_the_pin_and_an_api_says_401(self):
        r = self.c.get('/', environ_base=OUTSIDE)
        self.assertEqual((r.status_code, r.headers['Location']), (302, '/pin'))
        r = self.c.get('/checks', environ_base=OUTSIDE)
        self.assertEqual((r.status_code, r.headers['Location']), (302, '/pin?next=%2Fchecks'))
        for path in ('/api/claims', '/api/reminders', '/api/bank', '/api/post-queue', '/api/reminders/review.xlsx'):
            r = self.c.get(path, environ_base=OUTSIDE)
            self.assertEqual(r.status_code, 401, path)
            self.assertTrue(r.get_json()['pin_required'])
        self.assertEqual(self.c.post('/api/send-task', json={'task_type': 'eob_post', 'post': True}, environ_base=OUTSIDE).status_code, 401)

    def test_the_right_pin_opens_it_and_the_wrong_one_does_not(self):
        r = self.c.post('/pin', data={'pin': '0000'}, environ_base=OUTSIDE)
        self.assertEqual(r.status_code, 401)
        self.assertIn(b'Wrong PIN', r.data)
        r = self.c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN, 'next': '/checks'}, environ_base=OUTSIDE)
        self.assertEqual((r.status_code, r.headers['Location']), (302, '/checks'))
        self.assertIn('HttpOnly', r.headers['Set-Cookie'])
        with mock.patch.object(dashboard, 'render_template_string', return_value='page'):
            self.assertEqual(self.c.get('/', environ_base=OUTSIDE).status_code, 200)

    def test_five_wrong_tries_lock_the_address_even_for_the_right_pin(self):
        for _ in range(dashboard.PIN_MAX_TRIES):
            r = self.c.post('/pin', data={'pin': '1'}, environ_base=OUTSIDE)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN}, environ_base=OUTSIDE).status_code, 429)
        # Another address is not locked out by it.
        other = dashboard.app.test_client()
        self.assertEqual(other.post('/pin', data={'pin': dashboard.DASHBOARD_PIN}, environ_base={'REMOTE_ADDR': '198.51.100.9'}).status_code, 302)

    def test_the_hosts_own_timers_still_reach_the_api(self):
        # subprocess too: on the host this test really ran
        # `sudo systemctl start helixona-agent` (seen in the journal, 2026-12-07).
        with mock.patch.object(dashboard, 'sqs') as sqs, mock.patch.object(dashboard.subprocess, 'run') as run:
            r = self.c.post('/api/send-task', json={'task_type': 'unlocked_notes', 'bot': 'submissions'})
        run.assert_called_once()
        self.assertNotEqual(r.status_code, 401)

    def test_a_cookie_from_another_pin_or_an_old_one_is_refused(self):
        self.c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN}, environ_base=OUTSIDE)
        with mock.patch.object(dashboard, 'DASHBOARD_PIN', '9999'):
            self.assertEqual(self.c.get('/api/claims', environ_base=OUTSIDE).status_code, 401)
        with mock.patch('time.time', return_value=__import__('time').time() + dashboard.PIN_HOURS * 3600 + 5):
            self.assertEqual(self.c.get('/api/claims', environ_base=OUTSIDE).status_code, 401)

    def test_next_never_leaves_the_dashboard(self):
        for bad in ('https://evil.example', '//evil.example', 'javascript:alert(1)'):
            r = self.c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN, 'next': bad}, environ_base=OUTSIDE)
            self.assertEqual(r.headers['Location'], '/', bad)
            dashboard._pin_tries.clear()

    def test_logout_and_the_open_page_goes_back_to_the_door(self):
        self.c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN}, environ_base=OUTSIDE)
        self.c.get('/logout', environ_base=OUTSIDE)
        self.assertEqual(self.c.get('/api/claims', environ_base=OUTSIDE).status_code, 401)
        self.assertIn("if (res.status === 401) { location.href = '/pin'; return; }", dashboard.DASHBOARD_HTML)


class AnOpenPageDoesNotSitThereEmpty(unittest.TestCase):
    """2026-11-25: Karina's tab, open from before the PIN, showed "Nothing
    yet" on every panel — each loader swallowed the 401."""

    def test_any_401_from_the_api_sends_the_page_to_the_pin(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for src in (dashboard.DASHBOARD_HTML, open(os.path.join(here, 'dashboard_checks.html'), encoding='utf-8').read()):
            self.assertIn("if (res.status === 401 && url.indexOf('/api/') !== -1 && !window._goingToPin) {", src)
            self.assertIn("location.href = '/pin?next=' + encodeURIComponent(location.pathname);", src)
            self.assertLess(src.index('window.fetch = async function'), src.index("fetch('/api/"))




class VncPassword(unittest.TestCase):
    """The screens keep their password; the page past the PIN fills it in."""

    def test_the_password_is_only_in_the_page_past_the_pin(self):
        import dashboard
        old = dashboard.VNC_PASSWORD
        dashboard.VNC_PASSWORD = 'screen-pw-for-test'
        try:
            c = dashboard.app.test_client()
            away = {'REMOTE_ADDR': '203.0.113.9'}
            r = c.get('/', environ_base=away)
            self.assertNotIn(b'screen-pw-for-test', r.data)
            self.assertNotEqual(r.status_code, 200)
            r = c.get('/', environ_base={'REMOTE_ADDR': '127.0.0.1'})
            self.assertIn(b'const VNC_PW = "screen-pw-for-test"', r.data)
        finally:
            dashboard.VNC_PASSWORD = old

    def test_without_it_the_links_are_as_before(self):
        # The host has VNC_PASSWORD in its .env (2026-12-07: this test read
        # it there, failed, and held the deploy) — so it is set aside here.
        import dashboard
        old = dashboard.VNC_PASSWORD
        dashboard.VNC_PASSWORD = ''
        try:
            r = dashboard.app.test_client().get('/', environ_base={'REMOTE_ADDR': '127.0.0.1'})
        finally:
            dashboard.VNC_PASSWORD = old
        self.assertIn(b'const VNC_PW = ""', r.data)


class Architecture(unittest.TestCase):
    def test_the_map_is_linked_served_and_behind_the_pin(self):
        import dashboard
        self.assertIn('href="/architecture" target="_blank"', dashboard.DASHBOARD_HTML)
        c = dashboard.app.test_client()
        r = c.get('/architecture', environ_base={'REMOTE_ADDR': '127.0.0.1'})
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'Helixona billing bots', r.data)
        for b in (b'Intake', b'Follow-up', b'Priority', b'Denials', b'Posting', b'Remittance', b'Reminders'):
            self.assertIn(b, r.data)
        self.assertNotEqual(c.get('/architecture', environ_base={'REMOTE_ADDR': '203.0.113.9'}).status_code, 200)


class ScreensBehindThePin(unittest.TestCase):
    """The operator, 2026-12-07: "we already have the PIN, remove the VNC
    password". The screens ask the dashboard whether the visitor's PIN is good."""

    def test_the_dashboard_answers_for_the_cookie_not_for_the_caller(self):
        import dashboard
        c = dashboard.app.test_client()
        here = {'REMOTE_ADDR': '127.0.0.1'}
        self.assertEqual(c.get('/api/pin-valid', environ_base=here).status_code, 401, 'this host is not exempt here')
        c.post('/pin', data={'pin': dashboard.DASHBOARD_PIN}, environ_base={'REMOTE_ADDR': '203.0.113.50'})
        self.assertEqual(c.get('/api/pin-valid', environ_base=here).status_code, 204)

    def test_the_plugin_lets_in_a_good_cookie_only(self):
        import vnc_pin_auth as v
        self.assertEqual(v.pin_cookie('a=1; hx_pin=abc.def; b=2'), 'abc.def')
        self.assertEqual(v.pin_cookie('a=1'), '')
        p = v.PinCookie('http://127.0.0.1:5050/api/pin-valid')
        asked = []
        p._ask = lambda cookie: (asked.append(cookie), cookie == 'good')[1]
        with self.assertRaises(v.AuthenticationError):
            p.authenticate({})                                  # no cookie
        with self.assertRaises(v.AuthenticationError):
            p.authenticate({'Cookie': 'hx_pin=forged'})
        p.authenticate({'Cookie': 'x=1; hx_pin=good'})
        p.authenticate({'Cookie': 'hx_pin=good'})               # remembered for a minute
        self.assertEqual(asked, ['forged', 'good'])

    def test_a_dashboard_that_does_not_answer_lets_nobody_in(self):
        import vnc_pin_auth as v
        p = v.PinCookie('http://127.0.0.1:9/nothing-listens-here')
        with self.assertRaises(v.AuthenticationError):
            p.authenticate({'Cookie': 'hx_pin=anything'})

    def test_the_host_script_proves_the_door_before_it_removes_the_password(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # infra/ is not synced to the host — the script travels on its own,
        # to the root (2026-12-07: this test looked for infra/ there, failed
        # and held the deploy).
        path = next((p for p in (os.path.join(here, 'infra', 'vnc_use_pin.sh'), os.path.join(here, 'vnc_use_pin.sh'))
                     if os.path.exists(p)), None)
        if not path:
            self.skipTest('vnc_use_pin.sh is not on this machine')
        sh = open(path, encoding='utf-8').read()
        self.assertLess(sh.index('refuses a visitor without the PIN'), sh.index('The VNC password comes off'))
        self.assertIn("The VNC password STAYS", sh)
        self.assertIn("does not listen on localhost only", sh)
        self.assertIn('@.service', sh, 'template units are restarted by instance')


class FacingTheInternet(unittest.TestCase):
    def test_no_debugger_and_no_key_in_the_log(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        src = open(os.path.join(here, 'dashboard.py'), encoding='utf-8').read()
        self.assertNotIn('debug=True', src)
        self.assertIn("debug=os.environ.get('DASHBOARD_DEBUG', '') == '1'", src)
        self.assertNotIn('admin?key={admin_key()}', src)


class ThePeopleWhoOnlyLook(unittest.TestCase):
    """The operator, 2026-12-08: a dashboard for people who are not technical
    and do nothing with the bot. A second PIN that can read and cannot act."""

    def setUp(self):
        for name, value in (('VIEWER_PIN', '7788'), ('DASHBOARD_PIN', '2201')):
            p = mock.patch.object(dashboard, name, value)
            p.start()
            self.addCleanup(p.stop)
        dashboard._pin_tries.clear()
        self.c = dashboard.app.test_client()
        r = self.c.post('/pin', data={'pin': '7788'}, environ_base=OUTSIDE)
        self.assertEqual((r.status_code, r.headers['Location']), (302, '/view'))

    def test_it_sees_the_pages_and_the_data(self):
        r = self.c.get('/view', environ_base=OUTSIDE)
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'data-viewer="1"', r.data)
        self.assertIn(b'View only', r.data)
        self.assertIn(b'const VIEWER = true', r.data)
        self.assertEqual(self.c.get('/', environ_base=OUTSIDE).headers['Location'], '/view')
        for path in ('/api/reminders', '/api/post-queue', '/api/checks', '/api/run-status'):
            self.assertNotIn(self.c.get(path, environ_base=OUTSIDE).status_code, (401, 403), path)

    def test_it_cannot_run_stop_send_or_read_the_logs(self):
        with mock.patch.object(dashboard, 'sqs') as sqs, mock.patch.object(dashboard.subprocess, 'run') as run:
            for path, body in (('/api/send-task', {'task_type': 'patient_check_reminders', 'send': True, 'bot': 'reminders'}),
                               ('/api/send-task', {'task_type': 'eob_post', 'post': True, 'bot': 'posting'}),
                               ('/api/stop-agent', {}), ('/api/delete-all-claims', {}), ('/api/bank/review', {}),
                               ('/api/mfa-code', {'code': '123456'})):
                r = self.c.post(path, json=body, environ_base=OUTSIDE)
                self.assertEqual(r.status_code, 403, path)
                self.assertTrue(r.get_json()['read_only'])
            sqs.send_message.assert_not_called()
            sqs.purge_queue.assert_not_called()
            run.assert_not_called()
        for path in ('/api/logs', '/api/usage', '/api/pin-valid'):
            self.assertEqual(self.c.get(path, environ_base=OUTSIDE).status_code, 403, path)
        self.assertEqual(self.c.get('/admin', environ_base=OUTSIDE).headers['Location'], '/view')

    def test_the_screens_stay_closed_to_it(self):
        # The bots' screens ask /api/pin-valid about the hx_pin cookie; a viewer has none.
        raw = self.c.get_cookie('hx_view')
        self.assertIsNotNone(raw)
        self.assertIsNone(self.c.get_cookie('hx_pin'))
        other = dashboard.app.test_client()
        other.set_cookie('hx_pin', raw.value)          # the viewer cookie, presented as the operator's
        self.assertEqual(other.get('/api/pin-valid', environ_base={'REMOTE_ADDR': '127.0.0.1'}).status_code, 401)

    def test_without_a_viewer_pin_there_is_no_second_door(self):
        raw = self.c.get_cookie('hx_view').value
        with mock.patch.object(dashboard, 'VIEWER_PIN', ''):
            self.assertEqual(self.c.get('/api/reminders', environ_base=OUTSIDE).status_code, 401)
            fresh = dashboard.app.test_client()
            self.assertEqual(fresh.post('/pin', data={'pin': ''}, environ_base={'REMOTE_ADDR': '198.51.100.77'}).status_code, 401)
        # The operator's PIN still opens everything, and /view too.
        op = dashboard.app.test_client()
        op.post('/pin', data={'pin': '2201'}, environ_base={'REMOTE_ADDR': '198.51.100.78'})
        self.assertEqual(op.get('/view', environ_base={'REMOTE_ADDR': '198.51.100.78'}).status_code, 200)
        self.assertEqual(op.get('/', environ_base={'REMOTE_ADDR': '198.51.100.78'}).status_code, 200)

    def test_the_eob_opens_by_check_number_only(self):
        self.assertEqual(self.c.get('/api/eob_pdf/..%2Fetc', environ_base=OUTSIDE).status_code, 404)
        self.assertEqual(self.c.get('/api/eob_pdf/abc', environ_base=OUTSIDE).status_code, 400)
        table = mock.Mock()
        table.get_item.return_value = {'Item': {}}
        with mock.patch.object(dashboard, 'dynamodb') as ddb:
            ddb.Table.return_value = table
            r = self.c.get('/api/eob_pdf/31401901', environ_base=OUTSIDE)
        self.assertEqual(r.status_code, 404)
        self.assertIn('No EOB is saved', r.get_json()['error'])



class EnterSendsThePin(unittest.TestCase):
    def test_the_key_and_the_button_both_send_it(self):
        import dashboard
        page = dashboard.PIN_PAGE
        self.assertIn('<form method="post" action="/pin"', page)
        self.assertIn('<button type="submit">', page)
        self.assertIn("if (ev.key === 'Enter' || ev.keyCode === 13) {", page)
        self.assertIn('if (f.requestSubmit) f.requestSubmit(); else f.submit();', page)


if __name__ == '__main__':
    unittest.main()
