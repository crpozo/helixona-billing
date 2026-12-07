"""The dashboard's PIN, at the door of each bot's screen.

The screens (noVNC) are served by websockify on their own ports, which the
dashboard's PIN does not cover — so they carried a VNC password of their
own. The operator (2026-12-07): "we already have the PIN, remove that
password". This is how the PIN comes to guard the screens: websockify asks
this plugin before it opens a connection, and the plugin asks the dashboard
whether the visitor's PIN cookie is good. The browser sends that cookie to
every port of the same host, so a person past the PIN is let in and anyone
else is refused. x11vnc itself listens on localhost only.

    websockify --auth-plugin vnc_pin_auth.PinCookie \
               --auth-source http://127.0.0.1:5050/api/pin-valid ...

Fails closed: no cookie, a bad one, or a dashboard that does not answer —
no screen. infra/vnc_use_pin.sh installs it on the host.
"""
import time
import urllib.error
import urllib.request

try:
    from websockify.auth_plugins import AuthenticationError
except Exception:      # the tests run where websockify is not installed
    class AuthenticationError(Exception):
        def __init__(self, log_msg=None, response_code=403, response_headers={}, response_msg=None):
            self.code, self.headers, self.msg = response_code, response_headers, response_msg
            super().__init__('%s %s' % (response_code, log_msg or response_msg))

COOKIE = 'hx_pin'
DEFAULT_CHECK = 'http://127.0.0.1:5050/api/pin-valid'
KEEP_SECONDS = 60


def pin_cookie(header):
    """The hx_pin cookie's value out of a Cookie header, or ''."""
    for part in str(header or '').split(';'):
        name, _, value = part.strip().partition('=')
        if name == COOKIE and value:
            return value
    return ''


class PinCookie:
    def __init__(self, src=None):
        self.check_url = src or DEFAULT_CHECK
        self._good = {}          # cookie → good until (epoch seconds)

    def _ask(self, cookie):
        req = urllib.request.Request(self.check_url, headers={'Cookie': f'{COOKIE}={cookie}'})
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status in (200, 204)
        except urllib.error.HTTPError:
            return False
        except Exception:
            return False

    def authenticate(self, headers, target_host=None, target_port=None):
        cookie = pin_cookie(headers.get('Cookie') if headers else '')
        if not cookie:
            raise AuthenticationError(response_code=401, response_msg='Enter the dashboard PIN first')
        now = time.time()
        if self._good.get(cookie, 0) > now:
            return
        if not self._ask(cookie):
            self._good.pop(cookie, None)
            raise AuthenticationError(response_code=401, response_msg='Enter the dashboard PIN first')
        if len(self._good) > 200:
            self._good.clear()
        self._good[cookie] = now + KEEP_SECONDS
