"""
Helixona Billing Agent — Monitoring Dashboard
Real-time web UI to see what the agent is doing.
"""
import json
import re
from decimal import Decimal
import subprocess
from datetime import datetime
from flask import Flask, render_template_string, jsonify, request, send_file, redirect, make_response, abort
import boto3
import os
import secrets
from itsdangerous import URLSafeSerializer, BadSignature
from src.aws.clients import scan_all
from src import usage as claude_usage
from src.rules.submission_gate import evaluate_claim
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

session = boto3.Session(
    aws_access_key_id=os.environ['AWS_ACCESS_KEY_ID'],
    aws_secret_access_key=os.environ['AWS_SECRET_ACCESS_KEY'],
    region_name=os.environ.get('AWS_REGION', 'us-west-2')
)

dynamodb = session.resource('dynamodb')
sqs = session.client('sqs')
SQS_URL = os.environ['SQS_QUEUE_URL']
SQS_URL_RESUB = os.environ.get('SQS_QUEUE_URL_RESUB', '')
SQS_URL_EOB = os.environ.get('SQS_QUEUE_URL_EOB', '')
SQS_URL_DENIALS = os.environ.get('SQS_QUEUE_URL_DENIALS', '')
SQS_URL_PRIORITY = os.environ.get('SQS_QUEUE_URL_PRIORITY', '')
SQS_URL_REMINDERS = os.environ.get('SQS_QUEUE_URL_REMINDERS', '')
SQS_URL_POSTING = os.environ.get('SQS_QUEUE_URL_POSTING', '')
SQS_URL_ENCOUNTERS = os.environ.get('SQS_QUEUE_URL_ENCOUNTERS', '')
SQS_URL_CLAIMLOGS = os.environ.get('SQS_QUEUE_URL_CLAIMLOGS', '')
S3_BUCKET = os.environ.get('S3_BUCKET_NAME', '')
EC2_IP = "54.189.175.233"

# The super admin (2026-10-01): the one person who sees the Claude credits
# meter — what the bots spend on the Anthropic API and how long the balance
# lasts. The dashboard has no sign-in, so the proof is a key: visiting
# /admin?key=<DASHBOARD_ADMIN_KEY> once sets a signed cookie naming the
# admin's e-mail; /api/usage answers only to that cookie. The key comes from
# .env (DASHBOARD_ADMIN_KEY) or, failing that, is generated once into
# data/.admin_key on the host (git-ignored); read it there (sudo cat). It is
# not printed in the log.
ADMIN_EMAIL = os.environ.get('DASHBOARD_ADMIN_EMAIL', 'carlos@mindfultech.ec').strip().lower()
ADMIN_KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', '.admin_key')
ADMIN_COOKIE = 'hx_admin'


def admin_key():
    key = os.environ.get('DASHBOARD_ADMIN_KEY', '').strip()
    if key:
        return key
    try:
        with open(ADMIN_KEY_FILE, encoding='utf-8') as fh:
            key = fh.read().strip()
    except FileNotFoundError:
        key = ''
    if not key:
        key = secrets.token_urlsafe(24)
        os.makedirs(os.path.dirname(ADMIN_KEY_FILE), exist_ok=True)
        with open(ADMIN_KEY_FILE, 'w', encoding='utf-8') as fh:
            fh.write(key + '\n')
        try:
            os.chmod(ADMIN_KEY_FILE, 0o600)
        except OSError:
            pass
    return key


def _admin_serializer():
    return URLSafeSerializer(admin_key(), salt='helixona-admin')


def admin_email():
    """The admin's e-mail when the request carries the signed cookie, else ''."""
    raw = request.cookies.get(ADMIN_COOKIE, '')
    if not raw:
        return ''
    try:
        who = str(_admin_serializer().loads(raw)).strip().lower()
    except BadSignature:
        return ''
    return who if who == ADMIN_EMAIL else ''


def is_admin():
    return bool(admin_email())


# ── The door: a PIN before anything else ──────────────────────────────────
# The dashboard shows patients' names, checks and balances and can start the
# bots, and it had no door at all. Every page and every API now wants a PIN
# (the operator, 2026-11-25). The PIN comes from DASHBOARD_PIN in .env, else
# the one the operator chose. A correct PIN sets a signed cookie for 12
# hours; five wrong tries from one address lock that address out for 10
# minutes — four digits are ten thousand guesses. The host's own calls
# (the systemd timers posting to 127.0.0.1) pass without it.
DASHBOARD_PIN = os.environ.get('DASHBOARD_PIN', '2201').strip()
# The bots' screens (noVNC) are on their own ports. Since 2026-12-07 the PIN
# guards them too (vnc_pin_auth.py, installed by infra/vnc_use_pin.sh) and
# the VNC password is gone. Until that script has run on a host, VNC_PASSWORD
# in .env still connects a person past the PIN without typing it.
VNC_PASSWORD = os.environ.get('VNC_PASSWORD', '').strip()
PIN_COOKIE = 'hx_pin'
# A second, read-only door (the operator, 2026-12-08: "a dashboard for people
# who are not technical and do nothing with the bot — they only look").
# VIEWER_PIN opens /view and nothing that changes anything: no run, no stop,
# no log, no screen. Unset, /view is still there for whoever has the main PIN.
VIEWER_PIN = os.environ.get('VIEWER_PIN', '').strip()
VIEW_COOKIE = 'hx_view'
# What a viewer may not even read: the bots' logs and screens, the admin corner.
VIEWER_DENIED = ('/api/logs', '/admin', '/api/usage', '/api/pin-valid', '/api/mfa-code')
PIN_HOURS = 12
PIN_MAX_TRIES = 5
PIN_LOCK_SECONDS = 600
_pin_tries = {}      # address → [wrong tries, locked until (epoch seconds)]


def _pin_serializer():
    # Signed with the admin key AND the PIN: changing the PIN signs everyone out.
    return URLSafeSerializer(admin_key() + '|' + DASHBOARD_PIN, salt='helixona-pin')


def viewer_ok():
    """The request carries a good read-only cookie."""
    import time as _t
    raw = request.cookies.get(VIEW_COOKIE, '')
    if not raw or not VIEWER_PIN:
        return False
    try:
        issued = float(URLSafeSerializer(admin_key() + '|view|' + VIEWER_PIN, salt='helixona-view').loads(raw))
    except (BadSignature, TypeError, ValueError):
        return False
    return 0 <= _t.time() - issued < PIN_HOURS * 3600


def pin_ok():
    """The request carries a PIN cookie that is still good."""
    import time as _t
    raw = request.cookies.get(PIN_COOKIE, '')
    if not raw:
        return False
    try:
        issued = float(_pin_serializer().loads(raw))
    except (BadSignature, TypeError, ValueError):
        return False
    return 0 <= _t.time() - issued < PIN_HOURS * 3600


@app.route('/api/pin-valid')
def api_pin_valid():
    """204 when the caller's PIN cookie is good, 401 when not — whoever asks.
    The bots' screens ask it (vnc_pin_auth.py, from this host, passing the
    visitor's cookie on), so the host's own exemption does not apply here."""
    if not DASHBOARD_PIN or pin_ok():
        return '', 204
    return jsonify({'error': 'PIN required', 'pin_required': True}), 401


def _from_this_host():
    return (request.remote_addr or '') in ('127.0.0.1', '::1')


PIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Helixona · Enter PIN</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#ffffff;color:#1d1b18;font:15px system-ui,-apple-system,Segoe UI,sans-serif}
form{background:#ffffff;border:1px solid #e8e8e8;border-radius:14px;padding:30px 28px;width:min(320px,86vw);text-align:center;box-shadow:0 1px 2px rgba(15,23,42,.06),0 4px 14px rgba(15,23,42,.05)}
h1{font-size:18px;margin:0 0 6px}p{color:#7b756d;font-size:13px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;font-size:26px;letter-spacing:.5em;text-align:center;padding:12px;border-radius:10px;border:1px solid #d9d9d9;background:#ffffff;color:#1d1b18}
input:focus{outline:2px solid rgba(154,120,54,.25);border-color:#9a7836}
button{margin-top:14px;width:100%;padding:12px;border:0;border-radius:10px;background:#9a7836;color:#ffffff;font-weight:700;font-size:15px;cursor:pointer}
.err{color:#c81e1e;font-size:13px;margin-top:12px;min-height:18px}
</style></head><body>
<form method="post" action="/pin" autocomplete="off">
<h1>Helixona Billing</h1><p>Enter the PIN to continue</p>
<input name="pin" id="pin" type="password" inputmode="numeric" pattern="[0-9]*" maxlength="12" autofocus required aria-label="PIN" enterkeyhint="go">
<input type="hidden" name="next" value="{{ next }}">
<button type="submit">Enter</button><div class="err">{{ error }}</div>
</form>
<script>
// Enter sends the PIN, whatever the keyboard or the browser makes of the
// form on its own (2026-12-17: only the button did).
document.getElementById('pin').addEventListener('keydown', function (ev) {
  if (ev.key === 'Enter' || ev.keyCode === 13) {
    ev.preventDefault();
    var f = this.form;
    if (!this.value) return;
    if (f.requestSubmit) f.requestSubmit(); else f.submit();
  }
});
</script></body></html>"""


def _safe_next(target):
    """Only a path on this dashboard — never another site."""
    target = str(target or '/')
    return target if target.startswith('/') and not target.startswith('//') and '\\' not in target else '/'


@app.route('/pin', methods=['GET', 'POST'])
def pin_gate():
    import hmac
    import time as _t
    nxt = _safe_next(request.values.get('next'))
    addr = request.remote_addr or '?'
    tries, until = _pin_tries.get(addr, [0, 0])
    now = _t.time()
    if until > now:
        mins = int((until - now) // 60) + 1
        return render_template_string(PIN_PAGE, next=nxt, error=f'Too many wrong tries. Try again in {mins} min.'), 429
    if request.method == 'POST':
        typed = str(request.form.get('pin') or '').strip()
        if VIEWER_PIN and VIEWER_PIN != DASHBOARD_PIN and hmac.compare_digest(typed, VIEWER_PIN):
            _pin_tries.pop(addr, None)
            resp = make_response(redirect('/view'))
            resp.set_cookie(VIEW_COOKIE, URLSafeSerializer(admin_key() + '|view|' + VIEWER_PIN, salt='helixona-view').dumps(now),
                            max_age=PIN_HOURS * 3600, httponly=True, samesite='Lax')
            return resp
        if hmac.compare_digest(typed, DASHBOARD_PIN):
            _pin_tries.pop(addr, None)
            resp = make_response(redirect(nxt))
            resp.set_cookie(PIN_COOKIE, _pin_serializer().dumps(now), max_age=PIN_HOURS * 3600, httponly=True, samesite='Lax')
            return resp
        tries += 1
        if tries >= PIN_MAX_TRIES:
            _pin_tries[addr] = [0, now + PIN_LOCK_SECONDS]
            return render_template_string(PIN_PAGE, next=nxt, error='Too many wrong tries. Try again in 10 min.'), 429
        _pin_tries[addr] = [tries, 0]
        return render_template_string(PIN_PAGE, next=nxt, error=f'Wrong PIN. {PIN_MAX_TRIES - tries} tries left.'), 401
    return render_template_string(PIN_PAGE, next=nxt, error='')


@app.route('/logout')
def pin_logout():
    resp = make_response(redirect('/pin'))
    resp.delete_cookie(PIN_COOKIE)
    return resp


@app.before_request
def _require_pin():
    """Every page and every API, except the PIN page itself and the host's
    own calls. An API answers 401 in JSON (the open page then sends the
    person back to the PIN); a page is redirected."""
    if not DASHBOARD_PIN or request.path in ('/pin', '/logout', '/favicon.ico') or _from_this_host() or pin_ok():
        return None
    if viewer_ok():
        # Looking only: GET, and not the logs, the screens or the admin corner.
        denied = request.method not in ('GET', 'HEAD') or any(request.path == d or request.path.startswith(d + '/') for d in VIEWER_DENIED)
        if not denied:
            return redirect('/view') if request.path == '/' else None
        if request.path.startswith('/api/'):
            return jsonify({'error': 'This access is read-only', 'read_only': True}), 403
        return redirect('/view')
    if request.path.startswith('/api/'):
        return jsonify({'error': 'PIN required', 'pin_required': True}), 401
    from urllib.parse import quote
    return redirect('/pin' if request.path == '/' else '/pin?next=' + quote(request.full_path.rstrip('?'), safe=''))
KEY_FILE = "infra/helixona-agent-key.pem"

# Per-bot routing: which SQS queue + systemd unit each tab targets.
# Each bot is its own systemd unit with its own X display, noVNC port, SQS
# queue and Chrome profile. Keep this table in step with QUEUE_BY_ROLE in
# src/aws/clients.py — the agent side of the same mapping.
# Each bot also has a name that says what it does, in the vocabulary of a
# clinic visit: Intake takes a claim into the payer for the first time,
# Follow-up returns to one already on file, Remittance brings back what the
# payer remits — payments and the explanation of benefits. One place to
# change them.
BOT_ROUTING = {
    'submissions': {
        'queue_url': SQS_URL,
        'service': 'helixona-agent',
        'name': 'Intake',
        'emoji': '📋',
        'label': 'Blue Shield Submissions',
        'novnc_port': 6080,
    },
    'resubmissions': {
        'queue_url': SQS_URL_RESUB,
        'service': 'helixona-agent-resub',
        'name': 'Follow-up',
        'emoji': '🩺',
        'label': 'Blue Shield Resubmissions',
        'novnc_port': 6081,
    },
    'eob': {
        'queue_url': SQS_URL_EOB,
        'service': 'helixona-agent-eob',
        'name': 'Remittance',
        'emoji': '🧾',
        'label': 'Check reconciliation',
        'novnc_port': 6083,
    },
    # Denials (2026-09-30): eCW's denied claims, each one's reason codes,
    # and the SOP cheat sheet's action. Its own unit, display :103, queue
    # and Chrome profile, like the others.
    'denials': {
        'queue_url': SQS_URL_DENIALS,
        'service': 'helixona-agent-denials',
        'name': 'Denials',
        'emoji': '🚫',
        'label': 'Claim denials',
        'novnc_port': 6084,
    },
    # Priority (2026-10-26): every open claim dated by its logs, aged into
    # P1–P4, flagged against the status SLA. Display :104, noVNC 6085.
    'priority': {
        'queue_url': SQS_URL_PRIORITY,
        'service': 'helixona-agent-priority',
        'name': 'Priority',
        'emoji': '🎯',
        'label': 'Claim prioritization',
        'novnc_port': 6085,
    },
    # Reminders (2026-11-12): Blue Shield checks mailed to the patient —
    # who was told, who is due a reminder, who is past the deadline.
    # Display :105, noVNC 6086.
    'reminders': {
        'queue_url': SQS_URL_REMINDERS,
        'service': 'helixona-agent-reminders',
        'name': 'Reminders',
        'emoji': '💌',
        'label': 'Checks sent to patients',
        'novnc_port': 6086,
    },
    # Posting (B10, 2026-11): the payer's EOB to the payment in eCW — the
    # daily EOB download, what is ready to enter, the entering itself, and
    # the bank statement as the last check. Display :106, noVNC 6087.
    'posting': {
        'queue_url': SQS_URL_POSTING,
        'service': 'helixona-agent-posting',
        'name': 'Posting',
        'emoji': '💵',
        'label': 'EOB to eCW (B10)',
        'novnc_port': 6087,
    },
    # Encounters (B00, 2026-12): the encounters whose note is locked and
    # that have no claim yet, and Claims IPE All for them when asked. It
    # never submits. Display :107, noVNC 6088.
    'encounters': {
        'queue_url': SQS_URL_ENCOUNTERS,
        'service': 'helixona-agent-encounters',
        'name': 'Encounters',
        'emoji': '🗂️',
        'label': 'Encounter to claim (B00)',
        'novnc_port': 6088,
    },
    # Submission (B02, 2026-12): how long each claim has been in its status,
    # against its TAT. The tab reads helixona-claim-ledger; the claim-logs
    # reader fills it (display :108, noVNC 6089). Until that reader's own
    # bot is installed on the host — its queue URL in .env — the tab's tasks
    # go to the Priority bot, which reads the same eCW screens.
    'claimlogs': {
        'queue_url': SQS_URL_CLAIMLOGS or SQS_URL_PRIORITY,
        'service': 'helixona-agent-claimlogs' if SQS_URL_CLAIMLOGS else 'helixona-agent-priority',
        'runs_as': 'claimlogs' if SQS_URL_CLAIMLOGS else 'priority',
        'name': 'Submission',
        'emoji': '📮',
        'label': 'Submission monitor (B02)',
        'novnc_port': 6089 if SQS_URL_CLAIMLOGS else 6085,
    },
    # Surveillance (B04, 2026-12): the open claims nobody has followed up,
    # or not since longer than their status allows. It reads the same
    # ledger, and its tasks go to the same reader as Submission's.
    'surveillance': {
        'queue_url': SQS_URL_CLAIMLOGS or SQS_URL_PRIORITY,
        'service': 'helixona-agent-claimlogs' if SQS_URL_CLAIMLOGS else 'helixona-agent-priority',
        'runs_as': 'claimlogs' if SQS_URL_CLAIMLOGS else 'priority',
        'name': 'Surveillance',
        'emoji': '🛰️',
        'label': 'Open claim surveillance (B04)',
        'novnc_port': 6089 if SQS_URL_CLAIMLOGS else 6085,
    },
    # Payer Status (B06, 2026-12): the payer's portal asked about the claims
    # nobody worked in time, and a proposal for each — a note and a status a
    # person approves or rejects. Phase A: nothing is written in eCW. Its
    # tasks go where the reader's go, until it has a bot of its own.
    'payerstatus': {
        'queue_url': SQS_URL_CLAIMLOGS or SQS_URL_PRIORITY,
        'service': 'helixona-agent-claimlogs' if SQS_URL_CLAIMLOGS else 'helixona-agent-priority',
        'runs_as': 'claimlogs' if SQS_URL_CLAIMLOGS else 'priority',
        'name': 'Payer Status',
        'emoji': '🏦',
        'label': 'Payer status inquiry (B06)',
        'novnc_port': 6089 if SQS_URL_CLAIMLOGS else 6085,
    },
    # Reimbursement (B09, 2026-12): the payer's finalized claim against
    # three rules — should fight or no fight — from what the B06 stored. No
    # portal, no eCW; a person's word is recorded beside the bot's.
    'reimbursement': {
        'queue_url': SQS_URL_CLAIMLOGS or SQS_URL_PRIORITY,
        'service': 'helixona-agent-claimlogs' if SQS_URL_CLAIMLOGS else 'helixona-agent-priority',
        'runs_as': 'claimlogs' if SQS_URL_CLAIMLOGS else 'priority',
        'name': 'Reimbursement',
        'emoji': '⚖️',
        'label': 'Expected reimbursement and variance (B09)',
        'novnc_port': 6089 if SQS_URL_CLAIMLOGS else 6085,
    },
}


def _bot_from_request():
    """Resolve which bot a request targets. Defaults to 'submissions'."""
    bot = (request.args.get('bot') or '').strip()
    if not bot:
        body = request.get_json(silent=True) or {}
        bot = (body.get('bot') or '').strip()
    if bot not in BOT_ROUTING:
        bot = 'submissions'
    return bot

# ── Internal 16-state mapping (used for DynamoDB) ──
STATE_LABELS = {
    1: "Claims ECW (Ready to Submit)", 2: "HCFA Generated",
    3: "Awaiting BS Claim #", 4: "BS Claim # Captured",
    5: "Medical Record Pulled", 6: "AI Verification Complete",
    7: "Cover Letter Generated", 8: "SympliSend Started",
    9: "FLN# Captured", 10: "Paid", 11: "Reduced / Denied",
    12: "Appeal in Progress", 13: "Closed",
    14: "Under Review", 15: "Resubmitted", 16: "Final"
}

# ── Simplified pipeline stages for the UI ──
# Maps internal states → display stage
PIPELINE_STAGES = {
    "documentation": {"label": "Documentation Completed", "color": "#CDB486", "states": [1, 2, 3, 4, 5, 6, 7]},
    "ready":         {"label": "Ready to Submit to SympliSend", "color": "#E8D5B0", "states": [8]},
    "submitted":     {"label": "Submitted to SympliSend", "color": "#b09968", "states": [9, 10, 13, 16]},
    "revision":      {"label": "Revision Required SympliSend", "color": "#8a7450", "states": [11, 12, 14, 15]},
}

def _deployed():
    """Which commit this dashboard is running, written by deploy_code.sh.
    Falls back to this file's own timestamp, which a deploy always refreshes."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, 'DEPLOYED'), encoding='utf-8') as fh:
            commit, branch, when = (fh.read().split('\n') + ['', '', ''])[:3]
        if commit.strip():
            return f"{commit.strip()} · deployed {when.strip()}"
    except Exception:
        pass
    try:
        ts = os.path.getmtime(os.path.join(here, 'dashboard.py'))
        return 'deployed ' + datetime.utcfromtimestamp(ts).strftime('%Y-%m-%d %H:%M UTC')
    except Exception:
        return 'version unknown'


DEPLOYED = _deployed()

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Helixona Billing Agent — Dashboard</title>
<script>
  // Light by default (the operator, 2026-12-04); the moon in the header
  // switches to dark and the choice is kept in this browser.
  try { if (localStorage.getItem('hx_theme') === 'dark') document.documentElement.dataset.theme = 'dark'; } catch (e) {}
  function toggleTheme() {
      const dark = document.documentElement.dataset.theme !== 'dark';
      if (dark) document.documentElement.dataset.theme = 'dark'; else delete document.documentElement.dataset.theme;
      try { localStorage.setItem('hx_theme', dark ? 'dark' : 'light'); } catch (e) {}
      syncThemeBtn();
  }
  function syncThemeBtn() {
      const b = document.getElementById('theme-btn'); if (!b) return;
      const dark = document.documentElement.dataset.theme === 'dark';
      b.textContent = dark ? '☀️ Light mode' : '🌙 Dark mode'; b.title = dark ? 'Switch to light mode' : 'Switch to dark mode';
  }
  document.addEventListener('DOMContentLoaded', syncThemeBtn);
</script>
<link rel="icon" type="image/png" href="/static/helixona-logo.png">
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;500;600;700&family=Inter:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#ffffff;--bg2:#ffffff;--panel:#ffffff;--panel2:#f7f7f7;--card:#ffffff;--card2:#f7f7f7;
  --bdr:#e8e8e8;--bdr2:#d9d9d9;
  --accent:#9a7836;--accent2:#7d6029;--accent-glow:rgba(154,120,54,.14);
  --vio:#6d28d9;--vio2:#7c3aed;--vio3:#5b21b6;--viod:#6d28d9;
  --success:#0f8a5f;--warning:#b45309;--bad:#c81e1e;--info:#1d4ed8;
  --text-primary:#1d1b18;--text-secondary:#55504a;--text-muted:#7b756d;--text-dim:#a39c92;
  --border:#e8e8e8;--thead:transparent;--shadow:0 1px 2px rgba(15,23,42,.06),0 4px 14px rgba(15,23,42,.05);
  color-scheme:light;
}
:root[data-theme="dark"]{
  --bg:#07070a;--bg2:#0c0c12;--panel:#0f0f16;--panel2:#15151e;--card:#14141c;--card2:#1a1a24;
  --bdr:#1f1f2b;--bdr2:#2a2a38;
  --accent:#CDB486;--accent2:#b09968;--accent-glow:rgba(205,180,134,.18);
  --vio:#8b5cf6;--vio2:#a78bfa;--vio3:#c4b5fd;--viod:#6d28d9;
  --success:#10b981;--warning:#f59e0b;--bad:#ef4444;--info:#3b82f6;
  --text-primary:#f1f5f9;--text-secondary:#94a3b8;--text-muted:#64748b;--text-dim:#475569;
  --border:#1f1f2b;--thead:rgba(255,255,255,.015);--shadow:none;
  color-scheme:dark;
}
*{margin:0;padding:0;box-sizing:border-box}
html,body{background:var(--bg);color:var(--text-primary);font-family:'Inter',sans-serif;min-height:100vh;font-size:13px;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
input,textarea,select,button{font-family:'Inter',sans-serif}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--bdr2);border-radius:3px}

/* ========== LAYOUT ========== */
.app{display:block;min-height:100vh}
.shell{padding:18px 26px 40px;min-width:0}

/* ========== SIDEBAR ========== */
.brand{display:flex;align-items:center;gap:10px;padding:0 14px 0 0;margin-right:4px;border-right:1px solid var(--bdr)}
.brand img{height:30px;opacity:.95}
.brand-t{font-family:'Playfair Display',serif;font-size:15px;font-weight:600;color:var(--accent);line-height:1}
.brand-s{font-size:9px;color:var(--text-muted);text-transform:uppercase;letter-spacing:1.2px;margin-top:3px}


.sb-sec{font-size:9px;text-transform:uppercase;letter-spacing:1.5px;color:var(--text-dim);font-weight:600;padding:0 10px;margin-top:8px;display:flex;align-items:center;gap:6px}
.sb-list{display:flex;flex-direction:column;gap:3px;max-height:240px;overflow-y:auto}
.sb-item{display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:8px;cursor:pointer;transition:all .15s}
.sb-item:hover{background:var(--card)}
.sb-ico{width:26px;height:26px;border-radius:7px;display:flex;align-items:center;justify-content:center;font-size:11px;flex-shrink:0;font-weight:600}
.sb-info{min-width:0;flex:1}
.sb-l{font-size:9px;color:var(--text-muted);text-transform:uppercase;letter-spacing:.6px}
.sb-n{font-size:11px;color:var(--text-primary);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

.sb-foot{margin-top:auto;background:linear-gradient(135deg,rgba(239,68,68,.1),transparent);border:1px solid rgba(239,68,68,.22);border-radius:11px;padding:12px;text-align:center}
.sb-foot-t{font-size:11px;font-weight:600;color:var(--bad);margin-bottom:2px}
.sb-foot-s{font-size:9px;color:var(--text-muted)}

/* ========== TOPBAR ========== */
.tb{display:flex;align-items:center;justify-content:space-between;margin-bottom:22px;gap:14px;flex-wrap:wrap}
.tb-l{display:flex;align-items:center;gap:14px}
.acct{display:flex;align-items:center;gap:10px;background:var(--card);border:1px solid var(--bdr);padding:6px 14px 6px 6px;border-radius:30px}
.avatar{width:32px;height:32px;border-radius:50%;background:linear-gradient(135deg,var(--accent),var(--viod));display:flex;align-items:center;justify-content:center;font-weight:700;font-size:13px;color:#000}
.acct-i{line-height:1.2}
.acct-h{font-size:10px;color:var(--text-muted);display:flex;align-items:center;gap:6px}
.acct-h .pro{background:var(--accent);color:#000;font-size:8px;font-weight:700;padding:1px 5px;border-radius:4px;letter-spacing:.5px}
.acct-n{font-size:12px;font-weight:600;color:var(--text-primary)}

.tb-r{display:flex;align-items:center;gap:10px}
.icbtn{width:36px;height:36px;border-radius:9px;background:var(--card);border:1px solid var(--bdr);display:flex;align-items:center;justify-content:center;cursor:pointer;color:var(--text-secondary);position:relative;transition:all .2s;font-size:14px}
.icbtn:hover{color:var(--text-primary);border-color:var(--bdr2)}

.btn{padding:9px 16px;border-radius:9px;font-size:12px;font-weight:600;cursor:pointer;border:none;transition:all .2s;display:inline-flex;align-items:center;gap:7px;color:var(--text-primary);background:transparent}
.btn:hover{background:var(--card)}
.btn-refresh{background:transparent;border:1px solid var(--bdr);color:var(--text-secondary);padding:5px 10px;font-size:11px}
.btn-refresh:hover{border-color:var(--accent);color:var(--accent)}
.btn-primary{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#000;width:100%;padding:11px;justify-content:center}
.btn-primary:hover{box-shadow:0 6px 20px rgba(205,180,134,.3)}

.stop-btn{padding:8px 16px;border-radius:9px;font-size:12px;font-weight:600;cursor:pointer;color:var(--bad);border:1px solid rgba(239,68,68,.35);background:rgba(239,68,68,.08);transition:all .2s;display:inline-flex;align-items:center;gap:6px}
.stop-btn:hover{background:rgba(239,68,68,.18);box-shadow:0 6px 20px rgba(239,68,68,.2)}
.stop-btn.stopping{opacity:.6;cursor:wait}

.novnc-link{display:flex;align-items:center;gap:6px;padding:8px 14px;border-radius:9px;font-size:11px;color:var(--text-secondary);background:var(--card);border:1px solid var(--bdr);transition:all .2s}
.novnc-link:hover{border-color:var(--accent);color:var(--accent)}
.live-screen{margin:0 24px 14px;border:1px solid var(--bdr);border-radius:12px;background:var(--card);overflow:hidden}
.live-screen-bar{display:flex;align-items:center;gap:14px;padding:8px 14px;font-size:12px;border-bottom:1px solid var(--bdr)}
.live-screen-bar a{color:var(--accent);font-size:11px;margin-left:auto}
.live-screen iframe{display:block;width:100%;height:min(72vh,820px);border:0;background:#000}

.status-badge{display:flex;align-items:center;gap:7px;background:rgba(16,185,129,.08);border:1px solid rgba(16,185,129,.25);padding:6px 12px;border-radius:30px;font-size:11px;color:var(--success);font-weight:500}
.status-dot{width:6px;height:6px;background:var(--success);border-radius:50%;animation:p 2s infinite}
@keyframes p{0%,100%{box-shadow:0 0 0 0 rgba(16,185,129,.4)}50%{box-shadow:0 0 0 5px transparent}}

/* Row currently being processed by the agent */
tr.processing-row{background:rgba(59,130,246,.10) !important;animation:rowPulse 1.6s ease-in-out infinite}
@keyframes rowPulse{0%,100%{box-shadow:inset 3px 0 0 var(--info)}50%{box-shadow:inset 3px 0 0 #93c5fd}}
.proc-badge{display:inline-flex;align-items:center;gap:6px;background:rgba(59,130,246,.15);border:1px solid rgba(59,130,246,.4);color:var(--info);padding:3px 9px;border-radius:30px;font-size:10px;font-weight:600;white-space:nowrap}
.proc-spin{width:8px;height:8px;border-radius:50%;background:var(--info);box-shadow:0 0 0 0 rgba(59,130,246,.5);animation:p 1.2s infinite}

/* ========== HERO ========== */
.hero{display:grid;grid-template-columns:1fr 1fr 1fr 340px;gap:14px;margin-bottom:18px}
.hero-h{display:flex;align-items:center;justify-content:space-between;grid-column:1/-1;margin-bottom:-2px}
.hero-h-l{display:flex;align-items:center;gap:12px}
.hero-h-t{font-family:'Playfair Display',serif;font-size:28px;font-weight:600;letter-spacing:-.5px}
.hero-h-l .rec{display:flex;align-items:center;gap:6px;color:var(--text-muted);font-size:11px}
.pill-ct{background:var(--card);border:1px solid var(--bdr);padding:4px 10px;border-radius:30px;font-size:10px;color:var(--text-secondary);font-weight:600}
.chip{background:var(--card);border:1px solid var(--bdr);padding:6px 12px;border-radius:8px;font-size:11px;font-weight:500;color:var(--text-secondary);cursor:pointer;display:flex;align-items:center;gap:6px;transition:all .15s}
.chip:hover{color:var(--text-primary);border-color:var(--bdr2)}
.chip .ar{font-size:8px;color:var(--text-muted)}

.bigcard{background:linear-gradient(180deg,var(--panel) 0%,var(--bg2) 100%);border:1px solid var(--bdr);border-radius:16px;padding:18px;position:relative;overflow:hidden;display:flex;flex-direction:column;min-height:200px;transition:all .25s}
.bigcard:hover{border-color:var(--bdr2);transform:translateY(-2px);box-shadow:0 10px 30px rgba(0,0,0,.4)}
.bc-top{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px}
.bc-id{display:flex;align-items:center;gap:9px}
.bc-icon{width:30px;height:30px;border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:14px}
.bc-meta{line-height:1.25}
.bc-tag{font-size:9px;color:var(--text-muted);text-transform:uppercase;letter-spacing:.7px;margin-bottom:2px}
.bc-name{font-size:13px;font-weight:600;color:var(--text-primary)}
.bc-arrow{width:28px;height:28px;border-radius:8px;background:var(--card);border:1px solid var(--bdr);display:flex;align-items:center;justify-content:center;color:var(--text-secondary);font-size:11px;cursor:pointer;transition:all .15s}
.bc-arrow:hover{color:var(--text-primary);transform:rotate(-45deg)}
.bc-lbl{font-size:10px;color:var(--text-muted);text-transform:uppercase;letter-spacing:.8px;margin-bottom:4px}
.bc-num{font-family:'Playfair Display',serif;font-size:36px;font-weight:700;line-height:1.05;letter-spacing:-1px}
.bc-num .pct{font-size:20px;color:var(--text-secondary);font-weight:500;margin-left:2px}
.bc-delta{display:inline-flex;align-items:center;gap:5px;background:rgba(16,185,129,.1);color:var(--success);font-size:11px;font-weight:600;padding:3px 9px;border-radius:30px;margin-top:8px;width:fit-content}
.bc-delta.dn{background:rgba(239,68,68,.1);color:var(--bad)}
.bc-spark{position:absolute;bottom:0;left:0;right:0;height:70px;pointer-events:none}

.promo{background:radial-gradient(120% 100% at 100% 0%,rgba(167,139,250,.28),transparent 60%),linear-gradient(160deg,#1e1531 0%,#0d0a18 100%);border:1px solid rgba(167,139,250,.25);border-radius:16px;padding:20px;position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between;min-height:200px}
.promo::before{content:'';position:absolute;top:-30px;right:-30px;width:160px;height:160px;background:radial-gradient(circle,rgba(167,139,250,.18),transparent 70%);pointer-events:none}
.promo-top{display:flex;justify-content:space-between;align-items:flex-start;position:relative}
.promo-logo{display:flex;align-items:center;gap:7px;font-family:'Playfair Display',serif;font-size:13px;color:#fff;font-weight:600}
.promo-logo .d{width:14px;height:14px;border-radius:50%;background:linear-gradient(135deg,#fff,#c4b5fd)}
.promo-new{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.18);font-size:9px;color:#fff;padding:3px 8px;border-radius:30px;font-weight:600;letter-spacing:.6px}
.promo-h{font-family:'Playfair Display',serif;font-size:20px;font-weight:600;color:#fff;line-height:1.15;margin-top:10px;position:relative}
.promo-p{font-size:11px;color:rgba(255,255,255,.65);line-height:1.5;margin-top:8px;position:relative}
.promo-btns{display:flex;flex-direction:column;gap:8px;margin-top:14px;position:relative}
.promo-btn{background:rgba(255,255,255,.92);color:#1a0b3a;padding:10px;border-radius:9px;font-weight:600;font-size:12px;text-align:center;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:7px;transition:all .2s;border:none}
.promo-btn:hover{background:#fff;transform:translateY(-1px)}
.promo-btn.alt{background:rgba(255,255,255,.08);color:#fff;border:1px solid rgba(255,255,255,.15)}
.promo-btn.alt:hover{background:rgba(255,255,255,.14)}

/* ========== HERO KPI (submission progress) ========== */
.hero-kpi{background:linear-gradient(135deg,var(--panel) 0%,var(--bg2) 100%);border:1px solid var(--bdr);border-radius:16px;padding:24px 26px;margin-bottom:18px;position:relative;overflow:hidden}
.hero-kpi::after{content:'';position:absolute;top:-50px;right:-50px;width:240px;height:240px;background:radial-gradient(circle,var(--accent-glow),transparent 60%);pointer-events:none}
.hero-kpi-top{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:16px;flex-wrap:wrap;gap:14px;position:relative}
.hero-kpi-headline{font-family:'Playfair Display',serif;line-height:1}
.hero-num{font-size:68px;font-weight:700;color:var(--accent);letter-spacing:-2.5px;text-shadow:0 0 28px var(--accent-glow)}
.hero-denom{font-size:18px;color:var(--text-muted);font-family:'Inter';font-weight:500;margin-left:8px}
.hero-denom #hero-total{color:var(--text-primary);font-weight:600}
.hero-kpi-pct{font-size:13px;color:var(--text-secondary);text-align:right}
.hero-kpi-pct strong{font-family:'Playfair Display',serif;font-size:22px;color:var(--success);font-weight:600;margin-right:4px}
.hero-progress{position:relative;height:8px;background:var(--card2);border-radius:4px;overflow:hidden}
.hero-progress-fill{height:100%;background:linear-gradient(90deg,var(--accent),var(--success));border-radius:4px;transition:width .5s ease;box-shadow:0 0 18px var(--accent-glow)}
.date-filter{display:flex;align-items:center;gap:8px;margin:0 0 14px;position:relative;flex-wrap:wrap}
.date-filter[hidden]{display:none}
.hero-loading .hero-num,.hero-loading #hero-total,.hero-loading #hero-pct,.hero-loading #hero-remaining{opacity:.35;animation:heroPulse 1s ease-in-out infinite}
@keyframes heroPulse{50%{opacity:.12}}
.date-filter label{font-size:11px;color:var(--text-muted);font-weight:600;text-transform:uppercase;letter-spacing:.4px}
.date-filter select,.date-filter input[type=date]{background:var(--card2);border:1px solid var(--bdr2);border-radius:8px;color:var(--text-primary);font-size:12px;padding:6px 9px;font-family:'Inter';color-scheme:dark}
.date-filter input[type=date]:focus,.date-filter select:focus{outline:none;border-color:var(--accent)}
.date-filter .df-clear{background:none;border:1px solid var(--bdr2);border-radius:8px;color:var(--text-muted);font-size:12px;padding:6px 10px;cursor:pointer;display:none}
.date-filter .df-clear:hover{color:var(--text-primary);border-color:var(--accent)}
.date-filter.active .df-clear{display:inline-block}
.date-filter .df-hint{font-size:11px;color:var(--accent);font-weight:600;display:none}
.date-filter.active .df-hint{display:inline}

/* ========== PIPELINE ========== */
.pipeline-section{margin-bottom:20px}
.section-title{font-size:13px;font-weight:600;margin:0 0 12px;display:flex;align-items:center;gap:10px;color:var(--text-primary)}
.pipeline-flow{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}
.pipeline-stage{background:linear-gradient(180deg,var(--panel) 0%,var(--bg2) 100%);border:1px solid var(--bdr);border-radius:14px;padding:18px 16px 22px;position:relative;cursor:pointer;transition:all .25s;overflow:hidden}
.pipeline-stage:hover{border-color:var(--bdr2);transform:translateY(-2px);box-shadow:0 10px 24px rgba(0,0,0,.4)}
.stage-count{font-family:'Playfair Display',serif;font-size:42px;font-weight:700;line-height:1;letter-spacing:-1.5px;margin-bottom:6px}
.stage-name{font-size:11px;color:var(--text-secondary);font-weight:500;line-height:1.35;margin-bottom:12px}
.stage-bar{position:absolute;bottom:0;left:0;right:0;height:3px;box-shadow:0 0 16px currentColor}
.stage-details{display:flex;flex-wrap:wrap;gap:4px;margin-top:8px}
.detail-chip{background:var(--card);border:1px solid var(--bdr);font-size:9.5px;padding:3px 7px;border-radius:30px;color:var(--text-secondary);font-weight:500}
.detail-chip.has-count{color:var(--text-primary)}
.stage-arrow{position:absolute;right:-12px;top:50%;transform:translateY(-50%);width:22px;height:22px;background:var(--card);border:1px solid var(--bdr);border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:11px;color:var(--text-secondary);z-index:3}

/* ========== SUB-TABS & MAIN GRID ========== */
.subtabs{display:flex;gap:18px;border-bottom:1px solid var(--bdr);padding-bottom:0;margin-bottom:16px;overflow-x:auto}
.subtab{padding:10px 0;font-size:12px;font-weight:600;color:var(--text-muted);cursor:pointer;border-bottom:2px solid transparent;transition:all .15s;white-space:nowrap;display:flex;align-items:center;gap:6px}
.subtab .s{font-size:9px;color:var(--text-dim);font-weight:500;display:block}
.subtab.on{color:var(--text-primary);border-bottom-color:var(--accent)}

.main{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:18px;align-items:start}

/* ========== CLAIMS TABLE ========== */
.claims-section{background:var(--panel);border:1px solid var(--bdr);border-radius:14px;overflow:hidden}
.claims-section .section-title{padding:14px 18px;margin:0;border-bottom:1px solid var(--bdr)}
.mfa-box{background:var(--card2);border:1px solid var(--bdr2);border-radius:10px;padding:10px 12px;margin:0 0 14px}
.mfa-box label{display:block;font-size:11px;font-weight:600;margin-bottom:6px}
.mfa-box input{background:var(--card);border:1px solid var(--bdr2);border-radius:8px;color:var(--text-primary);font-size:16px;letter-spacing:4px;padding:6px 10px;width:150px;font-family:'Inter'}
.mfa-box input:focus{outline:none;border-color:var(--accent)}
.claims-search{background:var(--card2);border:1px solid var(--bdr2);border-radius:8px;color:var(--text-primary);font-size:12px;padding:6px 10px;font-family:'Inter';width:300px;margin-left:14px}
.claims-search:focus{outline:none;border-color:var(--accent)}
.claims-search::placeholder{color:var(--text-dim)}
.claims-table-wrap{overflow-x:auto;max-height:760px;overflow-y:auto}
.claims-table-wrap.hide-payer .col-payer{display:none}
/* One main-column panel per tab — the claims table on Intake and Follow-up,
   the checks table on Remittance — pinned so an extra panel can never again
   push the rail out of its column. */
.main > #checks-section, .main > #post-section, .main > #bank-section, .main > #folders-section, .main > #denials-section, .main > #priority-section, .main > #encounters-section, .main > #submission-section, .main > #surveillance-section, .main > #payerstatus-section, .main > #reimbursement-section, .main > #reminders-section, .main > #claims-section-submissions{grid-column:1}
.ftree details{margin:2px 0 2px 14px;border-left:1px solid var(--bdr);padding-left:10px}
.ftree > details{margin-left:0;border-left:none;padding-left:0}
.ftree summary{cursor:pointer;padding:6px 4px;list-style:none;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.ftree summary::-webkit-details-marker{display:none}
.ftree summary::before{content:'▸';display:inline-block;width:12px;color:var(--text-muted);transition:transform .15s}
.ftree details[open] > summary::before{transform:rotate(90deg)}
.ftree .fname{font-weight:600}
.ftree .fcount{font-size:11px;color:var(--text-muted)}
.ftree .fcount b{color:var(--text-secondary);font-weight:600}
.ftree table{width:auto;min-width:60%;margin:4px 0 8px 26px;font-size:12px}
.ftree td{padding:5px 10px;border-bottom:1px solid var(--bdr);vertical-align:top}
.ftree td.num{text-align:right;font-variant-numeric:tabular-nums}
.ftree .unread{color:var(--warning)}
.ftree mark{background:rgba(205,180,134,.35);color:inherit;border-radius:3px;padding:0 2px}
.chk-filter{font-size:11px;padding:3px 9px;border:1px solid var(--bdr);border-radius:12px;background:transparent;color:inherit;cursor:pointer}
.chk-filter.on{border-color:var(--accent);color:var(--accent)}
.btn.on{border-color:var(--accent);color:var(--accent)}
.chk-tiles{display:flex;flex-wrap:wrap;gap:10px;padding:10px 14px 4px}
.chk-tile{min-width:118px;padding:10px 12px;border:1px solid var(--bdr);border-radius:10px;background:var(--card);cursor:pointer}
.chk-tile-n{font-size:22px;font-weight:700;line-height:1.1}
.chk-tile-l{font-size:11px;color:var(--text-muted);margin-top:2px}
.chk-tile.on{background:var(--card2)}
.chk-tile-m{font-size:10px;color:var(--text-dim);margin-top:3px}
#payerstatus-body td, #reimbursement-body td{vertical-align:top}
.verdict-pill{display:inline-block;padding:3px 9px;border-radius:30px;font-size:10.5px;font-weight:600;white-space:nowrap;background:var(--card2)}
.todo{font-size:11px;line-height:1.5;color:var(--text-secondary);max-width:280px}
.todo strong{color:var(--text-primary)}
.action{background:var(--card);border:1px solid var(--bdr);border-radius:10px;padding:12px 14px;margin-bottom:10px}
.action-t{font-size:12.5px;font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:8px}
.action-d{font-size:11px;color:var(--text-secondary);line-height:1.5;margin:5px 0 8px}
.action-row{display:flex;gap:8px;align-items:center}
.action-row input{margin:0 !important;flex:1}
.action .btn-run{background:var(--accent);color:#111;border:none;border-radius:8px;padding:8px 14px;font-weight:700;font-size:11.5px;cursor:pointer;white-space:nowrap}
.action .btn-run:hover{background:var(--accent2)}
.advanced{margin-top:12px;border-top:1px solid var(--bdr);padding-top:10px}
.advanced summary{font-size:11px;color:var(--text-muted);cursor:pointer;list-style:none}
.advanced summary::before{content:'▸ ';color:var(--text-dim)}
.advanced[open] summary::before{content:'▾ '}
.advanced[open] summary{margin-bottom:10px}
.main > .task-panel{grid-column:2;grid-row:1}
.eob-plan{padding:10px 12px 14px;border-top:1px solid var(--bdr)}
.eob-plan .btn-plan{font-size:12px;padding:5px 10px;border:1px solid var(--bdr);border-radius:6px;background:transparent;color:inherit;cursor:pointer}
.eob-plan .plan-hint{font-size:11px;color:var(--text-muted);margin-left:8px}
.plan-head{margin:10px 0 6px;font-size:12px}
.plan-ok{color:var(--success);font-weight:600}
.plan-held{color:var(--warning);font-weight:600}
.plan-tot{color:var(--text-muted);margin-left:8px}
.plan-reasons{margin:4px 0 8px 18px;padding:0;font-size:12px}
/* A reason wraps inside the card instead of stretching the table's
   horizontal scroll out of reach. */
.plan-reasons li,.plan-claim-h,.plan-note,.plan-err{max-width:900px;overflow-wrap:anywhere}
.plan-claim{margin-top:10px;padding-top:8px;border-top:1px dashed var(--bdr)}
.plan-claim-h{font-size:12px;margin-bottom:4px}
.plan-note{font-size:11px;color:var(--text-muted);margin-top:4px}
.plan-err{color:var(--bad);font-size:12px;margin-top:8px}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
table{width:100%;border-collapse:collapse}
thead th{background:var(--thead);padding:11px 14px;text-align:left;font-size:9px;font-weight:600;color:var(--text-muted);text-transform:uppercase;letter-spacing:.6px;border-bottom:1px solid var(--bdr);position:sticky;top:0;z-index:2}
tbody td{padding:12px 14px;font-size:12px;border-bottom:1px solid var(--bdr);color:var(--text-secondary);vertical-align:top;line-height:1.45}
td.nowrap,th.nowrap{white-space:nowrap}
td .sub{font-size:10.5px;color:var(--text-muted);font-weight:400;margin-top:3px;white-space:nowrap}
.docs{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center}
.docs .doc{white-space:nowrap;display:inline-flex;align-items:center;gap:6px}
.docs .doc a{margin-left:0 !important}
.doc-missing{color:var(--text-dim);font-size:11px}
.docs-cell{min-width:230px}
tbody tr{transition:background .15s}
tbody tr:hover{background:var(--card)}
tbody tr:last-child td{border-bottom:none}
.state-pill{display:inline-block;padding:3px 9px;border-radius:30px;font-size:10px;font-weight:600;white-space:nowrap}
.state-pill.submitted{background:rgba(16,185,129,.12);color:var(--success)}
.state-pill.documentation{background:rgba(205,180,134,.12);color:var(--accent)}
.state-pill.ready{background:rgba(59,130,246,.12);color:var(--info)}
.state-pill.revision{background:rgba(239,68,68,.12);color:var(--bad)}
.state-pill.pending{background:rgba(245,158,11,.12);color:var(--warning)}
.state-pill.ready{background:rgba(16,185,129,.12);color:var(--success)}
.hero-archived{font-size:10.5px;color:var(--text-dim);font-weight:400;margin-top:6px;max-width:400px;line-height:1.5;margin-left:auto}
.hcfa-link{cursor:pointer;color:var(--accent);font-size:11px;font-weight:500;padding:3px 7px;border-radius:6px;background:var(--accent-glow);display:inline-block;transition:all .15s}
.hcfa-link:hover{background:rgba(205,180,134,.25);box-shadow:0 0 0 1px var(--accent)}
.empty-state{text-align:center;padding:30px 20px;color:var(--text-muted);font-size:12px}

/* ========== TASK PANEL ========== */
.task-panel{display:flex;flex-direction:column;gap:14px}
.task-card{background:var(--panel);border:1px solid var(--bdr);border-radius:14px;padding:16px 18px}
.task-card h3{font-size:12px;font-weight:600;margin-bottom:12px;display:flex;align-items:center;gap:8px;color:var(--text-primary)}
.task-card label{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.7px;color:var(--text-muted);display:block;margin-bottom:6px;margin-top:8px}
.task-card label:first-of-type{margin-top:0}
.task-card select,.task-card textarea,.task-card input{width:100%;background:var(--bg2);border:1px solid var(--bdr);color:var(--text-primary);padding:9px 11px;border-radius:8px;font-size:12px;outline:none;font-family:'Inter',sans-serif;margin-bottom:6px}
.task-card select:focus,.task-card textarea:focus,.task-card input:focus{border-color:var(--accent)}
.task-card textarea{min-height:90px;font-family:'JetBrains Mono','Monaco',monospace;font-size:11px;line-height:1.5;resize:vertical}
.task-steps{background:var(--card);border:1px solid var(--bdr);border-radius:9px;padding:11px 14px;margin:10px 0 12px;font-size:11px;line-height:1.55}
.task-steps-title{font-size:11px;font-weight:600;color:var(--accent);margin-bottom:5px}
.task-steps-desc{color:var(--text-secondary);margin-bottom:6px}
.task-steps ol{margin:8px 0 0 18px;color:var(--text-secondary);font-size:10.5px;line-height:1.6}
.task-steps li{margin-bottom:4px}
.task-steps code{background:rgba(205,180,134,.1);color:var(--accent);padding:1px 5px;border-radius:4px;font-size:10px;font-family:'JetBrains Mono','Monaco',monospace}
.task-steps strong{color:var(--text-primary)}

/* logs */
.logs-panel{background:var(--panel);border:1px solid var(--bdr);border-radius:14px;display:flex;flex-direction:column;max-height:340px}
.logs-header{padding:12px 16px;border-bottom:1px solid var(--bdr);display:flex;justify-content:space-between;align-items:center}
.logs-header h3{font-size:12px;font-weight:600;display:flex;align-items:center;gap:6px}
.logs-body{flex:1;overflow-y:auto;padding:8px 14px;font-family:'JetBrains Mono','Monaco',monospace;font-size:10.5px;line-height:1.6}
.log-line{padding:2px 0;color:var(--text-secondary);word-break:break-all}
.log-line.info{color:var(--text-secondary)}
.log-line.success{color:var(--success)}
.log-line.warning{color:var(--warning)}
.log-line.error{color:var(--bad)}

/* fix coding ivs files */

/* table tools: search, quick dates, sortable headers, the draft */
.tbl-tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:12px 14px 0}
.tbl-tools input[type=search]{flex:1;min-width:200px;max-width:340px;background:var(--card);border:1px solid var(--bdr2);color:var(--text-primary);border-radius:8px;padding:8px 11px;font-size:12px}
.tbl-tools input[type=search]:focus{outline:2px solid var(--accent-glow);border-color:var(--accent)}
.tbl-chip{background:var(--card);border:1px solid var(--bdr2);color:var(--text-secondary);border-radius:999px;padding:6px 11px;font-size:11px;font-weight:600;cursor:pointer}
.tbl-chip:hover,.tbl-chip.on{border-color:var(--accent);color:var(--accent)}
.tbl-count{margin-left:auto;font-size:11px;color:var(--text-muted)}
th.sortable{cursor:pointer;user-select:none;white-space:nowrap}
.tbl-tools.auto{margin:0 6px 10px;justify-content:flex-start}
.tbl-tools.auto .tbl-count{margin-left:4px}
tbody tr[hidden]{display:none}
tr.tbl-nomatch td{text-align:center;color:var(--text-muted);padding:22px;font-size:13px}
th.sortable:hover{color:var(--text-primary)}
th.sortable .arr{display:inline-block;width:10px;margin-left:4px;color:var(--accent)}
.draft-back[hidden]{display:none}
.draft-back{position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:1200;display:flex;align-items:center;justify-content:center;padding:20px}
.draft-box{background:var(--card);border:1px solid var(--bdr2);border-radius:14px;max-width:640px;width:100%;max-height:84vh;display:flex;flex-direction:column;box-shadow:0 24px 60px rgba(0,0,0,.35)}
.draft-head{display:flex;gap:12px;align-items:flex-start;padding:16px 18px;border-bottom:1px solid var(--bdr)}
.draft-head b{font-size:14px;display:block}
.draft-head span{font-size:11px;color:var(--text-muted)}
.draft-body{padding:16px 18px;overflow:auto;white-space:pre-wrap;font-size:13px;line-height:1.55;color:var(--text-primary)}
.theme-btn{font-size:14px;line-height:1;padding:8px 11px}

:root:not([data-theme="dark"]) .btn-run,:root:not([data-theme="dark"]) .btn-primary,:root:not([data-theme="dark"]) .hcfa-tab.active{color:#fff}
.card,.task-card,.hero,.claims-section,.chk-tile{box-shadow:var(--shadow)}

/* ══════ 2026-12 look (the operator's mock-up): a quiet page, serif headings,
   one row of numbers, the actions at the top, the Run panel in a drawer. ══════ */
.shell{max-width:1480px;margin:0 auto;padding:10px 34px 60px}
.tb{margin-bottom:6px;padding:14px 0;border-bottom:0}
.brand{border-right:1px solid var(--bdr);padding-right:26px;margin-right:22px;gap:0}
.brand img{height:34px}
:root:not([data-theme="dark"]) .brand img{filter:invert(1) hue-rotate(180deg);opacity:.82}
.brand-t{display:none}
.brand-s{font-family:'Playfair Display',serif;font-size:21px;font-weight:600;letter-spacing:-.2px;text-transform:none;color:var(--text-primary);margin:0 0 0 0}
.brand > div{display:none}
.tb-title{font-family:'Playfair Display',serif;font-size:21px;font-weight:600;letter-spacing:-.2px;color:var(--text-primary)}
.status-badge{background:none;border:0;padding:0 16px 0 0;font-size:13px;color:var(--success);border-right:1px solid var(--bdr);border-radius:0;margin-right:6px}
.status-dot{width:8px;height:8px;animation:none}
.tb .novnc-link,.tb-more{font-size:13px;font-weight:500;color:var(--text-primary);padding:9px 16px;border-radius:10px;border:1px solid var(--bdr2);background:var(--card);cursor:pointer}
.tb-more{border:0;background:none;font-size:20px;line-height:1;padding:6px 10px;letter-spacing:1px}
.tb-more:hover{background:var(--card2)}
.tb-wrap{position:relative}
.tb-menu[hidden],.pop[hidden],.rail-back[hidden]{display:none}
.tb-menu,.pop{position:absolute;right:0;top:calc(100% + 8px);background:var(--card);border:1px solid var(--bdr2);border-radius:12px;box-shadow:0 14px 40px rgba(30,25,15,.16);padding:6px;z-index:900;min-width:230px;display:flex;flex-direction:column;gap:2px}
.tb-menu > *{display:flex !important;align-items:center;gap:8px;border:0 !important;background:none !important;border-radius:8px !important;padding:9px 12px !important;font-size:13px !important;font-weight:500;color:var(--text-primary);cursor:pointer;text-align:left;width:100%;height:auto;justify-content:flex-start;box-shadow:none !important}
.tb-menu > *:hover{background:var(--card2) !important}
.tb-menu > [hidden]{display:none !important}
.tb-menu .stop-btn{color:var(--bad);border-top:1px solid var(--bdr) !important;border-radius:0 0 8px 8px !important;margin-top:4px}
.tb-menu #ts{font-size:11px !important;color:var(--text-muted) !important;cursor:default}
.ic{width:19px;height:19px;flex:none;fill:none;stroke:currentColor;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}

.subtabs{gap:0;border-bottom:1px solid var(--bdr);margin-bottom:34px;padding:0 6px}
.subtab{padding:16px 26px 17px;font-size:15px;font-weight:400;color:var(--text-secondary);gap:10px;border-bottom:2px solid transparent;margin-bottom:-1px}
.subtab:hover{color:var(--text-primary)}
.subtab.on{font-family:'Playfair Display',serif;font-weight:600;font-size:16px;color:var(--text-primary);border-bottom-color:var(--accent)}
.subtab.on .ic{color:var(--accent)}

.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;flex-wrap:wrap;margin:0 6px 30px}
.page-head h1{font-family:'Playfair Display',serif;font-size:clamp(30px,3.6vw,46px);font-weight:600;letter-spacing:-1px;line-height:1.05;color:var(--text-primary);text-wrap:balance}
.page-sub{font-size:16px;color:var(--text-secondary);margin-top:8px}
.page-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.pa{font:500 15px/1 'Inter',sans-serif;padding:14px 20px;border-radius:12px;border:0;background:none;color:var(--text-primary);cursor:pointer}
.pa:hover{background:var(--card2)}
.pa.primary{font-family:'Playfair Display',serif;font-weight:600;font-size:16px;background:var(--text-primary);color:var(--bg);padding:15px 24px}
.pa.primary:hover{opacity:.88;background:var(--text-primary)}
.pa.line{border:1px solid var(--bdr2)}
.pa:focus-visible,.pill:focus-visible,.tb-more:focus-visible,.row-more:focus-visible,.btn-view:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.page-head .run-state{margin:12px 0 0;display:inline-block;border-radius:10px;font-size:13px}
.page-head .run-state small{display:inline;margin-left:8px}
.page-head .run-state[hidden]{display:none}

.kpis{display:flex;flex-wrap:wrap;gap:0;margin:0 6px 30px;padding-bottom:30px;border-bottom:1px solid var(--bdr)}
.kpis[hidden]{display:none}
.kpi{padding:0 46px;border-left:1px solid var(--bdr)}
.kpi:first-child{padding-left:4px;border-left:0}
.kpi b{display:block;font-family:'Playfair Display',serif;font-weight:600;font-size:clamp(34px,4vw,52px);line-height:1.05;color:var(--accent);letter-spacing:-1px;font-variant-numeric:lining-nums tabular-nums}
.kpi span{font-size:15px;color:var(--text-secondary)}
.kpi.note{margin-left:auto;align-self:center;border-left:1px solid var(--bdr);font-size:16px;font-style:italic;color:var(--text-secondary);padding-right:0}
.kpi.note em{font-family:'Playfair Display',serif;font-size:20px;color:var(--accent);font-style:italic}

.hero-kpi{background:none;border:0;border-bottom:1px solid var(--bdr);border-radius:0;padding:0 6px 26px;box-shadow:none;margin-bottom:30px}
.hero-kpi::after{display:none}
.hero-num{font-size:52px;letter-spacing:-1px;text-shadow:none}
.hero-progress{height:4px}
.hero-progress-fill{box-shadow:none;background:var(--accent)}
.date-filter select,.date-filter input[type=date]{color-scheme:light dark;background:var(--card)}
body[data-bot="reminders"] #hero-submissions{display:none}

.main{grid-template-columns:minmax(0,1fr) !important;gap:0}
.claims-section{background:none;border:0;border-radius:0;box-shadow:none;overflow:visible}
.claims-section .section-title{font-family:'Playfair Display',serif;font-size:28px;font-weight:600;letter-spacing:-.4px;padding:0 6px 18px;border:0;flex-wrap:wrap}
.claims-section .section-title .btn{font-family:'Inter',sans-serif}
.claims-table-wrap{max-height:none;overflow-y:visible}
thead th{font-size:11px;letter-spacing:1.6px;font-weight:600;color:var(--text-primary);padding:14px 20px;border-bottom:1px solid var(--bdr2);position:static}
tbody td{padding:15px 20px;font-size:15px;color:var(--text-secondary);vertical-align:middle}
tbody td strong{color:var(--text-primary)}
tbody tr:hover{background:var(--card2)}
.cell-sub{font-size:12px;color:var(--text-muted);margin-top:2px}
.chk-tile{box-shadow:none}

.rem-bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 6px 14px}
.pill{font:400 15px/1 'Inter',sans-serif;padding:11px 20px;border-radius:999px;border:1px solid transparent;background:none;color:var(--text-primary);cursor:pointer}
.pill:hover{background:var(--card2)}
.pill.on{background:color-mix(in srgb,var(--accent) 16%,var(--bg));border-color:color-mix(in srgb,var(--accent) 30%,var(--bg))}
.rem-bar .grow{flex:1}
.rem-bar .ctl{position:relative}
.rem-bar .box{display:flex;align-items:center;gap:8px;border:1px solid var(--bdr2);background:var(--card);border-radius:10px;padding:10px 14px;font:400 14px/1 'Inter',sans-serif;color:var(--text-primary);cursor:pointer}
.rem-bar .box.on{border-color:var(--accent);color:var(--accent)}
.rem-bar input[type=search]{border:0;background:none;outline:0;font:400 14px/1.2 'Inter',sans-serif;color:var(--text-primary);width:230px;max-width:46vw;padding:0}
.rem-bar .plain{border:0;background:none;font:500 14px/1 'Inter',sans-serif;color:var(--text-primary);padding:10px 12px;border-radius:8px;cursor:pointer}
.rem-bar .plain:hover{background:var(--card2)}
.pop{min-width:340px;max-width:min(640px,92vw);padding:14px;gap:12px}
.pop.left{right:auto;left:0}
.pop .chk-tiles{padding:0}
.pop .date-filter{margin:0}
.pop a{padding:9px 12px;border-radius:8px;font-size:13px;color:var(--text-primary)}
.pop a:hover{background:var(--card2)}
.pop h4{font:600 11px/1 'Inter',sans-serif;letter-spacing:1.4px;text-transform:uppercase;color:var(--text-muted)}
.st-pill{display:inline-block;font:500 13px/1 'Inter',sans-serif;padding:7px 14px;border-radius:999px;background:color-mix(in srgb,var(--accent) 16%,var(--bg));color:var(--text-primary);white-space:nowrap}
.st-pill.bad{background:color-mix(in srgb,var(--bad) 13%,var(--bg))}
.st-pill.ok{background:color-mix(in srgb,var(--success) 14%,var(--bg))}
.st-pill.quiet{background:var(--card2);color:var(--text-secondary)}
.btn-view{display:inline-flex;align-items:center;gap:8px;font:500 14px/1 'Inter',sans-serif;padding:9px 18px;border-radius:10px;border:1px solid var(--bdr2);background:var(--card);color:var(--text-primary);cursor:pointer}
.btn-view:hover{border-color:var(--accent)}
.row-more{border:0;background:none;font-size:20px;letter-spacing:1px;color:var(--text-primary);padding:4px 10px;border-radius:8px;cursor:pointer}
.row-more:hover{background:var(--bdr)}
tr.row-detail[hidden]{display:none}
tr.row-detail td{background:var(--card2);padding:16px 20px 18px;font-size:13px}
.detail-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:16px 28px}
.detail-grid h5{font:600 10px/1 'Inter',sans-serif;letter-spacing:1.4px;text-transform:uppercase;color:var(--text-muted);margin-bottom:6px}
.foot-note{margin:16px 6px 0;font-size:14px;font-style:italic;color:var(--text-muted)}

/* Viewer: the same pages with nothing to press that changes anything. */
body[data-viewer] .page-actions, body[data-viewer] .main > .task-panel, body[data-viewer] .rail-back, body[data-viewer] #live-toggle,
body[data-viewer] #stopBtn, body[data-viewer] #novnc-link, body[data-viewer] #usage-pill, body[data-viewer] .run-toasts,
body[data-viewer] #bank-file, body[data-viewer] [onclick*="uploadBank"], body[data-viewer] [onclick*="reviewBank"],
body[data-viewer] [onclick*="uploadEncounterFile"], body[data-viewer] [onclick*="skipProgressNote"], body[data-viewer] #live-screen,
body[data-viewer] #usage-panel{display:none !important}
.view-tag{font:500 12px/1 'Inter',sans-serif;color:var(--text-muted);border:1px solid var(--bdr2);border-radius:999px;padding:6px 12px;margin-left:14px}
.file-link{display:inline-flex;align-items:center;gap:6px;font:500 13px/1 'Inter',sans-serif;color:var(--text-primary);border:1px solid var(--bdr2);border-radius:8px;padding:6px 10px;margin:2px 6px 2px 0;background:var(--card)}
.file-link:hover{border-color:var(--accent);color:var(--accent)}
/* The Run panel and the log: a drawer on the right, opened from "Run & log". */
.main > .task-panel{position:fixed;top:0;right:0;bottom:0;width:min(420px,94vw);z-index:1050;background:var(--bg);border-left:1px solid var(--bdr2);padding:18px 18px 30px;overflow-y:auto;transform:translateX(102%);visibility:hidden;transition:transform .22s ease, visibility 0s linear .22s;box-shadow:none;grid-column:auto !important;grid-row:auto !important}
body.rail-open .main > .task-panel{transform:none;visibility:visible;transition:transform .22s ease, visibility 0s;box-shadow:-18px 0 50px rgba(30,25,15,.16)}
.bs-drawer{box-shadow:none}
.bs-drawer.active{box-shadow:-20px 0 40px rgba(0,0,0,.3)}
.kpi b,.hero-num,.page-head h1,.pa.primary{font-feature-settings:'lnum' 1,'tnum' 1}
.rail-back{position:fixed;inset:0;background:rgba(25,20,12,.32);z-index:1040}
.rail-head{display:flex;align-items:center;justify-content:space-between;font-family:'Playfair Display',serif;font-size:20px;font-weight:600;margin-bottom:4px}
.task-card,.logs-panel{box-shadow:none}
@media (prefers-reduced-motion:reduce){.main > .task-panel{transition:none}}
@media(max-width:900px){.shell{padding:8px 16px 50px}.subtab{padding:14px 14px}.kpi{padding:0 22px}.kpi.note{margin-left:0;border-left:0;padding-left:4px;flex-basis:100%;margin-top:14px}.rem-bar input[type=search]{width:150px}}
/* run status: a dot on each tab, one line in the Run panel, a small notice */
.tabbar{display:flex;align-items:stretch;gap:4px;border-bottom:1px solid var(--bdr);margin-bottom:34px;padding:0 6px;position:relative}
.tabbar .subtabs{flex:0 1 auto;min-width:0;overflow:hidden;border-bottom:0;margin-bottom:-1px;padding:0;flex-wrap:nowrap;gap:0}
.tabbar .subtab{flex:0 1 auto;min-width:150px;max-width:250px;padding:16px 10px 17px 18px;gap:9px}
@media(max-width:700px){.tabbar .subtab{min-width:0;max-width:none}}
.tabbar .subtab > span:first-of-type{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.tabbar .subtab[hidden],.tabbar .subtab.over{display:none}
.tabbar .subtab:focus-visible{outline:2px solid var(--accent);outline-offset:-3px;border-radius:6px}
.tabbar .subtab .run-dot{order:2}
.tab-x{order:3;flex:none;width:22px;height:22px;border:0;border-radius:6px;background:none;color:var(--text-dim);font-size:16px;line-height:1;cursor:pointer;padding:0;margin-left:2px}
.tab-x:hover,.tab-x:focus-visible{background:var(--card2);color:var(--text-primary);outline:none}
.tabbar-btn{flex:none;align-self:center;display:inline-flex;align-items:center;gap:8px;height:36px;padding:0 12px;border:1px solid var(--bdr);border-radius:9px;background:var(--card);color:var(--text-primary);font:500 14px 'Inter',sans-serif;cursor:pointer;position:relative;white-space:nowrap}
.tabbar-btn:hover,.tabbar-btn[aria-expanded="true"]{border-color:var(--accent);color:var(--accent)}
.tabbar-btn.sq{width:36px;padding:0;justify-content:center;font-size:18px;border-color:transparent;color:var(--text-secondary)}
.tabbar-btn.sq:hover{border-color:var(--bdr);background:var(--card2)}
.tabbar-btn[hidden]{display:none}
.tab-badge{min-width:18px;height:18px;border-radius:9px;background:var(--accent);color:#fff;font-size:11px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;padding:0 5px}
.tab-badge[hidden]{display:none}
.tabbar .pop{left:6px;right:auto;min-width:320px;max-width:min(420px,94vw);max-height:min(70vh,560px);overflow:auto;padding:10px;gap:4px}
.tabbar .pop.end{left:auto;right:6px;min-width:230px}
.tabbar .pop[hidden]{display:none}
.tabbar .pop input[type=search]{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid var(--bdr2);border-radius:8px;background:var(--card);color:var(--text-primary);font-size:13px;margin-bottom:6px}
.bots-group{font-size:10px;letter-spacing:.12em;text-transform:uppercase;color:var(--text-muted);font-weight:600;padding:10px 8px 4px}
.bots-item{display:flex;align-items:center;gap:10px;width:100%;padding:9px 8px;border:0;border-radius:8px;background:none;color:var(--text-primary);font:400 14px 'Inter',sans-serif;cursor:pointer;text-align:left}
.bots-item:hover,.bots-item:focus-visible{background:var(--card2);outline:none}
.bots-item .nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bots-item .op{font-size:11px;color:var(--text-muted)}
.bots-empty{padding:14px 8px;color:var(--text-muted);font-size:13px}
.st-dot{width:8px;height:8px;border-radius:50%;flex:none;background:#c9c9c9}
.st-dot.running{background:var(--success)}
.st-dot.bad{background:#f59e0b}
.page-area{font-size:11px;letter-spacing:.16em;text-transform:uppercase;color:var(--text-muted);font-weight:600;margin-bottom:8px}
#allbots-home{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px;padding:6px 6px 40px}
#allbots-home[hidden]{display:none}
#allbots-home h2{grid-column:1/-1;font:600 28px 'Playfair Display',serif;margin:0 0 2px;color:var(--text-primary)}
#allbots-home .hint{grid-column:1/-1;color:var(--text-secondary);font-size:15px;margin:0 0 10px}
#allbots-home .bots-group{grid-column:1/-1;padding:8px 0 0}
.bot-card{display:flex;flex-direction:column;gap:8px;padding:16px;border:1px solid var(--bdr);border-radius:12px;background:var(--card);cursor:pointer;text-align:left;font:inherit;color:var(--text-primary)}
.bot-card:hover,.bot-card:focus-visible{border-color:var(--accent);outline:none}
.bot-card .top{display:flex;align-items:center;gap:10px;font:600 16px 'Playfair Display',serif}
.bot-card .top .st-dot{margin-left:auto}
.bot-card .sub{font-size:13px;color:var(--text-secondary)}
.bot-card .last{font-size:12px;color:var(--text-muted)}
body[data-home] .shell > :not(.tb):not(.tabbar):not(#allbots-home){display:none !important}
.run-dot{width:8px;height:8px;border-radius:50%;flex:none;display:none}
/* One rule, on the tab as in the menu of all bots: running is green (and
   beats), ended with errors is amber; a run that ended well and has not
   been looked at yet is a green ring. */
.run-dot.running{display:inline-block;background:var(--success);animation:runpulse 1.4s ease-in-out infinite}
.run-dot.done{display:inline-block;background:none;box-shadow:inset 0 0 0 2px var(--success)}
.run-dot.failed{display:inline-block;background:#f59e0b}
@keyframes runpulse{0%,100%{opacity:1}50%{opacity:.3}}
@media (prefers-reduced-motion:reduce){.run-dot.running{animation:none}}
.run-state{font-size:12px;line-height:1.45;padding:9px 12px;border-radius:9px;border:1px solid var(--bdr);margin:0 0 12px;color:var(--text-primary)}
.run-state.running{border-color:#f59e0b}
.run-state.done{border-color:var(--success)}
.run-state.failed{border-color:var(--bad)}
.run-state small{display:block;color:var(--text-muted);font-size:11px;margin-top:2px}
.run-toasts{position:fixed;right:30px;bottom:90px;display:flex;flex-direction:column;gap:8px;z-index:999;max-width:340px}
.run-toast{background:var(--card);border:1px solid var(--success);border-radius:11px;padding:11px 12px 11px 14px;font-size:12px;color:var(--text-primary);box-shadow:0 10px 30px rgba(0,0,0,.45);display:flex;gap:10px;align-items:flex-start}
.run-toast.failed{border-color:var(--bad)}
.run-toast b{display:block}
.run-toast span{color:var(--text-muted)}
.run-toast button{background:none;border:1px solid var(--bdr);color:var(--text-secondary);border-radius:7px;font-size:11px;padding:4px 8px;cursor:pointer;flex:none}
.run-toast button:hover{border-color:var(--accent);color:var(--accent)}
/* toast */
.toast{position:fixed;bottom:30px;right:30px;background:var(--card);border:1px solid var(--bdr);padding:13px 22px;border-radius:11px;font-size:12px;font-weight:500;color:var(--text-primary);opacity:0;transform:translateY(20px);transition:all .3s;pointer-events:none;z-index:1000;box-shadow:0 10px 30px rgba(0,0,0,.5)}
.toast.success,.toast.error{opacity:1;transform:translateY(0)}
.toast.success{border-color:var(--success);box-shadow:0 10px 30px rgba(16,185,129,.3)}
.toast.error{border-color:var(--bad);box-shadow:0 10px 30px rgba(239,68,68,.3)}

/* HCFA Lightbox */
.hcfa-lightbox{position:fixed;inset:0;background:rgba(0,0,0,.92);backdrop-filter:blur(10px);z-index:1100;display:none;flex-direction:column;padding:24px}
.hcfa-lightbox.active{display:flex}
.hcfa-lightbox-header{display:flex;align-items:center;gap:18px;padding-bottom:14px;border-bottom:1px solid var(--bdr);flex-wrap:wrap}
.hcfa-lightbox-header h3{font-size:14px;font-weight:600;color:var(--text-primary)}
.hcfa-tabs{display:flex;gap:8px;flex:1}
.hcfa-tab{background:var(--card);border:1px solid var(--bdr);color:var(--text-secondary);padding:7px 14px;border-radius:8px;font-size:11px;font-weight:600;cursor:pointer;transition:all .15s}
.hcfa-tab:hover{color:var(--text-primary)}
.hcfa-tab.active{background:var(--accent);color:#000;border-color:var(--accent)}
.hcfa-lightbox-close{background:var(--card);border:1px solid var(--bdr);color:var(--text-secondary);width:34px;height:34px;border-radius:8px;cursor:pointer;font-size:14px;transition:all .15s}
.hcfa-lightbox-close:hover{color:var(--bad);border-color:var(--bad)}
.hcfa-lightbox-body{flex:1;overflow:auto;padding:18px;display:flex;align-items:center;justify-content:center}
.hcfa-lightbox-body img{max-width:100%;max-height:100%;object-fit:contain;border-radius:8px;box-shadow:0 0 40px rgba(0,0,0,.6)}
.hcfa-placeholder{text-align:center;color:var(--text-muted);font-size:13px;padding:40px}

/* BS Drawer */
.bs-drawer-overlay{position:fixed;inset:0;background:rgba(0,0,0,.6);backdrop-filter:blur(4px);z-index:1090;opacity:0;pointer-events:none;transition:opacity .2s}
.bs-drawer-overlay.active{opacity:1;pointer-events:auto}
.bs-drawer{position:fixed;top:0;right:0;bottom:0;width:480px;max-width:96vw;background:var(--panel);border-left:1px solid var(--bdr);z-index:1095;transform:translateX(100%);transition:transform .3s ease;display:flex;flex-direction:column;box-shadow:-20px 0 40px rgba(0,0,0,.5)}
.bs-drawer.active{transform:translateX(0)}
.bs-drawer-header{padding:18px 22px;border-bottom:1px solid var(--bdr);display:flex;justify-content:space-between;align-items:center}
.bs-drawer-header h2{font-family:'Playfair Display',serif;font-size:18px;font-weight:600;color:var(--accent)}
.bs-drawer-close{background:var(--card);border:1px solid var(--bdr);color:var(--text-secondary);width:32px;height:32px;border-radius:8px;cursor:pointer;font-size:13px;transition:all .15s}
.bs-drawer-close:hover{color:var(--bad);border-color:var(--bad)}
.bs-drawer-meta{padding:12px 22px;border-bottom:1px solid var(--bdr);font-size:11px;color:var(--text-secondary)}
.bs-drawer-meta strong{color:var(--accent)}
.bs-drawer-body{flex:1;overflow-y:auto;padding:14px 22px}
.bs-claim-card{background:var(--card);border:1px solid var(--bdr);border-radius:10px;padding:12px 14px;margin-bottom:8px;transition:all .15s}
.bs-claim-card:hover{border-color:var(--accent)}

.footer{text-align:center;padding:22px 0 10px;color:var(--text-dim);font-size:10px;border-top:1px solid var(--bdr);margin-top:24px}
.footer a{color:var(--accent)}

@media(max-width:1320px){
  .hero{grid-template-columns:1fr 1fr 1fr}
  .hero .promo{grid-column:1/-1;min-height:auto;flex-direction:row;align-items:center;gap:20px}
  .hero .promo>div:nth-child(2){flex:1}
  .hero .promo-btns{flex-direction:row}
  .main{grid-template-columns:1fr}
  .main > .task-panel{grid-column:1;grid-row:auto}
}
@media(max-width:1080px){
  .pipeline-flow{grid-template-columns:repeat(2,1fr)}
  .hero{grid-template-columns:1fr 1fr}
}
@media(max-width:780px){
  .hero{grid-template-columns:1fr}
  .hero .promo{flex-direction:column}
  .hero-num{font-size:46px}
}
</style>
</head>
<body{% if viewer %} data-viewer="1"{% endif %}>
<div class="app">

  <!-- ═══════════════ MAIN ═══════════════ -->
  <div class="shell">

    <!-- TOPBAR -->
    <div class="tb">
      <div class="tb-l">
        <div class="brand">
          <img src="/static/helixona-logo.png" alt="Helixona">
          <div>
            <div class="brand-t">Helixona<sup style="font-size:8px;color:var(--text-muted)">®</sup></div>
            <div class="brand-s">Billing Agent · v1</div>
          </div>
        </div>
        <span class="tb-title">Billing Agent</span>{% if viewer %}<span class="view-tag">View only</span>{% endif %}
        <button id="stopBtn" class="stop-btn" onclick="stopAgent()">⛔ Stop Agent</button>
        <a id="novnc-link" href="http://54.189.175.233:6080/vnc.html" target="_blank" class="novnc-link">🖥️ noVNC</a>
        <button id="live-toggle" class="novnc-link" onclick="toggleLiveScreen()" title="Watch the active bot's browser here">👁️ Live screen</button>
      </div>
      <div class="tb-r">
        <div class="status-badge"><div class="status-dot"></div>Agent Running · 54.189.175.233</div>
        <span style="font-size:10px;color:var(--text-muted)" id="ts">—</span>
        <button id="theme-btn" class="novnc-link theme-btn" type="button" onclick="toggleTheme()" title="Switch to dark mode" aria-label="Switch between light and dark mode">🌙</button>
        {% if not viewer %}<a id="view-link" href="/view" target="_blank" class="novnc-link" title="The same pages with nothing to press: what the team sees">👁️ View-only page</a>{% endif %}
        <a href="/architecture" target="_blank" class="novnc-link" title="3D map of the bots and the systems each one touches">🗺️ Architecture</a>
        <a href="/audit" class="novnc-link" title="Every submission the bot made, with its documents">🧾 Audit Log</a>
        <a id="usage-pill" class="novnc-link" href="#" hidden onclick="toggleUsage();return false" title="Claude API credits — super admin only">💳 Claude credits · <b id="usage-left" style="color:var(--text-primary)">—</b></a>
        <div class="icbtn" onclick="loadData();loadLogs()" title="Refresh">↻</div>
        <div class="tb-wrap">
          <button class="tb-more" id="tb-more" type="button" aria-label="More" aria-haspopup="true" onclick="togglePop('tb-menu', event)">⋯</button>
          <div class="tb-menu" id="tb-menu" hidden></div>
        </div>
      </div>
    </div>

    <!-- BOT TABS -->
    <div class="tabbar" id="tabbar">
      <button class="tabbar-btn" id="allbots-btn" type="button" aria-haspopup="true" aria-expanded="false" aria-controls="allbots-menu" onclick="toggleAllBots()">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/><rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/></svg>
        <span>All bots</span><span aria-hidden="true">▾</span><span class="tab-badge" id="allbots-count" hidden></span>
      </button>
      <div class="pop" id="allbots-menu" hidden>
        <input type="search" id="allbots-search" placeholder="Search a bot…" aria-label="Search a bot" oninput="renderAllBots()">
        <div id="allbots-list"></div>
      </div>
    <div class="subtabs" id="bot-tabs" role="tablist" aria-label="Open bots">
      <div class="subtab on" data-bot="submissions" onclick="setActiveBot('submissions')">📋 Intake · Blue Shield Submissions</div>
      <div class="subtab" data-bot="resubmissions" onclick="setActiveBot('resubmissions')">🩺 Follow-up · Blue Shield Resubmissions</div>
      <div class="subtab" data-bot="eob" onclick="setActiveBot('eob')">🧾 Remittance · Checks</div>
      <div class="subtab" data-bot="denials" onclick="setActiveBot('denials')">🚫 Denials · Claim denials</div>
      <div class="subtab" data-bot="priority" onclick="setActiveBot('priority')">🎯 Priority · Claim prioritization</div>
      <div class="subtab" data-bot="reminders" onclick="setActiveBot('reminders')">💌 Reminders · Checks sent to patients</div>
      <div class="subtab" data-bot="posting" onclick="setActiveBot('posting')">💵 Posting · EOB to eCW (B10)</div>
      <div class="subtab" data-bot="encounters" onclick="setActiveBot('encounters')">🗂️ Encounters · Encounter to claim (B00)</div>
      <div class="subtab" data-bot="claimlogs" onclick="setActiveBot('claimlogs')">📮 Submission · Submission monitor (B02)</div>
      <div class="subtab" data-bot="surveillance" onclick="setActiveBot('surveillance')">🛰️ Surveillance · Open claim surveillance (B04)</div>
      <div class="subtab" data-bot="payerstatus" onclick="setActiveBot('payerstatus')">🏦 Payer Status · Payer status inquiry (B06)</div>
      <div class="subtab" data-bot="reimbursement" onclick="setActiveBot('reimbursement')">⚖️ Reimbursement · Expected reimbursement and variance (B09)</div>
    </div>
      <button class="tabbar-btn sq" id="tab-add" type="button" aria-label="Open a bot" title="Open a bot" onclick="toggleAllBots()">+</button>
      <button class="tabbar-btn sq" id="tab-more" type="button" aria-haspopup="true" aria-expanded="false" aria-label="More open tabs" title="More open tabs" onclick="toggleTabMore()" hidden>⋯</button>
      <div class="pop end" id="tab-more-menu" hidden></div>
    </div>
    <div id="allbots-home" hidden></div>

    <div class="page-head" id="page-head">
      <div>
        <div class="page-area" id="page-area"></div>
        <h1 id="page-title">Billing Agent</h1>
        <div class="page-sub" id="page-sub"></div>
        <div id="run-state-top" class="run-state" hidden></div>
      </div>
      <div class="page-actions" id="page-actions"></div>
    </div>
    <div class="kpis" id="rem-kpis" hidden></div>

    <!-- HERO KPI: Submission progress (Bot 1 — Submissions) -->
    <div class="hero-kpi" id="hero-submissions">
      <div class="hero-kpi-top">
        <div class="hero-kpi-headline">
          <span class="hero-num" id="hero-submitted">—</span>
          <span class="hero-denom"><span id="hero-num-label" hidden></span><span id="hero-of"> of <span id="hero-total">—</span> <span id="hero-denom-label">claims submitted</span></span></span>
        </div>
        <div class="hero-kpi-pct"><strong id="hero-pct">—</strong> <span id="hero-pct-label">complete</span> · <span id="hero-remaining">—</span> <span id="hero-remaining-label">remaining</span>
          <div id="hero-archived" class="hero-archived" hidden></div></div>
      </div>
      <div class="date-filter" id="date-filter">
        <label for="df-from">Dates</label>
        <select id="df-field" onchange="onDateFilterChange()">
          <option value="dos">Service date</option>
          <option value="sent">Sent date</option>
        </select>
        <input type="date" id="df-from" onchange="onDateFilterChange()">
        <span style="color:var(--text-dim)">→</span>
        <input type="date" id="df-to" onchange="onDateFilterChange()">
        <button class="df-clear" onclick="clearDateFilter()">✕ Clear</button>
        <span class="df-hint" id="df-hint"></span>
      </div>
      <div class="hero-progress"><div class="hero-progress-fill" id="hero-progress-fill"></div></div>
    </div>


    <!-- LIVE SCREEN — the active bot's noVNC display, embedded -->
    <div class="live-screen" id="live-screen" hidden>
      <div class="live-screen-bar">
        <span id="live-screen-title">🖥️ Live screen</span>
        <a id="live-screen-open" href="#" target="_blank">open in a new tab ↗</a>
        <button class="btn" onclick="toggleLiveScreen()">✕ Hide</button>
      </div>
      <iframe id="live-screen-frame" title="Bot screen (noVNC)"></iframe>
    </div>

    <!-- CLAUDE CREDITS — the super admin's meter; filled by loadUsage() when /api/usage answers -->
    <div class="live-screen" id="usage-panel" hidden>
      <div class="live-screen-bar">
        <span>💳 Claude credits · what the bots spend on the Anthropic API</span>
        <span id="usage-who" style="font-size:11px;color:var(--text-muted)"></span>
        <button class="btn" onclick="toggleUsage()" style="margin-left:auto">✕ Hide</button>
      </div>
      <div style="padding:14px 16px">
        <div id="usage-tiles" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:14px"></div>
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px;font-size:12px">
          <span>Balance the Anthropic console shows today: $</span>
          <input id="usage-balance" type="number" step="0.01" min="0" placeholder="e.g. 250.00" style="width:120px;padding:7px 9px;border-radius:8px;border:1px solid var(--bdr);background:var(--bg2);color:var(--text-primary)">
          <button class="btn" onclick="saveCredits()" style="border:1px solid var(--bdr)">Save</button>
          <span id="usage-note" style="color:var(--text-muted)">The meter counts from that moment; remaining = balance − spend since. Prices are the list rates per model.</span>
        </div>
        <div id="usage-days" style="font-size:12px"></div>
      </div>
    </div>

    <!-- MAIN: claims + admin rail -->
    <div class="main">

      <!-- DENIALS — eCW's denied claims, the payer's reason codes, the SOP's action -->
      <div class="claims-section" id="denials-section" hidden>
        <div class="section-title">
          🚫 Denied claims
          <span id="denials-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/api/denials.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadDenials()">↻ Refresh</button>
        </div>
        <div id="denials-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="denials-tiles"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Claim</th><th>Patient · DOS</th><th>Payer</th><th>Codes billed</th><th class="num">Charges · Balance</th><th>eCW status</th><th>Denial reason</th><th>SOP action</th>
              </tr>
            </thead>
            <tbody id="denials-body"><tr><td colspan="8" class="empty-state">No review yet. Use <strong>▶ Run → Review denied claims in eCW</strong> on the right. The bot lists the claims eCW shows as denied, reads the reason codes on each, and looks the answer up in the SOP cheat sheet.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- REMINDERS — Blue Shield checks mailed to the patient -->
      <div class="claims-section" id="reminders-section" hidden>
        <div class="section-title">Checks to review
          <span id="reminders-meta" style="font:500 12px 'Inter',sans-serif;color:var(--text-muted);margin-left:12px"></span>
        </div>
        <div id="reminders-run" hidden></div>
        <div class="rem-bar">
          <button class="pill" type="button" data-f="to remind" onclick="setRemindersFilter('to remind')">Due now</button>
          <button class="pill" type="button" data-f="in the mail" onclick="setRemindersFilter('in the mail')">In the mail</button>
          <button class="pill" type="button" data-f="open" onclick="setRemindersFilter('open')">All</button>
          <span class="grow"></span>
          <div class="ctl">
            <button class="box" id="rem-more" type="button" aria-haspopup="true" onclick="togglePop('rem-pop', event)"><span id="rem-more-label">More filters</span> <span aria-hidden="true">⌄</span></button>
            <div class="pop" id="rem-pop" hidden>
              <h4>Dates</h4>
              <div id="rem-dates"></div>
              <div style="display:flex;gap:8px;flex-wrap:wrap">
                <button class="tbl-chip" type="button" onclick="setReminderDates(7)">Checks of the last 7 days</button>
                <button class="tbl-chip" type="button" onclick="setReminderDates(30)">Last 30 days</button>
                <button class="tbl-chip" type="button" onclick="clearDateFilter()">All dates</button>
              </div>
              <h4>Status</h4>
              <div class="chk-tiles" id="reminders-tiles"></div>
            </div>
          </div>
          <label class="box" style="cursor:text"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>
            <input type="search" id="reminders-search" placeholder="Search check # or patient…" oninput="renderReminders()" aria-label="Search the checks"></label>
          <div class="ctl">
            <button class="plain" type="button" aria-haspopup="true" onclick="togglePop('rem-export', event)">Export</button>
            <div class="pop" id="rem-export" hidden style="min-width:250px;gap:2px;padding:6px">
              <a href="/api/reminders/review.xlsx" title="What would be sent and to whom, with each message — for review before sending">⬇ Review list (Excel)</a>
              <a href="/api/reminders.csv">⬇ CSV</a>
            </div>
          </div>
          <button class="plain" type="button" onclick="loadReminders()" title="Refresh" aria-label="Refresh"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 5v5h-5"/><path d="M19 13a7 7 0 1 1-1.7-6.6L20 10"/></svg></button>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr id="reminders-head">
                <th>Check #</th><th>Patient</th><th class="num">Amount</th><th>Status</th><th>Draft</th><th></th>
              </tr>
            </thead>
            <tbody id="reminders-body"><tr><td colspan="8" class="empty-state">Nothing yet. Use <strong>Test on 1 check</strong> first. The bot finds the Blue Shield checks made out to the patient, reads the patient in eCW and writes the reminder as a draft. Nothing is sent until you run <strong>Send the reminders</strong>.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Draft only · Nothing is sent <strong>automatically</strong> <span id="reminders-count" style="font-style:normal;margin-left:10px"></span></div>
      </div>

      <!-- REIMBURSEMENT (B09) — the payer's finalized claim against three rules -->
      <div class="claims-section" id="reimbursement-section" hidden>
        <div class="section-title">
          ⚖️ Should fight or no fight
          <span id="reimbursement-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" id="reimbursement-csv" href="/api/reimbursement.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadReimbursement(true)">↻ Refresh</button>
        </div>
        <div id="reimbursement-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="reimbursement-tiles"></div>
        <div class="tbl-tools" style="margin:0 6px 10px">
          <input type="search" id="reimbursement-search" placeholder="Search claim #, payer claim, flag, code or result…" oninput="renderReimbursement()" aria-label="Search the checks">
          <span class="tbl-count" id="reimbursement-count" style="margin-left:4px"></span>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead><tr id="reimbursement-head"></tr></thead>
            <tbody id="reimbursement-body"><tr><td colspan="8" class="empty-state">Nothing checked yet. Use <strong>Run &amp; log → B09 · Check these claims</strong> with claims the Payer Status tab has already looked up. Nothing is read from the portal or eCW.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Read-only · The bot <strong>flags</strong>, people fight · <strong>"Should fight" and "No fight" only record a person's decision</strong> — nothing is written in eCW or in the portal · Amounts and codes; no patient data</div>
      </div>

      <!-- PAYER STATUS (B06) — what the payer's portal says, and a proposal a person decides on -->
      <div class="claims-section" id="payerstatus-section" hidden>
        <div class="section-title">
          🏦 Payer status and proposals
          <span id="payerstatus-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" id="payerstatus-csv" href="/api/payerstatus.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadPayerStatus(true)">↻ Refresh</button>
        </div>
        <div id="payerstatus-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="payerstatus-tiles"></div>
        <div class="tbl-tools" style="margin:0 6px 10px">
          <input type="search" id="payerstatus-search" placeholder="Search claim #, payer claim, status, CPT or reason…" oninput="renderPayerStatus()" aria-label="Search the reviews">
          <span class="tbl-count" id="payerstatus-count" style="margin-left:4px"></span>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead><tr id="payerstatus-head"></tr></thead>
            <tbody id="payerstatus-body"><tr><td colspan="7" class="empty-state">Nothing looked up yet. Use <strong>Run &amp; log → B06 · Read only these claims</strong> with a few claim numbers first. The bot asks Blue Shield's portal about each claim; nothing is changed there, and eCW is not opened.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Read-only · The bot <strong>proposes</strong>, a person decides · <strong>Approve only records the decision — nothing is written in eCW</strong> · Amounts and the payer's own words; no patient data</div>
      </div>

      <!-- SURVEILLANCE (B04) — open claims nobody followed up, or not in time -->
      <div class="claims-section" id="surveillance-section" hidden>
        <div class="section-title">
          🛰️ Open claims that need someone
          <span id="surveillance-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" id="surveillance-csv" href="/api/surveillance.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadSurveillance(true)">↻ Refresh</button>
        </div>
        <div id="surveillance-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="surveillance-tiles"></div>
        <div class="tbl-tools" style="margin:0 6px 10px">
          <input type="search" id="surveillance-search" placeholder="Search claim #, patient, payer, status or owner…" oninput="renderSurveillance()" aria-label="Search the claims">
          <span class="tbl-count" id="surveillance-count" style="margin-left:4px"></span>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead><tr id="surveillance-head"></tr></thead>
            <tbody id="surveillance-body"><tr><td colspan="13" class="empty-state">Nothing read yet. Use <strong>Run &amp; log → B04 · Read only these claims</strong> with a few claim numbers first. The bot opens each claim in eCW and reads its notes and its logs; nothing is changed.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Read-only · An alert is an open claim with <strong>no follow-up note at all</strong>, or with no note and no status change for longer than its status allows · The person decides what to do</div>
      </div>

      <!-- SUBMISSION (B02) — days in status against the TAT -->
      <div class="claims-section" id="submission-section" hidden>
        <div class="section-title">
          📮 Claims by time in their status
          <span id="submission-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/api/submission.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadSubmission(true)">↻ Refresh</button>
        </div>
        <div id="submission-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="submission-tiles"></div>
        <div class="tbl-tools" style="margin:0 6px 10px">
          <input type="search" id="submission-search" placeholder="Search claim #, patient, payer or status…" oninput="renderSubmission()" aria-label="Search the claims">
          <span class="tbl-count" id="submission-count" style="margin-left:4px"></span>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead><tr id="submission-head"></tr></thead>
            <tbody id="submission-body"><tr><td colspan="12" class="empty-state">Nothing read yet. Use <strong>Run &amp; log → B02 · Read only these claims</strong> with a few claim numbers first. The bot opens each claim's Billing Logs in eCW and reads them; nothing is changed.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Read-only · Days are counted from the claim's latest status change · A status that is not in the TAT table shows <strong>no TAT</strong></div>
      </div>

      <!-- ENCOUNTERS (B00) — locked notes that have no claim yet -->
      <div class="claims-section" id="encounters-section" hidden>
        <div class="section-title">
          🗂️ Encounters waiting for a claim
          <span id="encounters-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/api/encounters.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadEncounters()">↻ Refresh</button>
        </div>
        <div id="encounters-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="encounters-tiles"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr><th>Service date</th><th>Patient</th><th>Provider</th><th>Resource</th><th>Primary insurance</th></tr>
            </thead>
            <tbody id="encounters-body"><tr><td colspan="5" class="empty-state">Nothing read yet. Use <strong>List the locked encounters</strong>: the bot opens eCW → Billing → Encounters with <strong>Progress Notes Locked</strong> and lists every encounter that has no claim yet. Nothing is written in eCW.</td></tr></tbody>
          </table>
        </div>
        <div class="section-title" style="margin-top:14px">Claims created by this bot</div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr><th>When</th><th class="num">Encounters</th><th class="num">Still listed</th><th>Claims IPE window</th><th>Submitted</th></tr>
            </thead>
            <tbody id="encounters-history"><tr><td colspan="5" class="empty-state">No claim has been created by this bot yet.</td></tr></tbody>
          </table>
        </div>
        <div class="foot-note">Locked notes only · Claims are created, <strong>never submitted</strong>: coding is checked first</div>
      </div>

      <!-- PRIORITY — open claims by aging, overdue first -->
      <div class="claims-section" id="priority-section" hidden>
        <div class="section-title">
          🎯 Open claims by priority
          <span id="priority-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/api/priority.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadPriority()">↻ Refresh</button>
        </div>
        <div id="priority-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="priority-tiles"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Priority</th><th>Claim</th><th>Patient · DOS</th><th>Payer</th><th>eCW status</th><th class="num">Balance</th><th>Days · reference date</th><th>SLA</th>
              </tr>
            </thead>
            <tbody id="priority-body"><tr><td colspan="8" class="empty-state">No prioritization yet. Use <strong>▶ Run → Test on 1 claim</strong> first, then <strong>Prioritize all open claims</strong>. The bot lists every claim with a balance, dates each one by its Billing Logs or follow-up notes, and sorts P1 → P4 with the overdue first.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- CHEQUES (Remittance) — posted / unposted / not in eCW / no copy -->
      <div class="claims-section" id="checks-section" hidden>
        <div class="section-title">
          ✅ Checks
          <span id="checks-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/checks" target="_blank" style="margin-left:auto" title="The same checks on one page for the billing team">↗ Team page</a>
          <a class="btn" href="/api/checks.csv">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadChecks()">↻ Refresh</button>
        </div>
        <div id="checks-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="checks-tiles"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Check #</th><th>Copy in SharePoint</th><th class="num">Amount</th><th>Blue Shield</th><th>eCW</th><th>Verdict</th><th>What to do</th>
              </tr>
            </thead>
            <tbody id="checks-body"><tr><td colspan="7" class="empty-state">No reconciliation yet. Use <strong>▶ Run → Reconcile all checks</strong> (or <strong>Test one check</strong>) on the right. If the log stops at Blue Shield’s 2-step, type the e-mailed code in the <strong>Blue Shield code</strong> box.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- POSTING QUEUE (Posting bot, B10) — which payments are ready to be entered in eCW -->
      <div class="claims-section" id="post-section" hidden>
        <div class="section-title">
          📥 Payments to enter in eCW
          <span id="post-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <a class="btn" href="/api/post-queue.csv" style="margin-left:auto">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadPostQueue()">↻ Refresh</button>
        </div>
        <div class="chk-tiles" id="post-tiles"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Stage</th><th>Check</th><th>Payer · patient</th><th class="num">Amount</th><th>Tracker</th><th>EOB</th><th>Why · last attempt</th>
              </tr>
            </thead>
            <tbody id="post-body"><tr><td colspan="7" class="empty-state">Nothing yet. Run <strong>▶ Run → Daily run</strong>: it downloads the EOBs from Blue Shield, reads Karina's tracker and lists here what is ready to enter in eCW. A payment is ready when its check number is in the tracker (deposited) and its EOB is saved.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- BANK (Posting bot, B10) — the bank statement against the checks, the 835s and eCW -->
      <div class="claims-section" id="bank-section" hidden>
        <div class="section-title">
          🏦 Bank reconciliation
          <span id="bank-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <input type="file" id="bank-file" accept=".csv,.xlsx,.xlsm,.txt" style="margin-left:auto;font-size:11px;max-width:210px">
          <button class="btn" onclick="uploadBank()">⬆ Upload statement</button>
          <a class="btn" href="/api/bank.csv">⬇ CSV</a>
          <button class="btn btn-refresh" onclick="loadBank()">↻ Refresh</button>
        </div>
        <div id="bank-run" style="font-size:12px;color:var(--text-muted);margin:8px 14px 0;line-height:1.7"></div>
        <div class="chk-tiles" id="bank-tiles"></div>
        <div id="bank-missing" style="margin:0 14px"></div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Date</th><th>Bank line</th><th class="num">Amount</th><th>Status</th><th>What it is</th><th class="num">Variance</th><th>Review</th>
              </tr>
            </thead>
            <tbody id="bank-body"><tr><td colspan="7" class="empty-state">No bank statement yet. Export the account's transactions from the bank as CSV or Excel and use <strong>⬆ Upload statement</strong>. Each credit is matched to the checks and EFTs the Checks table already knows, and to what eCW has posted. Nothing is written to the bank or to eCW.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- SHAREPOINT FOLDERS (Remittance) — what was collected from each folder, to check the reading -->
      <div class="claims-section" id="folders-section" hidden>
        <div class="section-title" style="cursor:pointer" onclick="toggleFolders()" title="What the bot read in each SharePoint folder — to check it is reading the right files">
          📁 SharePoint folders, as the bot read them
          <span id="folders-meta" style="font-size:11px;color:var(--text-muted);margin-left:8px;font-weight:500"></span>
          <button class="btn" id="folders-toggle" style="margin-left:auto" onclick="event.stopPropagation();toggleFolders()">Show</button>
        </div>
        <div id="folders-body" hidden>
          <div style="display:flex;gap:8px;align-items:center;padding:10px 14px 0">
            <input id="folders-search" class="claims-search" autocomplete="off" placeholder="Find a check # or file…" style="max-width:260px" oninput="renderFolders()">
            <button class="btn" onclick="foldersOpenAll(true)">Expand all</button>
            <button class="btn" onclick="foldersOpenAll(false)">Collapse</button>
            <button class="btn btn-refresh" onclick="loadFolders()">↻ Refresh</button>
          </div>
          <div class="ftree" id="folders-tree" style="padding:8px 14px 14px"><div class="empty-state">No folder has been read yet.</div></div>
        </div>
      </div>

      <!-- CLAIMS TABLE -->
      <div class="claims-section" id="claims-section-submissions">
        <div class="section-title">
          📋 Claims<span id="claims-payer-title" style="font-weight:500;color:var(--text-muted);margin-left:8px;font-size:12px;"></span>
          <span id="claims-type-counts" style="font-weight:500;margin-left:12px;font-size:11px;"></span>
          <input id="claims-search" class="claims-search" autocomplete="off"
                 placeholder="Search: patient, claim #, BS ref, DOS, subscriber…"
                 oninput="onClaimsSearch()">
          <button class="btn btn-refresh" onclick="loadData()">↻ Refresh</button>
          <span id="claims-eta" style="font-size:11px;color:var(--info);font-weight:600;margin-left:auto;display:none">⏱ </span>
          <span id="claims-meta" style="font-size:11px;color:var(--text-muted);margin-left:14px"></span>
        </div>
        <div class="claims-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Claim #</th><th>Patient</th><th>DOS</th><th class="col-payer">Payer</th><th class="num">Charges</th>
                <th>Documents</th><th>Submission</th><th>Stage</th>
              </tr>
            </thead>
            <tbody id="claims-body"><tr><td colspan="8" class="empty-state">No claims yet. Use <strong>▶ Run → Get documentation from eCW</strong> on the right.</td></tr></tbody>
          </table>
        </div>
      </div>


      <!-- RIGHT RAIL -->
      <div class="task-panel">

        <!-- RUN: one card per thing the bot can do, in plain words -->
        <div class="task-card" id="send-task-card">
          <div class="rail-head"><span>Run &amp; log</span><button class="btn" type="button" onclick="toggleRail(false)">Close</button></div>
          <h3>▶ Run</h3>
          <div id="run-state" class="run-state" hidden></div>
          <div id="actions"></div>
          <div class="mfa-box" id="mfa-box">
            <label for="mfa-code">🔐 Blue Shield code <span style="font-weight:400;color:var(--text-muted)">— only when the log says the bot is waiting at Blue Shield's 2-step</span></label>
            <div style="display:flex;gap:8px;align-items:center">
              <input id="mfa-code" inputmode="numeric" maxlength="8" placeholder="6 digits" autocomplete="one-time-code"
                     onkeydown="if(event.key==='Enter'){event.preventDefault();sendMfaCode();}">
              <button class="btn" type="button" onclick="sendMfaCode()">Send code</button>
              <span id="mfa-status" style="font-size:11px;color:var(--text-muted)"></span>
            </div>
          </div>
          <details class="advanced" id="advanced">
            <summary>Advanced · raw task, delete data</summary>
            <label>Task Type</label>
            <select id="task-type" onchange="updateTaskTemplate()">
              <optgroup label="🛡️ Blue Shield Claims Bot" data-bot="submissions resubmissions">
                <option value="bs_missing_docs" data-bot="submissions resubmissions">📋 ECW Obtain Claims Documentation</option>
                <option value="blueshield_submissions" data-bot="submissions resubmissions">📤 Blue Shield Submissions</option>
                <option value="ecw_status_update" data-bot="submissions resubmissions">📝 ECW Status Update</option>
              </optgroup>
              <optgroup label="🚫 Denials" data-bot="denials">
                <option value="claim_denials" data-bot="denials">🚫 Review denied claims: eCW reasons + SOP action</option>
              </optgroup>
              <optgroup label="🎯 Priority" data-bot="priority">
                <option value="submission_probe" data-bot="priority">🔎 B02 probe: Claims and Billing Logs on a few claims (reads only)</option>
                <option value="claim_priority" data-bot="priority">🎯 Prioritize open claims: aging P1–P4, overdue by SLA</option>
              </optgroup>
              <optgroup label="💌 Reminders" data-bot="reminders">
                <option value="patient_check_reminders" data-bot="reminders">💌 Checks sent to patients: find them, draft or send the reminder</option>
              </optgroup>
              <optgroup label="🧾 Remittance · EOB Bot" data-bot="eob">
                <option value="check_reconcile" data-bot="eob">✅ Reconcile checks: copies · Blue Shield · eCW</option>
                <option value="check_test_one" data-bot="eob">🧪 Test of 1: one Blue Shield check vs SharePoint vs eCW</option>
              </optgroup>
              <optgroup label="⚖️ Reimbursement · B09" data-bot="reimbursement">
                <option value="reimbursement_review" data-bot="reimbursement">⚖️ Check claims against the reimbursement rules (no portal, reads only)</option>
                <option value="b10_probe_era" data-bot="reimbursement">🔎 B10 probe · ERA: the unposted 835s in eCW, by payer and age (reads only)</option>
                <option value="b10_probe_uhc" data-bot="reimbursement">🔎 B10 probe · UHC: the portal's sign-in and Search PRA (reads only)</option>
              </optgroup>
              <optgroup label="🏦 Payer Status · B06" data-bot="payerstatus">
                <option value="payer_status_review" data-bot="payerstatus">🏦 Look up claims in Blue Shield's portal and propose (reads only)</option>
                <option value="reimbursement_check" data-bot="payerstatus">🔎 B09 check: the reimbursement rules on what the B06 stored (no portal, reads only)</option>
              </optgroup>
              <optgroup label="🛰️ Surveillance · B04" data-bot="surveillance">
                <option value="claim_logs_sync" data-bot="surveillance">🛰️ Read claims: header, follow-up notes and Billing Logs (reads only)</option>
              </optgroup>
              <optgroup label="📮 Submission · B02" data-bot="claimlogs">
                <option value="payer_status_probe" data-bot="claimlogs">🔎 B06 probe: Blue Shield claim status for a few claims (reads only)</option>
                <option value="surveillance_probe" data-bot="claimlogs">🔎 B04 probe: claim header and Follow Up Logs on a few claims (reads only)</option>
                <option value="claim_logs_sync" data-bot="claimlogs">📮 Read claims and their Billing Logs (reads only)</option>
              </optgroup>
              <optgroup label="🗂️ Encounters · B00" data-bot="encounters">
                <option value="encounter_claims" data-bot="encounters">🗂️ Locked encounters without a claim (lists; creates only with create:true)</option>
              </optgroup>
              <optgroup label="💵 Posting · B10" data-bot="posting">
                <option value="b10_daily" data-bot="posting">📥 Daily run: save the EOBs, read the tracker, list what is ready</option>
                <option value="eob_post" data-bot="posting">💵 Enter the ready payments in eCW (dry run unless post:true)</option>
              </optgroup>
            </select>

            <div id="task-steps" class="task-steps"></div>

            <div style="margin:10px 0;padding:10px 12px;background:rgba(205,180,134,0.06);border:1px solid rgba(205,180,134,0.18);border-radius:8px">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
                <span style="color:var(--accent);font-weight:600;font-size:11px">🧪 Only these claims</span>
                <span style="color:var(--text-muted);font-size:10px">(empty = all · several: 239, 240, 241)</span>
              </div>
              <input type="text" id="test-claim-id" placeholder="e.g. 239 or 239, 240, 241" style="margin-bottom:0">
            </div>

            <label>Task Payload (JSON)</label>
            <textarea id="task-payload"></textarea>
            <button class="btn btn-primary" onclick="sendTask()">🚀 Send to SQS</button>
            <button class="btn" style="background:rgba(239,68,68,.1);color:var(--bad);border:1px solid rgba(239,68,68,.3);margin-top:8px;width:100%;padding:10px;border-radius:8px;font-weight:600;font-size:11.5px;cursor:pointer" onclick="deleteAllClaims()">🗑️ Delete All Claims &amp; Start Over</button>
          </details>
        </div>

        <!-- LIVE LOGS -->
        <div class="logs-panel">
          <div class="logs-header">
            <h3>🔴 Live Agent Logs</h3>
            <button class="btn" onclick="clearLogs('cleared by you')" title="Clear the panel; the journal on the server keeps everything">🗑 Clear</button>
            <button class="btn btn-refresh" onclick="loadLogs()">↻</button>
          </div>
          <div class="logs-body" id="logs-body">
            <div class="log-line info">Loading logs...</div>
          </div>
        </div>

        <!-- OPEN TASKS -->
        <div class="task-card" id="tasks-card">
          <h3>🚨 Open Tasks</h3>
          <div id="tasks-list">
            <div class="empty-state" style="padding:18px">No open tasks</div>
          </div>
        </div>

      </div>
    </div>

    <div class="footer">Helixona Billing Agent · v1 · <a href="https://helixona.com" target="_blank">helixona.com</a> · Auto-refresh 10s · <span title="The code this dashboard is running. If a change you expect is missing, this tells you whether the deploy landed.">{{ deployed }}</span></div>

  </div>
</div>

<div class="draft-back" id="draft-back" hidden onclick="if(event.target===this)this.hidden=true">
  <div class="draft-box" role="dialog" aria-modal="true" aria-labelledby="draft-title">
    <div class="draft-head"><div style="flex:1"><b id="draft-title"></b><span id="draft-sub"></span></div>
      <button class="btn" type="button" onclick="document.getElementById('draft-back').hidden=true">Close</button></div>
    <div class="draft-body" id="draft-body"></div>
  </div>
</div>
<div class="rail-back" id="rail-back" hidden onclick="toggleRail(false)"></div>
<div class="toast" id="toast"></div>
<div class="run-toasts" id="run-toasts" aria-live="polite"></div>

<!-- HCFA Lightbox Viewer -->
<div class="hcfa-lightbox" id="hcfa-lightbox">
  <div class="hcfa-lightbox-header">
    <h3 id="hcfa-lightbox-title">HCFA Form</h3>
    <div class="hcfa-tabs" id="hcfa-tabs"></div>
    <button class="hcfa-lightbox-close" onclick="closeHCFAViewer()">✕</button>
  </div>
  <div class="hcfa-lightbox-body" id="hcfa-lightbox-body">
    <div class="hcfa-placeholder">Loading...</div>
  </div>
</div>

<!-- BS Claims Drawer -->
<div class="bs-drawer-overlay" id="bs-overlay" onclick="closeBSDrawer()"></div>
<div class="bs-drawer" id="bs-drawer">
  <div class="bs-drawer-header">
    <h2 id="bs-drawer-title">Claims</h2>
    <button class="bs-drawer-close" onclick="closeBSDrawer()">✕</button>
  </div>
  <div class="bs-drawer-meta" id="bs-drawer-meta">
    <span>Loading...</span>
  </div>
  <div class="bs-drawer-body" id="bs-drawer-body">
    <div class="empty-state">No claims data yet.</div>
  </div>
</div>

<script>
// The PIN: any answer of 401 from this dashboard's own API means the PIN is
// missing or ran out. Go back to the door rather than sit there empty
// (2026-11-25: a page open from before the PIN showed "Nothing yet").
(function () {
    const real = window.fetch.bind(window);
    window.fetch = async function (input, init) {
        const res = await real(input, init);
        try {
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            if (res.status === 401 && url.indexOf('/api/') !== -1 && !window._goingToPin) {
                window._goingToPin = true;
                location.href = '/pin?next=' + encodeURIComponent(location.pathname);
            }
        } catch (e) {}
        return res;
    };
})();

// ═══════════════ Augmentations on top of the original dashboard JS ═══════════════
// Wraps loadData to also render hero cards, sidebar list,
// nav counts and refreshed timestamp.
window.scrollToEl = function(sel){
  const el = document.querySelector(sel);
  if(el) el.scrollIntoView({behavior:'smooth',block:'start'});
};

(function(){
  const $ = id => document.getElementById(id);
  const getState = c => parseInt(c.state || c.current_state || 0);
  function getStages(){
    try { return PIPELINE_STAGES; } catch(e){ return {}; }
  }
  function stageKeyFor(s){
    for(const [k,v] of Object.entries(getStages()))
      if(v.states && v.states.includes(s)) return k;
    return 'documentation';
  }

  function areaSpark(values,color){
    const w=320,h=70,n=values.length||7;
    const mx=Math.max(...values,1), mn=Math.min(...values,0);
    const rng=mx-mn||1;
    const pts=values.map((v,i)=>{
      const x=(i/(n-1))*w;
      const y=h-((v-mn)/rng)*(h-16)-8;
      return [x,y];
    });
    const path=pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+','+p[1].toFixed(1)).join(' ');
    const area=path+` L${w},${h} L0,${h} Z`;
    const last=pts[pts.length-1];
    const gid='gs'+Math.random().toString(36).slice(2,8);
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" style="width:100%;height:100%">
      <defs><linearGradient id="${gid}" x1="0" x2="0" y1="0" y2="1">
        <stop offset="0%" stop-color="${color}" stop-opacity=".35"/>
        <stop offset="100%" stop-color="${color}" stop-opacity="0"/>
      </linearGradient></defs>
      <path d="${area}" fill="url(#${gid})"/>
      <path d="${path}" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="filter:drop-shadow(0 0 4px ${color})"/>
      <circle cx="${last[0]}" cy="${last[1]}" r="3" fill="${color}" style="filter:drop-shadow(0 0 6px ${color})"/>
    </svg>`;
  }

  function renderHeroCards(claims){
    const stages = getStages() || {};
    const order = ['submitted','documentation','ready'];
    const iconBg = {
      submitted:'rgba(16,185,129,.15)',
      documentation:'rgba(205,180,134,.15)',
      ready:'rgba(232,213,176,.15)'
    };
    const icons = {submitted:'✅', documentation:'📄', ready:'🚀'};
    const wrap = $('hero-cards');
    if(!wrap) return;
    const t = claims.length;
    wrap.innerHTML = order.map(k=>{
      const st = stages[k];
      if(!st) return '';
      const n = claims.filter(c=>st.states.includes(getState(c))).length;
      const pct = t ? Math.round(n/t*100) : 0;
      const base = Math.max(1, Math.round(n*.6));
      const series = [base, base+1, base-1, base+2, base, base+1, n];
      const up = n >= base;
      const colors = {submitted:'#10b981', documentation:'#CDB486', ready:'#E8D5B0', revision:'#ef4444'};
      const c = colors[k] || '#CDB486';
      return `
        <div class="bigcard">
          <div class="bc-top">
            <div class="bc-id">
              <div class="bc-icon" style="background:${iconBg[k]};color:${c}">${icons[k]||'•'}</div>
              <div class="bc-meta"><div class="bc-tag">${k==='submitted'?'In Blue Shield':k==='ready'?'Docs complete':'Gathering docs'}</div><div class="bc-name">${st.label}</div></div>
            </div>
            <div class="bc-arrow">↗</div>
          </div>
          <div class="bc-lbl">Claim Count</div>
          <div class="bc-num" style="color:${c}">${n}<span class="pct">/${t||0}</span></div>
          <div class="bc-delta ${up?'':'dn'}"><span>${up?'▲':'▼'}</span>${pct}%</div>
          <div class="bc-spark">${areaSpark(series,c)}</div>
        </div>`;
    }).join('');
  }

  function renderSidebar(claims){
    const stages = getStages() || {};
    const colors = {submitted:'#10b981', documentation:'#CDB486', ready:'#E8D5B0', revision:'#ef4444'};
    const list = $('sb-list');
    if($('sb-cnt')) $('sb-cnt').textContent = claims.length;
    if($('nv-cl'))  $('nv-cl').textContent  = claims.length;
    if($('nv-pipe'))$('nv-pipe').textContent = Object.values(stages).reduce((a,st)=>a+claims.filter(c=>st.states.includes(getState(c))).length,0);
    if($('top-cnt'))$('top-cnt').textContent = (claims.length||0)+' Active';
    if(!list) return;
    if(!claims.length){
      list.innerHTML = '<div class="empty-state" style="padding:14px;font-size:10px">No claims</div>';
      return;
    }
    const sorted = [...claims].sort((a,b)=>getState(b)-getState(a)).slice(0,6);
    list.innerHTML = sorted.map(c=>{
      const sk = stageKeyFor(getState(c));
      const stg = stages[sk];
      const c0 = colors[sk] || '#CDB486';
      const initial = (c.patient_name || '?').charAt(0).toUpperCase();
      return `<div class="sb-item" title="${c.claim_id||''}">
        <div class="sb-ico" style="background:${c0}22;color:${c0}">${initial}</div>
        <div class="sb-info">
          <div class="sb-l">${(stg&&stg.label)||sk}</div>
          <div class="sb-n">${c.charges || c.claim_id || '—'}</div>
        </div>
      </div>`;
    }).join('');
  }

  function updateTs(){
    if($('ts')) $('ts').textContent = 'Updated ' + new Date().toLocaleTimeString();
  }

  // Monkey-patch loadData once it exists.
  function install(){
    if(typeof window.loadData !== 'function'){ return setTimeout(install, 60); }
    const _origLoad = window.loadData;
    window.loadData = async function(){
      const r = await _origLoad.apply(this, arguments);
      try{
        const res = await fetch('/api/claims');
        const d = await res.json();
        const claims = d.claims || [];
        renderHeroCards(claims);
        renderSidebar(claims);
        updateTs();
      }catch(e){ console.warn('augment fetch failed', e); }
      return r;
    };
    // Run once immediately so the UI does not stay blank on first load.
    window.loadData();
  }

  if(document.readyState === 'loading'){
    document.addEventListener('DOMContentLoaded', install);
  } else {
    install();
  }
})();
</script>
    <script>
        const STATE_LABELS = {{ state_labels | tojson }};
        const PIPELINE_STAGES = {{ pipeline_stages | tojson }};

        const TASK_TEMPLATES = {
            bs_missing_docs: JSON.stringify({
                claim_ids: [],
                redo: false,
                note: "eCW only: discovers the claims, generates the HCFA forms and captures the IV Notes / encounter files. claim_ids (or the 'Only these claims' box, comma-separated) limits the run to those claims, found on the eCW Claims page or opened by direct lookup; with claim_ids, redo defaults to true — everything is collected again for them even when a file is already stored."
            }, null, 2),
            blueshield_submissions: JSON.stringify({
                note: "Uploads claim documentation (HCFA, Prog Notes, Encounter File) to Blue Shield via SympliSend."
            }, null, 2),
            ecw_status_update: JSON.stringify({
                note: "Updates claim status in ECW from 'Ready to Submit to Symplisend' to 'Claim sent via Symplisend' for all submitted claims."
            }, null, 2),
            claim_denials: JSON.stringify({
                since: "07/01/2025",
                statuses: ["ERA Payer Denied"],
                limit_claims: 0,
                reasons: true,
                redo: false
            }, null, 2),
            submission_probe: JSON.stringify({
                since: "07/01/2025",
                claims: ["65"],
                extra: 3,
                note: "B02 phase 0. Reads only: lists every Claim Status option, the Balance filter, and on each claim opens Billing Logs (Claim Status, Claim Submission) and closes with Cancel. The answers are in the log, on lines that start with B02-PROBE."
            }, null, 2),
            claim_priority: JSON.stringify({
                since: "07/01/2025",
                limit_claims: 0,
                create_claims: false,
                redo: false
            }, null, 2),
            patient_check_reminders: JSON.stringify({
                since: "07/01/2025",
                blue_shield: false,
                limit: 0,
                ecw: true,
                send: false,
                test_to: ""
            }, null, 2),
            b10_probe_era: JSON.stringify({
                max_pages: 60,
                note: "B10 probe, G7. Reads only: eCW → Billing → ERA with Posting Status UnPosted, every page. Says the list's columns, how many 835s are unposted, of which payers, how old and by which method. E-post is not pressed; no ERA is opened. Answers: log lines that start with B10-ERA."
            }, null, 2),
            b10_probe_uhc: JSON.stringify({
                secret: "uhc_credentials",
                days: 30,
                open_one: true,
                note: "B10 probe, G1. Reads only, in a browser profile of its own. Step 0: says whether the credentials exist in Secrets Manager (prod/helixona/uhc_credentials with username and password); without them it opens the sign-in page, types nothing and stops. Step 1: signs in — each field typed once — and says the state. If the portal asks for a verification (the phone call), it is NOT attempted and the probe stops. Steps 2-3: Claims and Payments → Search PRA, payment date over the last 30 days, the list's columns, and the fields of one PRA by presence and shape. Nothing is saved. Answers: log lines that start with B10-UHC."
            }, null, 2),
            reimbursement_review: JSON.stringify({
                claims: ["136", "2524", "4886"],
                named_only: true,
                note: "B09, phase B09A. Reads only, and only what the B06 stored: no portal, no eCW, no browser. Each claim is checked against three rules (allowed at least 50 % of billed; vitamin C not denied; no administration code denied) and stored in the Reimbursement tab as SHOULD_FIGHT, NO_FIGHT, FULL_DENIAL or without data. Without claims and named_only: every Blue Shield claim the B06 found FINALIZED and that has not been checked yet. redo:true checks them all again (after data/reimbursement.json changes)."
            }, null, 2),
            reimbursement_check: JSON.stringify({
                claims: ["136", "2524", "4886"],
                note: "B09 phase 0. Reads only, and only the B06's own table: no portal, no eCW, no browser, nothing written. For each claim: billed, allowed, paid and their shares; the J3490 lines; the administration codes; each rule's result and the claim's. Answers: log lines that start with B09-CHECK."
            }, null, 2),
            payer_status_review: JSON.stringify({
                claims: ["136", "2524", "4886"],
                named_only: true,
                note: "B06, phase A. Reads only, and only Blue Shield's portal: eCW is not opened. For each claim it finds the payer's claims, takes one by the rule, reads its detail and lines, and stores a proposal in the Payer Status tab. Without claims and named_only: the Blue Shield claims the Surveillance tab shows OVERDUE, the oldest first, at most max_claims. If the log says it waits for a Blue Shield code, use the code box."
            }, null, 2),
            payer_status_probe: JSON.stringify({
                claims: ["136"],
                extra: 3,
                ecw: true,
                note: "B06 phase 0. Reads only: signs in to Blue Shield's portal, searches each claim by Patient number (the eCW claim number) and date of service, then by name; reads the list, takes the claim by the rule, reads its detail and lines. Then looks at claim 136's Follow up panel in eCW without typing anything. If the log says it waits for a Blue Shield code, use the code box. Answers: log lines that start with B06-PROBE."
            }, null, 2),
            surveillance_probe: JSON.stringify({
                since: "07/01/2025",
                claims: ["9349", "2524", "4886"],
                extra: 2,
                note: "B04 phase 0. Reads only: on each claim, its header (Claim Date), the Last Updated By box, the Follow up panel's Logs window, and its Billing Logs; closes with Close and Cancel. The answers are in the log, on lines that start with B04-PROBE."
            }, null, 2),
            claim_logs_sync: JSON.stringify({
                since: "07/01/2025",
                claims: ["65", "2", "4", "7"],
                named_only: true,
                note: "B02. Reads only. With claims: opens only those and reads their Billing Logs (Claim Status, Claim Submission). Without claims and named_only: reads the whole list and opens the new and changed ones, at most max_claims (300); full:true begins a full pass that later runs continue."
            }, null, 2),
            encounter_claims: JSON.stringify({
                since: "07/01/2025",
                create: false,
                max_encounters: 150,
                note: "B00. Billing → Encounters, Progress Notes Locked, service date since → today. Lists the encounters that have no claim yet. With create:true it presses Claims IPE All → Yes and closes the Claims IPE window without pressing anything: claims are created, none is submitted."
            }, null, 2),
            b10_daily: JSON.stringify({
                since: "07/01/2025",
                limit_checks: 0,
                check_eft: "",
                note: "B10 daily run. Reads only: walks Blue Shield and saves each EOB (and the EOB of every deposited check that has none), asks again the status of uncashed checks, reads the scans and Karina's tracker, looks the checks up in eCW. The list of payments ready to enter is worked out from it."
            }, null, 2),
            eob_post: JSON.stringify({
                since: "07/01/2025",
                check_eft: "",
                limit_checks: 1,
                post: false,
                note: "B10. Enters in eCW the payments that are READY: the check number is in Karina's tracker (deposited) and the EOB is saved. post:false is a DRY RUN — the Payments popup is filled, photographed and cancelled; nothing is saved. post:true saves the payment (Payment Advisory), attaches the EOB, types the CPT lines, commits them and reads the payment back: Unposted must be 0."
            }, null, 2),
            check_reconcile: JSON.stringify({
                since: "07/01/2025",
                blue_shield: false,
                era: true,
                limit_checks: 0,
                check_eft: "",
                copies: true,
                limit_files: 0,
                ecw: true,
                note: "Read-only. blue_shield:true walks the portal first (limit_checks caps the checks, check_eft names one); false reuses the checks already captured. copies:true reads new check images from SharePoint (Insurance Checks, through the bot's browser — sign in once on the live screen; or the sharepoint_credentials app registration), or with source:'s3' from s3://<bucket>/checks/inbox/; limit_files caps them. ecw:true logs into eCW and reads Billing → Payments since `since` (by Check # when the run is about a few checks). Then every check gets a verdict: posted / unposted / not in eCW / not cashed / copy only, and a flag when we hold no copy."
            }, null, 2),
            check_test_one: JSON.stringify({
                since: "07/01/2025",
                blue_shield: true,
                limit_checks: 1,
                check_eft: "",
                copies: true,
                limit_files: 10,
                ecw: true,
                note: "One check, end to end. Blue Shield: the first check in the results (or check_eft) is opened and its status read today. SharePoint (Insurance Checks, through the bot's browser — sign in once on the live screen when the log asks): the images named after it are read first, then up to limit_files more. eCW: Billing → Payments, Check # = the check, Lookup. Its row lands in the ✅ Checks table under the 🧪 Last run filter. Read-only; nothing is posted."
            }, null, 2)
        };

        // Maps a dropdown value into a different SQS payload {task_type, stage?}.
        // The test of 1 is the reconciliation with one check taken from the
        // portal first; every other task sends its own value as the task_type.
        const TASK_DISPATCH = { check_test_one: { task_type: 'check_reconcile' } };

        const TASK_DESCRIPTIONS = {
            bs_missing_docs: {
                title: 'ECW obtain claims documentation',
                desc: 'eCW only — nothing is sent to Blue Shield. Discovers the claims in eCW, generates the HCFA forms and captures the Progress Notes, and stores them. Uploading to Blue Shield is the separate task "Blueshield Submissions".',
                steps: ['eCW → Billing → Claims: discover the claims and store them', 'Generate the HCFA form for each claim', 'Capture the Progress Notes', 'Nothing is uploaded — run Blueshield Submissions for that', 'To redo specific claims: list them in claim_ids (or the box above) — their documents are collected again', 'sync_only:true re-reads the claim list and sets aside what eCW no longer shows, collecting nothing']
            },
            blueshield_submissions: {
                title: 'Blueshield Submissions',
                desc: 'Uploads claim documentation (HCFA, Progress Notes, Encounter File) to Blue Shield via SympliSend.',
                steps: []
            },
            ecw_status_update: {
                title: 'ECW Status Update',
                desc: "Updates claim status in ECW from 'Ready to Submit to Symplisend' to 'Claim sent via Symplisend' for all submitted claims.",
                steps: []
            },
            check_reconcile: {
                title: 'Reconcile checks',
                desc: 'Which checks are posted, which are not, which never reached eCW, and which we hold no copy of. Reads only: check images, the Blue Shield checks (walked now with blue_shield:true, else the ones captured before), and the eCW Payments list.',
                steps: ['Blue Shield (blue_shield:true): Claims → Check claim status → each Check/EFT: amount, status, cashed date', 'SharePoint → Insurance Checks: read each check image (number + amount)', 'Flag every cashed check we hold no copy of', 'eCW → Billing → Payments since 07/01/2025: on file = posted (or entered but unposted)', 'Verdict per check in the ✅ Checks table; CSV export']
            },
            check_test_one: {
                title: 'Test of 1 — one check, end to end',
                desc: 'The whole flow on a single check, to watch it on the live screen and see what the bot tracks. Same task as Reconcile checks, with blue_shield:true and limit_checks:1.',
                steps: ['Blue Shield → Claims → Check claim status → the first check in the results (or check_eft) → Check/EFT details: amount, status (Check Cashed?), cashed date', 'SharePoint (or the S3 inbox): the image named after that check is read first — number + amount — then up to limit_files more', 'eCW → Billing → Payments → Rcvd Pmt Dts from since → Check # = the check → Lookup: on file or not, posted / unposted', 'Its row in ✅ Checks (filter 🧪 Last run); the steps show above the tiles as they happen']
            }
        };


        // ── Run: what each bot can do, in plain words. Each action is a
        // task the raw panel (Advanced) can also send; the words are the
        // only thing added.
        const ACTIONS = {
            submissions: [
                {icon: '📋', title: 'Get documentation from eCW', task: 'bs_missing_docs',
                 desc: 'Finds the claims in eCW, generates each HCFA and captures the IV Note and Progress Note. Nothing is sent to Blue Shield.',
                 input: {key: 'claim_ids', list: true, placeholder: 'Only these claims, e.g. 6234, 3865 (empty = all)', extra: {redo: true}}},
                {icon: '📤', title: 'Upload to Blue Shield', task: 'blueshield_submissions',
                 desc: 'Sends every complete packet (HCFA, IV Note, Progress Note) through SympliSend.',
                 input: {key: 'test_claim_id', placeholder: 'Only this claim, e.g. 6234 (empty = all ready)', extra: {testing_mode: true}}},
                {icon: '🔄', title: 'Refresh what eCW still lists', task: 'bs_missing_docs',
                 desc: 'Re-reads the eCW claim list and sets aside the claims it no longer shows — their status moved on. They keep their history and leave the count. Collects no documents.',
                 payload: {sync_only: true}},
                {icon: '📝', title: 'Mark sent claims in eCW', task: 'ecw_status_update',
                 desc: "Sets each submitted claim to 'Claim sent via Symplisend' in eCW."},
                {icon: '🔓', title: 'Notify about unlocked notes', task: 'unlocked_notes',
                 desc: 'E-mails each person whose IV Note is still not locked 3 business days after the visit, with their manager copied. Each note is told once. Runs on its own every weekday morning.',
                 payload: {weekly: false, remind: false, dry_run: false}},
                {icon: '📬', title: 'Weekly unlocked-notes summary', task: 'unlocked_notes',
                 desc: 'One e-mail to the billing team with every note still unlocked: eCW chart number, DOS, appointment type, who is responsible. Also sends the notices due. Runs on its own every Monday.',
                 payload: {weekly: true, remind: false, dry_run: false}},
                {icon: '🧪', title: 'Unlocked notes — dry run', task: 'unlocked_notes',
                 desc: 'Composes the notices and the summary and writes them to the log. Sends nothing.',
                 payload: {weekly: true, remind: false, dry_run: true}},
            ],
            eob: [
                {icon: '✅', title: 'Reconcile all checks', task: 'check_reconcile',
                 desc: 'Walks Blue Shield for new checks, reads new check images in SharePoint, looks each check up in eCW, reads the unposted 835s in Billing → ERA, and refreshes every verdict. Reads only.',
                 payload: {since: '07/01/2025', blue_shield: true, limit_checks: 0, check_eft: '', copies: true, limit_files: 0, ecw: true, era: true}},
                {icon: '💸', title: 'Refresh the 835s (ERA) only', task: 'check_reconcile',
                 desc: 'Reads Billing → ERA in eCW again and refreshes every verdict with it. Blue Shield, the scans, the tracker and the eCW lookups are not read again — their last answers stand. Minutes, not hours.',
                 payload: {since: '07/01/2025', blue_shield: false, limit_checks: 0, check_eft: '', copies: false, tracker: false, limit_files: 0, ecw: false, era: true}},
                {icon: '🔎', title: 'Look up the unchecked in eCW', task: 'check_reconcile',
                 desc: 'Looks up in eCW → Payments only the checks eCW has never answered for (the "eCW not checked" tile) and re-reads the tracker. Blue Shield, the scans and the 835s are not read again; every earlier eCW answer stands.',
                 payload: {since: '07/01/2025', blue_shield: false, limit_checks: 0, check_eft: '', copies: false, tracker: true, limit_files: 0, ecw: true, ecw_pending: true, era: false}},
                {icon: '🔁', title: 'Compare again (no new reads)', task: 'check_reconcile',
                 desc: 'Re-reads only the tracker spreadsheet and recomputes every verdict from what is already on file. Use it after a rule change. Nothing in Blue Shield, SharePoint scans or eCW is read.',
                 payload: {since: '07/01/2025', blue_shield: false, limit_checks: 0, check_eft: '', copies: false, tracker: true, limit_files: 0, ecw: false, era: false}},
                {icon: '🧪', title: 'Test one check', task: 'check_reconcile',
                 desc: 'One check end to end: Blue Shield today, its copy in SharePoint, eCW. Its row lands under the Last run tile.',
                 payload: {since: '07/01/2025', blue_shield: true, limit_checks: 1, check_eft: '', copies: true, limit_files: 10, ecw: true},
                 input: {key: 'check_eft', placeholder: 'Check #, e.g. 766832992 (empty = the next new check)'}},
            ],
        };
        ACTIONS.denials = [
            {icon: '🚫', title: 'Review denied claims in eCW', task: 'claim_denials',
             desc: 'Lists the claims under Claim Status ERA Payer Denied (Billing → Claims), opens each one for the payer reason codes, and matches them to the SOP cheat sheet: write off, inquiry, appeal, medical records, recode. Reads only; nothing in eCW changes.',
             payload: {since: '07/01/2025', limit_claims: 0, reasons: true, redo: false}},
            {icon: '🧪', title: 'Test on 5 claims', task: 'claim_denials',
             desc: 'The same review on the first five denied claims, with a screenshot of the first claim popup for a look at where the codes are.',
             payload: {since: '07/01/2025', limit_claims: 5, reasons: true, redo: true}},
            {icon: '📋', title: 'List only (no reasons)', task: 'claim_denials',
             desc: 'Lists the denied claims and their status without opening any claim. Minutes. Claims whose codes were read before keep them.',
             payload: {since: '07/01/2025', limit_claims: 0, reasons: false}},
        ];
        ACTIONS.priority = [
            {icon: '🧪', title: 'Test on 1 claim', task: 'claim_priority',
             desc: 'Lists the open claims (All Claims · Balance > 0), opens the first one, reads its Billing Logs or follow-up notes and dates it. Nothing is created in eCW. A screenshot of the claim popup is saved.',
             payload: {since: '07/01/2025', limit_claims: 1, create_claims: false, redo: true}},
            {icon: '🎯', title: 'Prioritize all open claims', task: 'claim_priority',
             desc: 'Encounters with a locked note and no claim (last 120 days) → Claims IPE All creates them. Then every claim with a balance is dated by its logs, aged into P1–P4 and flagged against the status SLA. Claims dated before keep their date.',
             payload: {since: '07/01/2025', limit_claims: 0, create_claims: true, redo: false}},
            {icon: '📋', title: 'Prioritize without creating claims', task: 'claim_priority',
             desc: 'The same, skipping the Claims IPE All step: nothing is written in eCW.',
             payload: {since: '07/01/2025', limit_claims: 0, create_claims: false, redo: false}},
        ];
        ACTIONS.payerstatus = [
            {icon: '🔎', title: 'B06 · Read only these claims', task: 'payer_status_review',
             desc: 'Asks Blue Shield’s portal about the claims you name: finds the payer’s claims, takes one by the rule, reads its detail and its lines, and stores a proposal here. About 20 seconds a claim. Reads only: nothing is changed in the portal and eCW is not opened.',
             payload: {named_only: true},
             input: {key: 'claims', list: true, placeholder: 'Claim numbers: 136, 2524, 4886'}},
            {icon: '🌙', title: 'Batch: the overdue Blue Shield claims, oldest first', task: 'payer_status_review',
             desc: 'Takes the Blue Shield claims the Surveillance tab shows OVERDUE, the oldest first, skips the ones looked up in the last 7 days, and asks the portal about each — at most 50 in a run (data/payer_status.json). Reads only; eCW is not opened.',
             confirm: 'This looks up as many as 50 claims in Blue Shield’s portal: about 20 minutes, during which this bot does nothing else and the other bots wait for the portal. Nothing is changed. Continue?',
             payload: {}},
        ];
        ACTIONS.reimbursement = [
            {icon: '🔎', title: 'B09 · Check these claims', task: 'reimbursement_review',
             desc: 'Checks the claims you name against the three reimbursement rules, from what the Payer Status tab already read of them, and stores the result here. A few seconds. No portal, no eCW; a claim the B06 has not looked up shows as “no data”.',
             payload: {named_only: true},
             input: {key: 'claims', list: true, placeholder: 'Claim numbers: 136, 2524, 4886'}},
            {icon: '🌙', title: 'Batch: every finalized Blue Shield claim not checked yet', task: 'reimbursement_review',
             desc: 'Takes every Blue Shield claim the B06 found FINALIZED in the portal and that has no check yet — or whose payer claim changed — and checks it. A few seconds. No portal, no eCW.',
             payload: {}},
            {icon: '♻️', title: 'Check everything again (after the lists change)', task: 'reimbursement_review',
             desc: 'The same batch over every finalized claim, also the ones already checked. For after data/reimbursement.json changes (vitamin C amounts, administration codes, the threshold). A person’s decision stays where the bot’s result did not change.',
             payload: {redo: true}},
        ];
        ACTIONS.reimbursement.push(
            {icon: '🔎', title: 'B10 probe · ERA (unposted 835s in eCW)', task: 'b10_probe_era',
             desc: 'Looks at eCW → Billing → ERA with Posting Status UnPosted and reads every page: the columns, how many 835s nobody posted, of which payers, how old. Reads only — E-post is not pressed. Answers in the log, on lines that start with B10-ERA.',
             payload: {max_pages: 60}},
            {icon: '🔎', title: 'B10 probe · UHC (sign-in and Search PRA)', task: 'b10_probe_uhc',
             desc: 'Tries UnitedHealthcare’s provider portal in a browser profile of its own and says where it got: inside, the sign-in form, or a verification step — which it does NOT attempt. Without credentials in Secrets Manager it types nothing. Inside, it reads the PRA list of the last 30 days and the fields of one PRA; nothing is saved. Answers in the log, on lines that start with B10-UHC.',
             confirm: 'This tries to sign in to UnitedHealthcare’s provider portal with the credentials in Secrets Manager (each field typed once). If the portal asks for the verification call, the bot stops without attempting it. Continue?',
             payload: {secret: 'uhc_credentials', days: 30, open_one: true}});
        ACTIONS.payerstatus.push(
            {icon: '🧮', title: 'B09 check · reimbursement rules on these claims', task: 'reimbursement_check',
             desc: 'Phase 0 of the B09. Works out the three reimbursement rules on what the B06 already stored for the claims you name — no portal, no eCW, nothing written. A few seconds. The answers are in the log, on lines that start with B09-CHECK.',
             payload: {},
             input: {key: 'claims', list: true, placeholder: 'Claim numbers: 136, 2524, 4886'}});
        ACTIONS.surveillance = [
            {icon: '🔎', title: 'B04 · Read only these claims', task: 'claim_logs_sync',
             desc: 'Opens only the claims you name and reads, in the one opening, the header (Claim Date), the Follow Up Logs and the Billing Logs. About 16 seconds a claim. Reads only: the notes window is closed with Close, the claim with Cancel.',
             payload: {since: '07/01/2025', named_only: true},
             input: {key: 'claims', list: true, placeholder: 'Claim numbers: 9349, 2524, 4886, 2, 4'}},
            {icon: '🌙', title: 'Batch: read new claims and look again at the alerts', task: 'claim_logs_sync',
             desc: 'Reads the whole list, opens the claims that are new or changed, then looks again — only at the box of the last note — at the open claims that would alert, the oldest first, and at those about to pass their TAT. At most 300 claims in this run. Reads only.',
             confirm: 'This reads the whole claims list and then opens up to 300 claims: about an hour and a half, during which this bot does nothing else. Nothing is changed in eCW. Continue?',
             payload: {since: '07/01/2025', full: false, max_claims: 300}},
        ];
        ACTIONS.claimlogs = [
            {icon: '🔎', title: 'B02 · Read only these claims', task: 'claim_logs_sync',
             desc: 'Opens only the claims you name and reads their Billing Logs (Claim Status and Claim Submission, every page). About 11 seconds a claim. Reads only: each claim is closed with Cancel. The result shows in the table.',
             payload: {since: '07/01/2025', named_only: true},
             input: {key: 'claims', list: true, placeholder: 'Claim numbers: 65, 2, 4, 7'}},
            {icon: '🌙', title: 'Batch: new and changed claims', task: 'claim_logs_sync',
             desc: 'Reads the whole list (All Claims, every balance), then opens the claims that are new or whose status changed — at most 300 in this run; the rest wait for the next. Reads only. Several minutes for the list, then about 11 seconds a claim.',
             confirm: 'This reads the whole claims list and then opens up to 300 claims: about an hour, during which this bot does nothing else. Nothing is changed in eCW. Continue?',
             payload: {since: '07/01/2025', full: false, max_claims: 300}},
            {icon: '📚', title: 'Begin a full pass (in batches)', task: 'claim_logs_sync',
             desc: 'Marks every claim to be read again and opens the first 300. Each later batch goes on where the last one stopped, until all are read (about 30 hours of reading in all). Reads only.',
             confirm: 'This begins a FULL pass over every claim (about 30 hours of reading, 300 claims per run). Each run takes about an hour, during which this bot does nothing else. Nothing is changed in eCW. Continue?',
             payload: {since: '07/01/2025', full: true, max_claims: 300}},
        ];
        ACTIONS.encounters = [
            {icon: '📋', title: 'List the locked encounters', task: 'encounter_claims',
             desc: 'Opens eCW → Billing → Encounters, service date 07/01/2025 to today, Progress Notes Locked, and lists every encounter that has no claim yet. Reads only: nothing is written in eCW.',
             payload: {since: '07/01/2025', create: false}},
            {icon: '🗂️', title: 'Create the claims (Claims IPE All)', task: 'encounter_claims',
             desc: 'WRITES TO eCW. Lists the locked encounters again, then presses Claims IPE All → Yes: eCW creates a claim for each one. The Claims IPE window is closed without pressing anything — no claim is submitted to a payer; coding is checked first. Watch it on the live screen.',
             confirm: 'This CREATES a claim in eCW for every encounter with a locked note in the list. Nothing is submitted. Run the list first and look at it. Continue?',
             payload: {since: '07/01/2025', create: true, max_encounters: 150}},
        ];
        ACTIONS.posting = [
            {icon: '📥', title: 'Daily run', task: 'b10_daily',
             desc: 'Walks Blue Shield and saves each new EOB (and the EOB of every deposited check that has none), asks again the status of uncashed checks, reads the scans and Karina&#39;s tracker, looks the checks up in eCW, and refreshes the list of payments ready to enter. Reads only.',
             payload: {since: '07/01/2025', limit_checks: 0, check_eft: ''}},
            {icon: '🔑', title: 'Sign in to SharePoint (one time)', task: 'b10_daily',
             desc: 'Opens SharePoint in this bot&#39;s browser and waits 10 minutes for you. Open Live screen, sign in with the Helixona account, answer Microsoft&#39;s code and tick Stay signed in. Needed once: each bot has its own browser. Blue Shield and eCW are not opened.',
             payload: {since: '07/01/2025', blue_shield: false, copies: true, limit_files: 1, tracker: false, ecw: false, era: false, sharepoint_wait: 600}},
            {icon: '🧪', title: 'Dry run: 1 payment in eCW', task: 'eob_post',
             desc: 'Takes one READY check (or the one you name), opens Single Ins Payment in eCW, fills the Payments popup with the values it would enter, takes a screenshot and cancels. Nothing is saved in eCW.',
             payload: {since: '07/01/2025', limit_checks: 1, post: false},
             input: {key: 'check_eft', placeholder: 'Check # (empty = the first ready check)'}},
            {icon: '💵', title: 'Post 1 payment in eCW', task: 'eob_post',
             desc: 'WRITES TO eCW. One READY check: saves the payment, attaches the EOB, types Allowed / Deduct / CoPay / Paid on each CPT line, commits, and reads the payment back — it is correct only when Unposted is 0. Watch it on the live screen.',
             confirm: 'This SAVES a payment in eCW for one check. Run the dry run for this check first and look at its screenshot. Continue?',
             payload: {since: '07/01/2025', limit_checks: 1, post: true},
             input: {key: 'check_eft', placeholder: 'Check # (empty = the first ready check)'}},
        ];
        ACTIONS.reminders = [
            {icon: '🧪', title: 'Test on 1 check', task: 'patient_check_reminders',
             desc: 'Takes the newest Blue Shield check made out to a patient, reads the patient in eCW, opens that patient&#39;s conversation in OhMD, proves it is the same person, types the reminder, takes a screenshot and clears the box. NOTHING IS SENT. Watch it on the live screen.',
             payload: {since: '07/01/2025', blue_shield: false, limit: 1, ecw: true, send: false, ohmd_test: true}},
            {icon: '🔎', title: 'Find new checks and draft', task: 'patient_check_reminders',
             desc: 'Walks the Blue Shield portal for new checks, keeps the ones made out to the patient that Helixona has not received, reads each patient in eCW and drafts each reminder that is due. Nothing is sent and OhMD is not opened.',
             payload: {since: '07/01/2025', blue_shield: true, limit: 0, ecw: true, send: false}},
            {icon: '✉️', title: 'Send the first 5 (pilot)', task: 'patient_check_reminders',
             desc: 'The same as Send the reminders, for the first 5 that are due only. Use it for the first real send: look at those 5 conversations in OhMD before sending the rest.',
             confirm: 'Send 5 reminders to PATIENTS through OhMD now?', dates: true,
             payload: {since: '07/01/2025', blue_shield: false, limit: 5, ecw: true, send: true}},
            {icon: '💌', title: 'Send the reminders', task: 'patient_check_reminders',
             desc: 'Sends every reminder that is due into the patient&#39;s OhMD conversation: the first notice, then one every few days, the last as a final notice. A patient who cannot be found or proven in OhMD is listed for a call. The bot never charges a card. With dates set in the Dates bar, only the checks in that range are sent.',
             confirm: 'Send the reminders to the PATIENTS through OhMD now? Check the drafts and the review list first.', dates: true,
             payload: {since: '07/01/2025', blue_shield: false, limit: 0, ecw: true, send: true}},
        ];
        ACTIONS.resubmissions = ACTIONS.submissions;

        function renderActions(bot) {
            const el = document.getElementById('actions');
            if (!el) return;
            const list = ACTIONS[bot] || [];
            el.innerHTML = list.map((a, i) => `
                <div class="action">
                  <div class="action-t">${a.icon} ${a.title}</div>
                  <div class="action-d">${a.desc}</div>
                  <div class="action-row">
                    ${a.input ? `<input type="text" id="action-in-${i}" placeholder="${a.input.placeholder}">` : '<span style="flex:1"></span>'}
                    <button class="btn-run" onclick="runAction('${bot}', ${i})">Run</button>
                  </div>
                </div>`).join('');
        }

        async function runAction(bot, i) {
            const a = (ACTIONS[bot] || [])[i];
            if (!a) return;
            // A send card keeps to the Dates bar: what is filtered on screen is
            // what goes out, and the question says so before anything is sent.
            const win = a.dates && typeof reminderDateWindow === 'function' ? reminderDateWindow() : null;
            const scope = !a.dates ? '' : win
                ? ' ONLY checks with ' + (win.field === 'dos' ? 'service' : 'check') + ' date ' + (win.from || 'any') + ' to ' + (win.to || 'any') + '.'
                : ' ALL dates (no date range is set).';
            if (a.confirm && !confirm(a.confirm + scope)) return;
            let payload = {};
            if (a.payload) payload = {...a.payload};
            else { try { payload = JSON.parse(TASK_TEMPLATES[a.task] || '{}'); } catch (e) { payload = {}; } }
            delete payload.note;
            const box = document.getElementById(`action-in-${i}`);
            const raw = box ? box.value.trim() : '';
            if (a.input && raw) {
                payload[a.input.key] = a.input.list ? raw.split(/[\s,;]+/).filter(Boolean) : raw;
                Object.assign(payload, a.input.extra || {});
            }
            if (win) Object.assign(payload, { date_field: win.field, date_from: win.from, date_to: win.to });
            payload.task_type = a.task;
            await postTask(payload, a.title);
        }

        async function postTask(payload, what) {
            payload.bot = window.activeBot;
            const res = await fetch('/api/send-task', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (data.success) {
                showToast(`${what || payload.task_type} started ✓`, 'success');
                // New run starting — wipe the panel so this run's logs are not
                // visually mixed with the previous run's output.
                clearLogs('new ' + (payload.task_type || 'task') + ' run');
                setTimeout(loadLogs, 3000);
            } else {
                showToast('Failed: ' + data.error, 'error');
            }
        }

        function updateTaskTemplate() {
            const type = document.getElementById('task-type').value;
            document.getElementById('task-payload').value = TASK_TEMPLATES[type] || '{}';
            renderTaskSteps(type);
        }

        function renderTaskSteps(type) {
            const el = document.getElementById('task-steps');
            const info = TASK_DESCRIPTIONS[type];
            if (!el || !info) { if (el) el.innerHTML = ''; return; }
            const stepsHtml = (info.steps && info.steps.length)
                ? `<ol>${info.steps.map(s => `<li>${s}</li>`).join('')}</ol>`
                : '';
            el.innerHTML = `
                <div class="task-steps-title">📋 ${info.title}</div>
                <div class="task-steps-desc">${info.desc}</div>
                ${stepsHtml}
            `;
        }

        // Active bot tab. Drives which SQS queue / systemd service the dashboard talks to.
        window.activeBot = 'submissions';

        const BOT_NOVNC = {{ bot_novnc | tojson }};
        const VIEWER = {{ (viewer or false) | tojson }};
        const VNC_PW = {{ vnc_password | tojson }};
        const vncPw = () => VNC_PW ? '&password=' + encodeURIComponent(VNC_PW) : '';
        const BOT_NAMES = {{ bot_names | tojson }};
        renderActions(window.activeBot);
        // ── Tabs that open and close, like a browser's (2026-12-17). Ten bots
        // did not fit in one row, and more are coming. "All bots" lists every
        // bot; the bar holds only the ones that are open. Closing a tab takes
        // it off the bar and nothing else: the bot is not stopped or changed.
        const TAB_GROUPS = [['Claims', ['submissions', 'resubmissions', 'denials', 'priority', 'claimlogs', 'surveillance', 'payerstatus']],
            ['Payments', ['eob', 'posting', 'reimbursement']], ['Patients', ['reminders']], ['Encounters', ['encounters']]];
        const TABS_KEY = 'hx_tabs', TABS_DEFAULT = ['submissions', 'denials', 'claimlogs'];
        const allBots = () => { const seen = TAB_GROUPS.flatMap(g => g[1]).filter(b => b in BOT_NOVNC); return seen.concat(Object.keys(BOT_NOVNC).filter(b => !seen.includes(b))); };
        const botGroups = () => { const rest = Object.keys(BOT_NOVNC).filter(b => !TAB_GROUPS.some(g => g[1].includes(b)));
            return TAB_GROUPS.map(g => [g[0], g[1].filter(b => b in BOT_NOVNC)]).concat(rest.length ? [['Other', rest]] : []).filter(g => g[1].length); };
        const areaOf = bot => (botGroups().find(g => g[1].includes(bot)) || ['Other'])[0];
        function loadTabs() {
            let st = null;
            try { st = JSON.parse(localStorage.getItem(TABS_KEY) || 'null'); } catch (e) { st = null; }
            if (!st || !Array.isArray(st.open)) st = { open: TABS_DEFAULT.slice(), active: TABS_DEFAULT[0] };
            st.open = st.open.filter((b, i, a) => b in BOT_NOVNC && a.indexOf(b) === i);
            if (!st.open.includes(st.active)) st.active = st.open[0] || '';
            return st;
        }
        let tabsState = loadTabs();
        function saveTabs() { try { localStorage.setItem(TABS_KEY, JSON.stringify(tabsState)); } catch (e) {} }
        // "#submission" as well as "#claimlogs": a link may use the bot's name.
        function botFromHash() {
            const h = decodeURIComponent((location.hash || '').slice(1)).toLowerCase();
            if (!h) return '';
            if (h in BOT_NOVNC) return h;
            return Object.keys(BOT_NAMES).find(b => String(BOT_NAMES[b] || '').toLowerCase().split(' ').join('-') === h || String(BOT_NAMES[b] || '').toLowerCase() === h) || '';
        }
        function setHash(bot) { try { history.replaceState(null, '', bot ? '#' + bot : location.pathname + location.search); } catch (e) {} }
        function openTab(bot) { closePops(); setActiveBot(bot); const t = document.querySelector('#bot-tabs .subtab[data-bot="' + bot + '"]'); if (t) t.focus(); }
        function closeTab(bot) {
            const i = tabsState.open.indexOf(bot);
            if (i < 0) return;
            tabsState.open.splice(i, 1);
            if (tabsState.active === bot || !tabsState.open.includes(tabsState.active)) {
                const next = tabsState.open[i] || tabsState.open[i - 1] || '';
                tabsState.active = next;
                saveTabs();
                if (next) setActiveBot(next); else showHome();
                return;
            }
            saveTabs();
            layoutTabs();
        }
        function showHome() {
            tabsState.active = '';
            saveTabs();
            document.body.setAttribute('data-home', '1');
            setHash('');
            layoutTabs();
            renderHome();
        }
        function statusOf(bot) {
            const s = (typeof runNow !== 'undefined' && runNow[bot]) || null;
            if (s && s.state === 'running') return ['running', 'Running'];
            if (s && typeof runUnseen === 'function' && runUnseen(bot, s) && runBad(s)) return ['bad', 'Finished with errors'];
            return ['', 'Idle'];
        }
        function botLine(bot, tag) {
            const st = statusOf(bot), open = tabsState.open.includes(bot);
            return '<' + tag + ' class="bots-item" type="button" data-open-bot="' + bot + '">' + svgIcon(TAB_ICONS[bot] || '')
                + '<span class="nm">' + (BOT_NAMES[bot] || bot) + '</span>' + (open ? '<span class="op">open</span>' : '')
                + '<span class="st-dot ' + st[0] + '" title="' + st[1] + '"></span></' + tag + '>';
        }
        function renderAllBots() {
            const list = document.getElementById('allbots-list'), box = document.getElementById('allbots-search');
            if (!list) return;
            const q = (box ? box.value : '').trim().toLowerCase();
            const hit = b => !q || [BOT_NAMES[b], b, (PAGES[b] || [])[0], (PAGES[b] || [])[1]].join(' ').toLowerCase().includes(q);
            const html = botGroups().map(g => { const bots = g[1].filter(hit); return bots.length ? '<div class="bots-group">' + g[0] + '</div>' + bots.map(b => botLine(b, 'button')).join('') : ''; }).join('');
            list.innerHTML = html || '<div class="bots-empty">No bot matches.</div>';
        }
        function renderHome() {
            const home = document.getElementById('allbots-home');
            if (!home) return;
            const on = document.body.hasAttribute('data-home');
            home.hidden = !on;
            if (!on) return;
            home.innerHTML = '<h2>All bots</h2><p class="hint">No tab is open. Open a bot to see its page; closing a tab never stops a bot.</p>'
                + botGroups().map(g => '<div class="bots-group">' + g[0] + '</div>' + g[1].map(b => {
                    const st = statusOf(b), s = (typeof runNow !== 'undefined' && runNow[b]) || null;
                    const last = s ? runHeadline(s) + ' · ' + runSub(s) : 'No run recorded yet';
                    return '<button class="bot-card" type="button" data-open-bot="' + b + '"><span class="top">' + svgIcon(TAB_ICONS[b] || '') + '<span>' + (BOT_NAMES[b] || b) + '</span><span class="st-dot ' + st[0] + '" title="' + st[1] + '"></span></span>'
                        + '<span class="sub">' + ((PAGES[b] || [])[1] || '') + '</span><span class="last">' + runEsc(last) + '</span></button>';
                }).join('')).join('');
        }
        function closePops() {
            for (const id of ['allbots-menu', 'tab-more-menu']) { const m = document.getElementById(id); if (m) m.hidden = true; }
            for (const id of ['allbots-btn', 'tab-more']) { const b = document.getElementById(id); if (b) b.setAttribute('aria-expanded', 'false'); }
        }
        function toggleAllBots(force) {
            const menu = document.getElementById('allbots-menu'), btn = document.getElementById('allbots-btn');
            const open = force === undefined ? menu.hidden : !!force;
            closePops();
            if (!open) return;
            menu.hidden = false; btn.setAttribute('aria-expanded', 'true');
            const box = document.getElementById('allbots-search'); if (box) { box.value = ''; }
            renderAllBots();
            if (box) box.focus();
        }
        function toggleTabMore() {
            const menu = document.getElementById('tab-more-menu'), btn = document.getElementById('tab-more');
            const open = menu.hidden;
            closePops();
            if (!open) return;
            menu.hidden = false; btn.setAttribute('aria-expanded', 'true');
            const first = menu.querySelector('.bots-item'); if (first) first.focus();
        }
        // Which tabs show: the open ones, in the order they were opened. When
        // they do not fit even shrunk, the last ones — never the active one —
        // go to the "⋯" menu. One row, no sideways scroll.
        function layoutTabs() {
            const bar = document.getElementById('bot-tabs');
            if (!bar) return;
            const tabs = Array.from(bar.querySelectorAll('.subtab')), active = document.body.hasAttribute('data-home') ? '' : tabsState.active;
            for (const b of tabsState.open) { const t = tabs.find(x => x.dataset.bot === b); if (t) bar.appendChild(t); }
            for (const t of tabs) {
                const open = tabsState.open.includes(t.dataset.bot), on = t.dataset.bot === active;
                t.hidden = !open; t.classList.remove('over'); t.classList.toggle('on', on);
                t.setAttribute('role', 'tab'); t.setAttribute('aria-selected', on ? 'true' : 'false'); t.tabIndex = on ? 0 : -1;
            }
            const shown = () => tabs.filter(t => !t.hidden && !t.classList.contains('over'));
            const over = [];
            const narrow = window.matchMedia && window.matchMedia('(max-width: 700px)').matches;
            if (narrow) { for (const t of shown()) if (t.dataset.bot !== active) { t.classList.add('over'); over.push(t.dataset.bot); } }
            else {
                for (let guard = 0; guard < 40 && bar.scrollWidth > bar.clientWidth + 1; guard++) {
                    const cand = shown().filter(t => t.dataset.bot !== active).pop();
                    if (!cand) break;
                    cand.classList.add('over'); over.unshift(cand.dataset.bot);
                }
            }
            if (!shown().some(t => t.tabIndex === 0) && shown()[0]) shown()[0].tabIndex = 0;
            const more = document.getElementById('tab-more'), menu = document.getElementById('tab-more-menu');
            if (more) more.hidden = !over.length;
            if (menu) { menu.innerHTML = over.map(b => botLine(b, 'button')).join(''); if (!over.length) menu.hidden = true; }
            bar.dataset.over = over.join(' ');
            updateAllBotsCount();
        }
        // A bot that is not open and is running, or ended with errors: the
        // "All bots" button counts it. Its tab is not opened for it.
        function updateAllBotsCount() {
            const badge = document.getElementById('allbots-count');
            if (!badge) return;
            const n = allBots().filter(b => !tabsState.open.includes(b) && statusOf(b)[0]).length;
            badge.hidden = !n; badge.textContent = n || '';
            badge.title = n ? n + ' bot(s) that are not open are running or ended with errors' : '';
        }
        document.addEventListener('click', ev => {
            const pick = ev.target.closest('[data-open-bot]');
            if (pick) { openTab(pick.dataset.openBot); return; }
            if (!ev.target.closest('.tabbar .pop, #allbots-btn, #tab-add, #tab-more')) closePops();
        });
        document.addEventListener('keydown', ev => { if (ev.key === 'Escape') closePops(); });
        // The × of a tab, before the tab's own click.
        document.getElementById('bot-tabs').addEventListener('click', ev => {
            const x = ev.target.closest('.tab-x');
            if (!x) return;
            ev.stopPropagation(); ev.preventDefault();
            closeTab(x.closest('.subtab').dataset.bot);
        }, true);
        // Left and right move between the tabs on the bar; Enter opens one.
        document.getElementById('bot-tabs').addEventListener('keydown', ev => {
            const tab = ev.target.closest('.subtab');
            if (!tab || ev.target.closest('.tab-x')) return;
            const row = Array.from(document.querySelectorAll('#bot-tabs .subtab')).filter(t => !t.hidden && !t.classList.contains('over'));
            const i = row.indexOf(tab);
            if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') { ev.preventDefault(); const to = row[(i + (ev.key === 'ArrowRight' ? 1 : row.length - 1)) % row.length]; if (to) to.focus(); }
            else if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); setActiveBot(tab.dataset.bot); tab.focus(); }
            else if (ev.key === 'Home' && row[0]) { ev.preventDefault(); row[0].focus(); }
            else if (ev.key === 'End' && row.length) { ev.preventDefault(); row[row.length - 1].focus(); }
        });
        window.addEventListener('resize', () => { clearTimeout(window._tabsResize); window._tabsResize = setTimeout(layoutTabs, 120); });
        window.addEventListener('hashchange', () => { const b = botFromHash(); if (b && (b !== window.activeBot || document.body.hasAttribute('data-home'))) setActiveBot(b); });
        document.addEventListener('DOMContentLoaded', () => {
            try {
                // A link to a bot opens it; else the tab that was active; else
                // the first open one; with none open, the view of all bots.
                const want = botFromHash() || tabsState.active || tabsState.open[0] || '';
                if (want) setActiveBot(want); else { renderShell(window.activeBot || 'submissions'); showHome(); }
            } catch (e) { console.warn('shell', e); }
        });

        // ── The page's frame: line icons on the tabs, a title with the two
        // safe actions at the top, the rest behind "Run & log".
        const TAB_ICONS = {
            submissions: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 8l9 6 9-6"/>',
            resubmissions: '<path d="M20 5v5h-5"/><path d="M19 13a7 7 0 1 1-1.7-6.6L20 10"/>',
            eob: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18M7 15h5"/>',
            denials: '<circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/>',
            priority: '<path d="M5 21V4"/><path d="M5 4h13l-2.5 4.5L18 13H5"/>',
            reminders: '<path d="M18 9a6 6 0 0 0-12 0c0 6-2.5 8-2.5 8h17S18 15 18 9"/><path d="M13.7 20a2 2 0 0 1-3.4 0"/>',
            posting: '<path d="M12 3l9 4.5-9 4.5-9-4.5z"/><path d="M3 12l9 4.5 9-4.5M3 16.5L12 21l9-4.5"/>',
            encounters: '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4"/><path d="M10 12h5M10 16h5"/>',
            claimlogs: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
            surveillance: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/><path d="M11 8v3l2 1.5"/>',
            reimbursement: '<path d="M12 4v16"/><path d="M5 7h14"/><path d="M5 7l-3 7a3.5 3.5 0 0 0 6 0z"/><path d="M19 7l-3 7a3.5 3.5 0 0 0 6 0z"/><path d="M8 20h8"/>',
            payerstatus: '<path d="M3 10l9-6 9 6"/><path d="M5 10v8M10 10v8M14 10v8M19 10v8"/><path d="M3 20h18"/>',
        };
        // [title, subtitle, quiet action (index into ACTIONS), main action]. Only
        // actions that read are offered here; anything that writes or sends
        // stays in the Run panel, where it asks first.
        const PAGES = {
            submissions: ['New claims', 'Blue Shield · Gather each claim’s documents and send the packet', null, 0],
            resubmissions: ['Follow-up claims', 'Blue Shield · Claims sent back, documented and resubmitted', null, 0],
            eob: ['Check reconciliation', 'Blue Shield · Scans, the tracker and eCW compared check by check', 4, 0],
            denials: ['Denied claims', 'eCW · The payer’s reason and the SOP’s answer', 1, 0],
            priority: ['Claim priorities', 'eCW · Open claims by age, the overdue first', 0, 2],
            reminders: ['Patient check reminders', 'Blue Shield · Review and prepare patient reminders', 0, 1],
            posting: ['Payment posting', 'Blue Shield · From the EOB to the payment in eCW', 2, 0],
            encounters: ['Encounters to claims', 'eCW · Locked notes that have no claim yet', null, 0],
            claimlogs: ['Submission monitor', 'eCW · How long each claim has been in its status, against its TAT', null, null],
            surveillance: ['Open claim surveillance', 'eCW · Open claims never followed up, or not in time', null, null],
            reimbursement: ['Reimbursement', 'Blue Shield · The payer’s finalized claim against three rules: should fight or no fight', null, null],
            payerstatus: ['Payer status', 'Blue Shield · What the payer says of each overdue claim, and a proposal to approve', null, null],
        };
        const PAGE_LABELS = { 'Find new checks and draft': 'Find checks & draft', 'Dry run: 1 payment in eCW': 'Dry run on 1 payment',
            'Prioritize without creating claims': 'Prioritize open claims', 'Review denied claims in eCW': 'Review denied claims' };
        const svgIcon = d => '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true">' + d + '</svg>';
        function renderShell(bot) {
            document.body.dataset.bot = bot;
            document.querySelectorAll('#bot-tabs .subtab').forEach(tab => {
                if (tab.dataset.shell) return;
                const dot = tab.querySelector('.run-dot');
                const name = BOT_NAMES[tab.dataset.bot] || tab.dataset.bot;
                tab.innerHTML = svgIcon(TAB_ICONS[tab.dataset.bot] || '') + '<span>' + name + '</span>'
                    + '<button class="tab-x" type="button" tabindex="-1" aria-label="Close ' + name + '" title="Close this tab (the bot keeps running)">×</button>';
                tab.title = name;
                if (dot) tab.appendChild(dot);
                tab.dataset.shell = '1';
            });
            // Section titles lose their emoji; the words carry them.
            document.querySelectorAll('.claims-section .section-title').forEach(t => {
                const n = t.firstChild;
                if (n && n.nodeType === 3 && !t.dataset.clean) { n.textContent = n.textContent.replace(/^[^A-Za-z]+/, ''); t.dataset.clean = '1'; }
            });
            const pg = PAGES[bot] || [BOT_NAMES[bot] || bot, '', null, null];
            const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
            set('page-title', pg[0]); set('page-sub', pg[1]);
            set('page-area', 'Bots / ' + areaOf(bot));
            const acts = ACTIONS[bot] || [], box = document.getElementById('page-actions');
            const label = a => PAGE_LABELS[a.title] || a.title;
            if (box) box.innerHTML = VIEWER ? '' :
                (pg[2] != null && acts[pg[2]] ? `<button class="pa" type="button" onclick="runAction('${bot}', ${pg[2]})">${label(acts[pg[2]])}</button>` : '')
                + `<a class="pa" href="/view#${bot}" target="_blank" title="The read-only page for the team">View-only page</a>`
                + `<button class="pa line" type="button" onclick="toggleRail(true)">Run &amp; log</button>`
                + (pg[3] != null && acts[pg[3]] ? `<button class="pa primary" type="button" onclick="runAction('${bot}', ${pg[3]})">${label(acts[pg[3]])} →</button>` : '');
            const kp = document.getElementById('rem-kpis'); if (kp && bot !== 'reminders') kp.hidden = true;
            // The Dates bar lives in the top block; on Reminders it moves into "More filters".
            const df = document.getElementById('date-filter'), slot = document.getElementById('rem-dates'), home = document.getElementById('hero-submissions');
            if (df && slot && home) {
                if (bot === 'reminders') { if (df.parentNode !== slot) slot.appendChild(df); }
                else if (df.parentNode === slot) home.insertBefore(df, home.querySelector('.hero-progress'));
            }
        }
        function toggleRail(open) {
            const on = open === undefined ? !document.body.classList.contains('rail-open') : !!open;
            document.body.classList.toggle('rail-open', on);
            const back = document.getElementById('rail-back'); if (back) back.hidden = !on;
        }
        // The Run & log drawer opens from its button and from nothing else
        // (2026-12-18: it was found open on a page opened straight at a tab,
        // over the right half of the table). A page shown again — a reload,
        // the browser's back, a tab brought back with its state — starts
        // with it closed; and closed, it is not there at all (visibility),
        // so no focus or scroll inside it can bring it on screen.
        window.addEventListener('pageshow', () => toggleRail(false));
        document.addEventListener('DOMContentLoaded', () => toggleRail(false));
        function togglePop(id, ev) {
            if (ev) ev.stopPropagation();
            document.querySelectorAll('.pop, .tb-menu').forEach(p => { if (p.id !== id) p.hidden = true; });
            const el = document.getElementById(id); if (el) el.hidden = !el.hidden;
        }
        document.addEventListener('click', ev => {
            // The buttons of the tab bar open and close their own menus.
            if (ev.target.closest('.pop, .tb-menu, #allbots-btn, #tab-add, #tab-more')) return;
            document.querySelectorAll('.pop, .tb-menu').forEach(p => { p.hidden = true; });
        });
        document.addEventListener('keydown', ev => {
            if (ev.key !== 'Escape') return;
            document.querySelectorAll('.pop, .tb-menu').forEach(p => { p.hidden = true; });
            toggleRail(false);
        });
        // The top bar keeps the status and the live screen; everything else goes under "⋯".
        (function () {
            const menu = document.getElementById('tb-menu');
            if (!menu) return;
            const live = document.getElementById('live-toggle');
            if (live) { live.innerHTML = svgIcon('<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>') + ' Live screen'; document.querySelector('.tb-r').insertBefore(live, document.querySelector('.tb-wrap')); }
            const badge = document.querySelector('.status-badge');
            if (badge) { badge.title = badge.textContent.trim(); badge.innerHTML = '<div class="status-dot"></div>Agent running'; }
            const pick = ['#view-link', '#novnc-link', '.tb-r a[href="/architecture"]', '.tb-r a[href="/audit"]', '#usage-pill', '#theme-btn', '.tb-r .icbtn', '#ts', '#stopBtn'];
            pick.forEach(sel => { const el = document.querySelector(sel); if (el) menu.appendChild(el); });
            const ic = menu.querySelector('.icbtn'); if (ic) ic.textContent = '↻ Refresh the data';
        })();

        function heroLoading() {
            const hero = document.getElementById('hero-submissions'), num = document.getElementById('hero-submitted');
            if (!hero || !num) return;
            for (const id of ['hero-submitted', 'hero-total', 'hero-pct', 'hero-remaining']) { const el = document.getElementById(id); if (el) el.textContent = '…'; }
            const fill = document.getElementById('hero-progress-fill'); if (fill) fill.style.width = '0%';
            hero.classList.add('hero-loading');
            if (!window._heroWatch) {
                // Whichever tab writes the number next ends the loading state.
                window._heroWatch = new MutationObserver(() => { if (num.textContent.trim() !== '…') hero.classList.remove('hero-loading'); });
                window._heroWatch.observe(num, {childList: true, characterData: true, subtree: true});
            }
        }
        function setActiveBot(bot) {
            if (!(bot in BOT_NOVNC)) bot = 'submissions';
            window.activeBot = bot;
            if (!tabsState.open.includes(bot)) tabsState.open.push(bot);
            tabsState.active = bot;
            saveTabs();
            document.body.removeAttribute('data-home');
            renderHome();
            setHash(bot);
            renderShell(bot);
            // Until this tab's own numbers arrive the headline says "loading":
            // it used to keep showing the previous tab's figures.
            heroLoading();
            // Each bot runs on its own X display behind its own noVNC port —
            // pointing every tab at 6080 would show the submissions bot's
            // screen while claiming to show another's.
            const vnc = document.getElementById('novnc-link');
            if (vnc) vnc.href = `http://54.189.175.233:${BOT_NOVNC[bot]}/vnc.html` + (VNC_PW ? '?autoconnect=true&resize=scale' + vncPw() : '');
            if (typeof syncLiveScreen === 'function') syncLiveScreen();
            if (typeof renderRunStatus === 'function') { try { renderRunStatus(); } catch (e) {} }
            // Tab styling: which are on the bar, which is the active one.
            layoutTabs();
            // Show/hide task-type optgroups + options
            document.querySelectorAll('#task-type [data-bot]').forEach(el => {
                const owners = (el.dataset.bot || '').split(/\s+/).filter(Boolean);
                const mine = owners.includes(bot);
                el.hidden = !mine;
                el.disabled = !mine;
            });
            // Pick the first visible option for this bot
            const sel = document.getElementById('task-type');
            const firstVisible = Array.from(sel.options).find(o => !o.hidden);
            if (firstVisible) { sel.value = firstVisible.value; updateTaskTemplate(); }
            renderActions(bot);
            const df = document.getElementById('date-filter');
            if (df) df.hidden = (bot === 'eob' || bot === 'denials' || bot === 'priority' || bot === 'reminders' || bot === 'posting' || bot === 'encounters' || bot === 'claimlogs' || bot === 'surveillance' || bot === 'payerstatus' || bot === 'reimbursement');
            const numLabel = document.getElementById('hero-num-label');
            if (numLabel) { numLabel.hidden = false; numLabel.textContent = bot === 'eob' ? ' need attention,' : ' claims to send'; }
            const heroOf = document.getElementById('hero-of');
            if (heroOf) heroOf.hidden = (bot !== 'eob');
            // The headline counts something different per bot: what each has
            // sent, or — for Remittance — how many checks the three sources
            // agree on (a copy on file, cashed, posted in eCW, amounts equal).
            const denom = document.getElementById('hero-denom-label');
            if (denom) denom.textContent = bot === 'eob'
                ? 'checks compared: copy · Blue Shield · eCW' : 'claims';
            const pctLabel = document.getElementById('hero-pct-label');
            if (pctLabel) pctLabel.textContent = bot === 'eob' ? 'posted & matching' : 'ready to upload';
            const remLabel = document.getElementById('hero-remaining-label');
            if (remLabel) remLabel.textContent = bot === 'eob' ? 'eCW not checked yet' : 'still missing documents';
            // Remittance works per check, not per claim document — the claims
            // table's HCFA / IV note / progress-note columns mean nothing
            // there — so each tab shows exactly one main panel.
            const chkSec = document.getElementById('checks-section');
            if (chkSec) chkSec.hidden = (bot !== 'eob');
            const claimsSec = document.getElementById('claims-section-submissions');
            if (claimsSec) claimsSec.hidden = (bot === 'eob' || bot === 'denials' || bot === 'priority' || bot === 'reminders' || bot === 'posting' || bot === 'encounters' || bot === 'claimlogs' || bot === 'surveillance' || bot === 'payerstatus' || bot === 'reimbursement');
            if (bot === 'eob' && typeof loadChecks === 'function') loadChecks();
            // Denials: eCW's denied claims with the SOP's answer, one panel.
            const denSec = document.getElementById('denials-section');
            if (denSec) denSec.hidden = (bot !== 'denials');
            // Reminders: checks mailed to patients, one panel.
            const remSec = document.getElementById('reminders-section');
            if (remSec) remSec.hidden = (bot !== 'reminders');
            if (bot === 'reminders') {
                if (numLabel) numLabel.textContent = ' checks with patients,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'with a reminder due now';
                if (pctLabel) pctLabel.textContent = 'due now';
                if (remLabel) remLabel.textContent = 'past the deadline';
                if (typeof loadReminders === 'function') loadReminders();
            }
            // Priority: open claims by aging, one panel.
            const priSec = document.getElementById('priority-section');
            if (priSec) priSec.hidden = (bot !== 'priority');
            if (bot === 'priority') {
                if (numLabel) numLabel.textContent = ' open claims,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'overdue past their SLA';
                if (pctLabel) pctLabel.textContent = 'overdue';
                if (remLabel) remLabel.textContent = 'within SLA';
                if (typeof loadPriority === 'function') loadPriority();
            }
            if (bot === 'denials') {
                if (numLabel) numLabel.textContent = ' denied claims,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'with an SOP action';
                if (pctLabel) pctLabel.textContent = 'covered by the cheat sheet';
                if (remLabel) remLabel.textContent = 'need a person';
                if (typeof loadDenials === 'function') loadDenials();
            }
            // Posting (B10): the payments to enter and the bank, two panels.
            const postSec = document.getElementById('post-section');
            if (postSec) postSec.hidden = (bot !== 'posting');
            const bankSec = document.getElementById('bank-section');
            if (bankSec) bankSec.hidden = (bot !== 'posting');
            if (bot === 'posting') {
                if (numLabel) numLabel.textContent = ' payments ready to enter,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'checks in the queue';
                if (pctLabel) pctLabel.textContent = 'already posted';
                if (remLabel) remLabel.textContent = 'waiting for their deposit';
                if (typeof loadPostQueue === 'function') loadPostQueue();
                if (typeof loadBank === 'function') loadBank();
            }
            // Reimbursement (B09): should fight or no fight.
            const reimbSec = document.getElementById('reimbursement-section');
            if (reimbSec) reimbSec.hidden = (bot !== 'reimbursement');
            if (bot === 'reimbursement') {
                if (numLabel) numLabel.textContent = ' claims to fight,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'claims checked';
                if (pctLabel) pctLabel.textContent = 'looked at by a person';
                if (remLabel) remLabel.textContent = 'without data';
                if (typeof loadReimbursement === 'function') loadReimbursement();
            }
            // Payer Status (B06): what the portal says and what the bot proposes.
            const payerSec = document.getElementById('payerstatus-section');
            if (payerSec) payerSec.hidden = (bot !== 'payerstatus');
            if (bot === 'payerstatus') {
                if (numLabel) numLabel.textContent = ' proposals wait for a decision,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'claims looked up';
                if (pctLabel) pctLabel.textContent = 'of the proposals decided';
                if (remLabel) remLabel.textContent = 'need a person';
                if (typeof loadPayerStatus === 'function') loadPayerStatus();
            }
            // Surveillance (B04): the open claims that need someone.
            const survSec = document.getElementById('surveillance-section');
            if (survSec) survSec.hidden = (bot !== 'surveillance');
            if (bot === 'surveillance') {
                if (numLabel) numLabel.textContent = ' open claims need someone,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'open claims';
                if (pctLabel) pctLabel.textContent = 'followed up in time';
                if (remLabel) remLabel.textContent = 'not read yet';
                if (typeof loadSurveillance === 'function') loadSurveillance();
            }
            // Submission (B02): days in status against the TAT.
            const subSec = document.getElementById('submission-section');
            if (subSec) subSec.hidden = (bot !== 'claimlogs');
            if (bot === 'claimlogs') {
                if (numLabel) numLabel.textContent = ' claims past their TAT,';
                if (heroOf) heroOf.hidden = false;
                if (denom) denom.textContent = 'claims in the ledger';
                if (pctLabel) pctLabel.textContent = 'within their TAT';
                if (remLabel) remLabel.textContent = 'not read yet';
                if (typeof loadSubmission === 'function') loadSubmission();
            }
            // Encounters (B00): what is waiting for a claim.
            const encSec = document.getElementById('encounters-section');
            if (encSec) encSec.hidden = (bot !== 'encounters');
            if (bot === 'encounters') {
                if (numLabel) numLabel.textContent = ' encounters waiting for a claim,';
                if (heroOf) heroOf.hidden = true;
                if (pctLabel) pctLabel.textContent = 'locked notes only';
                if (remLabel) remLabel.textContent = 'claims created, last run';
                if (typeof loadEncounters === 'function') loadEncounters();
            }
            const fldSec = document.getElementById('folders-section');
            if (fldSec) fldSec.hidden = (bot !== 'eob');
            if (bot === 'eob' && typeof loadFolders === 'function') loadFolders();
            // Re-render from the claims already loaded, THEN refetch. The
            // table used to keep showing the previous tab's claims until the
            // next full fetch came back.
            if (window._allClaims) {
                const cached = applyDateFilter(claimsForActiveBot(window._allClaims));
                renderStats(cached);
                renderPipeline(cached);
                renderClaims(cached);
            }
            if (typeof loadCounts === 'function') loadCounts();
            if (typeof loadData === 'function') loadData();
            // Refresh logs for the new service
            clearLogs('switched to ' + bot);
            loadLogs();
        }

        

        async function sendTask() {
            const selected = document.getElementById('task-type').value;
            let payload;
            try {
                payload = JSON.parse(document.getElementById('task-payload').value);
            } catch (e) {
                showToast('Invalid JSON payload', 'error');
                return;
            }
            // Translate the dropdown value into {task_type, stage?} via TASK_DISPATCH if mapped,
            // otherwise the dropdown value IS the task_type.
            const dispatch = TASK_DISPATCH[selected];
            if (dispatch) {
                payload.task_type = dispatch.task_type;
                if (dispatch.stage !== undefined) payload.stage = dispatch.stage;
            } else {
                payload.task_type = selected;
            }
            // Add test claim ID if specified
            const testClaimId = (document.getElementById('test-claim-id').value || '').trim();
            if (testClaimId) {
                payload.test_claim_id = testClaimId;
                payload.testing_mode = true;
            }
            await postTask(payload, payload.task_type);
        }

        async function deleteAllClaims() {
            if (!confirm('⚠️ DELETE all claims from the database? This cannot be undone. The next pipeline run will rediscover claims from ECW.')) return;
            try {
                const res = await fetch('/api/delete-all-claims', { method: 'POST' });
                const data = await res.json();
                if (data.success) {
                    showToast(data.message + ' \\u2713', 'success');
                    setTimeout(loadData, 500);
                } else {
                    showToast('Delete failed: ' + data.error, 'error');
                }
            } catch (e) {
                showToast('Delete failed: ' + e.message, 'error');
            }
        }

        // ── Stage classification for each claim ──
        function getStageKey(state) {
            for (const [key, stage] of Object.entries(PIPELINE_STAGES)) {
                if (stage.states.includes(state)) return key;
            }
            return 'documentation';
        }

        function getStagePill(state, c) {
            const key = getStageKey(state);
            let label = PIPELINE_STAGES[key]?.label || 'Unknown';
            // A claim in the documentation stage with nothing stored — no
            // HCFA, no IV Note — is not documented yet, whatever its state
            // number says (2026-09-19: 24 IV claims read "Documentation
            // Completed" with every column empty).
            if (key === 'documentation' && c && !c.hcfa_s3_path && !c.prog_notes_s3_path) {
                return `<span class="state-pill pending" title="State ${state}: no HCFA and no IV Note stored yet — run Get documentation from eCW with this claim's number">Documentation Pending</span>`;
            }
            // Say what actually holds the packet back — and when nothing does.
            if (key !== 'submitted' && c) {
                const missing = missingFor(c);
                if (missing.length) return `<span class="state-pill pending" title="State ${state}: SympliSend needs these">${missing.join(' + ')} missing</span>`;
                return `<span class="state-pill ready" title="State ${state}: HCFA + IV Note + subscriber ID on file"${c.encounter_file_s3_path ? '' : ' data-np="1"'}>Ready to upload${c.encounter_file_s3_path ? '' : ' · no Progress Note'}</span>`;
            }
            return `<span class="state-pill ${key}">${label}</span>`;
        }

        // Manual override: flag a claim as not needing a Progress Note (e.g.,
        // diagnostic-only CPT mix). Posts to /api/claim/<cid>/skip_progress_note.
        async function skipProgressNote(claimId, skip) {
            const action = skip ? 'mark as NOT needing a Progress Note' : 'undo the override';
            if (!confirm(`Claim ${claimId}: ${action}?`)) return;
            try {
                const res = await fetch(`/api/claim/${claimId}/skip_progress_note`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ skip: skip }),
                });
                const data = await res.json();
                if (!res.ok) { alert('Failed: ' + (data.error || res.status)); return; }
                loadData();
            } catch (e) {
                alert('Error: ' + e.message);
            }
        }

        // Manual upload of a progress note PDF for a claim that the bot couldn't
        // capture. Opens a file picker, POSTs to /api/encounter_file/<cid>/upload.
        function uploadEncounterFile(claimId) {
            const input = document.createElement('input');
            input.type = 'file';
            input.accept = 'application/pdf,.pdf';
            input.style.display = 'none';
            document.body.appendChild(input);
            input.onchange = async () => {
                const file = input.files && input.files[0];
                document.body.removeChild(input);
                if (!file) return;
                if (!file.name.toLowerCase().endsWith('.pdf')) {
                    alert('Please choose a PDF file.');
                    return;
                }
                const fd = new FormData();
                fd.append('file', file);
                try {
                    const res = await fetch(`/api/encounter_file/${claimId}/upload`, { method: 'POST', body: fd });
                    const data = await res.json();
                    if (!res.ok) { alert('Upload failed: ' + (data.error || res.status)); return; }
                    alert(`✅ Uploaded progress note for claim ${claimId} (${data.size} bytes)`);
                    loadData();  // refresh table
                } catch (e) {
                    alert('Upload error: ' + e.message);
                }
            };
            input.click();
        }

        // Progress Note Date — prefer the Rx Start Date parsed from the IV Note
        // (iv_note_rx_start_date, stored as YYYY-MM-DD). This is the date used to
        // look up the progress note in ECW, and it's available even when the
        // encounter PDF capture failed. Fall back to encounter_date (MM/DD/YYYY)
        // when no IV Note Rx date was parsed yet. Cell is clickable to edit.
        function formatProgNoteDate(c) {
            const rx = c.iv_note_rx_start_date;
            let shown = '—';
            if (rx) {
                const m = String(rx).match(/^(\d{4})-(\d{2})-(\d{2})/);
                shown = m ? `${m[2]}/${m[3]}/${m[1]}` : rx;
            } else if (c.encounter_date) {
                shown = c.encounter_date;
            }
            const cid = c.claim_id;
            return `<span style="cursor:pointer;" onclick="editProgNoteDate('${cid}', '${rx || ''}')" title="Click to edit">${shown} <span style="color:var(--info);font-size:9px;">✏️</span></span>`;
        }

        // Manual edit of Progress Note Date (iv_note_rx_start_date in DDB).
        // Prompts user for MM/DD/YYYY, POSTs to /api/claim/<cid>/prog_note_date.
        async function editProgNoteDate(claimId, currentIso) {
            // Show current as MM/DD/YYYY in the prompt for clarity.
            let prefill = '';
            if (currentIso) {
                const m = String(currentIso).match(/^(\d{4})-(\d{2})-(\d{2})/);
                if (m) prefill = `${m[2]}/${m[3]}/${m[1]}`;
                else prefill = currentIso;
            }
            const val = prompt(`Progress Note Date for claim ${claimId} (MM/DD/YYYY, blank to clear):`, prefill);
            if (val === null) return;  // cancel
            try {
                const res = await fetch(`/api/claim/${claimId}/prog_note_date`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ date: val.trim() }),
                });
                const data = await res.json();
                if (!res.ok) { alert('Update failed: ' + (data.error || res.status)); return; }
                loadData();
            } catch (e) {
                alert('Update error: ' + e.message);
            }
        }

        // New submissions and resubmissions are separate bots with separate
        // queues, displays and browser profiles, so each tab shows only its own
        // claims. Anything not explicitly marked a resubmission counts as a new
        // submission — an unclassified claim belongs with the first-time work.
        function claimsForActiveBot(claims) {
            const isResub = c => /resub/i.test(c.submission_type || '');
            if (window.activeBot === 'resubmissions') return claims.filter(isResub);
            if (window.activeBot === 'submissions') return claims.filter(c => !isResub(c));
            if (window.activeBot === 'eob' || window.activeBot === 'denials' || window.activeBot === 'priority' || window.activeBot === 'reminders' || window.activeBot === 'posting' || window.activeBot === 'encounters' || window.activeBot === 'claimlogs' || window.activeBot === 'surveillance' || window.activeBot === 'payerstatus' || window.activeBot === 'reimbursement') return [];  // those tabs show their own tables
            return claims;
        }

        // ---- MFA relay ----
        // Blue Shield e-mails a 2-step code at every fresh login; when Gmail
        // cannot be read, the bot waits a few minutes for one typed here.
        async function sendMfaCode() {
            const inp = document.getElementById('mfa-code');
            const st = document.getElementById('mfa-status');
            const code = (inp.value || '').replace(/\D/g, '');
            if (code.length < 4) { st.textContent = 'type the digits first'; return; }
            st.textContent = 'sending…';
            try {
                const res = await fetch('/api/mfa-code', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({code})
                });
                const data = await res.json();
                st.textContent = data.success ? `✅ code delivered ${data.submitted_at}` : ('❌ ' + (data.error || 'failed'));
                if (data.success) inp.value = '';
            } catch (e) {
                st.textContent = '❌ ' + e;
            }
        }

        // ---- Live screen (noVNC, embedded) ----
        // Follows the active bot tab: Intake :6080, Follow-up :6081,
        // Remittance :6083. Interactive: a person can take over the bot's browser
        // (type a code, close a dialog) — the bot is not paused by it.
        function liveScreenUrl() {
            const bot = window.activeBot || 'submissions';
            const port = BOT_NOVNC[bot] || 6080;
            return `http://54.189.175.233:${port}/vnc.html?autoconnect=true&resize=scale&reconnect=true` + vncPw();
        }
        function syncLiveScreen() {
            const panel = document.getElementById('live-screen');
            if (!panel || panel.hidden) return;
            const url = liveScreenUrl();
            const fr = document.getElementById('live-screen-frame');
            if (fr && fr.src !== url) fr.src = url;
            const a = document.getElementById('live-screen-open');
            if (a) a.href = url;
            const t = document.getElementById('live-screen-title');
            const name = (typeof BOT_NAMES !== 'undefined' && BOT_NAMES[window.activeBot]) || window.activeBot || '';
            if (t) t.textContent = `🖥️ Live screen · ${name}`;
        }
        function toggleLiveScreen() {
            const panel = document.getElementById('live-screen');
            if (!panel) return;
            panel.hidden = !panel.hidden;
            if (panel.hidden) {
                const fr = document.getElementById('live-screen-frame');
                if (fr) fr.src = 'about:blank';
            } else {
                syncLiveScreen();
            }
            try { localStorage.setItem('liveScreen', panel.hidden ? '0' : '1'); } catch (e) {}
        }
        try { if (localStorage.getItem('liveScreen') === '1') setTimeout(toggleLiveScreen, 300); } catch (e) {}

        // ---- Checks (Remittance) ----
        // One row per check number: the copy we hold, Blue Shield's word,
        // eCW's payment, and the verdict. Filters are client-side.
        window._checksFilter = window._checksFilter || 'mismatch';
        const CHECK_FILTERS = [['last run', '🧪 Last run'], ['mismatch', '⚠ Needs attention'], ['all', 'All'], ['posted', 'Posted'], ['unposted', 'Unposted'],
                               ['not in eCW', 'Not in eCW'], ['not cashed', 'Not cashed'], ['eCW not checked', 'eCW not checked'],
                               ['other payer', 'Other payer'], ['no copy', 'No copy'], ['tracker no scan', 'In tracker, no scan'], ['in tracker', 'In tracker'], ['amounts', 'Amounts differ'], ['misread', 'Possible misread']];
        // "Needs attention" — the same definition as the team view: what a
        // person must act on. Cashed but not in eCW, entered but unposted, a
        // cashed check with no copy, amounts that disagree. Copy-only checks
        // (other payers), not-yet-cashed ones and an unread eCW are shown in
        // their own tiles, not counted here.
        const checkMismatch = r => ['not in eCW', 'unposted', 'unposted negative'].includes(r.verdict)
            || (r.flags || []).some(f => String(f).startsWith('no copy') || String(f).startsWith('in tracker, no scan') || String(f).startsWith('amounts differ') || String(f).startsWith('possible misread')
                                         || String(f).startsWith('cashed by patient') || String(f).startsWith('missing, ask Blue Shield'));
        // The rows the last run wrote: its targets (a test of 1), else
        // whatever carries the last reconciliation's timestamp.
        const inLastRun = (r, sm) => {
            const lr = sm.last_run || {};
            if ((lr.targets || []).length) return lr.targets.includes(String(r.check_number));
            return !!sm.reconciled_at && r.reconciled_at === sm.reconciled_at;
        };
        const RUN_STEPS = [['blue_shield', 'Blue Shield'], ['copies', 'Copies'], ['tracker', 'Tracker'], ['ecw', 'eCW'], ['era', 'ERA'], ['verdict', 'Verdict'], ['done', 'Done']];
        function setChecksFilter(f) { window._checksFilter = f; window._checksFilterChosen = true; renderChecks(); }
        function renderChecks() {
            const body = document.getElementById('checks-body');
            const meta = document.getElementById('checks-meta');
            const filt = document.getElementById('checks-filters');
            const data = window._checksData || {rows: [], summary: {}};
            const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
            const sm = data.summary || {};
            const lr = sm.last_run || {};
            // After a targeted run the tab opens on its check(s); the
            // operator's own choice of filter sticks for the session.
            if (!window._checksFilterChosen) window._checksFilter = (lr.targets || []).length ? 'last run' : 'mismatch';
            const mism = data.rows.filter(checkMismatch).length;
            const matching = data.rows.filter(r => r.verdict === 'posted' && !(r.flags || []).some(f => f !== 'other payer')).length;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            if (meta) meta.textContent = data.rows.length
                ? `${nf(sm.checks)} checks · ${sm.reconciled_at ? 'last reconciled ' + sm.reconciled_at : 'no reconciliation yet'}` : '';
            // The headline: what a person must act on, out of everything compared.
            if (window.activeBot === 'eob') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const total = data.rows.length;
                const of = document.getElementById('hero-of');
                if (of) of.hidden = false;
                set('hero-submitted', nf(mism));
                set('hero-total', nf(total));
                set('hero-pct', (total ? Math.round(matching / total * 100) : 0) + '%');
                set('hero-pct-label', 'posted & matching');
                set('hero-remaining', nf(sm.ecw_unchecked));
                set('hero-remaining-label', 'eCW not checked yet');
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (total ? Math.round(matching / total * 100) : 0) + '%';
            }
            const runEl = document.getElementById('checks-run');
            if (runEl) {
                const running = lr.started_at && !(lr.steps || {}).done;
                const chip = (label, text) => `<span style="display:inline-block;margin-right:10px"><strong>${esc(label)}:</strong> ${esc(text)}</span>`;
                runEl.innerHTML = lr.started_at ? [
                    `<span style="display:inline-block;margin-right:10px">${running ? '⏳ <strong>Run in progress</strong>' : '✔ <strong>Last run</strong>'} · ${esc(lr.mode || 'run')}${(lr.targets || []).length ? ' · check ' + esc(lr.targets.join(', ')) : ''} · ${esc(lr.started_at)}</span>`,
                    ...RUN_STEPS.filter(([k]) => (lr.steps || {})[k] && k !== 'done').map(([k, label]) => chip(label, lr.steps[k])),
                ].join('') : '';
            }
            // The tiles are the filter: one click, one question.
            const tiles = document.getElementById('checks-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._checksFilter === f ? ' on' : ''}" onclick="setChecksFilter('${f}')" style="border-color:${window._checksFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                tiles.innerHTML = data.rows.length ? [
                    tile('need attention', mism, 'mismatch', 'var(--bad)', 'a person must act'),
                    tile('cashed, not in eCW', sm.not_in_ecw, 'not in eCW', 'var(--bad)', 'enter the payment'),
                    tile('entered, unposted', sm.unposted, 'unposted', 'var(--warning)', 'finish posting'),
                    tile('no copy of the check', sm.no_copy, 'no copy', 'var(--bad)', 'cashed, nobody logged it'),
                    tile('in tracker, no scan', sm.tracker_no_scan, 'tracker no scan', 'var(--warning)', 'logged as received, scan missing'),
                    tile('amounts differ', sm.amount_mismatch, 'amounts', 'var(--warning)', 'check which is right'),
                    ...(sm.possible_misread ? [tile('possible misread', sm.possible_misread, 'misread', 'var(--warning)', 'one digit apart, same amount')] : []),
                    tile('posted & matching', matching, 'posted', 'var(--success)', 'nothing to do'),
                    tile('not cashed yet', sm.not_cashed, 'not cashed', 'var(--text-muted)', 'wait for the bank'),
                    tile('other payer', sm.other_payer, 'other payer', 'var(--text-muted)', 'not a Blue Shield check'),
                    tile('eCW not checked', sm.ecw_unchecked, 'eCW not checked', 'var(--info)', 'run again'),
                    ...(sm.unposted_negative ? [tile('unposted under zero', sm.unposted_negative, 'unposted negative', 'var(--bad)', 'adjusted payment or overpayment?')] : []),
                    tile('835 in eCW, not posted', sm.era_unposted, '835 unposted', 'var(--vio2)', 'payer sent it, nobody posted'),
                    tile('835 unposted, payment in eCW', sm.era_paid_in_ecw, '835 paid', 'var(--warning)', 'E-post would enter it twice'),
                    tile('835 unposted, no payment in eCW', sm.era_no_payment, '835 not paid', 'var(--vio2)', 'nothing entered for this check'),
                    ...(sm.era_not_looked ? [tile('835 unposted, eCW not looked up', sm.era_not_looked, '835 not looked', 'var(--info)', 'run the reconciliation again')] : []),
                    tile('in the tracker', sm.in_tracker, 'in tracker', 'var(--info)', 'the team logged it as received'),
                    tile('cashed by patient', sm.bs_cashed_patient, 'bs:cashed by patient', 'var(--bad)', 'Blue Shield check, bill the patient'),
                    tile('missing, ask Blue Shield to reissue', sm.bs_missing, 'bs:missing, ask Blue Shield to reissue', 'var(--bad)', 'issued 45+ days ago, never cashed'),
                    tile('cashed by Helixona', sm.bs_cashed_helixona, 'bs:cashed by Helixona', 'var(--success)', 'Blue Shield checks in hand'),
                    tile('Blue Shield checks sent', sm.bs_sent, 'bs:all', 'var(--info)', 'listed in the portal'),
                    ...((lr.targets || []).length ? [tile('last run', data.rows.filter(r => inLastRun(r, sm)).length, 'last run', 'var(--vio2)', 'the test just run')] : []),
                    tile('all checks', data.rows.length, 'all', 'var(--text-secondary)', ''),
                ].join('') : '';
                const depBad = (sm.deposits || []).filter(d => d.problem);
                if (depBad.length) tiles.innerHTML += `<div class="chk-tile" title="${esc(depBad.map(d => d.file + ' — ' + d.problem).join(' | '))}" style="border-color:var(--bdr);cursor:default"><div class="chk-tile-n" style="color:var(--warning)">${nf(depBad.length)}</div><div class="chk-tile-l">deposits that do not add up</div><div class="chk-tile-m">hover for the file</div></div>`;
                if (sm.unreadable) tiles.innerHTML += `<div class="chk-tile" title="${esc((sm.unreadable_files || []).map(u => u.file + ' — ' + u.problem).join(' | '))}" style="border-color:var(--bdr);cursor:default"><div class="chk-tile-n" style="color:var(--warning)">${nf(sm.unreadable)}</div><div class="chk-tile-l">scans not read</div><div class="chk-tile-m">tried again next run</div></div>`;
            }
            if (!body) return;
            const f = window._checksFilter;
            const rows = data.rows.filter(r => f === 'all' ? true
                : f.startsWith('bs:') ? (f === 'bs:all' ? !!r.in_blue_shield : r.bs_bucket === f.slice(3))
                : f === 'last run' ? inLastRun(r, sm)
                : f === 'mismatch' ? checkMismatch(r)
                : f === 'posted' ? (r.verdict === 'posted' && !(r.flags || []).some(x => x !== 'other payer'))
                : f === 'no copy' ? (r.flags || []).some(x => x.startsWith('no copy'))
                : f === 'tracker no scan' ? (r.flags || []).some(x => x.startsWith('in tracker, no scan'))
                : f === 'in tracker' ? !!r.in_tracker
                : f === 'other payer' ? (r.flags || []).some(x => x === 'other payer')
                : f === '835 unposted' ? (r.flags || []).some(x => x.startsWith('835 in eCW'))
                : f === '835 paid' ? (r.flags || []).some(x => x === 'ERA unposted, payment already in eCW')
                : f === '835 not paid' ? (r.flags || []).some(x => x === 'ERA unposted, no payment in eCW')
                : f === '835 not looked' ? (r.flags || []).some(x => x.startsWith('ERA unposted, eCW not looked up'))
                : f === 'amounts' ? (r.flags || []).some(x => x.startsWith('amounts differ'))
                : f === 'misread' ? (r.flags || []).some(x => x.startsWith('possible misread'))
                : r.verdict === f);
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="7" class="empty-state">${data.rows.length ? 'Nothing under this tile.' : 'No reconciliation yet. Use <strong>▶ Run → Reconcile all checks</strong> (or <strong>Test one check</strong>) on the right. If the log stops at Blue Shield’s 2-step, type the e-mailed code in the <strong>Blue Shield code</strong> box.'}</td></tr>`;
                return;
            }
            const color = v => v === 'posted' ? 'var(--success)' : v === 'unposted' ? 'var(--warning)' : v === 'unposted negative' ? 'var(--bad)' : v === 'not in eCW' ? 'var(--bad)' : v === 'eCW not checked' ? 'var(--info)' : v === '835 only' ? 'var(--vio2)' : 'var(--text-muted)';
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '')).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const todo = r => {
                const out = [];
                const flags = r.flags || [];
                if (r.verdict === 'not in eCW') out.push(`<strong>Enter the payment in eCW</strong>${r.has_copy ? ` — the scan is in ${esc(r.copy_folder || 'SharePoint')}` : ''}.`);
                if (r.verdict === 'unposted') out.push(`<strong>Finish posting</strong>${r.ecw_unposted ? ' ' + money(r.ecw_unposted) : ''} in eCW.`);
                if (r.verdict === 'unposted negative') out.push(`eCW shows <strong>${esc(r.ecw_unposted)} unposted — under zero</strong>: more was applied than the check holds. An adjusted payment without its reversal, or an overpayment. <strong>Look at the payment in eCW.</strong>`);
                if (flags.includes('ERA unposted, payment already in eCW')) out.push('eCW holds this check’s 835 unposted <strong>and already has the payment</strong> (entered by hand). <strong>Do not E-post it</strong> — it would enter the payment twice.');
                if (flags.includes('ERA unposted, no payment in eCW')) out.push('eCW holds this check’s 835 unposted and <strong>has no payment for it</strong>.');
                if (flags.some(x => x.startsWith('cashed by patient'))) out.push(`<strong>The patient cashed this check</strong>${r.bs_patients ? ' (' + esc(r.bs_patients) + ')' : ''} — bill the patient.`);
                if (flags.some(x => x.startsWith('missing, ask Blue Shield'))) out.push(`Issued ${esc(r.bs_date || '')}, never cashed, not received — <strong>ask Blue Shield to reissue</strong>.`);
                if (flags.some(x => x.startsWith('no copy'))) out.push('<strong>Scan the check</strong> into SharePoint › Insurance Checks — the tracker does not list it either.');
                if (flags.some(x => x.startsWith('in tracker, no scan'))) out.push(`The tracker says it was received${r.tracker_received ? ' ' + esc(r.tracker_received) : ''}, but no folder holds its scan — <strong>find it or scan it</strong> into Insurance Checks.`);
                if (flags.some(x => x.startsWith('amounts differ'))) out.push('<strong>Check which amount is right</strong>: copy, Blue Shield and eCW disagree.');
                const mis = flags.find(x => x.startsWith('possible misread'));
                if (mis) out.push(`<strong>Look at the scan</strong>: ${esc(mis)} — same amount, one digit apart. Probably one check, not two.`);
                if (r.verdict === '835 only') out.push('<strong>eCW holds the 835 but nothing else knows this payment</strong>. Confirm the check reached Helixona, then post it.');
                if (flags.some(x => x.startsWith('835 in eCW')) && r.verdict !== '835 only') out.push('eCW holds the 835 from the payer and it is <strong>not posted</strong>.');
                if (r.verdict === 'eCW not checked') out.push('eCW was not read for this check yet — <strong>run again</strong>.');
                if (r.verdict === 'not cashed') out.push('Issued, not cashed — wait for the bank.');
                if (!out.length) out.push('Nothing — the sources agree.');
                return out.join('<br>');
            };
            body.innerHTML = rows.map(r => {
                const amounts = [['copy', r.copy_amount], ['Blue Shield', r.bs_amount], ['eCW', r.ecw_amount], ['835', r.era_amount], ['tracker', r.tracker_amount]].filter(([, v]) => v);
                const differ = (r.flags || []).some(x => x.startsWith('amounts differ'));
                const amountCell = !amounts.length ? '<span style="color:var(--text-muted)">—</span>'
                    : differ ? amounts.map(([k, v]) => `<div style="font-size:11px">${money(v)} <span style="color:var(--text-muted)">${k}</span></div>`).join('')
                    : `<strong>${money(amounts[0][1])}</strong>`;
                const copyCell = r.has_copy
                    ? (r.copy_url ? `<a href="${esc(r.copy_url)}" target="_blank" title="${esc(r.copy_file)}">${esc(r.copy_folder || '')}</a>` : `<span title="${esc(r.copy_file)}">${esc(r.copy_folder || '')}</span>`)
                      + `<div style="font-size:11px;color:var(--text-muted)">${esc(String(r.copy_file || '').split('/').pop())}${r.deposit_file ? (r.deposit_slip === false ? ` · 📎 batch of ${esc(String((sm.deposits || []).find(d => d.file === r.deposit_file)?.count || ''))} checks` : ` · 🏦 deposit${r.deposit_date ? ' ' + esc(r.deposit_date) : ''} ${money(r.deposit_total)}`) + (r.copy_page ? ' · p.' + esc(String(r.copy_page)) : '') : (r.copy_page > 1 ? ' · p.' + esc(String(r.copy_page)) : '')}</div>`
                    : r.in_tracker ? '<span style="color:var(--warning);font-weight:600">✗ no scan</span>'
                    : '<span style="color:var(--bad);font-weight:600">✗ no copy</span>';
                const trackerCell = r.in_tracker
                    ? `<div style="font-size:11px;color:var(--info)" title="tracker ${esc(r.tracker_sheet || '')}${r.tracker_payer ? ' · ' + esc(r.tracker_payer) : ''}">📒 tracker${r.tracker_received ? ' · received ' + esc(r.tracker_received) : ''}${r.tracker_deposit ? ' · deposited ' + esc(r.tracker_deposit) : ''}${r.tracker_posted ? ' · posted: ' + esc(r.tracker_posted) : ''}</div>`
                    : '';
                const bucketColor = /patient|missing/.test(r.bs_bucket || '') ? 'var(--bad)' : /not on file|sent to/.test(r.bs_bucket || '') ? 'var(--warning)' : r.bs_bucket === 'cashed by Helixona' ? 'var(--success)' : 'var(--text-muted)';
                const bsCell = r.in_blue_shield
                    ? `${esc(r.bs_status || '—')}${r.cashed_date ? `<div style="font-size:11px;color:var(--text-muted)">cashed ${esc(r.cashed_date)}</div>` : r.bs_date ? `<div style="font-size:11px;color:var(--text-muted)">issued ${esc(r.bs_date)}</div>` : ''}`
                      + (r.bs_payee ? `<div style="font-size:11px;color:var(--text-muted)">paid to ${esc(r.bs_payee)}${r.bs_payee_kind && r.bs_payee_kind !== 'Helixona' ? ' (' + esc(r.bs_payee_kind) + ')' : ''}</div>` : '')
                      + (r.bs_bucket ? `<div style="font-size:11px;color:${bucketColor};font-weight:600">${esc(r.bs_bucket)}</div>` : '')
                    : '<span style="color:var(--text-muted)">other payer</span>';
                const eraCell = r.in_era
                    ? `<div style="font-size:11px;color:var(--vio2)" title="ERA file ${esc(r.era_file || '')} · ${esc(r.era_payer || '')}">835 unposted${r.era_amount ? ' ' + money(r.era_amount) : ''}${r.era_file ? ' · file ' + esc(r.era_file) : ''}</div>`
                    : '';
                const ecwCell = r.in_ecw
                    ? `on file${r.ecw_payment_id ? ' · #' + esc(r.ecw_payment_id) : ''}<div style="font-size:11px;color:var(--text-muted)">${r.ecw_posted ? 'posted ' + money(r.ecw_posted) : ''}${r.ecw_unposted && Number(r.ecw_unposted) > 0 ? ` · <span style="color:var(--warning)">unposted ${money(r.ecw_unposted)}</span>` : ''}</div>`
                    : r.verdict === 'eCW not checked' ? '<span style="color:var(--info)">not checked</span>' : '<span style="color:var(--text-muted)">not found</span>';
                return `
                <tr${inLastRun(r, sm) ? ' style="background:rgba(99,102,241,.06)"' : ''}>
                  <td title="checked ${esc(r.reconciled_at || '')}"><strong>${esc(r.check_full || r.check_number)}</strong>${inLastRun(r, sm) ? ' <span title="in the last run">🧪</span>' : ''}</td>
                  <td>${copyCell}${trackerCell}</td>
                  <td class="num">${amountCell}</td>
                  <td>${bsCell}</td>
                  <td>${ecwCell}${eraCell}</td>
                  <td><span class="verdict-pill" style="color:${color(r.verdict)}">● ${esc(r.verdict)}</span></td>
                  <td class="todo">${todo(r)}</td>
                </tr>`;
            }).join('');
        }
        // ---- Denials ----
        // One row per denied claim: what eCW shows, the reason codes read off
        // the claim, and the SOP cheat sheet's action. Filters are client-side.
        window._denialsFilter = window._denialsFilter || 'all';
        const DENIAL_KINDS = [['write off', 'Write off', 'var(--text-muted)', 'the SOP says write off the balance'],
                              ['inquiry', 'Send an inquiry', 'var(--info)', 'ask the payer to reprocess'],
                              ['appeal', 'Appeal', 'var(--warning)', 'send an appeal with the SOP letter'],
                              ['medical records', 'Send medical records', 'var(--warning)', 'medical necessity / documentation'],
                              ['recode', 'Recode and rebill', 'var(--vio2)', 'a coding change'],
                              ['review', 'Needs a person', 'var(--bad)', 'no rule fits, or several do']];
        function setDenialsFilter(f) { window._denialsFilter = f; renderDenials(); }
        function renderDenials() {
            const data = window._denials;
            if (!data) return;
            const sm = data.summary || {};
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const meta = document.getElementById('denials-meta');
            if (meta) meta.textContent = data.rows.length ? `${nf(sm.claims)} denied claims · ${sm.run_at ? 'last reviewed ' + sm.run_at : ''}` : '';
            if (window.activeBot === 'denials') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const total = data.rows.length, matched = Number(sm.matched || 0);
                set('hero-submitted', nf(total));
                set('hero-total', nf(matched));
                set('hero-pct', (total ? Math.round(matched / total * 100) : 0) + '%');
                set('hero-remaining', nf(total - matched));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (total ? Math.round(matched / total * 100) : 0) + '%';
            }
            const run = document.getElementById('denials-run');
            if (run) {
                const lr = sm.last_run || {};
                const steps = lr.steps || {}, order = lr.order || [];
                run.innerHTML = order.length ? `<strong>Last run</strong> ${esc(lr.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tiles = document.getElementById('denials-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._denialsFilter === f ? ' on' : ''}" onclick="setDenialsFilter('${f}')" style="border-color:${window._denialsFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                tiles.innerHTML = data.rows.length ? [
                    tile('denied claims', data.rows.length, 'all', 'var(--text-secondary)', 'in eCW since ' + (sm.since || '')),
                    ...DENIAL_KINDS.map(([k, label, color, meaning]) => tile(label, data.rows.filter(r => r.action_kind === k).length, k, color, meaning)),
                    tile('no reason code read', data.rows.filter(r => !(r.denial_codes || []).length).length, 'no codes', 'var(--info)', 'open the claim in eCW'),
                ].join('') : '';
            }
            const body = document.getElementById('denials-body');
            if (!body) return;
            const f = window._denialsFilter;
            const rows = data.rows.filter(r => f === 'all' ? true : f === 'no codes' ? !(r.denial_codes || []).length : r.action_kind === f);
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="8" class="empty-state">${data.rows.length ? 'Nothing under this tile.' : 'No review yet. Use <strong>▶ Run → Review denied claims in eCW</strong> on the right.'}</td></tr>`;
                return;
            }
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const kindColor = k => (DENIAL_KINDS.find(x => x[0] === k) || [])[2] || 'var(--text-muted)';
            body.innerHTML = rows.map(r => {
                // The bare number of a group code (16 next to CO-16) is for matching, not for reading.
                const codes = (r.denial_codes || []).filter((c, i, all) => !/^\d+$/.test(c) || !all.some(g => g.endsWith('-' + c)));
                const hits = r.sop_matches || [];
                const sop = hits.length
                    ? hits.map(h => `<div style="margin-bottom:4px"><span style="color:${kindColor(h.kind)};font-weight:600">${esc(h.kind)}</span> <span style="color:var(--text-muted);font-size:11px">SOP ${esc(h.sop_row)} · ${esc(h.drug || h.codes)} · ${esc(h.payer)}</span><div style="font-size:12px" title="${esc(h.action)}">${esc(String(h.action).slice(0, 220))}${String(h.action).length > 220 ? '…' : ''}</div></div>`).join('')
                    : `<span style="color:var(--bad);font-weight:600">no rule fits</span><div style="font-size:11px;color:var(--text-muted)">${codes.length ? 'a person decides' : 'read the reason on the claim first'}</div>`;
                return `
                <tr>
                  <td><strong>${esc(r.claim_id)}</strong></td>
                  <td>${esc(r.patient || '—')}<div style="font-size:11px;color:var(--text-muted)">${esc(r.dos || '')}</div></td>
                  <td>${esc(r.payer || '—')}</td>
                  <td>${esc((r.cpt_codes || []).join(', ') || r.cpt || '—')}</td>
                  <td class="num">${money(r.charges)}<div style="font-size:11px;color:var(--text-muted)">${r.balance ? 'balance ' + money(r.balance) : ''}</div></td>
                  <td>${esc(r.ecw_status || r.ecw_status_filter || '—')}</td>
                  <td>${codes.length ? codes.map(c => `<span class="verdict-pill" style="color:var(--warning)">${esc(c)}</span>`).join(' ') : (r.nothing_posted ? '<span class="verdict-pill" style="color:var(--text-muted)" title="No payment or adjustment is posted on this claim in eCW — the 835 denial was never posted, so there are no reason codes to read">nothing posted</span>' : '<span style="color:var(--text-muted)">not read</span>')}${r.denial_text ? `<div style="font-size:11px;color:var(--text-muted)" title="${esc(r.denial_text)}">${esc(String(r.denial_text).slice(0, 120))}</div>` : ''}</td>
                  <td>${sop}</td>
                </tr>`;
            }).join('');
        }
        async function loadDenials() {
            try {
                const res = await fetch('/api/denials');
                const data = await res.json();
                if (data.error) { console.warn('denials', data.error); return; }
                window._denials = data;
                renderDenials();
            } catch (e) { console.warn('denials', e); }
        }

        // ---- Payments to enter in eCW (B10) ----
        window._postFilter = window._postFilter || 'work';
        const POST_STAGE = {'ready': 'var(--success)', 'EOB missing': 'var(--warning)', 'needs a person': 'var(--bad)', 'held': 'var(--warning)',
                            '$0 EOB': 'var(--info)', 'waiting for deposit': 'var(--text-muted)', 'other payer': 'var(--info)',
                            'posted': 'var(--text-muted)', 'voided': 'var(--text-muted)'};
        function setPostFilter(f) { window._postFilter = f; renderPostQueue(); }
        function renderPostQueue() {
            const data = window._postQueue;
            if (!data) return;
            const sm = data.summary || {};
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const work = r => ['ready', 'EOB missing', 'needs a person', 'held'].includes(r.stage);
            const meta = document.getElementById('post-meta');
            if (meta) meta.textContent = data.rows.length ? `${nf(sm.ready)} ready · ${money(sm.ready_amount)} · ${nf(sm.waiting_for_deposit)} waiting for their deposit` : '';
            if (window.activeBot === 'posting') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const total = data.rows.length, posted = sm.posted || 0;
                set('hero-submitted', nf(sm.ready)); set('hero-total', nf(total));
                set('hero-pct', (total ? Math.round(posted / total * 100) : 0) + '%'); set('hero-remaining', nf(sm.waiting_for_deposit));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (total ? Math.round(posted / total * 100) : 0) + '%';
            }
            const tiles = document.getElementById('post-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._postFilter === f ? ' on' : ''}" onclick="setPostFilter('${f}')" style="border-color:${window._postFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                tiles.innerHTML = data.rows.length ? [
                    tile('to work', data.rows.filter(work).length, 'work', 'var(--text-secondary)', 'ready, missing, held'),
                    tile('ready to post', sm.ready, 'ready', 'var(--success)', money(sm.ready_amount) + ' · deposited, EOB saved'),
                    tile('EOB missing', sm.EOB_missing, 'EOB missing', 'var(--warning)', 'deposited · the next daily run downloads it'),
                    tile('needs a person', sm.needs_a_person, 'needs a person', 'var(--bad)', 'in eCW, not finished'),
                    tile('held', sm.held, 'held', 'var(--warning)', 'the plan is not complete'),
                    tile('$0 EOBs', sm.zero, '$0 EOB', 'var(--info)', 'no check · steps to define'),
                    tile('waiting for deposit', sm.waiting_for_deposit, 'waiting for deposit', 'var(--text-muted)', money(sm.waiting_for_deposit_amount) + ' · not in the tracker'),
                    tile('other payers', sm.other_payer, 'other payer', 'var(--info)', 'EOB in the scan · by hand for now'),
                    tile('posted', sm.posted, 'posted', 'var(--text-muted)', money(sm.posted_amount)),
                ].join('') : '';
            }
            const body = document.getElementById('post-body');
            if (!body) return;
            const f = window._postFilter;
            const rows = data.rows.filter(r => f === 'work' ? work(r) : r.stage === f).slice(0, 500);
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="7" class="empty-state">${data.rows.length ? 'Nothing under this tile.' : 'Nothing yet. Run <strong>▶ Run → Daily run</strong>.'}</td></tr>`;
                return;
            }
            body.innerHTML = rows.map(r => `
                <tr>
                  <td><span class="verdict-pill" style="color:${POST_STAGE[r.stage] || 'var(--text-muted)'};font-weight:700">${esc(r.stage)}</span></td>
                  <td><strong>${esc(r.check_as_printed || r.check)}</strong><div style="font-size:11px;color:var(--text-muted)">${esc(r.check_date || '')}${r.payment_id ? ' · eCW payment ' + esc(r.payment_id) : ''}</div></td>
                  <td>${esc(r.payer || '')}<div style="font-size:11px;color:var(--text-muted)">${esc((r.patients || []).join(' · '))}${(r.claim_ids || []).length ? ' · claim ' + esc(r.claim_ids.join(', ')) : ''}</div></td>
                  <td class="num">${money(r.amount)}${r.approve_to_pay && r.approve_to_pay !== r.amount ? `<div style="font-size:11px;color:var(--text-muted)">${money(r.approve_to_pay)} approved</div>` : ''}</td>
                  <td>${r.in_tracker ? '<span style="color:var(--success)">deposited</span>' : '<span style="color:var(--text-muted)">not yet</span>'}<div style="font-size:11px;color:var(--text-muted)">${r.tracker_deposit ? 'dep. ' + esc(r.tracker_deposit) : ''}${r.tracker_received ? ' · rcvd ' + esc(r.tracker_received) : ''}</div></td>
                  <td>${r.eob_file ? `<a class="file-link" href="/api/eob_pdf/${esc(r.check)}" target="_blank" rel="noopener" title="The EOB saved from the payer's portal">EOB</a>` : r.has_eob ? '<span style="color:var(--success)">in the scan</span>' : '<span style="color:var(--warning)">not saved</span>'}${r.scan_url ? `<a class="file-link" href="${esc(r.scan_url)}" target="_blank" rel="noopener" title="${esc(r.scan_file || 'The scanned check in SharePoint')}">Check scan</a>` : ''}</td>
                  <td style="font-size:12px">${esc(r.reason || '')}${r.last_attempt ? `<div style="font-size:11px;color:var(--text-muted)">${esc(r.last_mode === 'post' ? 'post' : 'dry run')}: ${esc(r.last_attempt)} · ${esc(r.last_attempt_at || '')}${r.claim_status ? ' · status → ' + esc(r.claim_status) : ''}</div>` : ''}</td>
                </tr>`).join('');
        }
        async function loadPostQueue() {
            try {
                const res = await fetch('/api/post-queue');
                const data = await res.json();
                if (data.error) { console.warn('post-queue', data.error); return; }
                window._postQueue = data;
                renderPostQueue();
            } catch (e) { console.warn('post-queue', e); }
        }

        // ---- Bank reconciliation (B10) ----
        window._bankFilter = window._bankFilter || 'attention';
        const BANK_STATUS = {'matched · posted': 'var(--success)', 'matched · not posted': 'var(--warning)', 'unmatched': 'var(--bad)',
                             'ambiguous': 'var(--warning)', 'reversed': 'var(--bad)', 'reversal': 'var(--text-muted)',
                             'other income': 'var(--text-muted)', 'debit': 'var(--text-muted)'};
        function setBankFilter(f) { window._bankFilter = f; renderBank(); }
        function renderBank() {
            const data = window._bank;
            if (!data) return;
            const sm = data.summary || {};
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const needs = r => !r.resolved_at && ['matched · not posted', 'unmatched', 'ambiguous', 'reversed'].includes(r.status);
            const meta = document.getElementById('bank-meta');
            if (meta) meta.textContent = data.rows.length ? `${nf(sm.credits)} credits · ${money(sm.credits_amount)} · ${esc(sm.from || '')} → ${esc(sm.to || '')}` : '';
            const run = document.getElementById('bank-run');
            if (run) {
                const up = sm.last_upload || {};
                run.innerHTML = up.at ? `<strong>Last statement</strong> ${esc(up.file || '')} · ${esc(up.at)} · ${nf(up.transactions)} line(s), ${nf(up.added)} new` + (sm.checks_reconciled_at ? ` · <strong>checks as of</strong> ${esc(sm.checks_reconciled_at)}` : '') + (sm.accounted === false ? ' · <span style="color:var(--bad)">the buckets do not add up to the credits — tell the developer</span>' : '') : '';
            }
            const tiles = document.getElementById('bank-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._bankFilter === f ? ' on' : ''}" onclick="setBankFilter('${f}')" style="border-color:${window._bankFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                tiles.innerHTML = data.rows.length ? [
                    tile('need a person', data.rows.filter(needs).length, 'attention', 'var(--bad)', money(sm.variance) + ' not explained or not posted'),
                    tile('matched & posted', sm.posted, 'matched · posted', 'var(--success)', money(sm.posted_amount)),
                    tile('matched, not posted', sm.not_posted, 'matched · not posted', 'var(--warning)', money(sm.not_posted_amount) + ' · post in eCW'),
                    tile('unmatched', sm.unmatched, 'unmatched', 'var(--bad)', money(sm.unmatched_amount) + ' in the bank, unexplained'),
                    tile('ambiguous', sm.ambiguous, 'ambiguous', 'var(--warning)', 'more than one explanation'),
                    tile('reversed', sm.reversed, 'reversed', 'var(--bad)', money(sm.reversed_amount) + ' taken back'),
                    tile('not in bank', sm.not_in_bank, 'missing', 'var(--bad)', money(sm.not_in_bank_amount) + ' recorded, never credited'),
                    tile('other income', sm.other, 'other income', 'var(--text-muted)', 'cards and others, not reconciled here'),
                    tile('all lines', data.rows.length, 'all', 'var(--text-secondary)', ''),
                ].join('') : '';
            }
            const miss = document.getElementById('bank-missing');
            if (miss) {
                const list = (window._bankFilter === 'missing' || window._bankFilter === 'attention') ? (data.missing || []) : [];
                miss.innerHTML = list.length ? '<div style="font-size:12px;margin:10px 0 4px"><strong>Recorded as deposited, not in the bank</strong></div>' + list.map(m =>
                    `<div style="font-size:12px;padding:6px 0;border-top:1px solid var(--bdr)"><span class="verdict-pill" style="color:var(--bad)">not in bank</span> ${esc(m.date)} · <strong>${money(m.amount)}</strong> · ${esc(m.what)} · ${nf((m.items || []).length)} check(s): ${esc((m.items || []).slice(0, 8).join(', '))}${(m.items || []).length > 8 ? ' …' : ''}<div style="font-size:11px;color:var(--text-muted)">${esc(m.reason)}${m.file ? ' · ' + esc(m.file) : ''}</div></div>`).join('') : '';
            }
            const body = document.getElementById('bank-body');
            if (!body) return;
            const f = window._bankFilter;
            const rows = data.rows.filter(r => f === 'all' ? true : f === 'attention' ? needs(r) : f === 'missing' ? false : r.status === f);
            window._bankShown = rows;
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="7" class="empty-state">${data.rows.length ? (f === 'missing' ? 'See the list above.' : 'Nothing under this tile.') : 'No bank statement yet. Use <strong>⬆ Upload statement</strong> above.'}</td></tr>`;
                return;
            }
            body.innerHTML = rows.map((r, i) => `
                <tr>
                  <td>${esc(r.date)}</td>
                  <td>${esc(r.desc || '—')}<div style="font-size:11px;color:var(--text-muted)">${esc(r.kind)}${r.ref ? ' · ref ' + esc(r.ref) : ''}</div></td>
                  <td class="num">${money(r.amount)}</td>
                  <td><span class="verdict-pill" style="color:${BANK_STATUS[r.status] || 'var(--text-muted)'};font-weight:700">${esc(r.status)}</span></td>
                  <td>${(r.items || []).length ? `<strong>${nf(r.items.length)}</strong> item(s): ${esc(r.items.slice(0, 6).join(', '))}${r.items.length > 6 ? ' …' : ''}` : ''}<div style="font-size:11px;color:var(--text-muted)">${r.rule ? 'by ' + esc(r.rule) + (r.note ? ' — ' + esc(r.note) : '') : ''}${r.reason ? (r.rule ? ' · ' : '') + esc(r.reason) : ''}${(r.payers || []).length ? ' · ' + esc(r.payers.join(', ')) : ''}</div></td>
                  <td class="num">${Number(r.variance) > 0 ? '<span style="color:var(--bad)">' + money(r.variance) + '</span>' : ''}</td>
                  <td>${r.resolved_at ? `<span style="font-size:11px;color:var(--success)">✓ ${esc(r.resolved_by || '')}</span><div style="font-size:11px;color:var(--text-muted)" title="${esc(r.resolved_note || '')}">${esc(r.resolved_at)}</div>` : (needs(r) ? `<button class="btn" onclick="reviewBank(${i})">Mark reviewed</button>` : '')}</td>
                </tr>`).join('');
        }
        async function loadBank() {
            try {
                const res = await fetch('/api/bank');
                const data = await res.json();
                if (data.error) { console.warn('bank', data.error); return; }
                window._bank = data;
                renderBank();
            } catch (e) { console.warn('bank', e); }
        }
        async function uploadBank() {
            const input = document.getElementById('bank-file');
            if (!input || !input.files.length) { alert('Choose the statement file first (CSV or Excel).'); return; }
            const form = new FormData();
            form.append('file', input.files[0]);
            try {
                const res = await fetch('/api/bank/upload', {method: 'POST', body: form});
                const data = await res.json();
                if (data.error) { alert('Statement not read: ' + data.error); return; }
                alert(data.transactions + ' line(s) read, ' + data.added + ' new.');
                input.value = '';
                loadBank();
            } catch (e) { alert('Upload failed: ' + e); }
        }
        async function reviewBank(i) {
            const r = (window._bankShown || [])[i];
            if (!r) return;
            let who = '';
            try { who = localStorage.getItem('helixona_reviewer') || ''; } catch (e) {}
            who = prompt('Your name (the review is recorded under it):', who);
            if (!who) return;
            const note = prompt('What was found / what was done about this line:', '');
            if (note === null) return;
            try { localStorage.setItem('helixona_reviewer', who); } catch (e) {}
            const res = await fetch('/api/bank/review', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id: r.id, by: who, note: note, status: r.status})});
            const data = await res.json();
            if (data.error) { alert(data.error); return; }
            loadBank();
        }

        // ---- Reminders (Blue Shield checks mailed to patients) ----
        window._remindersFilter = window._remindersFilter || 'to remind';
        const REMINDER_STAGES = {'in the mail': 'var(--text-muted)', 'to remind': 'var(--warning)', 'to verify': 'var(--bad)', 'reminded': 'var(--info)', 'deadline passed': 'var(--bad)', 'received': 'var(--success)', 'cashed': 'var(--success)', 'voided': 'var(--text-muted)'};
        function setRemindersFilter(f) { window._remindersFilter = f; renderReminders(); }
        function showReminderDraft(i) {
            const r = (window._remindersShown || [])[i];
            if (!r) return;
            document.getElementById('draft-title').textContent = (r.patient || '') + ' · check ' + (r.check_full || r.check_number || '');
            document.getElementById('draft-sub').textContent = (r.next_action === 'final' ? 'Final notice' : r.next_action === 'reminder' ? 'Reminder' : 'First notice')
                + (r.draft_subject ? ' · ' + r.draft_subject : '') + ' · not sent yet';
            document.getElementById('draft-body').textContent = r.draft_text || '';
            document.getElementById('draft-back').hidden = false;
        }
        // The Dates bar at the top filters this table too, and the send cards
        // send that same window — what is on screen is what goes out.
        const REM_COLS = [['check_date', 'Check #'], ['patient', 'Patient'], ['amount', 'Amount', 'num'], ['stage', 'Status'], ['', 'Draft'], ['', '']];
        function toggleReminderRow(i) { const el = document.getElementById('rem-detail-' + i); if (el) el.hidden = !el.hidden; }
        // What a person needs to know about the row, in two words.
        function reminderPill(r) {
            const open = r.stage === 'to remind' || r.stage === 'in the mail' || r.stage === 'reminded' || r.stage === 'to verify' || r.stage === 'deadline passed';
            if (r.stage === 'to remind' && !(r.acct_no || r.dob || r.phone || r.email)) return ['Not read', 'quiet'];
            if (open && r.card_on_file === false && r.stage === 'to remind') return ['No card', 'bad'];
            if (r.stage === 'to remind') return [r.next_action === 'final' ? 'Final notice' : 'To remind', ''];
            if (r.stage === 'to verify') return ['Status not confirmed', 'bad'];
            if (r.stage === 'deadline passed') return ['Deadline passed', 'bad'];
            if (r.stage === 'received' || r.stage === 'cashed') return [r.stage === 'cashed' ? 'Cashed' : 'Received', 'ok'];
            return [String(r.stage || '').replace(/^./, c => c.toUpperCase()), 'quiet'];
        }
        function sortReminders(key) {
            const cur = window._remSort || {};
            window._remSort = { key, dir: cur.key === key ? -cur.dir : 1 };
            renderReminders();
        }
        function setReminderDates(days) {
            const iso = d => d.toISOString().slice(0, 10);
            const to = new Date(), from = new Date(Date.now() - days * 86400000);
            document.getElementById('df-field').value = 'sent';
            document.getElementById('df-from').value = iso(from);
            document.getElementById('df-to').value = iso(to);
            onDateFilterChange();
        }
        function reminderDateWindow() {
            const from = (document.getElementById('df-from') || {}).value || '', to = (document.getElementById('df-to') || {}).value || '';
            if (!from && !to) return null;
            return { field: ((document.getElementById('df-field') || {}).value === 'dos') ? 'dos' : 'check', from, to };
        }
        function renderReminders() {
            const data = window._reminders;
            if (!data) return;
            const sm = data.summary || {};
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const open = r => r.stage === 'in the mail' || r.stage === 'to remind' || r.stage === 'to verify' || r.stage === 'reminded' || r.stage === 'deadline passed';
            // On this tab the second date choice is the check's date.
            const dfOpt = document.querySelector('#df-field option[value="sent"]');
            if (dfOpt) dfOpt.textContent = window.activeBot === 'reminders' ? 'Check date' : 'Sent date';
            const win = reminderDateWindow();
            const q = ((document.getElementById('reminders-search') || {}).value || '').trim().toLowerCase();
            const amt = r => Number(String(r.amount == null ? '' : r.amount).replace(/[^0-9.-]/g, '') || 0);
            const base = data.rows.filter(r => {
                if (win) {
                    const d = _toISO(win.field === 'dos' ? r.dos : r.check_date);
                    if (!d || (win.from && d < win.from) || (win.to && d > win.to)) return false;
                }
                return !q || [r.patient, r.check_number, r.check_full, (r.claim_ids || []).join(' '), r.bs_status].join(' ').toLowerCase().includes(q);
            });
            const count = sel => base.filter(sel).length;
            const sum = sel => base.filter(sel).reduce((t, r) => t + amt(r), 0);
            const meta = document.getElementById('reminders-meta');
            if (meta) meta.textContent = data.rows.length ? `${nf(sm.outstanding)} checks with patients · ${money(sm.outstanding_amount)} · ${sm.run_at ? 'last run ' + sm.run_at + ' (' + (sm.mode || '') + ')' : ''}` : '';
            if (window.activeBot === 'reminders') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const total = sm.outstanding || 0, due = sm['to remind'] || 0;
                set('hero-submitted', nf(total)); set('hero-total', nf(due));
                set('hero-pct', (total ? Math.round(due / total * 100) : 0) + '%'); set('hero-remaining', nf(sm['deadline passed'] || 0));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (total ? Math.round(due / total * 100) : 0) + '%';
            }
            const run = document.getElementById('reminders-run');
            if (run) {
                const lr = sm.last_run || {}; const steps = lr.steps || {}, order = lr.order || [];
                run.innerHTML = order.length ? `<strong>Last run</strong> ${esc(lr.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tiles = document.getElementById('reminders-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._remindersFilter === f ? ' on' : ''}" onclick="setRemindersFilter('${f}')" style="border-color:${window._remindersFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                const st = name => count(r => r.stage === name);
                tiles.innerHTML = data.rows.length ? [
                    tile('with patients', count(open), 'open', 'var(--text-secondary)', money(sum(open)) + ' not received'),
                    tile('reminder due', st('to remind'), 'to remind', 'var(--warning)', 'a message is drafted'),
                    ...(st('to verify') ? [tile('status not confirmed', st('to verify'), 'to verify', 'var(--bad)', 'not sent: Blue Shield not read lately')] : []),
                    tile('in the mail', st('in the mail'), 'in the mail', 'var(--text-muted)', 'just issued, not chased yet'),
                    tile('reminded', st('reminded'), 'reminded', 'var(--info)', 'waiting for the patient'),
                    tile('deadline passed', st('deadline passed'), 'deadline passed', 'var(--bad)', money(sum(r => r.stage === 'deadline passed')) + ' · a person decides'),
                    tile('not read in eCW', count(r => open(r) && !(r.acct_no || r.dob || r.phone)), 'no_identity', 'var(--bad)', 'nothing yet to prove the patient'),
                    tile('cashed', st('cashed'), 'cashed', 'var(--success)', 'Blue Shield shows it cashed · no reminder'),
                    ...(count(r => open(r) && r.card_on_file === false) ? [tile('no card on file', count(r => open(r) && r.card_on_file === false), 'no_card', 'var(--bad)', 'eCW has no card to charge')] : []),
                    tile('voided', st('voided'), 'voided', 'var(--text-muted)', 'reissued: waiting for the new check'),
                    tile('received', st('received'), 'received', 'var(--success)', 'the check is at Helixona'),
                ].join('') : '';
            }
            // The mock-up's row of numbers, and the three pills with their counts.
            const kp = document.getElementById('rem-kpis');
            if (kp) {
                const withP = count(open), due = count(r => r.stage === 'to remind'), late = count(r => r.stage === 'deadline passed');
                kp.hidden = window.activeBot !== 'reminders' || !data.rows.length;
                kp.innerHTML = `<div class="kpi"><b>${nf(withP)}</b><span>Checks with patients</span></div>`
                    + `<div class="kpi"><b>${nf(due)}</b><span>Reminders due</span></div>`
                    + `<div class="kpi"><b>${money(sum(open))}</b><span>Outstanding</span></div>`
                    + `<div class="kpi note"><em>${withP ? Math.round(due / withP * 100) : 0}%</em> due now · ${nf(late)} past deadline</div>`;
            }
            const pillN = { 'to remind': count(r => r.stage === 'to remind'), 'in the mail': count(r => r.stage === 'in the mail'), 'open': count(open) };
            const pillT = { 'to remind': 'Due now', 'in the mail': 'In the mail', 'open': 'All' };
            document.querySelectorAll('#reminders-section .pill').forEach(b => {
                b.textContent = `${pillT[b.dataset.f]} (${nf(pillN[b.dataset.f])})`;
                b.classList.toggle('on', window._remindersFilter === b.dataset.f);
            });
            const moreOn = !(window._remindersFilter in pillT) || !!win;
            const more = document.getElementById('rem-more');
            if (more) more.classList.toggle('on', moreOn);
            const moreL = document.getElementById('rem-more-label');
            if (moreL) moreL.textContent = !(window._remindersFilter in pillT) ? 'Filter: ' + window._remindersFilter.replace('_', ' ') : win ? 'Filter: dates' : 'More filters';
            const body = document.getElementById('reminders-body');
            if (!body) return;
            const f = window._remindersFilter;
            const rows = base.filter(r => f === 'open' ? open(r) : f === 'no_identity' ? (open(r) && !(r.acct_no || r.dob || r.phone)) : f === 'cashed' ? r.stage === 'cashed' : f === 'no_card' ? (open(r) && r.card_on_file === false) : r.stage === f);
            const sort = window._remSort;
            if (sort && sort.key) {
                const val = r => sort.key === 'amount' ? amt(r) : sort.key === 'reminders_sent' ? Number(r.reminders_sent || 0)
                    : sort.key === 'check_date' ? _toISO(r.check_date)
                    : sort.key === 'contact' ? String(r.ohmd_status || r.acct_no || r.email || '').toLowerCase()
                    : String(r[sort.key] == null ? '' : r[sort.key]).toLowerCase();
                rows.sort((a, b) => { const x = val(a), y = val(b); return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; });
            }
            const head = document.getElementById('reminders-head');
            if (head) head.innerHTML = REM_COLS.map(([k, label, cls]) => k
                ? `<th class="sortable${cls ? ' ' + cls : ''}" onclick="sortReminders('${k}')" title="Sort by this column">${label}<span class="arr">${sort && sort.key === k ? (sort.dir > 0 ? '▲' : '▼') : ''}</span></th>`
                : `<th>${label}</th>`).join('');
            const cnt = document.getElementById('reminders-count');
            if (cnt) cnt.textContent = `· ${nf(rows.length)} shown · ${money(rows.reduce((t, r) => t + amt(r), 0))}` + (win ? ` · ${win.field === 'dos' ? 'service' : 'check'} date ${win.from || '…'} → ${win.to || '…'}` : '');
            window._remindersShown = rows;
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="8" class="empty-state">${data.rows.length ? 'Nothing under this tile.' : 'Nothing yet. Use <strong>▶ Run → Test on 1 check</strong> on the right.'}</td></tr>`;
                return;
            }
            body.innerHTML = rows.map((r, i) => { const [pl, pc] = reminderPill(r); return `
                <tr>
                  <td><strong>${esc(r.check_full || r.check_number)}</strong><div class="cell-sub">${esc(r.check_date || '')}</div></td>
                  <td>${esc(r.patient || '—')}<div class="cell-sub">${esc(r.dos || '')}${(r.claim_ids || []).length ? ' · claim ' + esc(r.claim_ids.join(', ')) : ''}</div></td>
                  <td class="num">${money(r.amount)}</td>
                  <td><span class="st-pill ${pc}">${esc(pl)}</span></td>
                  <td>${r.draft_text && r.next_action ? `<button class="btn-view" type="button" onclick="showReminderDraft(${i})"><svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h6"/></svg>View</button>` : '<span class="cell-sub">—</span>'}</td>
                  <td class="num"><button class="row-more" type="button" onclick="toggleReminderRow(${i})" aria-label="Details of this check">⋯</button></td>
                </tr>
                <tr class="row-detail" id="rem-detail-${i}" hidden><td colspan="6"><div class="detail-grid">
                  <div><h5>Blue Shield</h5>${esc(r.bs_status || '—')}<div style="font-size:11px;color:var(--text-muted)">${r.in_hand ? 'at Helixona: ' + esc(r.in_hand_how) : r.cashed ? 'cashed ' + esc(r.cashed_date || '') : r.reconciled ? 'not received' : 'not reconciled yet'}</div></div>
                  <div><h5>Contact · OhMD</h5>${r.ohmd_status ? `<span style="color:${r.ohmd_status === 'sent' ? 'var(--success)' : r.ohmd_status === 'typed' ? 'var(--info)' : 'var(--bad)'}" title="${esc(r.ohmd_reason || '')}">OhMD: ${esc(r.ohmd_status)}</span>` : (r.acct_no || r.dob) ? 'acct ' + esc(r.acct_no || '—') : r.email ? esc(r.email) : (open(r) ? '<span style="color:var(--bad)">not read in eCW yet</span>' : '—')}<div style="font-size:11px;color:var(--text-muted)">${esc(r.phone || '')}${r.email_source ? ' · ' + esc(r.email_source) : ''}</div>${r.card_on_file === false ? '<div style="font-size:11px;color:var(--bad)">no card on file</div>' : r.card_on_file === true ? '<div style="font-size:11px;color:var(--text-muted)">card on file</div>' : ''}</div>
                  <div><h5>Reminders</h5><strong>${nf(r.reminders_sent)}</strong> sent<div style="font-size:11px;color:var(--text-muted)">${r.last_reminder_at ? 'last ' + esc(r.last_reminder_at) : ''}${r.deadline ? ' · deadline ' + esc(r.deadline) : ''}</div></div>
                  <div><h5>Files</h5>${r.has_eob ? `<a class="file-link" href="/api/eob_pdf/${esc(r.check_number)}" target="_blank" rel="noopener">EOB</a>` : '<span class="cell-sub">no EOB saved for this check</span>'}</div>
                  <div><h5>Stage</h5>${esc(r.stage)}${(r.claim_ids || []).length && r.claim_match ? '<div class="cell-sub">claim matched by ' + esc(r.claim_match) + '</div>' : ''}${(r.claim_ids || []).length ? '' : '<div class="cell-sub">no eCW claim matched</div>'}</div>
                </div></td></tr>`; }).join('');
        }
        async function loadReminders() {
            try {
                const res = await fetch('/api/reminders');
                const data = await res.json();
                if (data.error) { console.warn('reminders', data.error); return; }
                window._reminders = data;
                renderReminders();
            } catch (e) { console.warn('reminders', e); }
        }

        // ---- Priority (open claims by aging) ----
        window._priorityFilter = window._priorityFilter || 'all';
        const PRIORITY_BANDS = [['P1', '91+ days', 'var(--bad)'], ['P2', '61–90 days', 'var(--warning)'], ['P3', '31–60 days', 'var(--info)'], ['P4', '0–30 days', 'var(--text-muted)']];
        function setPriorityFilter(f) { window._priorityFilter = f; renderPriority(); }
        function renderPriority() {
            const data = window._priority;
            if (!data) return;
            const sm = data.summary || {};
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const meta = document.getElementById('priority-meta');
            if (meta) meta.textContent = data.rows.length ? `${nf(data.rows.length)} open claims · ${money(sm.balance)} outstanding · ${sm.run_at ? 'last run ' + sm.run_at : ''}` : '';
            if (window.activeBot === 'priority') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const total = data.rows.length, over = data.rows.filter(r => r.overdue).length;
                set('hero-submitted', nf(total)); set('hero-total', nf(over));
                set('hero-pct', (total ? Math.round(over / total * 100) : 0) + '%'); set('hero-remaining', nf(total - over));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (total ? Math.round(over / total * 100) : 0) + '%';
            }
            const run = document.getElementById('priority-run');
            if (run) {
                const lr = sm.last_run || {}; const steps = lr.steps || {}, order = lr.order || [];
                run.innerHTML = order.length ? `<strong>Last run</strong> ${esc(lr.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tiles = document.getElementById('priority-tiles');
            if (tiles) {
                const tile = (label, n, f, color, meaning) => `<div class="chk-tile${window._priorityFilter === f ? ' on' : ''}" onclick="setPriorityFilter('${f}')" style="border-color:${window._priorityFilter === f ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${label}</div>${meaning ? `<div class="chk-tile-m">${meaning}</div>` : ''}</div>`;
                tiles.innerHTML = data.rows.length ? [
                    tile('open claims', data.rows.length, 'all', 'var(--text-secondary)', money(sm.balance) + ' outstanding'),
                    tile('overdue', data.rows.filter(r => r.overdue).length, 'overdue', 'var(--bad)', 'past the SLA for their status'),
                    ...PRIORITY_BANDS.map(([p, label, color]) => tile(p + ' · ' + label, data.rows.filter(r => r.priority === p).length, p, color, money(sm[p + '_balance']))),
                    tile('undated', data.rows.filter(r => !r.ref_date).length, 'undated', 'var(--text-muted)', 'no log date found'),
                ].join('') : '';
            }
            const body = document.getElementById('priority-body');
            if (!body) return;
            const f = window._priorityFilter;
            const rows = data.rows.filter(r => f === 'all' ? true : f === 'overdue' ? r.overdue : f === 'undated' ? !r.ref_date : r.priority === f);
            if (!rows.length) {
                body.innerHTML = `<tr><td colspan="8" class="empty-state">${data.rows.length ? 'Nothing under this tile.' : 'No prioritization yet. Use <strong>▶ Run → Test on 1 claim</strong> on the right.'}</td></tr>`;
                return;
            }
            const color = p => (PRIORITY_BANDS.find(x => x[0] === p) || [])[2] || 'var(--text-muted)';
            body.innerHTML = rows.map(r => `
                <tr>
                  <td><span class="verdict-pill" style="color:${color(r.priority)};font-weight:700">${esc(r.priority)}</span>${r.overdue ? ' <span class="verdict-pill" style="color:var(--bad)">overdue</span>' : ''}</td>
                  <td><strong>${esc(r.claim_id)}</strong></td>
                  <td>${esc(r.patient || '—')}<div style="font-size:11px;color:var(--text-muted)">${esc(r.dos || '')}</div></td>
                  <td>${esc(r.payer || '—')}<div style="font-size:11px;color:var(--text-muted)">${r.era_payer ? 'ERA payer · Billing Logs' : 'follow-up notes'}</div></td>
                  <td>${esc(r.status || '—')}</td>
                  <td class="num">${money(r.balance)}<div style="font-size:11px;color:var(--text-muted)">${r.charges ? 'of ' + money(r.charges) : ''}</div></td>
                  <td>${r.days >= 0 ? `<strong>${nf(r.days)}</strong> days` : '<span style="color:var(--text-muted)">no date</span>'}<div style="font-size:11px;color:var(--text-muted)" title="${esc(r.snippet || '')}">${esc(r.ref_date || '')}${r.ref_source ? ' · ' + esc(r.ref_source) : ''}</div></td>
                  <td>${nf(r.sla_days)} days${r.overdue ? `<div style="font-size:11px;color:var(--bad)">${nf(r.days - r.sla_days)} over</div>` : ''}</td>
                </tr>`).join('');
        }
        async function loadPriority() {
            try {
                const res = await fetch('/api/priority');
                const data = await res.json();
                if (data.error) { console.warn('priority', data.error); return; }
                window._priority = data;
                renderPriority();
            } catch (e) { console.warn('priority', e); }
        }

        // ── Surveillance (B04) ──
        const SURV_SHOW = 300;
        const SURV_COLS = [['claim_id', 'Claim', 'num'], ['patient', 'Patient · payer'], ['status', 'Status · owner'], ['dos', 'DOS · claim date'], ['aging_dos', 'Age (DOS)', 'num'],
            ['aging_claim', 'Age (claim)', 'num'], ['balance', 'Balance', 'num'], ['last_note_at', 'Last note'], ['last_status_change_at', 'Last status change'],
            ['days_idle', 'Days idle', 'num'], ['tat_limit', 'TAT'], ['alert', 'Alert'], ['', 'Notes']];
        window._survTile = 'alerts'; window._survSort = null;
        function setSurvTile(f) { window._survTile = (window._survTile === f ? 'open' : f); renderSurveillance(); }
        function sortSurveillance(key) { const cur = window._survSort || {}; window._survSort = { key, dir: cur.key === key ? -cur.dir : 1 }; renderSurveillance(); }
        function renderSurveillance() {
            const data = window._surveillance;
            if (!data) return;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const sm = data.summary || {}, rows = data.rows || [], run = data.last_run || {};
            const meta = document.getElementById('surveillance-meta');
            if (meta) meta.textContent = rows.length ? `${nf(sm.read)} of ${nf(sm.open)} open claims read · as of ${data.as_of || ''} (${data.timezone || ''}) · oldest first by ${data.sort_by === 'claim_date' ? 'claim date' : 'service date'}` : '';
            if (window.activeBot === 'surveillance') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const judged = (sm.alerts || 0) + (sm.within || 0);
                set('hero-submitted', nf(sm.alerts)); set('hero-total', nf(sm.open));
                set('hero-pct', judged ? Math.round((sm.within || 0) / judged * 100) + '%' : '—'); set('hero-remaining', nf(sm.not_read));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (judged ? Math.round((sm.within || 0) / judged * 100) : 0) + '%';
            }
            const runEl = document.getElementById('surveillance-run');
            if (runEl) {
                const steps = run.steps || {}, order = run.order || [];
                runEl.innerHTML = order.length ? `<strong>Last run</strong> ${esc(run.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tileOf = {open: r => r.open, alerts: r => !!r.alert, never: r => r.alert === 'NEVER_FOLLOWED_UP', overdue: r => r.alert === 'OVERDUE', soon: r => r.due_soon,
                within: r => r.open && r.read && !r.alert && r.tat_limit != null, no_tat: r => r.open && (r.flags || []).includes('NO_TAT'),
                unread: r => r.open && !r.read, closed: r => !r.open};
            const f = window._survTile;
            const tiles = document.getElementById('surveillance-tiles');
            if (tiles) {
                const tile = (label, n, key, color, meaning) => `<div class="chk-tile${f === key ? ' on' : ''}" data-surv="${esc(key)}" style="border-color:${f === key ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${esc(label)}</div>${meaning ? `<div class="chk-tile-m">${esc(meaning)}</div>` : ''}</div>`;
                const cats = Object.entries(sm.by_category || {}).sort((a, b) => b[1].alerts - a[1].alerts);
                tiles.innerHTML = rows.length ? [
                    tile('need someone', sm.alerts, 'alerts', 'var(--bad)', 'oldest first'),
                    tile('never followed up', sm.never_followed, 'never', 'var(--bad)', 'no note at all'),
                    tile('overdue', sm.overdue, 'overdue', 'var(--warning)', 'no work for longer than the TAT'),
                    tile('due within ' + (data.due_soon_days || 2) + ' days', sm.due_soon, 'soon', 'var(--info, var(--accent))', ''),
                    tile('in time', sm.within, 'within', 'var(--ok, var(--accent))', ''),
                    tile('open claims', sm.open, 'open', 'var(--text-secondary)', nf(sm.read) + ' read'),
                    tile('no TAT', sm.no_tat, 'no_tat', 'var(--text-muted)', 'never alerts as overdue'),
                    tile('not read yet', sm.not_read, 'unread', 'var(--text-muted)', ''),
                    ...cats.map(([name, v]) => tile(name, v.alerts, 'cat:' + name, 'var(--text-secondary)', 'alerts of ' + nf(v.open) + ' open')),
                ].join('') : '';
                tiles.querySelectorAll('.chk-tile').forEach(el => el.addEventListener('click', () => setSurvTile(el.dataset.surv)));
            }
            // The CSV follows the category that is chosen.
            const csv = document.getElementById('surveillance-csv');
            if (csv) { const cat = f.startsWith('cat:') ? f.slice(4) : ''; csv.href = '/api/surveillance.csv' + (cat ? '?category=' + encodeURIComponent(cat) : ''); csv.textContent = cat ? '⬇ CSV · ' + cat : '⬇ CSV'; }
            const sort = window._survSort;
            const head = document.getElementById('surveillance-head');
            if (head) head.innerHTML = SURV_COLS.map(([k, label, cls]) => k
                ? `<th class="sortable${cls ? ' ' + cls : ''}" onclick="sortSurveillance('${k}')" title="Sort by this column">${label}<span class="arr">${sort && sort.key === k ? (sort.dir > 0 ? '▲' : '▼') : ''}</span></th>`
                : `<th>${label}</th>`).join('');
            const box = document.getElementById('surveillance-search');
            const q = (box ? box.value : '').trim().toLowerCase();
            let shown = rows.filter(f.startsWith('cat:') ? (r => r.open && !!r.alert && r.category === f.slice(4)) : (tileOf[f] || tileOf.open));
            if (q) shown = shown.filter(r => [r.claim_id, r.patient, r.payer, r.status, r.category, r.owner, r.last_note_by].join(' ').toLowerCase().includes(q));
            if (sort) {
                const numeric = ['claim_id', 'balance', 'aging_dos', 'aging_claim', 'days_idle', 'tat_limit'].includes(sort.key);
                const val = r => { const v = r[sort.key]; return numeric ? (v === '' || v == null ? null : Number(String(v).replace(/[^0-9.-]/g, ''))) : String(v || '').toLowerCase(); };
                shown = shown.slice().sort((a, b) => { const x = val(a), y = val(b);
                    if (x == null || x === '') return (y == null || y === '') ? 0 : 1;
                    if (y == null || y === '') return -1;
                    return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; });
            }
            const count = document.getElementById('surveillance-count');
            if (count) count.textContent = rows.length ? (shown.length > SURV_SHOW ? `showing the first ${nf(SURV_SHOW)} of ${nf(shown.length)} — the CSV has them all` : `${nf(shown.length)} claim(s)`) : '';
            const body = document.getElementById('surveillance-body');
            if (!body) return;
            if (!shown.length) {
                body.innerHTML = `<tr><td colspan="13" class="empty-state">${rows.length ? 'No claim under this tile.' : 'Nothing read yet. Use <strong>Run &amp; log → B04 · Read only these claims</strong> with a few claim numbers first.'}</td></tr>`;
                return;
            }
            const sub = t => `<div style="font-size:11px;color:var(--text-muted)">${t}</div>`;
            const alertPill = r => r.alert === 'NEVER_FOLLOWED_UP' ? '<span class="verdict-pill" style="color:var(--bad);font-weight:700">never followed up</span>'
                : r.alert === 'OVERDUE' ? `<span class="verdict-pill" style="color:var(--warning);font-weight:700">overdue · ${nf(r.days_over)}${r.tat_type === 'business' ? ' bd' : ' d'} over</span>`
                : r.due_soon ? `<span class="verdict-pill" style="color:var(--info, var(--accent))">due in ${nf(r.due_in)}${r.tat_type === 'business' ? ' bd' : ' d'}</span>` : '';
            const note = r => (r.flags || []).filter(c => c !== 'NOT_READ').map(c => `<span class="verdict-pill" style="color:var(--text-muted)">${esc(c.toLowerCase().replace(/_/g, ' '))}</span>`).join(' ')
                + (!r.read && r.open ? '<span style="font-size:11px;color:var(--text-muted)">notes not read yet</span>' : '')
                + (r.read && r.stale_days > 0 ? ` <span style="font-size:11px;color:var(--text-muted)" title="When its last note was last looked at in eCW">looked at ${nf(r.stale_days)} day(s) ago</span>` : '');
            body.innerHTML = shown.slice(0, SURV_SHOW).map(r => `
                <tr>
                  <td class="num"><strong>${esc(r.claim_id)}</strong></td>
                  <td>${esc(r.patient || '—')}${sub(esc(r.payer || ''))}</td>
                  <td>${esc(r.status || '—')}${sub(esc([r.category, r.owner].filter(Boolean).join(' · ')))}</td>
                  <td>${esc(r.dos || '—')}${sub(r.claim_date ? 'claim ' + esc(r.claim_date) : '')}</td>
                  <td class="num">${r.aging_dos == null ? '—' : nf(r.aging_dos)}</td>
                  <td class="num">${r.aging_claim == null ? '—' : nf(r.aging_claim)}</td>
                  <td class="num">${money(r.balance)}</td>
                  <td>${r.last_note_at ? esc(r.last_note_at) : (r.read ? '<span style="color:var(--bad)">none</span>' : '—')}${sub(esc(r.last_note_by || '') + (r.notes > 1 ? ' · ' + nf(r.notes) + ' notes' : ''))}</td>
                  <td>${esc(r.last_status_change_at || '—')}</td>
                  <td class="num">${r.days_idle == null ? '—' : '<strong>' + nf(r.days_idle) + '</strong>'}${sub(r.last_work_is ? 'since the last ' + esc(r.last_work_is) : '')}</td>
                  <td>${r.tat_limit == null ? `<span style="color:var(--text-muted)">${esc(r.tat_text)}</span>` : esc(r.tat_text)}</td>
                  <td>${alertPill(r)}${r.times_alerted > 1 ? sub('alerted ' + nf(r.times_alerted) + ' times since ' + esc(r.first_alert_at)) : ''}</td>
                  <td>${note(r)}</td>
                </tr>`).join('');
        }
        async function loadSurveillance(fresh) {
            try {
                const res = await fetch('/api/surveillance' + (fresh ? '?fresh=1' : ''));
                const data = await res.json();
                if (data.error) { console.warn('surveillance', data.error); return; }
                window._surveillance = data;
                renderSurveillance();
            } catch (e) { console.warn('surveillance', e); }
        }

        // ── Reimbursement (B09) ──
        // The bot's result and, beside it, a person's. The two buttons record
        // the person's word and nothing else.
        const REIMB_COLS = [['claim_id', 'Claim', 'num'], ['dos', 'DOS · eCW status'], ['processed', 'Payer claim'], ['pct_allowed', 'Amounts', 'num'], ['rules', 'Rules'], ['lines', 'J3490 · administration'], ['result', 'Bot'], ['human', 'Person']];
        const REIMB_OUT = { SHOULD_FIGHT: ['should fight', 'var(--bad)'], NO_FIGHT: ['no fight', 'var(--ok, var(--accent))'], FULL_DENIAL: ['full denial → B06', 'var(--warning)'],
            NO_PAYER_DATA: ['no data', 'var(--text-muted)'], NOT_FINALIZED: ['not finalized', 'var(--text-muted)'], READ_INCOMPLETE: ['not read whole', 'var(--warning)'],
            IN_NETWORK_SKIPPED: ['in network', 'var(--text-muted)'], CIGNA_SKIPPED: ['Cigna', 'var(--text-muted)'], OTHER_PAYER_SKIPPED: ['other payer', 'var(--text-muted)'] };
        const REIMB_FLAG = { FLAG_UNDER_50: 'under the threshold', FLAG_VITC_DENIED: 'vitamin C denied', FLAG_ADMIN_DENIED: 'administration denied' };
        window._reimbTile = 'should_fight'; window._reimbSort = null;
        function setReimbTile(f) { window._reimbTile = (window._reimbTile === f ? 'all' : f); renderReimbursement(); }
        function sortReimbursement(key) { const cur = window._reimbSort || {}; window._reimbSort = { key, dir: cur.key === key ? -cur.dir : 1 }; renderReimbursement(); }
        function renderReimbursement() {
            const data = window._reimbursement;
            if (!data) return;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '—' : '$' + Number(v).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const share = v => (v === '' || v == null) ? '—' : Number(v).toFixed(1) + ' %';
            const sm = data.summary || {}, rows = data.rows || [], run = data.last_run || {};
            const meta = document.getElementById('reimbursement-meta');
            if (meta) meta.textContent = rows.length ? `${nf(sm.checked)} claim(s) checked · ${esc(data.basis || 'allowed')} at least ${Math.round((data.threshold || 0.5) * 100)} % of billed · from what Payer Status read` : '';
            if (window.activeBot === 'reimbursement') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const judged = (sm.should_fight || 0) + (sm.no_fight || 0);
                set('hero-submitted', nf(sm.should_fight)); set('hero-total', nf(sm.checked));
                set('hero-pct', judged ? Math.round((sm.decided || 0) / judged * 100) + '%' : '—'); set('hero-remaining', nf(sm.no_data));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (judged ? Math.round((sm.decided || 0) / judged * 100) : 0) + '%';
            }
            const runEl = document.getElementById('reimbursement-run');
            if (runEl) {
                const steps = run.steps || {}, order = run.order || [];
                runEl.innerHTML = order.length ? `<strong>Last run</strong> ${esc(run.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tileOf = {all: r => true, should_fight: r => r.verdict === 'SHOULD_FIGHT', no_fight: r => r.verdict === 'NO_FIGHT', full_denial: r => r.result === 'FULL_DENIAL' && !r.human,
                no_data: r => r.pile === 'no_data', other_payer: r => r.pile === 'other_payer', to_look: r => (r.result === 'SHOULD_FIGHT' || r.result === 'NO_FIGHT') && !r.human,
                disagree: r => !!r.human && r.human !== r.result};
            const f = window._reimbTile;
            const tiles = document.getElementById('reimbursement-tiles');
            if (tiles) {
                const tile = (label, n, key, color, meaning) => `<div class="chk-tile${f === key ? ' on' : ''}" data-reimb="${esc(key)}" style="border-color:${f === key ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${esc(label)}</div>${meaning ? `<div class="chk-tile-m">${esc(meaning)}</div>` : ''}</div>`;
                tiles.innerHTML = rows.length ? [
                    tile('should fight', sm.should_fight, 'should_fight', 'var(--bad)', 'a rule failed, or a person said so'),
                    tile('no fight', sm.no_fight, 'no_fight', 'var(--ok, var(--accent))', 'the three rules pass'),
                    tile('full denial', sm.full_denial, 'full_denial', 'var(--warning)', 'nothing allowed → Payer Status'),
                    tile('no data', sm.no_data, 'no_data', 'var(--text-muted)', 'not read, or not finalized'),
                    tile('other payer', sm.other_payer, 'other_payer', 'var(--text-muted)', 'not in this phase'),
                    tile('not looked at yet', sm.to_look, 'to_look', 'var(--info, var(--accent))', 'no person’s decision'),
                    tile('person disagreed', sm.disagree, 'disagree', 'var(--text-secondary)', ''),
                    tile('all checked', sm.checked, 'all', 'var(--text-secondary)', ''),
                ].join('') : '';
                tiles.querySelectorAll('.chk-tile').forEach(el => el.addEventListener('click', () => setReimbTile(el.dataset.reimb)));
            }
            const csv = document.getElementById('reimbursement-csv');
            if (csv) { const pile = ['should_fight', 'no_fight', 'full_denial', 'no_data', 'other_payer'].includes(f) ? f : ''; csv.href = '/api/reimbursement.csv' + (pile ? '?show=' + pile : ''); }
            const sort = window._reimbSort;
            const head = document.getElementById('reimbursement-head');
            if (head) head.innerHTML = REIMB_COLS.map(([k, label, cls]) => ['rules', 'lines'].includes(k) ? `<th>${label}</th>`
                : `<th class="sortable${cls ? ' ' + cls : ''}" onclick="sortReimbursement('${k}')" title="Sort by this column">${label}<span class="arr">${sort && sort.key === k ? (sort.dir > 0 ? '▲' : '▼') : ''}</span></th>`).join('');
            const box = document.getElementById('reimbursement-search');
            const q = (box ? box.value : '').trim().toLowerCase();
            let shown = rows.filter(tileOf[f] || tileOf.all);
            if (q) shown = shown.filter(r => [r.claim_id, r.payer_claim, r.payer, r.ecw_status, r.result, r.human, (r.flags || []).join(' '), (r.j3490 || []).map(j => j.is).join(' '), (r.admin || []).map(a => a.code).join(' ')].join(' ').toLowerCase().includes(q));
            if (sort) {
                const numeric = ['claim_id', 'pct_allowed'].includes(sort.key);
                const dated = ['dos', 'processed'].includes(sort.key);
                const day = v => { const t = String(v || ''); return t.includes('/') ? t.slice(6) + t.slice(0, 2) + t.slice(3, 5) : t; };
                const val = r => { const v = r[sort.key]; return numeric ? (v === '' || v == null ? null : Number(v)) : dated ? day(v) : String(v || '').toLowerCase(); };
                shown = shown.slice().sort((a, b) => { const x = val(a), y = val(b);
                    if (x == null || x === '') return (y == null || y === '') ? 0 : 1;
                    if (y == null || y === '') return -1;
                    return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; });
            }
            const count = document.getElementById('reimbursement-count');
            if (count) count.textContent = rows.length ? `${nf(shown.length)} claim(s)` : '';
            const body = document.getElementById('reimbursement-body');
            if (!body) return;
            if (!shown.length) {
                body.innerHTML = `<tr><td colspan="8" class="empty-state">${rows.length ? 'No claim under this tile.' : 'Nothing checked yet. Use <strong>Run &amp; log → B09 · Check these claims</strong> with claims the Payer Status tab has already looked up.'}</td></tr>`;
                return;
            }
            const sub = t => t ? `<div style="font-size:11px;color:var(--text-muted)">${t}</div>` : '';
            const pill = (text, color) => `<span class="verdict-pill" style="color:${color};font-weight:700">${esc(text)}</span>`;
            const mark = ok => ok == null ? '<span style="color:var(--text-muted)">—</span>' : ok ? '<span style="color:var(--ok, var(--accent))">✓</span>' : '<span style="color:var(--bad);font-weight:700">✗</span>';
            const rulesCell = r => !r.rule1 ? '<span style="color:var(--text-muted)">not applied</span>' : [
                `<div>${mark(r.rule1.pass)} ${esc(r.rule1.basis)} ${share(r.rule1.pct)} of billed${sub('needs ' + share(r.rule1.needs))}</div>`,
                `<div style="margin-top:4px">${mark(r.rule2.pass)} vitamin C ${r.rule2.vitamin_c_lines ? (r.rule2.pass ? 'not denied' : 'denied') : '<span style="color:var(--text-muted)">— none recognised</span>'}</div>`,
                `<div style="margin-top:4px">${mark(r.rule3.pass)} administration ${(r.rule3.present || []).length ? (r.rule3.pass ? 'not denied' : 'denied: ' + esc(r.rule3.denied.join(', '))) : '<span style="color:var(--text-muted)">— none on the claim</span>'}</div>`].join('');
            const linesCell = r => { const js = (r.j3490 || []).map(j => `<div>${j.denied ? '<span style="color:var(--bad)">✗</span>' : ''} <strong>${esc(j.is === 'J3490_UNKNOWN_AMOUNT' ? 'J3490 · amount not in the list' : j.is)}</strong> · ${money(j.billed)} → ${money(j.allowed)} <span style="color:var(--text-muted)">(${share(j.pct_allowed)})</span></div>`).join('');
                const ad = (r.admin || []).length ? `<div style="margin-top:6px;font-size:11px;color:var(--text-muted)">admin: ${(r.admin || []).map(a => a.denied ? '<span style="color:var(--bad);font-weight:700">' + esc(a.code) + ' ✗</span>' : esc(a.code)).join(', ')}</div>` : '';
                const nw = (r.not_worth || []).length ? sub('denied, not worth a fight: ' + esc(r.not_worth.map(n => n.is).join(', '))) : '';
                return (js || ad) ? js + ad + nw : '—'; };
            const humanCell = r => {
                const can = ['SHOULD_FIGHT', 'NO_FIGHT', 'FULL_DENIAL'].includes(r.result);
                const btn = (act, label) => `<button class="btn btn-refresh" style="margin:4px 4px 0 0;white-space:nowrap" data-reimb-act="${act}" data-claim="${esc(r.claim_id)}">${label}</button>`;
                const state = r.human ? pill(r.human === 'SHOULD_FIGHT' ? 'should fight' : 'no fight', r.human === 'SHOULD_FIGHT' ? 'var(--bad)' : 'var(--ok, var(--accent))') : '';
                return state + (r.human ? sub(esc(r.decided_by || '') + ' · ' + esc(r.decided_at || '')) + (r.human !== r.result && r.result !== 'FULL_DENIAL' ? sub('the bot said otherwise') : '') : '')
                    + (can ? `<div>${r.human ? btn('clear', 'Clear') : btn('should_fight', 'Should fight') + btn('no_fight', 'No fight')}</div>` : '') + (r.human ? sub('recorded only') : ''); };
            body.innerHTML = shown.map(r => { const o = REIMB_OUT[r.result] || [String(r.result || '').toLowerCase(), 'var(--text-muted)']; return `
                <tr>
                  <td class="num"><strong>${esc(r.claim_id)}</strong>${sub('checked ' + esc(String(r.checked_at || '').slice(0, 10)))}</td>
                  <td>${esc(r.dos || '—')}${sub(esc(r.ecw_status || ''))}${sub(r.payment_in_ecw ? 'payment posted in eCW' : (r.payer_claim ? 'not posted in eCW yet' : ''))}</td>
                  <td>${r.payer_claim ? '<strong>' + esc(r.payer_claim) + '</strong>' + (r.marks ? ' (' + esc(r.marks) + ')' : '') : '—'}${sub(r.payer_claim ? esc(r.payer_status) + ' ' + esc(r.processed) : esc(r.payer || ''))}</td>
                  <td class="num" style="white-space:nowrap">${r.billed === '' ? '—' : 'allowed <strong>' + share(r.pct_allowed) + '</strong>' + sub('billed ' + money(r.billed)) + sub('allowed ' + money(r.allowed)) + sub('paid ' + money(r.paid) + ' · ' + share(r.pct_paid))}</td>
                  <td style="white-space:nowrap">${rulesCell(r)}</td>
                  <td>${linesCell(r)}</td>
                  <td style="max-width:260px">${pill(o[0], o[1])}${(r.flags || []).map(fl => sub(esc(REIMB_FLAG[fl] || fl))).join('')}${sub(esc(r.why || ''))}${(r.data || []).includes('J3490_UNKNOWN_AMOUNT') ? sub('a J3490 of an amount not in the list — a datum, not an alert') : ''}</td>
                  <td>${humanCell(r)}</td>
                </tr>`; }).join('');
            body.querySelectorAll('[data-reimb-act]').forEach(el => el.addEventListener('click', () => reimbAct(el.dataset.reimbAct, el.dataset.claim)));
        }
        async function reimbAct(act, claim) {
            try {
                const res = await fetch('/api/reimbursement/decision', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({claim_id: claim, action: act})});
                if (res.status === 401) { location.href = '/pin'; return; }
                const out = await res.json();
                if (out.error) { alert(out.error); return; }
                await loadReimbursement(true);
            } catch (e) { alert('The decision was not saved: ' + e); }
        }
        async function loadReimbursement(fresh) {
            try {
                const res = await fetch('/api/reimbursement' + (fresh ? '?fresh=1' : ''));
                const data = await res.json();
                if (data.error) { console.warn('reimbursement', data.error); return; }
                window._reimbursement = data;
                renderReimbursement();
            } catch (e) { console.warn('reimbursement', e); }
        }

        // ── Payer Status (B06) ──
        // Phase A: Approve, Reject and Edit note record a person's decision in
        // the bot's own table. None of them writes in eCW.
        const PAYER_COLS = [['claim_id', 'Claim', 'num'], ['dos', 'DOS · eCW status'], ['processed', 'Payer claim'], ['paid', 'Amounts', 'num'], ['denied_count', 'Denied'], ['outcome', 'Proposal'], ['decision', 'Decision']];
        const PAYER_OUT = { DENIED_LINES: ['denied lines', 'var(--bad)'], NO_ACTION: ['no action', 'var(--ok, var(--accent))'], RECHECK: ['look again later', 'var(--info, var(--accent))'],
            NOT_FOUND_IN_PORTAL: ['not found in the portal', 'var(--warning)'], AMBIGUOUS_PAYER_CLAIM: ['which payer claim?', 'var(--warning)'], NEEDS_HUMAN: ['needs a person', 'var(--warning)'],
            READ_INCOMPLETE: ['not read whole', 'var(--warning)'], PORTAL_LOGIN_FAILED: ['portal sign-in failed', 'var(--warning)'] };
        window._payerTile = 'to_review'; window._payerSort = null; window._payerEdit = null;
        function setPayerTile(f) { window._payerTile = (window._payerTile === f ? 'all' : f); renderPayerStatus(); }
        function sortPayerStatus(key) { const cur = window._payerSort || {}; window._payerSort = { key, dir: cur.key === key ? -cur.dir : 1 }; renderPayerStatus(); }
        function renderPayerStatus() {
            const data = window._payerstatus;
            if (!data) return;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '—' : '$' + Number(v).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const sm = data.summary || {}, rows = data.rows || [], run = data.last_run || {};
            const meta = document.getElementById('payerstatus-meta');
            if (meta) meta.textContent = rows.length ? `${nf(sm.reviewed)} claim(s) looked up · ${esc(data.payer || '')} · writing to eCW is ${data.writing ? 'ON' : 'off'}` : '';
            if (window.activeBot === 'payerstatus') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const decided = (sm.approved || 0) + (sm.rejected || 0), asked = decided + (sm.to_review || 0);
                set('hero-submitted', nf(sm.to_review)); set('hero-total', nf(sm.reviewed));
                set('hero-pct', asked ? Math.round(decided / asked * 100) + '%' : '—'); set('hero-remaining', nf(sm.needs_human));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (asked ? Math.round(decided / asked * 100) : 0) + '%';
            }
            const runEl = document.getElementById('payerstatus-run');
            if (runEl) {
                const steps = run.steps || {}, order = run.order || [];
                runEl.innerHTML = order.length ? `<strong>Last run</strong> ${esc(run.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tileOf = {all: r => true, to_review: r => r.decision === 'pending' && r.outcome === 'DENIED_LINES', approved: r => r.decision === 'approved', rejected: r => r.decision === 'rejected',
                needs_human: r => r.exception, no_action: r => r.outcome === 'NO_ACTION', recheck: r => r.outcome === 'RECHECK', written: r => r.decision === 'written'};
            const f = window._payerTile;
            const tiles = document.getElementById('payerstatus-tiles');
            if (tiles) {
                const tile = (label, n, key, color, meaning) => `<div class="chk-tile${f === key ? ' on' : ''}" data-payer="${esc(key)}" style="border-color:${f === key ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${esc(label)}</div>${meaning ? `<div class="chk-tile-m">${esc(meaning)}</div>` : ''}</div>`;
                tiles.innerHTML = rows.length ? [
                    tile('to review', sm.to_review, 'to_review', 'var(--bad)', 'denied lines, no decision yet'),
                    tile('approved', sm.approved, 'approved', 'var(--ok, var(--accent))', 'recorded only'),
                    tile('rejected', sm.rejected, 'rejected', 'var(--text-secondary)', ''),
                    tile('written to eCW', sm.written, 'written', 'var(--text-muted)', data.writing ? '' : 'writing is off'),
                    tile('needs a person', sm.needs_human, 'needs_human', 'var(--warning)', 'not found, unclear or not read'),
                    tile('no action', sm.no_action, 'no_action', 'var(--text-secondary)', 'finalized, nothing denied'),
                    tile('look again later', sm.recheck, 'recheck', 'var(--info, var(--accent))', 'the payer has not finished'),
                    tile('all looked up', sm.reviewed, 'all', 'var(--text-secondary)', ''),
                ].join('') : '';
                tiles.querySelectorAll('.chk-tile').forEach(el => el.addEventListener('click', () => setPayerTile(el.dataset.payer)));
            }
            const csv = document.getElementById('payerstatus-csv');
            if (csv) { const pile = ['to_review', 'approved', 'rejected', 'needs_human'].includes(f) ? f : ''; csv.href = '/api/payerstatus.csv' + (pile ? '?show=' + pile : ''); }
            const sort = window._payerSort;
            const head = document.getElementById('payerstatus-head');
            if (head) head.innerHTML = PAYER_COLS.map(([k, label, cls]) => `<th class="sortable${cls ? ' ' + cls : ''}" onclick="sortPayerStatus('${k}')" title="Sort by this column">${label}<span class="arr">${sort && sort.key === k ? (sort.dir > 0 ? '▲' : '▼') : ''}</span></th>`).join('');
            const box = document.getElementById('payerstatus-search');
            const q = (box ? box.value : '').trim().toLowerCase();
            let shown = rows.filter(tileOf[f] || tileOf.all);
            if (q) shown = shown.filter(r => [r.claim_id, r.payer_claim, r.ecw_status, r.payer_status, r.outcome, r.decision, r.denied_reasons, (r.denied || []).map(g => (g.codes || []).join(' ')).join(' ')].join(' ').toLowerCase().includes(q));
            if (sort) {
                const numeric = ['claim_id', 'paid', 'denied_count'].includes(sort.key);
                const dated = ['dos', 'processed'].includes(sort.key);
                const day = v => { const t = String(v || ''); return t.includes('/') ? t.slice(6) + t.slice(0, 2) + t.slice(3, 5) : t; };
                const val = r => { const v = r[sort.key]; return numeric ? (v === '' || v == null ? null : Number(v)) : dated ? day(v) : String(v || '').toLowerCase(); };
                shown = shown.slice().sort((a, b) => { const x = val(a), y = val(b);
                    if (x == null || x === '') return (y == null || y === '') ? 0 : 1;
                    if (y == null || y === '') return -1;
                    return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; });
            }
            const count = document.getElementById('payerstatus-count');
            if (count) count.textContent = rows.length ? `${nf(shown.length)} claim(s)` : '';
            const body = document.getElementById('payerstatus-body');
            if (!body) return;
            if (!shown.length) {
                body.innerHTML = `<tr><td colspan="7" class="empty-state">${rows.length ? 'No claim under this tile.' : 'Nothing looked up yet. Use <strong>Run &amp; log → B06 · Read only these claims</strong> with a few claim numbers first.'}</td></tr>`;
                return;
            }
            const sub = t => t ? `<div style="font-size:11px;color:var(--text-muted)">${t}</div>` : '';
            const pill = (text, color) => `<span class="verdict-pill" style="color:${color};font-weight:700">${esc(text)}</span>`;
            const codes = g => { const seen = new Map(); (g.codes || []).forEach(c => seen.set(c, (seen.get(c) || 0) + 1)); return Array.from(seen).map(([c, n]) => n > 1 ? c + ' ×' + n : c).join(', '); };
            const denied = r => (r.denied || []).length ? (r.denied || []).map(g => `<div style="margin-bottom:6px"><strong>${nf((g.lines || []).length)} of ${nf(r.line_count)} line(s)</strong> · ${esc(codes(g))}${sub(esc(g.reason))}</div>`).join('')
                : (r.line_count ? `<span style="color:var(--text-muted)">none of ${nf(r.line_count)}</span>` : '—');
            const others = r => (r.portal_rows || []).length > 1 ? `<details style="margin-top:4px"><summary style="font-size:11px;color:var(--text-muted);cursor:pointer">${nf(r.portal_rows.length)} payer claims for this visit</summary>`
                + r.portal_rows.map(p => `<div style="font-size:11px;color:var(--text-muted)">${esc(p.number)} ${(p.marks || []).length ? '(' + esc(p.marks.join(', ')) + ')' : ''} · ${esc(p.status)} ${esc(p.modified)} · paid ${money(p.paid)}</div>`).join('') + '</details>' : '';
            const editing = window._payerEdit;
            const noteBox = r => !r.note ? '' : (editing === r.claim_id
                ? `<textarea id="payer-note-${esc(r.claim_id)}" rows="7" style="width:100%;min-width:340px;box-sizing:border-box;font:12px/1.5 ui-monospace,Menlo,monospace;padding:8px;border:1px solid var(--bdr);border-radius:8px;margin-top:6px">${esc(r.note)}</textarea>`
                  + `<div style="margin-top:6px;display:flex;gap:6px"><button class="btn btn-refresh" data-payer-act="save" data-claim="${esc(r.claim_id)}">Save note</button><button class="btn btn-refresh" data-payer-act="cancel" data-claim="${esc(r.claim_id)}">Cancel</button></div>`
                  + sub('The first line is the note’s mark and stays as it is.')
                : `<pre style="white-space:pre-wrap;font:12px/1.5 ui-monospace,Menlo,monospace;margin:6px 0 0;padding:8px;background:var(--card2);border-radius:8px;min-width:300px;max-width:520px">${esc(r.note)}</pre>` + (r.edited ? sub('edited by ' + esc(r.note_edited_by || '') + ' · ' + esc(r.note_edited_at || '')) : ''));
            const decisionCell = r => {
                const can = !!r.note;
                const state = r.decision === 'approved' ? pill('approved', 'var(--ok, var(--accent))') : r.decision === 'rejected' ? pill('rejected', 'var(--text-secondary)') : (can ? pill('pending', 'var(--warning)') : '');
                const btn = (act, label) => `<button class="btn btn-refresh" style="margin:4px 4px 0 0" data-payer-act="${act}" data-claim="${esc(r.claim_id)}">${label}</button>`;
                const buttons = !can ? '' : r.decision === 'pending' ? btn('approve', 'Approve') + btn('reject', 'Reject') + btn('edit', 'Edit note') : btn('reopen', 'Reopen');
                return state + (r.decided_by && r.decision !== 'pending' ? sub(esc(r.decided_by) + ' · ' + esc(r.decided_at || '')) : '') + (r.reject_reason ? sub('“' + esc(r.reject_reason) + '”') : '')
                    + `<div>${buttons}</div>` + (r.decision === 'approved' ? sub('recorded only — not written in eCW') : '');
            };
            body.innerHTML = shown.map(r => { const o = PAYER_OUT[r.outcome] || [String(r.outcome || '').toLowerCase(), 'var(--text-muted)']; return `
                <tr>
                  <td class="num"><strong>${esc(r.claim_id)}</strong>${sub('looked up ' + esc(String(r.reviewed_at || '').slice(0, 10)))}</td>
                  <td>${esc(r.dos || '—')}${sub(esc(r.ecw_status || ''))}${sub(r.balance ? 'balance ' + esc(r.balance) : '')}</td>
                  <td>${r.payer_claim ? '<strong>' + esc(r.payer_claim) + '</strong>' + (r.marks ? ' (' + esc(r.marks) + ')' : '') : '—'}${sub(r.payer_claim ? esc(r.payer_status) + ' ' + esc(r.processed) + (r.received ? ' · received ' + esc(r.received) : '') : '')}${sub(esc(r.rule || ''))}${others(r)}</td>
                  <td class="num" style="white-space:nowrap">${r.payer_claim ? 'paid <strong>' + money(r.paid) + '</strong>' + sub('billed ' + money(r.billed) + ' · allowed ' + money(r.allowed)) + sub('ded ' + money(r.deductible) + ' · copay ' + money(r.copay) + ' · coins ' + money(r.coinsurance)) + sub('patient resp. ' + money(r.resp)) + sub(r.check_date ? 'check ' + esc(r.check_date) : '') : '—'}</td>
                  <td style="max-width:240px">${denied(r)}</td>
                  <td>${pill(o[0], o[1])}${r.proposed_status ? ' → <strong>' + esc(r.proposed_status) + '</strong>' : ''}${r.recheck_on ? sub('look again on ' + esc(r.recheck_on)) : ''}${sub(esc(r.why || ''))}${noteBox(r)}</td>
                  <td>${decisionCell(r)}</td>
                </tr>`; }).join('');
            body.querySelectorAll('[data-payer-act]').forEach(el => el.addEventListener('click', () => payerAct(el.dataset.payerAct, el.dataset.claim)));
        }
        async function payerAct(act, claim) {
            if (act === 'edit') { window._payerEdit = claim; renderPayerStatus(); return; }
            if (act === 'cancel') { window._payerEdit = null; renderPayerStatus(); return; }
            const send = {claim_id: claim, action: act};
            if (act === 'save') { const box = document.getElementById('payer-note-' + claim); send.action = 'edit'; send.note = box ? box.value : ''; }
            if (act === 'reject') { const why = prompt('Why is this proposal wrong? (optional — it helps to teach the bot)'); if (why === null) return; send.reason = why; }
            try {
                const res = await fetch('/api/payerstatus/decision', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(send)});
                if (res.status === 401) { location.href = '/pin'; return; }
                const out = await res.json();
                if (out.error) { alert(out.error); return; }
                window._payerEdit = null;
                await loadPayerStatus(true);
            } catch (e) { alert('The decision was not saved: ' + e); }
        }
        async function loadPayerStatus(fresh) {
            try {
                const res = await fetch('/api/payerstatus' + (fresh ? '?fresh=1' : ''));
                const data = await res.json();
                if (data.error) { console.warn('payerstatus', data.error); return; }
                window._payerstatus = data;
                renderPayerStatus();
            } catch (e) { console.warn('payerstatus', e); }
        }

        // ── Submission (B02) ──
        // Thousands of claims: the search, the tiles and the order work on
        // all of them, and the table draws the first SUB_SHOW of the result.
        const SUB_SHOW = 300;
        const SUB_COLS = [['claim_id', 'Claim', 'num'], ['patient', 'Patient · DOS'], ['payer', 'Payer'], ['balance', 'Balance', 'num'], ['status', 'Status · since'],
            ['days_in_status', 'Days', 'num'], ['tat_limit', 'TAT'], ['days_over', 'Over', 'num'], ['submitted_at', 'Submitted'], ['ch_accepted_at', 'Clearinghouse accepted'],
            ['sent_at', 'Sent'], ['', 'Notes']];
        window._subTile = 'all'; window._subSort = null;
        function setSubTile(f) { window._subTile = (window._subTile === f ? 'all' : f); renderSubmission(); }
        function sortSubmission(key) { const cur = window._subSort || {}; window._subSort = { key, dir: cur.key === key ? -cur.dir : 1 }; renderSubmission(); }
        function renderSubmission() {
            const data = window._submission;
            if (!data) return;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const money = v => (v === '' || v == null) ? '' : '$' + Number(String(v).replace(/[^0-9.-]/g, '') || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
            const day = v => String(v || '').slice(0, 10);
            const sm = data.summary || {}, rows = data.rows || [], run = data.last_run || {}, last = data.reader || {};
            const meta = document.getElementById('submission-meta');
            if (meta) meta.textContent = rows.length ? `${nf(sm.read)} of ${nf(sm.claims)} claims read · as of ${data.as_of || ''} (${data.timezone || ''}) · TAT table ${data.tat_version || ''}` : '';
            if (window.activeBot === 'claimlogs') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                const judged = (sm.overdue || 0) + (sm.within || 0);
                set('hero-submitted', nf(sm.overdue)); set('hero-total', nf(sm.claims));
                set('hero-pct', judged ? Math.round((sm.within || 0) / judged * 100) + '%' : '—'); set('hero-remaining', nf((sm.claims || 0) - (sm.read || 0)));
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = (judged ? Math.round((sm.within || 0) / judged * 100) : 0) + '%';
            }
            const runEl = document.getElementById('submission-run');
            if (runEl) {
                const steps = run.steps || {}, order = run.order || [];
                const full = last.full_pass ? ` · full pass: ${esc(last.full_pass)}` : '';
                const left = last.left > 0 ? ` · <strong>${nf(last.left)}</strong> claim(s) wait for the next run` : '';
                const whole = last.run_at && last.list_complete === false ? ' · <span style="color:var(--bad)">the list was not read whole</span>' : '';
                const un = data.unparsed || {}, ut = un.texts || [], us = un.statuses || [];
                const cut = (ut.length || us.length) ? `<details style="margin-top:6px"><summary style="cursor:pointer">${nf(ut.length)} description(s) the parser could not cut · ${nf(us.length)} status name(s) it does not know</summary>`
                    + ut.map(x => `<div>${nf(x.claims)} claim(s) · ${esc(x.text)}</div>`).join('') + us.map(x => `<div>${nf(x.claims)} claim(s) · status: ${esc(x.status)}</div>`).join('') + '</details>' : '';
                runEl.innerHTML = (order.length ? `<strong>Last run</strong> ${esc(run.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '') + left + full + whole + cut;
            }
            const has = (r, c) => (r.exceptions || []).includes(c);
            const tileOf = {all: r => true, overdue: r => r.overdue, within: r => r.tat_limit != null && r.days_in_status != null && !r.overdue && !r.closed,
                closed: r => r.closed, no_tat: r => r.tat_limit == null && !r.closed, exceptions: r => (r.exceptions || []).length > 0, unread: r => !r.logs_read};
            const f = window._subTile;
            const tiles = document.getElementById('submission-tiles');
            if (tiles) {
                const tile = (label, n, key, color, meaning) => `<div class="chk-tile${f === key ? ' on' : ''}" data-sub="${esc(key)}" style="border-color:${f === key ? color : 'var(--bdr)'}"><div class="chk-tile-n" style="color:${color}">${nf(n)}</div><div class="chk-tile-l">${esc(label)}</div>${meaning ? `<div class="chk-tile-m">${esc(meaning)}</div>` : ''}</div>`;
                const worst = Object.entries(sm.by_status || {}).filter(e => e[1].overdue > 0).sort((a, b) => b[1].overdue - a[1].overdue).slice(0, 5);
                tiles.innerHTML = rows.length ? [
                    tile('claims', sm.claims, 'all', 'var(--text-secondary)', nf(sm.read) + ' read'),
                    tile('past their TAT', sm.overdue, 'overdue', 'var(--bad)', 'longest over first'),
                    tile('within their TAT', sm.within, 'within', 'var(--ok, var(--accent))', ''),
                    tile('closed', sm.closed, 'closed', 'var(--text-muted)', 'paid or settled: never overdue'),
                    tile('no TAT', sm.no_tat, 'no_tat', 'var(--text-muted)', 'status not in the TAT table'),
                    tile('to look at', Object.values(sm.exceptions || {}).reduce((a, b) => a + b, 0) ? rows.filter(tileOf.exceptions).length : 0, 'exceptions', 'var(--warning)', Object.entries(sm.exceptions || {}).map(e => e[0].toLowerCase().replace(/_/g, ' ') + ' ' + e[1]).join(' · ')),
                    tile('not read yet', (sm.claims || 0) - (sm.read || 0), 'unread', 'var(--text-muted)', 'their logs were not opened'),
                    ...Object.entries(sm.by_group || {}).map(([name, v]) => tile(name, v.claims, 'group:' + name, 'var(--info, var(--accent))', nf(v.overdue) + ' past their TAT')),
                    ...worst.map(([name, v]) => tile(name, v.overdue, 'status:' + name, 'var(--bad)', 'past TAT of ' + nf(v.claims))),
                ].join('') : '';
                tiles.querySelectorAll('.chk-tile').forEach(el => el.addEventListener('click', () => setSubTile(el.dataset.sub)));
            }
            const sort = window._subSort;
            const head = document.getElementById('submission-head');
            if (head) head.innerHTML = SUB_COLS.map(([k, label, cls]) => k
                ? `<th class="sortable${cls ? ' ' + cls : ''}" onclick="sortSubmission('${k}')" title="Sort by this column">${label}<span class="arr">${sort && sort.key === k ? (sort.dir > 0 ? '▲' : '▼') : ''}</span></th>`
                : `<th>${label}</th>`).join('');
            const box = document.getElementById('submission-search');
            const q = (box ? box.value : '').trim().toLowerCase();
            let shown = rows.filter(f.startsWith('status:') ? (r => r.status === f.slice(7)) : f.startsWith('group:') ? (r => r.group === f.slice(6)) : (tileOf[f] || tileOf.all));
            if (q) shown = shown.filter(r => [r.claim_id, r.patient, r.payer, r.status, r.dos].join(' ').toLowerCase().includes(q));
            if (sort) {
                const numeric = ['claim_id', 'balance', 'days_in_status', 'tat_limit', 'days_over'].includes(sort.key);
                const val = r => { const v = r[sort.key]; return numeric ? (v === '' || v == null ? null : Number(String(v).replace(/[^0-9.-]/g, ''))) : String(v || '').toLowerCase(); };
                shown = shown.slice().sort((a, b) => { const x = val(a), y = val(b);
                    if (x == null || x === '') return (y == null || y === '') ? 0 : 1;      // blanks last, both ways
                    if (y == null || y === '') return -1;
                    return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; });
            }
            const count = document.getElementById('submission-count');
            if (count) count.textContent = rows.length ? (shown.length > SUB_SHOW ? `showing the first ${nf(SUB_SHOW)} of ${nf(shown.length)} — the CSV has them all` : `${nf(shown.length)} claim(s)`) : '';
            const body = document.getElementById('submission-body');
            if (!body) return;
            if (!shown.length) {
                body.innerHTML = `<tr><td colspan="12" class="empty-state">${rows.length ? 'No claim matches.' : 'Nothing read yet. Use <strong>Run &amp; log → B02 · Read only these claims</strong> with a few claim numbers first.'}</td></tr>`;
                return;
            }
            const note = r => (r.exceptions || []).map(c => `<span class="verdict-pill" style="color:var(--warning)">${esc(c.toLowerCase().replace(/_/g, ' '))}</span>`).join(' ')
                + (r.submit_cycles > 1 ? ` <span style="font-size:11px;color:var(--text-muted)" title="First Submitted ${esc(r.submitted_first_at)} · first Clearinghouse Accepted ${esc(r.ch_accepted_first_at)}">${r.submit_cycles} submission cycles</span>` : '')
                + (!r.logs_read ? '<span style="font-size:11px;color:var(--text-muted)">logs not read yet</span>' : '');
            body.innerHTML = shown.slice(0, SUB_SHOW).map(r => `
                <tr>
                  <td class="num"><strong>${esc(r.claim_id)}</strong></td>
                  <td>${esc(r.patient || '—')}<div style="font-size:11px;color:var(--text-muted)">${esc(r.dos || '')}</div></td>
                  <td>${esc(r.payer || '—')}</td>
                  <td class="num">${money(r.balance)}</td>
                  <td>${esc(r.status || '—')}<div style="font-size:11px;color:var(--text-muted)" title="${r.last_change_from ? 'from ' + esc(r.last_change_from) : ''}">${r.last_change_at ? 'since ' + esc(r.last_change_at) : ''}</div></td>
                  <td class="num">${r.days_in_status == null ? '—' : '<strong>' + nf(r.days_in_status) + '</strong>'}</td>
                  <td>${r.closed ? '<span style="color:var(--text-muted)">closed</span>' : r.tat_limit == null ? '<span style="color:var(--text-muted)">no TAT</span>' : esc(r.tat_text)}</td>
                  <td class="num">${r.closed ? '' : r.overdue ? `<span style="color:var(--bad);font-weight:700" title="${r.tat_type === 'business' ? nf(r.days_counted) + ' business days in this status' : ''}">${nf(r.days_over)}${r.tat_type === 'business' ? '<span style="font-size:10px;font-weight:500"> bd</span>' : ''}</span>` : (r.tat_limit != null && r.days_in_status != null ? '<span style="color:var(--text-muted)">—</span>' : '')}</td>
                  <td>${esc(r.submitted_at || '—')}</td>
                  <td>${esc(r.ch_accepted_at || '—')}</td>
                  <td title="${r.sent_at ? 'From Billing Logs → Claim Submission. First sent: ' + esc(r.sent_first_at || r.sent_at) : 'Billing Logs → Claim Submission has no entry for this claim'}">${r.sent_at ? esc(r.sent_at) : (r.no_submission_log ? '<span style="color:var(--text-muted)">no submission log</span>' : '—')}<div style="font-size:11px;color:var(--text-muted)">${esc([r.sent_channel, r.sent_payer ? 'to ' + r.sent_payer : ''].filter(Boolean).join(' · '))}</div></td>
                  <td>${note(r)}</td>
                </tr>`).join('');
        }
        async function loadSubmission(fresh) {
            try {
                const res = await fetch('/api/submission' + (fresh ? '?fresh=1' : ''));
                const data = await res.json();
                if (data.error) { console.warn('submission', data.error); return; }
                window._submission = data;
                renderSubmission();
            } catch (e) { console.warn('submission', e); }
        }

        // ── Encounters (B00) ──
        window._encFilter = '';
        function setEncFilter(f) { window._encFilter = (window._encFilter === f ? '' : f); renderEncounters(); }
        function renderEncounters() {
            const data = window._encounters;
            if (!data) return;
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
            const sm = data.summary || {}, rows = data.rows || [], hist = data.history || [];
            const meta = document.getElementById('encounters-meta');
            if (meta) meta.textContent = sm.run_at ? `${sm.filter || 'Progress Notes Locked'} · service date ${sm.since || ''} → ${sm.until || ''} · read ${sm.run_at}` : '';
            if (window.activeBot === 'encounters') {
                const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                set('hero-submitted', nf(sm.waiting)); set('hero-pct', sm.oldest ? 'oldest ' + sm.oldest : '—');
                set('hero-remaining', hist.length ? nf(hist[0].encounters) : '0');
                const fill = document.getElementById('hero-progress-fill');
                if (fill) fill.style.width = '0%';
            }
            const run = document.getElementById('encounters-run');
            if (run) {
                const lr = data.last_run || {}; const steps = lr.steps || {}, order = lr.order || [];
                run.innerHTML = order.length ? `<strong>Last run</strong> ${esc(lr.started_at || '')} · ` + order.map(k => `<strong>${esc(k)}:</strong> ${esc(steps[k])}`).join(' · ') : '';
            }
            const tiles = document.getElementById('encounters-tiles');
            if (tiles) {
                const f = window._encFilter;
                const tile = (label, n, key, meaning) => `<div class="chk-tile${f === key && key ? ' on' : ''}" data-enc="${esc(key)}" style="border-color:${f === key && key ? 'var(--accent)' : 'var(--bdr)'}"><div class="chk-tile-n">${nf(n)}</div><div class="chk-tile-l">${esc(label)}</div>${meaning ? `<div class="chk-tile-m">${esc(meaning)}</div>` : ''}</div>`;
                const payers = Object.entries(sm.by_payer || {}).sort((a, b) => b[1] - a[1]).slice(0, 6);
                tiles.innerHTML = sm.run_at ? [tile('waiting for a claim', sm.waiting, '', sm.oldest ? 'service dates ' + sm.oldest + ' → ' + sm.newest : Number(sm.waiting) > 0 ? 'rows not read' : 'nothing waiting'),
                    ...payers.map(([name, n]) => tile(name, n, name, ''))].join('') : '';
                tiles.querySelectorAll('.chk-tile').forEach(el => el.addEventListener('click', () => setEncFilter(el.dataset.enc)));
            }
            const body = document.getElementById('encounters-body');
            if (body) {
                const shown = rows.filter(r => !window._encFilter || (r.insurance || '(none)') === window._encFilter);
                body.innerHTML = shown.length ? shown.map(r => `
                    <tr><td>${esc(r.service_date)}</td><td><strong>${esc(r.patient || '—')}</strong></td><td>${esc(r.provider || '—')}</td><td>${esc(r.resource || '—')}</td><td>${esc(r.insurance || '—')}</td></tr>`).join('')
                    : `<tr><td colspan="5" class="empty-state">${sm.run_at ? (rows.length ? 'Nothing under this tile.' : Number(sm.waiting) > 0 ? 'eCW lists ' + nf(sm.waiting) + ' encounter(s), but their rows could not be read. Nothing was changed in eCW.' : 'Nothing is waiting: every encounter with a locked note already has a claim.') : 'Nothing read yet. Use <strong>List the locked encounters</strong>.'}</td></tr>`;
            }
            const hb = document.getElementById('encounters-history');
            if (hb && hist.length) {
                const part = (n, label) => (n == null ? '' : `${nf(n)} ${label}`);
                hb.innerHTML = hist.map(h => `
                    <tr><td>${esc(h.at)}</td><td class="num"><strong>${nf(h.encounters)}</strong></td><td class="num">${nf(h.left)}</td>
                    <td>${esc([part(h.electronic, 'ready electronic'), part(h.paper, 'ready paper'), part(h.with_errors, 'with errors')].filter(Boolean).join(' · ') || '—')}</td>
                    <td>No — window closed, nothing pressed</td></tr>`).join('');
            }
        }
        async function loadEncounters() {
            try {
                const res = await fetch('/api/encounters');
                const data = await res.json();
                if (data.error) { console.warn('encounters', data.error); return; }
                window._encounters = data;
                renderEncounters();
            } catch (e) { console.warn('encounters', e); }
        }

        // ── Every table: click a column to sort (again: the other way), and a
        // search box above it. Done on the rows as drawn, so it works for all
        // the tables alike and survives each refresh: the table is redrawn
        // every few seconds and the order and the search are put back.
        // Reminders has its own (it also sorts what it exports).
        const SMART_TABLES = ['claims-body', 'checks-body', 'post-body', 'bank-body', 'denials-body', 'priority-body', 'encounters-body', 'encounters-history'];
        const NO_SEARCH = ['encounters-history'];
        window._tbl = {};
        function cellKey(td) {
            const raw = (td ? td.innerText : '').trim();
            const first = raw.split(String.fromCharCode(10))[0].trim();
            let m = first.match(/^(\d{1,2})[-\/](\d{1,2})[-\/](\d{4})/);
            if (m) return [1, Number(m[3]) * 10000 + Number(m[1]) * 100 + Number(m[2])];
            m = first.match(/^(\d{4})-(\d{2})-(\d{2})/);
            if (m) return [1, Number(m[1]) * 10000 + Number(m[2]) * 100 + Number(m[3])];
            const num = first.replace(/[$,%\s]/g, '').replace(/^\((.*)\)$/, '-$1');
            if (num !== '' && /^-?\d*\.?\d+$/.test(num)) return [1, parseFloat(num)];
            m = first.match(/^P([1-9])(?![0-9A-Za-z])/);                        // P1 … P4
            if (m) return [1, Number(m[1])];
            m = first.match(/^-?[\d,]*\.?\d+/);                 // "34 days"
            if (m && /^[\d$(-]/.test(first)) return [1, parseFloat(m[0].replace(/,/g, ''))];
            return [raw === '' || raw === '—' ? 3 : 2, raw.toLowerCase()];
        }
        function applyTable(id) {
            const body = document.getElementById(id), st = window._tbl[id];
            if (!body || !st) return;
            // Its own reordering is not a redraw: the watch is off while it works.
            if (st.watch) st.watch.disconnect();
            try {
                body.querySelectorAll('tr.tbl-nomatch').forEach(tr => tr.remove());
                const rows = Array.from(body.rows).filter(tr => !tr.querySelector('.empty-state'));
                if (st.col != null && rows.length > 1) {
                    const keyed = rows.map((tr, i) => [cellKey(tr.cells[st.col]), i, tr]);
                    keyed.sort((a, b) => {
                        // Blanks stay last whichever way the column goes.
                        if (a[0][0] !== b[0][0]) return (a[0][0] === 3 || b[0][0] === 3) ? a[0][0] - b[0][0] : (a[0][0] - b[0][0]) * st.dir;
                        if (a[0][1] < b[0][1]) return -st.dir;
                        if (a[0][1] > b[0][1]) return st.dir;
                        return a[1] - b[1];
                    });
                    for (const k of keyed) body.appendChild(k[2]);
                }
                const q = (st.q || '').trim().toLowerCase();
                let shown = 0;
                for (const tr of rows) { const hit = !q || tr.textContent.toLowerCase().includes(q); tr.hidden = !hit; if (hit) shown++; }
                if (q && rows.length && !shown) {
                    const tr = document.createElement('tr'); tr.className = 'tbl-nomatch';
                    const td = document.createElement('td'); td.colSpan = 20; td.textContent = 'No row matches “' + st.q.trim() + '”.';
                    tr.appendChild(td); body.appendChild(tr);
                }
                if (st.count) st.count.textContent = q ? shown + ' of ' + rows.length : '';
                const head = body.closest('table').tHead;
                if (head) Array.from(head.rows[head.rows.length - 1].cells).forEach((th, i) => {
                    const arr = th.querySelector('.arr'); if (arr) arr.textContent = st.col === i ? (st.dir > 0 ? '▲' : '▼') : '';
                    if (st.col === i) th.setAttribute('aria-sort', st.dir > 0 ? 'ascending' : 'descending'); else th.removeAttribute('aria-sort');
                });
            } finally { if (st.watch) st.watch.observe(body, {childList: true}); }
        }
        function smartTable(id) {
            const body = document.getElementById(id);
            if (!body || window._tbl[id]) return;
            const table = body.closest('table'), head = table && table.tHead;
            if (!head) return;
            const st = window._tbl[id] = {col: null, dir: 1, q: ''};
            Array.from(head.rows[head.rows.length - 1].cells).forEach((th, i) => {
                if (!th.textContent.trim()) return;
                th.classList.add('sortable'); th.title = 'Sort by this column';
                th.tabIndex = 0; th.setAttribute('role', 'button');
                const arr = document.createElement('span'); arr.className = 'arr'; th.appendChild(arr);
                const go = () => { st.dir = st.col === i ? -st.dir : 1; st.col = i; applyTable(id); };
                th.addEventListener('click', go);
                th.addEventListener('keydown', ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); go(); } });
            });
            if (!NO_SEARCH.includes(id)) {
                const tools = document.createElement('div'); tools.className = 'tbl-tools auto';
                const box = document.createElement('input'); box.type = 'search'; box.placeholder = 'Search this table…';
                box.setAttribute('aria-label', 'Search this table');
                const count = document.createElement('span'); count.className = 'tbl-count';
                box.addEventListener('input', () => { st.q = box.value; applyTable(id); });
                tools.appendChild(box); tools.appendChild(count); st.count = count;
                const wrap = table.closest('.claims-table-wrap') || table;
                wrap.parentNode.insertBefore(tools, wrap);
            }
            st.watch = new MutationObserver(() => { if (st.col != null || st.q) applyTable(id); });
            st.watch.observe(body, {childList: true});
        }
        document.addEventListener('DOMContentLoaded', () => { for (const id of SMART_TABLES) { try { smartTable(id); } catch (e) { console.warn('table', id, e); } } });

        async function loadChecks() {
            try {
                const res = await fetch('/api/checks');
                window._checksData = await res.json();
                renderChecks();
            } catch (e) { console.error('loadChecks failed', e); }
        }

        // ---- Date filter (hero card) ----
        // Filters everything the page shows — the headline counter, the
        // pipeline, the stats and the claims table — by service date or by
        // the date the packet was sent. Claims carry dates in two shapes:
        // dos "MM/DD/YYYY" and symplisend_submitted_at "YYYY-MM-DD HH:MM:SS
        // UTC"; both normalise to ISO so <input type=date> values compare as
        // plain strings.
        function _claimDateISO(c, field) {
            if (field === 'sent') {
                const m = String(c.symplisend_submitted_at || '').match(/^(\d{4}-\d{2}-\d{2})/);
                return m ? m[1] : '';
            }
            // The claim's service date — the same one the DOS column shows and
            // the one eCW's Claims list filters on. Not the encounter date: that
            // is when the IV was given, and showing it as the DOS made claim
            // 7807 read 2026-08-17 where eCW says 08/19/2026, and made every
            // claim sharing an encounter look like a duplicate (2026-09-21).
            return _toISO(c.service_date) || _toISO(c.dos);
        }

        function _toISO(v) {
            const t = String(v || '').trim();
            let m = t.match(/^(\d{4})-(\d{2})-(\d{2})/);
            if (m) return `${m[1]}-${m[2]}-${m[3]}`;
            m = t.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})/);
            return m ? `${m[3]}-${m[1].padStart(2, '0')}-${m[2].padStart(2, '0')}` : '';
        }

        function dateFilterActive() {
            return !!((document.getElementById('df-from') || {}).value
                      || (document.getElementById('df-to') || {}).value);
        }

        function applyDateFilter(claims) {
            const from = (document.getElementById('df-from') || {}).value || '';
            const to = (document.getElementById('df-to') || {}).value || '';
            if (!from && !to) return claims;
            const field = (document.getElementById('df-field') || {}).value || 'dos';
            return claims.filter(c => {
                const d = _claimDateISO(c, field);
                if (!d) return false;
                if (from && d < from) return false;
                if (to && d > to) return false;
                return true;
            });
        }

        function onDateFilterChange() {
            const bar = document.getElementById('date-filter');
            if (bar) bar.classList.toggle('active', dateFilterActive());
            if (window.activeBot === 'reminders') { renderReminders(); return; }
            // Re-render from the cached load; a filter change should not cost
            // a 3MB refetch.
            if (window._allClaims) {
                const claims = applyDateFilter(claimsForActiveBot(window._allClaims));
                renderStats(claims);
                renderPipeline(claims);
                renderClaims(claims);
            } else {
                loadData();
            }
            loadCounts();
        }

        function clearDateFilter() {
            for (const id of ['df-from', 'df-to']) {
                const el = document.getElementById(id);
                if (el) el.value = '';
            }
            onDateFilterChange();
        }

        // The claims headline (2026-09-20): what is still to send, out of the
        // claims in eCW — the table below shows exactly those; the sent ones
        // are the bar and the small print.
        // "Sent" — one definition for the headline, the tally and the table:
        // a claim in a submitted state (FLN# captured, paid, closed, final)
        // or flagged as sent through SympliSend. Sent claims are the audit
        // log's business; this page is about what is still to send.
        const isSent = c => (PIPELINE_STAGES.submitted.states || []).includes(parseInt(c.state || c.current_state || 0)) || !!c.symplisend_submitted;
        // eCW's claim lookup no longer lists this claim — its status moved on,
        // or it fell outside the window the bot searches. The bot keeps the row
        // for its history; it is not something we are waiting to send.
        const isArchived = c => c.ecw_visible === false;
        // What SympliSend needs — the submission gate's own rule: the HCFA,
        // the IV Note (of the right patient) and a verified subscriber ID.
        // The Progress Note rides along when we hold it; it never holds the
        // packet back.
        const missingFor = c => [
            !c.hcfa_s3_path ? 'HCFA' : '',
            !c.prog_notes_s3_path ? 'IV Note' : '',
            (c.prog_notes_s3_path && c.iv_note_patient_mismatch) ? 'IV Note is another patient' : '',
            // The note must be locked in eCW (2026-10-02): unsigned notes were unlocked notes.
            (c.prog_notes_s3_path && !c.iv_note_patient_mismatch && c.iv_note_locked === false) ? 'IV Note not locked' : '',
            (c.prog_notes_s3_path && !c.iv_note_patient_mismatch && c.iv_note_locked === undefined) ? 'IV Note lock not verified' : '',
            !c.subscriber_id ? 'Subscriber ID' : c.subscriber_id_unverified ? 'Subscriber ID unverified' : '',
        ].filter(Boolean);
        const needsWork = c => missingFor(c).length > 0;

        // The claims headline (2026-09-20): how many claims are still to
        // send, and how many of those have a complete packet — exactly the
        // rows the table shows.
        function paintClaimsHero(pending, ready) {
            const nf = n => Number(n || 0).toLocaleString('en-US');
            const pct = pending ? Math.round((ready / pending) * 100) : 0;
            const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
            set('hero-submitted', nf(pending));
            const lbl = document.getElementById('hero-num-label');
            if (lbl) { lbl.hidden = false; lbl.textContent = pending === 1 ? ' claim to send' : ' claims to send'; }
            const of = document.getElementById('hero-of');
            if (of) of.hidden = true;
            set('hero-pct', pct + '%');
            set('hero-pct-label', 'ready to upload');
            set('hero-remaining', nf(pending - ready));
            set('hero-remaining-label', 'still missing documents');
            const note = document.getElementById('hero-archived');
            if (note) {
                const n = window._archivedCount || 0;
                note.hidden = !n;
                note.textContent = n ? `${nf(n)} more are kept for their history — eCW's claim lookup no longer lists them` : '';
            }
            const fill = document.getElementById('hero-progress-fill');
            if (fill) fill.style.width = pct + '%';
        }

        async function loadCounts() {
            if (window.activeBot === 'eob' || window.activeBot === 'denials' || window.activeBot === 'priority' || window.activeBot === 'reminders' || window.activeBot === 'posting' || window.activeBot === 'encounters' || window.activeBot === 'claimlogs' || window.activeBot === 'surveillance' || window.activeBot === 'payerstatus' || window.activeBot === 'reimbursement') return;   // those tabs write their own headline
            // With a date filter on, the headline is computed from the cached
            // claims with the SAME state definition the server uses
            // (PIPELINE_STAGES.submitted) — one definition, two callers.
            if (dateFilterActive() && window._allClaims) {
                const rows = applyDateFilter(claimsForActiveBot(window._allClaims));
                const live = rows.filter(c => !isSent(c));
                window._archivedCount = live.filter(isArchived).length;
                const pending = live.filter(c => !isArchived(c));
                paintClaimsHero(pending.length, pending.filter(c => !needsWork(c)).length);
                const hint = document.getElementById('df-hint');
                if (hint) hint.textContent = 'filtered';
                return;
            }
            try {
                const res = await fetch('/api/claim-counts');
                const data = await res.json();
                const c = data[window.activeBot];
                if (!c || !c.total) return;
                window._archivedCount = c.archived ?? 0;
                paintClaimsHero(c.pending ?? (c.total - c.submitted), c.ready ?? 0);
            } catch (e) { /* the next tick will retry */ }
        }

        async function loadData() {
            try {
                const res = await fetch('/api/claims');
                // The PIN lasts 12 hours: an open page whose PIN ran out goes back to the door.
                if (res.status === 401) { location.href = '/pin'; return; }
                const data = await res.json();
                window._allClaims = data.claims;
                const claims = applyDateFilter(claimsForActiveBot(data.claims));
                renderStats(claims);
                renderPipeline(claims);
                renderClaims(claims);
                renderTasks(data.tasks);
            } catch (e) {
                console.error('Failed to load data:', e);
            }
        }

        // Incremental log rendering — only APPEND new lines instead of replacing
        // the whole panel on every poll. Stops the 5s flicker that wiped any text
        // the user was selecting / reading. State:
        //   _logSeen        : Set of recently-rendered lines (de-dupe)
        //   _logRunAnchor   : timestamp set when a new task is sent; lines older
        //                    than this are filtered out so a fresh run starts clean
        let _logSeen = new Set();
        let _logRunAnchor = 0;
        const _MAX_LOG_LINES = 800;
        const _MAX_SEEN = 1500;

        function clearLogs(reason) {
            const body = document.getElementById('logs-body');
            if (body) body.innerHTML = `<div class="log-line info">— logs cleared (${reason}) —</div>`;
            _logSeen = new Set();
            _logRunAnchor = Date.now();
        }

        // Best-effort parse of journalctl's "May 21 03:25:11" prefix → ms timestamp.
        function _parseLogTs(line) {
            const m = (line || '').match(/^([A-Z][a-z]{2})\s+(\d+)\s+(\d{2}):(\d{2}):(\d{2})/);
            if (!m) return 0;
            const months = {Jan:0,Feb:1,Mar:2,Apr:3,May:4,Jun:5,Jul:6,Aug:7,Sep:8,Oct:9,Nov:10,Dec:11};
            const now = new Date();
            const d = new Date(now.getFullYear(), months[m[1]] || 0, parseInt(m[2]),
                               parseInt(m[3]), parseInt(m[4]), parseInt(m[5]));
            return d.getTime();
        }

        async function loadLogs() {
            if (VIEWER) return;
            try {
                const res = await fetch('/api/logs?bot=' + encodeURIComponent(window.activeBot || 'submissions'));
                const data = await res.json();
                const body = document.getElementById('logs-body');
                if (!body) return;
                // First load: clear the "Loading..." placeholder.
                if (body.firstElementChild && body.firstElementChild.textContent === 'Loading logs...') {
                    body.innerHTML = '';
                }
                // Preserve user's scroll position unless they're pinned to the bottom.
                const atBottom = (body.scrollHeight - body.scrollTop - body.clientHeight) < 40;
                const frag = document.createDocumentFragment();
                let added = 0;
                for (const line of (data.logs || [])) {
                    if (_logSeen.has(line)) continue;
                    if (_logRunAnchor && _parseLogTs(line) > 0 && _parseLogTs(line) < _logRunAnchor) continue;
                    _logSeen.add(line);
                    let cls = 'info';
                    if (line.includes('ERROR')) cls = 'error';
                    else if (line.includes('WARNING')) cls = 'warning';
                    else if (line.includes('complete') || line.includes('SUCCESS')) cls = 'success';
                    const div = document.createElement('div');
                    div.className = 'log-line ' + cls;
                    div.textContent = line;
                    frag.appendChild(div);
                    added++;
                }
                if (added > 0) {
                    body.appendChild(frag);
                    // Trim the panel — keep newest _MAX_LOG_LINES only.
                    while (body.childElementCount > _MAX_LOG_LINES) body.removeChild(body.firstElementChild);
                    // Trim the seen-set so it doesn't grow forever.
                    if (_logSeen.size > _MAX_SEEN) {
                        const arr = Array.from(_logSeen);
                        _logSeen = new Set(arr.slice(arr.length - _MAX_SEEN / 2));
                    }
                    if (atBottom) body.scrollTop = body.scrollHeight;
                }
            } catch (e) {
                console.error('Failed to load logs:', e);
            }
        }

        function renderStats(claims) {
            if (window.activeBot === 'eob' || window.activeBot === 'denials' || window.activeBot === 'priority' || window.activeBot === 'reminders' || window.activeBot === 'posting' || window.activeBot === 'encounters' || window.activeBot === 'claimlogs' || window.activeBot === 'surveillance' || window.activeBot === 'payerstatus' || window.activeBot === 'reimbursement') return;   // those tabs write their own headline
            const live = claims.filter(c => !isSent(c));
            window._archivedCount = live.filter(isArchived).length;
            const pending = live.filter(c => !isArchived(c));
            paintClaimsHero(pending.length, pending.filter(c => !needsWork(c)).length);
        }

        function renderPipeline(claims) {
            const grid = document.getElementById('pipeline-grid');
            if (!grid) return;
            const getState = c => parseInt(c.state || c.current_state || 0);
            grid.innerHTML = '';

            const stageKeys = Object.keys(PIPELINE_STAGES);
            stageKeys.forEach((key, idx) => {
                const stage = PIPELINE_STAGES[key];
                const stageClaims = claims.filter(c => stage.states.includes(getState(c)));
                const count = stageClaims.length;

                // Build detail chips showing internal state breakdown
                const breakdown = {};
                for (const c of stageClaims) {
                    const s = getState(c);
                    const label = STATE_LABELS[s] || `State ${s}`;
                    breakdown[label] = (breakdown[label] || 0) + 1;
                }
                const detailChips = Object.entries(breakdown).map(([label, cnt]) =>
                    `<span class="detail-chip has-count">${cnt} ${label}</span>`
                ).join('');

                const arrow = idx < stageKeys.length - 1
                    ? '<div class="stage-arrow">→</div>'
                    : '';

                grid.innerHTML += `
                    <div class="pipeline-stage" onclick="openBSDrawer('${key}', '${stage.label}')">
                        <div class="stage-count" style="color: ${stage.color};">${count}</div>
                        <div class="stage-name">${stage.label}</div>
                        <div class="stage-bar" style="background: ${stage.color};"></div>
                        ${detailChips ? `<div class="stage-details">${detailChips}</div>` : ''}
                        ${arrow}
                    </div>`;
            });
        }

        // ---- Claims search (table only) ----
        // Filters just the table, not the headline or the pipeline: search is
        // for finding a row, the date filter is for scoping the numbers.
        // Client-side over the cached load, so clearing the box restores every
        // row instantly — the audit page's slow-response race cannot happen.
        function applyClaimsSearch(claims) {
            const q = ((document.getElementById('claims-search') || {}).value || '')
                .trim().toLowerCase();
            if (!q) return claims;
            const terms = q.split(/\s+/);
            return claims.filter(c => {
                const hay = [c.claim_id, c.patient_name, c.dos, c.service_date,
                             c.original_ref_no, c.subscriber_id, c.claim_status,
                             c.ecw_status_code, c.submission_type, c.cpt]
                    .map(v => String(v || '').toLowerCase()).join(' ');
                return terms.every(t => hay.includes(t));
            });
        }

        let _claimsSearchTimer = null;
        function onClaimsSearch() {
            clearTimeout(_claimsSearchTimer);
            _claimsSearchTimer = setTimeout(() => {
                if (window._allClaims) {
                    renderClaims(applyDateFilter(claimsForActiveBot(window._allClaims)));
                } else {
                    loadData();
                }
            }, 150);
        }

        function renderClaims(claims) {
            const body = document.getElementById('claims-body');
            const meta = document.getElementById('claims-meta');
            // Claims already sent to SympliSend are done and live in the
            // audit log (2026-09-20): this table is what is still to send.
            const submittedN = claims.filter(isSent).length;
            claims = claims.filter(c => !isSent(c) && !isArchived(c));
            const beforeSearch = claims.length;
            claims = applyClaimsSearch(claims);
            const searching = claims.length !== beforeSearch;
            if (!claims.length) {
                body.innerHTML = searching
                    ? '<tr><td colspan="8" class="empty-state">No claims match the search.</td></tr>'
                    : submittedN ? `<tr><td colspan="8" class="empty-state">Nothing to send — every claim here (${submittedN}) is already sent to SympliSend. See the <a href="/audit">Audit Log</a>.</td></tr>`
                    : '<tr><td colspan="8" class="empty-state">No claims yet. Use <strong>▶ Run → Get documentation from eCW</strong> on the right.</td></tr>';
                if (meta) meta.textContent = searching ? `0 of ${beforeSearch} claims match` : '';
                return;
            }
            if (searching && meta) {
                meta.textContent = `${claims.length} of ${beforeSearch} claims match`;
            }
            // Show metadata about the last scrape
            if (meta) {
                const scraped = claims.find(c => c.scraped_at);
                meta.textContent = scraped ? `Last scraped: ${scraped.scraped_at}` : '';
            }
            // Find the single most-recent processing_at across ALL claims. The bot
            // processes claims serially, so only the claim with the LATEST timestamp
            // (and within the last 90s, with a non-empty current_step) is "live".
            let _liveProcessingAt = null;
            let _liveProcessingClaimId = null;
            for (const cc of claims) {
                if (!cc.processing_at) continue;
                if (!(cc.current_step || '').trim()) continue;
                try {
                    const _ts = new Date(String(cc.processing_at).replace(' UTC', 'Z').replace(' ', 'T')).getTime();
                    if (!isNaN(_ts) && (Date.now() - _ts) < 90000) {
                        if (_liveProcessingAt === null || _ts > _liveProcessingAt) {
                            _liveProcessingAt = _ts;
                            _liveProcessingClaimId = cc.claim_id;
                        }
                    }
                } catch(e) {}
            }
            // Sort claims by readiness so, top→bottom, the user sees:
            //   0. The claim being processed RIGHT NOW (live)
            //   1. Pending — still missing HCFA / IV / Progress note
            //   2. Ready to submit — all docs captured, not yet sent
            //   3. Submitted — done, sinks to the bottom (out of attention)
            // Within each group, newer service dates first.
            const _claimNeedsWork = (c) => !c.symplisend_submitted && needsWork(c);
            const _readinessRank = (c) => {
                if (_liveProcessingClaimId !== null && c.claim_id === _liveProcessingClaimId) return 0;
                if (c.symplisend_submitted) return 3;
                if (_claimNeedsWork(c)) return 1;
                return 2;
            };
            claims.sort((a, b) => {
                const ra = _readinessRank(a);
                const rb = _readinessRank(b);
                if (ra !== rb) return ra - rb;
                return (b.service_date || '').localeCompare(a.service_date || '');
            });
            // If every claim shares one payer, hide the column and surface the
            // payer name once in the section title — saves a wide column for a
            // value that never changes.
            const _uniquePayers = [...new Set(claims.map(c => (c.payer || '').trim()).filter(Boolean))];
            const _payerTitle = document.getElementById('claims-payer-title');
            const _hidePayer = _uniquePayers.length === 1;
            if (_payerTitle) _payerTitle.textContent = _hidePayer ? `· ${_uniquePayers[0]}` : '';
            const _tableWrap = document.querySelector('#claims-section-submissions .claims-table-wrap');
            if (_tableWrap) _tableWrap.classList.toggle('hide-payer', _hidePayer);

            // Type counts — Office Visit vs IV Therapy, plus IVs missing their
            // progress note (encounter_file_s3_path empty) so reviewers see at a
            // glance how many still need a doc.
            const _officeRe = /\b(9920[1-5]|9921[1-5])\b/;
            let _ovCount = 0, _ivCount = 0, _ivNoProgCount = 0;
            for (const c of claims) {
                const isOfc = !!c.office_visit || _officeRe.test(String(c.cpt || ''));
                if (isOfc) {
                    _ovCount++;
                } else {
                    _ivCount++;
                    if (!c.encounter_file_s3_path) _ivNoProgCount++;
                }
            }
            const _typeCounts = document.getElementById('claims-type-counts');
            if (_typeCounts) {
                const missingPart = _ivNoProgCount > 0
                    ? ` <span style="color:var(--text-muted);margin:0 4px;">·</span>` +
                      `<span style="color:var(--text-muted);" title="No Progress Note captured — it is attached when we hold one, but it never holds the packet back">📄 ${_ivNoProgCount} without progress note</span>`
                    : '';
                _typeCounts.innerHTML = `<span style="color:#3b82f6;">🏥 ${_ovCount} Office Visit${_ovCount === 1 ? '' : 's'}</span>` +
                                        ` <span style="color:var(--text-muted);margin:0 4px;">·</span>` +
                                        `<span style="color:var(--text-muted);">💉 ${_ivCount} IV Therap${_ivCount === 1 ? 'y' : 'ies'}</span>` +
                                        missingPart;
            }

            body.innerHTML = claims.map(c => {
                const state = parseInt(c.state || c.current_state || 0);
                const stageKey = getStageKey(state);
                // HCFA status.
                //
                // This used to show the chip whenever state >= 2, whether or
                // not the file existed — so a claim whose PDF capture failed
                // still read "📄 HCFA" and looked complete. The subscriber ID
                // is parsed out of HCFA box 1a, so those claims were also
                // missing that, and the pair blocked submission silently.
                //
                // Now: the chip only when the file is really in S3, and a
                // visible failure when generation was attempted without one.
                const hcfaTitle = c.hcfa_generated_at ? `Generated: ${c.hcfa_generated_at}` : '';
                const hcfaTried = !!c.hcfa_triggered || !!c.hcfa_generated_at;
                let hcfaCell;
                if (c.hcfa_s3_path) {
                    hcfaCell = `<span class="hcfa-link" onclick="window.open('/api/hcfa_pdf/${c.claim_id}', '_blank')" title="${hcfaTitle}">📄 HCFA</span>`;
                } else if (hcfaTried) {
                    const when = c.hcfa_generated_at ? ` at ${c.hcfa_generated_at}` : '';
                    hcfaCell = `<span style="color:#ef4444;font-size:11px;font-weight:600;" title="ECW was asked for the HCFA${when} but the PDF never downloaded. Re-run ECW Obtain Claims Documentation for this claim.">🚫 HCFA failed</span>`;
                } else {
                    hcfaCell = '<span class="doc-missing">HCFA —</span>';
                }
                // Submission type from Box 22
                const subType = c.submission_type || (state >= 2 ? 'Pending' : '—');
                const refNo = c.original_ref_no || '';
                const subscriberId = c.subscriber_id || '';
                const subColor = subType === 'First Time Submission' ? '#4ade80' 
                    : subType === 'Resubmission' ? '#f59e0b' : 'var(--text-muted)';
                let subCell;
                if (subType === 'Resubmission' && refNo) {
                    subCell = `<span style="color:${subColor};font-weight:600;font-size:11px;">${subType}</span><br><span style="font-size:10px;color:var(--text-muted);">Ref: ${refNo}</span>`;
                } else if (subType === 'First Time Submission') {
                    subCell = `<span style="color:${subColor};font-weight:600;font-size:11px;">${subType}</span>`
                        + (subscriberId ? `<br><span style="font-size:10px;color:var(--text-muted);">ID: ${subscriberId}</span>` : '');
                } else {
                    subCell = `<span style="color:${subColor};font-weight:500;font-size:11px;">${subType}</span>`;
                }
                // ECW claim-status indicator (post-submission status update in eCW).
                // Green ✓ once the bot set the claim to "Claim sent via Symplisend" and
                // verified it; amber ⏳ while submitted but the ECW status isn't updated yet.
                if (c.ecw_status_updated) {
                    const _ecwTip = 'ECW status set to "' + (c.ecw_status_code || 'Claim sent via Symplisend') + '"'
                        + (c.ecw_status_updated_at ? ' · ' + c.ecw_status_updated_at : '');
                    subCell += `<br><span style="font-size:10px;color:#4ade80;font-weight:600;" title="${_ecwTip}">✓ ECW status updated</span>`;
                } else if (c.symplisend_submitted) {
                    subCell += `<br><span style="font-size:10px;color:var(--warning);" title="Submitted to SympliSend — ECW claim status not updated yet">⏳ ECW status pending</span>`;
                }
                // Progress Notes — clickable if captured
                const hasProgNotes = !!c.prog_notes_s3_path;
                const lockPill = !hasProgNotes ? ''
                    : c.iv_note_locked === true ? `<span style="font-size:10px;color:#4ade80;margin-left:4px" title="Locked in eCW${c.iv_note_signed_by ? ' — signed by ' + c.iv_note_signed_by : ''}">🔒</span>`
                    : c.iv_note_locked === false ? `<span style="font-size:10px;color:var(--warning);margin-left:4px;font-weight:600" title="Not locked in eCW${c.note_owner ? ' — to be locked by ' + c.note_owner : ''}${c.unlock_notice_sent_at ? ' · notice sent ' + String(c.unlock_notice_sent_at).slice(0, 10) : ''}">🔓 not locked</span>`
                    : `<span style="font-size:10px;color:var(--text-muted);margin-left:4px" title="Lock not verified yet — read again on the next documentation run">🔓?</span>`;
                const progNotesCell = hasProgNotes
                    ? `<span class="hcfa-link" onclick="window.open('/api/prog_notes/${c.claim_id}', '_blank')" title="Captured: ${c.prog_notes_captured_at || ''}">📝 IV Note</span>${lockPill}`
                    : '<span class="doc-missing">IV Note —</span>';
                // Office visit (E/M CPT 99201-99205 / 99211-99215) → only HCFA + IV Note,
                // no Progress Note required. Honor the persisted flag or detect from CPT.
                const isOffice = !!c.office_visit || /\b(9920[1-5]|9921[1-5])\b/.test(String(c.cpt || ''));
                const officeVisitCell = isOffice
                    ? `<span style="color:#3b82f6;font-size:11px;font-weight:600;" title="CPT ${c.cpt || ''} — Progress Note not required">🏥 Office Visit</span>`
                    : `<span style="color:var(--text-muted);font-size:11px;">💉 IV Therapy</span>`;
                // Encounter File — clickable if captured; N/A for office visits;
                // "Not Found" (red) when the Encounters tab had no row matching
                // the Rx Start Date + allowed visit type; "Needs Review" (yellow)
                // for any other failure (capture/PDF/click problems where the
                // encounter exists but couldn't be retrieved).
                // Manual-upload affordance for any failed state (Not Found /
                // Needs Review): user clicks "Upload" → file picker → POST PDF
                // to /api/encounter_file/<cid>/upload → DDB cleared + S3 written.
                // "Skip" button flags the claim as not needing a Progress Note
                // (manual override for diagnostic-only / mixed CPT cases).
                const uploadBtn = `<a href="#" onclick="event.stopPropagation();uploadEncounterFile('${c.claim_id}');return false;" style="margin-left:6px;color:var(--info);text-decoration:underline;font-size:10px;">📤 Upload</a>`;
                const skipBtn = `<a href="#" onclick="event.stopPropagation();skipProgressNote('${c.claim_id}', true);return false;" style="margin-left:6px;color:var(--success);text-decoration:underline;font-size:10px;" title="Mark this claim as not needing a Progress Note (submittable without one)">✓ Skip</a>`;
                let encFileCell = '<span class="doc-missing">Progress Note —</span>';
                if (c.encounter_file_s3_path) {
                    encFileCell = `<span class="hcfa-link" onclick="window.open('/api/encounter_file/${c.claim_id}', '_blank')" title="Captured: ${c.encounter_file_captured_at || ''}">📄 Progress Note</span>`;
                } else if (isOffice) {
                    encFileCell = `<span style="color:var(--text-muted);font-size:11px;">N/A · Office Visit</span>`;
                } else if (c.progress_note_not_required) {
                    // Manual override flag set — claim is treated like no-progress-note-needed.
                    encFileCell = `<span style="color:#4ade80;font-size:11px;font-weight:600;" title="Manually flagged: no Progress Note needed">✓ Not Required</span>` +
                                  ` <a href="#" onclick="event.stopPropagation();skipProgressNote('${c.claim_id}', false);return false;" style="margin-left:4px;color:var(--text-muted);text-decoration:underline;font-size:10px;" title="Undo manual override">undo</a>`;
                } else if (c.encounter_capture_failed === 'no_np_or_fu_visit_type'
                           || c.encounter_capture_failed === 'no_rx_start_date') {
                    const reason = c.encounter_capture_failed === 'no_rx_start_date'
                        ? 'No Rx Start Date parsed from IV Note'
                        : 'No encounter on target date with allowed visit type';
                    encFileCell = `<span style="color:#ef4444;font-size:11px;font-weight:600;" title="${reason}">🚫 Not Found</span>${uploadBtn}${skipBtn}`;
                } else if (c.encounter_revision_needed) {
                    encFileCell = `<span style="color:#f59e0b;font-size:11px;font-weight:600;" title="${c.encounter_capture_failed || 'capture failed'}">⚠️ Needs Review</span>${uploadBtn}${skipBtn}`;
                }
                // Currently-processing indicator: only the SINGLE claim with the
                // newest processing_at AND a non-empty current_step lights up. The
                // bot clears current_step at end of each iteration, so the badge
                // disappears as soon as work moves on, not 90s later.
                const _stepLive = (c.current_step || '').trim();
                const isProcessing = (_liveProcessingClaimId !== null
                                      && c.claim_id === _liveProcessingClaimId
                                      && _stepLive.length > 0);
                const rowClass = isProcessing ? 'processing-row' : '';
                const procBadge = isProcessing
                    ? `<br><span class="proc-badge"><span class="proc-spin"></span>${_stepLive}</span>`
                    : '';
                const doc = (inner, title) => `<span class="doc" title="${title || ''}">${inner}</span>`;
                return `<tr class="${rowClass}">
                    <td class="nowrap" style="font-weight:600;color:var(--accent);">${c.claim_id || '—'}<div class="sub">${officeVisitCell}</div>${procBadge}</td>
                    <td class="nowrap">${c.patient_name || '—'}</td>
                    <td class="nowrap">${c.service_date || c.dos || '—'}</td>
                    <td class="col-payer nowrap">${(c.payer || '—').replace(' of California', '')}</td>
                    <td class="num nowrap">${c.charges || '—'}</td>
                    <td class="docs-cell"><div class="docs">${doc(hcfaCell, 'HCFA form')}${doc(progNotesCell, 'IV Note')}${doc(encFileCell, 'Progress Note')}</div>${(c.encounter_date || c.prog_note_date || c.iv_note_rx_start_date) && !isOffice ? `<div class="sub">Progress note date ${formatProgNoteDate(c)}</div>` : ''}</td>
                    <td style="min-width:150px">${subCell}</td>
                    <td class="nowrap">${getStagePill(state, c)}</td>
                </tr>`;
            }).join('');

            // Simple per-doc rate indicator. Avg time/claim from deltas between
            // consecutive recent processing_at stamps; drop outliers (<1s, >5min)
            // to ignore stuck claims. This is just informational — not a live
            // backlog countdown.
            const _parseTs = (x) => {
                if (!x) return NaN;
                try { return new Date(String(x).replace(' UTC', 'Z').replace(' ', 'T')).getTime(); }
                catch(e) { return NaN; }
            };
            const _tsAsc = claims
                .map(c => _parseTs(c.processing_at))
                .filter(t => !isNaN(t))
                .sort((a, b) => a - b);
            const _deltas = [];
            for (let i = 1; i < _tsAsc.length; i++) {
                const d = _tsAsc[i] - _tsAsc[i - 1];
                if (d > 1000 && d < 300000) _deltas.push(d);
            }
            const _avgMs = _deltas.length > 0 ? _deltas.reduce((a, b) => a + b, 0) / _deltas.length : null;
            const TYPICAL_UNITS_PER_CLAIM = 2.5;
            const _perUnitSec = _avgMs !== null ? Math.round((_avgMs / TYPICAL_UNITS_PER_CLAIM) / 1000) : null;

            window._etaState = _perUnitSec !== null ? { perUnitSec: _perUnitSec } : null;
            renderEta();
        }

        function renderEta() {
            const etaEl = document.getElementById('claims-eta');
            if (!etaEl) return;
            const s = window._etaState;
            if (!s || s.perUnitSec == null) { etaEl.style.display = 'none'; return; }
            etaEl.style.display = 'inline';
            etaEl.style.color = 'var(--text-muted)';
            etaEl.style.fontWeight = '500';
            etaEl.textContent = `⏱ ~${s.perUnitSec}s/doc avg`;
        }

        function renderTasks(tasks) {
            const list = document.getElementById('tasks-list');
            if (!tasks.length) {
                list.innerHTML = '<div class="empty-state" style="padding:20px;">No open tasks</div>';
                return;
            }
            list.innerHTML = tasks.map(t => `
                <div style="padding:10px;border-bottom:1px solid var(--border);font-size:13px;">
                    <strong style="color:var(--warning);">${t.task_type}</strong> — ${t.claim_id || ''}
                    <div style="color:var(--text-muted);font-size:11px;margin-top:4px;">${t.notes || ''}</div>
                </div>
            `).join('');
        }

        function showToast(msg, type) {
            const toast = document.getElementById('toast');
            toast.textContent = msg;
            toast.className = 'toast ' + type;
            setTimeout(() => { toast.className = 'toast'; }, 3000);
        }

        // ─── BS Claims Drawer ───
        let bsClaimsCache = null;

        async function loadBSClaims() {
            try {
                const res = await fetch('/api/bs-claims');
                bsClaimsCache = await res.json();
            } catch (e) {
                console.error('Failed to load BS claims:', e);
            }
        }

        function openBSDrawer(stageKey, stageName) {
            document.getElementById('bs-overlay').classList.add('active');
            document.getElementById('bs-drawer').classList.add('active');
            document.getElementById('bs-drawer-title').textContent = stageName;

            // Show claims for this stage
            const stage = PIPELINE_STAGES[stageKey];
            if (!stage) return;

            fetch('/api/claims').then(r => r.json()).then(data => {
                const claims = data.claims || [];
                const filtered = claims.filter(c => {
                    const s = parseInt(c.state || c.current_state || 0);
                    return stage.states.includes(s);
                });

                document.getElementById('bs-drawer-meta').innerHTML =
                    `<span>📊 <strong>${filtered.length}</strong> claims in this stage</span>`;

                if (filtered.length === 0) {
                    document.getElementById('bs-drawer-body').innerHTML =
                        `<div class="empty-state">No claims in <strong>${stageName}</strong> yet.</div>`;
                    return;
                }

                document.getElementById('bs-drawer-body').innerHTML = filtered.map(c => {
                    const state = parseInt(c.state || c.current_state || 0);
                    return `<div class="bs-claim-card">
                        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
                            <strong style="color:var(--accent);">${c.patient_name || 'Unknown'}</strong>
                            <span class="state-pill documentation" style="font-size:10px;">${STATE_LABELS[state] || 'State ' + state}</span>
                        </div>
                        <div style="display:grid;grid-template-columns:1fr 1fr;gap:4px 16px;font-size:11px;color:var(--text-secondary);">
                            <span>Claim #: <strong style="color:var(--text-primary);">${c.claim_id}</strong></span>
                            <span>DOS: ${c.service_date || '—'}</span>
                            <span>DOS: <strong>${c.encounter_date || '—'}</strong></span>
                            <span>Charges: <strong style="color:var(--warning);">${c.charges || '—'}</strong></span>
                            <span>Subscriber: ${c.subscriber_id || '—'}</span>
                            <span>Payer: ${c.payer || '—'}</span>
                        </div>
                    </div>`;
                }).join('');
            });
        }

        function closeBSDrawer() {
            document.getElementById('bs-overlay').classList.remove('active');
            document.getElementById('bs-drawer').classList.remove('active');
        }

        // ─── HCFA Viewer ───
        let hcfaCurrentClaimId = null;
        let hcfaCurrentView = 'popup'; // 'popup' or 'after_click'

        async function openHCFAViewer(claimId, patientName) {
            hcfaCurrentClaimId = claimId;
            hcfaCurrentView = 'popup';

            document.getElementById('hcfa-lightbox').classList.add('active');
            document.getElementById('hcfa-lightbox-title').textContent =
                `HCFA — Claim ${claimId} (${patientName})`;

            // Build tabs
            const tabsEl = document.getElementById('hcfa-tabs');
            tabsEl.innerHTML = `
                <button class="hcfa-tab active" data-view="popup" onclick="switchHCFATab('popup', this)">📋 Claim Popup</button>
                <button class="hcfa-tab" data-view="after_click" onclick="switchHCFATab('after_click', this)">📄 After HCFA Click</button>
            `;

            loadHCFAImage(claimId, 'popup');
        }

        function switchHCFATab(view, tabEl) {
            // Update tab styles
            document.querySelectorAll('.hcfa-tab').forEach(t => t.classList.remove('active'));
            tabEl.classList.add('active');
            hcfaCurrentView = view;
            loadHCFAImage(hcfaCurrentClaimId, view);
        }

        function loadHCFAImage(claimId, view) {
            const body = document.getElementById('hcfa-lightbox-body');
            const imgUrl = `/api/hcfa/${claimId}/${view}?t=${Date.now()}`;
            body.innerHTML = `<div class="hcfa-placeholder">Loading screenshot...</div>`;

            const img = new Image();
            img.onload = () => {
                body.innerHTML = '';
                body.appendChild(img);
            };
            img.onerror = () => {
                body.innerHTML = `<div class="hcfa-placeholder">
                    <div style="font-size:48px;margin-bottom:16px;">📭</div>
                    <div style="font-size:14px;">No screenshot available for this view.</div>
                    <div style="font-size:12px;margin-top:8px;color:var(--text-muted);">Run the HCFA generation task to capture screenshots.</div>
                </div>`;
            };
            img.src = imgUrl;
        }

        function closeHCFAViewer() {
            document.getElementById('hcfa-lightbox').classList.remove('active');
            hcfaCurrentClaimId = null;
        }

        // Close on Escape
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape') {
                closeHCFAViewer();
                closeBSDrawer();
            }
        });

        // Stop Agent
        async function stopAgent() {
            const who = (typeof BOT_NAMES !== 'undefined' && BOT_NAMES[window.activeBot]) || 'this bot';
            if (!confirm('⛔ Stop ' + who + '? Its browser is closed, the tasks waiting for it are dropped and the bot is stopped. The other bots keep working. It starts again when you run something on its tab.')) return;
            const btn = document.getElementById('stopBtn');
            btn.disabled = true;
            btn.classList.add('stopping');
            btn.innerHTML = '⏳ Stopping...';
            try {
                const resp = await fetch('/api/stop-agent?bot=' + encodeURIComponent(window.activeBot || 'submissions'), { method: 'POST' });
                const d = await resp.json();
                if (d.success) {
                    btn.innerHTML = '✅ Stopped';
                    btn.style.borderColor = 'var(--success)';
                    btn.style.background = 'rgba(16,185,129,0.15)';
                    setTimeout(() => {
                        btn.innerHTML = '⛔ Stop Agent';
                        btn.disabled = false;
                        btn.classList.remove('stopping');
                        btn.style.borderColor = '';
                        btn.style.background = '';
                        loadLogs();
                    }, 3000);
                } else {
                    btn.innerHTML = '❌ Error';
                    alert('Stop failed: ' + (d.error || 'Unknown'));
                    setTimeout(() => {
                        btn.innerHTML = '⛔ Stop Agent';
                        btn.disabled = false;
                        btn.classList.remove('stopping');
                    }, 2000);
                }
            } catch (e) {
                btn.innerHTML = '❌ Error';
                alert('Stop failed: ' + e);
                setTimeout(() => {
                    btn.innerHTML = '⛔ Stop Agent';
                    btn.disabled = false;
                    btn.classList.remove('stopping');
                }, 2000);
            }
        }

        // ── Fix Coding IVs saved reports ──
        function _fmtBytes(b) {
            if (b < 1024) return b + ' B';
            if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
            return (b / 1048576).toFixed(1) + ' MB';
        }
        function _fmtRunId(rid) {
            // YYYYMMDD_HHMMSS → YYYY-MM-DD HH:MM:SS
            const m = rid.match(/^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})$/);
            if (!m) return rid;
            return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}`;
        }
        

        

        // Auto-refresh
        updateTaskTemplate();
        loadData();
        loadLogs();
        loadBSClaims();
        // The headline counter polls a counts-only endpoint so it keeps up with
        // the bot; the full claims table costs ~3MB a call, so it refreshes on
        // a slower beat.
        setInterval(loadCounts, 4000);
        setInterval(loadData, 15000);
        // The checks table is small; keep it live while a run is going.
        setInterval(() => { if (window.activeBot === 'eob') loadChecks(); }, 15000);
        setInterval(() => { if (window.activeBot === 'denials') loadDenials(); }, 15000);
        setInterval(() => { if (window.activeBot === 'priority') loadPriority(); }, 15000);
        setInterval(() => { if (window.activeBot === 'encounters') loadEncounters(); }, 15000);
        setInterval(() => { if (window.activeBot === 'claimlogs') loadSubmission(); }, 60000);
        setInterval(() => { if (window.activeBot === 'surveillance') loadSurveillance(); }, 60000);
        setInterval(() => { if (window.activeBot === 'reimbursement') loadReimbursement(); }, 60000);
        setInterval(() => { if (window.activeBot === 'payerstatus' && !document.querySelector('#payerstatus-body textarea')) loadPayerStatus(); }, 60000);
        setInterval(() => { if (window.activeBot === 'reminders') loadReminders(); }, 15000);
        setInterval(() => { if (window.activeBot === 'eob') loadFolders(); }, 60000);
        setInterval(() => { if (window.activeBot === 'posting') loadBank(); }, 60000);
        setInterval(() => { if (window.activeBot === 'posting') loadPostQueue(); }, 30000);

        // ---- SharePoint folders (Remittance) ----
        // The folder tree exactly as the bot walked it, with the check
        // numbers it read in each folder — so a person can open
        // Posted Checks → 2026 → 01'2026 → 01-06-2026 and compare with SharePoint.
        function toggleFolders() {
            const b = document.getElementById('folders-body'), t = document.getElementById('folders-toggle');
            if (!b) return;
            b.hidden = !b.hidden;
            if (t) t.textContent = b.hidden ? 'Show' : 'Hide';
            if (!b.hidden && typeof loadFolders === 'function') loadFolders();
        }
        function foldersOpenAll(open) { document.querySelectorAll('#folders-tree details').forEach(d => d.open = open); }
        async function loadFolders() {
            try {
                const res = await fetch('/api/checks/folders');
                window._foldersData = await res.json();
                renderFolders();
            } catch (e) { console.error('loadFolders failed', e); }
        }
        function renderFolders() {
            const el = document.getElementById('folders-tree');
            const meta = document.getElementById('folders-meta');
            const data = window._foldersData;
            if (!el || !data) return;
            const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
            const q = (document.getElementById('folders-search')?.value || '').trim().toLowerCase();
            // Highlight the search hit without a regex (no escaping to get wrong).
            const hi = s => { const str = String(s ?? ''); if (!q) return esc(str); const at = str.toLowerCase().indexOf(q);
                return at < 0 ? esc(str) : esc(str.slice(0, at)) + '<mark>' + esc(str.slice(at, at + q.length)) + '</mark>' + esc(str.slice(at + q.length)); };
            const hit = f => !q || (f.checks || []).some(c => String(c.check_number).includes(q) || String(c.file).toLowerCase().includes(q))
                                  || (f.unreadable || []).some(u => String(u.file).toLowerCase().includes(q))
                                  || Object.values(f.children || {}).some(hit);
            const node = (name, f, depth) => {
                if (!hit(f)) return '';
                const kids = Object.keys(f.children || {}).sort().map(k => node(k, f.children[k], depth + 1)).join('');
                const rows = (f.checks || []).filter(c => !q || String(c.check_number).includes(q) || String(c.file).toLowerCase().includes(q) || Object.values(f.children || {}).length === 0 && hit(f))
                    .sort((a, b) => String(a.file).localeCompare(String(b.file)));
                const unread = (f.unreadable || []).filter(u => !q || String(u.file).toLowerCase().includes(q));
                const table = (rows.length || unread.length) ? `<table><tbody>${rows.map(c => `
                    <tr><td><strong>${hi(c.check_number)}</strong></td><td class="num">${c.amount ? '$' + esc(c.amount) : '<span class="unread">no amount</span>'}</td>
                        <td>${c.url ? `<a href="${esc(c.url)}" target="_blank">${hi(c.file)}</a>` : hi(c.file)}</td>
                        <td style="color:var(--text-muted)">${esc(c.read_by || '')}${c.payer ? ' · ' + esc(c.payer) : ''}</td></tr>`).join('')}${unread.map(u => `
                    <tr><td class="unread">not read</td><td></td><td>${u.url ? `<a href="${esc(u.url)}" target="_blank">${hi(u.file)}</a>` : hi(u.file)}</td><td class="unread" style="font-size:11px">${esc(u.problem || '')}</td></tr>`).join('')}</tbody></table>` : '';
                return `<details${q || depth === 0 ? ' open' : ''}><summary><span class="fname">${esc(name)}</span>
                    <span class="fcount"><b>${f.total_checks}</b> check${f.total_checks === 1 ? '' : 's'} · ${f.total_files} file${f.total_files === 1 ? '' : 's'}${f.total_unreadable ? ` · <span class="unread">${f.total_unreadable} not read</span>` : ''}</span></summary>${table}${kids}</details>`;
            };
            const roots = Object.keys(data.tree || {}).sort();
            el.innerHTML = roots.length ? roots.map(k => node(k, data.tree[k], 0)).join('') : '<div class="empty-state">No folder has been read yet.</div>';
            if (meta) meta.textContent = `${data.total_checks} checks read from ${data.total_files} files in ${data.folders} folders` + (data.total_unreadable ? ` · ${data.total_unreadable} files not read` : '') + (data.skipped && data.skipped.length ? ` · left out: ${data.skipped.join(', ')}` : '');
        }
        setInterval(loadLogs, 5000);
        setInterval(loadBSClaims, 30000);

        // ---- Claude credits (super admin only) ----
        // /api/usage answers 403 to everyone but the admin cookie; then the
        // pill stays hidden and nothing else changes on the page.
        const usd = v => '$' + (Number(v) || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
        const ktok = v => (Number(v) || 0).toLocaleString('en-US');
        function toggleUsage() {
            const p = document.getElementById('usage-panel');
            if (p) p.hidden = !p.hidden;
        }
        async function loadUsage() {
            try {
                const res = await fetch('/api/usage');
                if (res.status !== 200) return;
                const u = await res.json();
                const pill = document.getElementById('usage-pill');
                const left = document.getElementById('usage-left');
                if (pill) pill.hidden = false;
                const c = u.credits;
                if (left) left.textContent = c ? usd(c.remaining_usd) + ' left' + (c.days_left !== null && c.days_left !== undefined ? ' · ~' + c.days_left + ' days' : '') : usd(u.month_cost_usd) + ' this month';
                const who = document.getElementById('usage-who');
                if (who) who.textContent = 'visible only to ' + (u.admin || '');
                const tile = (label, value, sub) => `<div style="background:var(--bg2);border:1px solid var(--bdr);border-radius:12px;padding:12px 14px"><div style="font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:var(--text-muted)">${label}</div><div style="font-size:22px;font-weight:600;margin:4px 0 2px">${value}</div><div style="font-size:11px;color:var(--text-muted)">${sub || ''}</div></div>`;
                const t = u.total || {};
                const tiles = [];
                if (c) {
                    tiles.push(tile('Remaining', usd(c.remaining_usd), 'of ' + usd(c.balance_usd) + ' entered ' + String(c.as_of || '').slice(0, 10)));
                    tiles.push(tile('Runs out in', c.days_left === null || c.days_left === undefined ? '—' : '~' + c.days_left + ' days', 'at ' + usd(c.per_day_usd) + ' a day (last 14 days)'));
                } else {
                    tiles.push(tile('Remaining', '—', 'enter the console balance below'));
                }
                tiles.push(tile('Spent today', usd(u.today_cost_usd), u.today || ''));
                tiles.push(tile('Spent this month', usd(u.month_cost_usd), ''));
                tiles.push(tile('All time', usd(t.cost_usd), ktok(t.calls) + ' calls · ' + ktok(t.input_tokens) + ' in · ' + ktok(t.output_tokens) + ' out tokens'));
                const models = Object.entries(t.models || {}).sort((a, b) => b[1] - a[1]);
                if (models.length) tiles.push(tile('By model', models.map(([m, v]) => m.replace(/_/g, '-') + ' ' + usd(v)).join(' · '), 'list prices per million tokens'));
                const el = document.getElementById('usage-tiles');
                if (el) el.innerHTML = tiles.join('');
                const days = (u.days || []).slice(-14).reverse();
                const dl = document.getElementById('usage-days');
                if (dl) dl.innerHTML = days.length
                    ? '<table style="width:100%;border-collapse:collapse"><thead><tr style="color:var(--text-muted);font-size:10px;text-transform:uppercase;letter-spacing:.06em"><th style="text-align:left;padding:6px 8px">Day</th><th style="text-align:right;padding:6px 8px">Calls</th><th style="text-align:right;padding:6px 8px">Tokens in</th><th style="text-align:right;padding:6px 8px">Tokens out</th><th style="text-align:right;padding:6px 8px">Cost</th></tr></thead><tbody>'
                      + days.map(d => `<tr style="border-top:1px solid var(--bdr)"><td style="padding:6px 8px">${d.day}</td><td style="text-align:right;padding:6px 8px">${ktok(d.calls)}</td><td style="text-align:right;padding:6px 8px">${ktok(d.input_tokens)}</td><td style="text-align:right;padding:6px 8px">${ktok(d.output_tokens)}</td><td style="text-align:right;padding:6px 8px">${usd(d.cost_usd)}</td></tr>`).join('')
                      + '</tbody></table>'
                    : '<div class="empty-state">No API call has been tallied yet. The meter starts with the next check the bot reads.</div>';
            } catch (e) {
                console.error('usage', e);
            }
        }
        async function saveCredits() {
            const inp = document.getElementById('usage-balance');
            const note = document.getElementById('usage-note');
            const v = parseFloat(inp && inp.value);
            if (!(v >= 0)) { if (note) note.textContent = 'Enter the balance in dollars first.'; return; }
            const res = await fetch('/api/usage/credits', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({balance_usd: v})});
            if (note) note.textContent = res.ok ? 'Saved. The meter counts from now.' : 'Could not save (' + res.status + ').';
            loadUsage();
        }
        loadUsage();
        setInterval(loadUsage, 60000);

        // ── Run status: is a bot running, did it finish. The log scrolls
        // away, so each tab carries a dot (amber = running, green = finished,
        // red = finished with errors), the Run panel says it in one line, and
        // a small notice appears when a run ends and closes by itself.
        const TASK_NAMES = { b10_probe_era: 'B10 probe · ERA', b10_probe_uhc: 'B10 probe · UHC', reimbursement_review: 'Reimbursement', reimbursement_check: 'B09 check', payer_status_review: 'Payer status', payer_status_probe: 'B06 probe', surveillance_probe: 'B04 probe', claim_logs_sync: 'Claim logs', submission_probe: 'B02 probe', encounter_claims: 'Encounters to claims', b10_daily: 'Daily run', eob_post: 'Payment entry', check_reconcile: 'Check reconciliation',
            check_test_one: 'Test of one check', claim_denials: 'Denials review', claim_priority: 'Prioritization',
            patient_check_reminders: 'Reminders', bs_missing_docs: 'Get documentation', blueshield_submissions: 'Upload to Blue Shield',
            ecw_status_update: 'eCW status update' };
        const BASE_TITLE = document.title;
        const runEsc = v => String(v == null ? '' : v).replace(/[&<>"]/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch]));
        let runSeen = {}, runPrev = null, runNow = {};
        try { runSeen = JSON.parse(localStorage.getItem('hx_run_seen') || '{}') || {}; } catch (e) { runSeen = {}; }
        const runName = s => (TASK_NAMES[s.task] || s.task || 'Run') + (s.detail ? ' · ' + s.detail : '');
        const runClock = iso => { const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); };
        const runTook = sec => sec == null ? '' : sec < 90 ? sec + ' s' : Math.round(sec / 60) + ' min';
        const runBad = s => s.state === 'failed' || s.state === 'stopped' || (s.errors || 0) > 0;
        const runUnseen = (bot, s) => s.state !== 'running' && !!s.finished_at && runSeen[bot] !== s.finished_at && (s.age_seconds == null || s.age_seconds < 43200);
        function runHeadline(s) {
            if (s.state === 'running') return '⏳ Running · ' + runName(s);
            if (s.state === 'stopped') return '■ Stopped before finishing · ' + runName(s);
            if (s.state === 'failed') return '✖ Ended with an error · ' + runName(s);
            return ((s.errors || 0) > 0 ? '⚠ Finished, ' + s.errors + ' error(s) in the log · ' : '✔ Finished · ') + runName(s);
        }
        function runSub(s) {
            if (s.state === 'running') return 'started ' + runClock(s.started_at) + ' · ' + runTook(s.seconds) + ' so far';
            if (s.state === 'stopped') return 'started ' + runClock(s.started_at) + ' · the agent was stopped or restarted';
            return 'at ' + runClock(s.finished_at) + ' · took ' + runTook(s.seconds) + (s.last_error ? ' · ' + s.last_error : '');
        }
        function markRunSeen(bot) {
            const s = runNow[bot];
            if (s && s.finished_at) { runSeen[bot] = s.finished_at; try { localStorage.setItem('hx_run_seen', JSON.stringify(runSeen)); } catch (e) {} }
            const t = document.getElementById('run-toast-' + bot); if (t) t.remove();
            renderRunStatus();
        }
        function renderRunStatus() {
            let unseen = 0;
            document.querySelectorAll('#bot-tabs .subtab').forEach(tab => {
                let dot = tab.querySelector('.run-dot');
                if (!dot) { dot = document.createElement('span'); dot.className = 'run-dot'; tab.appendChild(dot); }
                const bot = tab.dataset.bot, s = runNow[bot];
                let cls = '';
                if (s && s.state === 'running') cls = 'running';
                else if (s && runUnseen(bot, s)) { cls = runBad(s) ? 'failed' : 'done'; unseen++; }
                dot.className = 'run-dot ' + cls;
                dot.title = s && cls ? runHeadline(s) + ' · ' + runSub(s) : '';
            });
            document.title = (unseen ? '(' + unseen + ') ' : '') + BASE_TITLE;
            try { updateAllBotsCount(); renderHome(); if (!document.getElementById('allbots-menu').hidden) renderAllBots(); } catch (e) {}
            const el = document.getElementById('run-state'), s = runNow[window.activeBot || 'submissions'];
            if (!el) return;
            if (!s) { el.hidden = true; const t0 = document.getElementById('run-state-top'); if (t0) t0.hidden = true; return; }
            el.hidden = false;
            el.className = 'run-state ' + (s.state === 'running' ? 'running' : runBad(s) ? 'failed' : 'done');
            el.innerHTML = '<strong>' + runEsc(runHeadline(s)) + '</strong><small>' + runEsc(runSub(s)) + '</small>';
            const top = document.getElementById('run-state-top');
            if (top) { top.hidden = false; top.className = el.className; top.innerHTML = el.innerHTML; }
        }
        function showRunToast(bot, s) {
            const box = document.getElementById('run-toasts');
            if (!box || document.getElementById('run-toast-' + bot)) return;
            const t = document.createElement('div');
            t.className = 'run-toast' + (runBad(s) ? ' failed' : ''); t.id = 'run-toast-' + bot;
            const txt = document.createElement('div'); txt.style.flex = '1';
            txt.innerHTML = '<b>' + runEsc((BOT_NAMES[bot] || bot) + ' · ' + runHeadline(s)) + '</b><span>' + runEsc(runSub(s)) + '</span>';
            const view = document.createElement('button'); view.type = 'button'; view.textContent = 'View';
            view.onclick = () => { setActiveBot(bot); markRunSeen(bot); };
            const x = document.createElement('button'); x.type = 'button'; x.textContent = '✕'; x.setAttribute('aria-label', 'Dismiss');
            x.onclick = () => t.remove();
            t.append(txt, view, x); box.appendChild(t);
            setTimeout(() => t.remove(), 30000);
        }
        async function loadRunStatus() {
            let data;
            try { data = await (await fetch('/api/run-status')).json(); } catch (e) { return; }
            runNow = (data && data.bots) || {};
            for (const [bot, s] of Object.entries(runNow)) {
                // Only a run that ended while this page was open raises the
                // notice; an older one shows on its tab and in the Run panel.
                const was = runPrev && runPrev[bot];
                if (was && was.state === 'running' && s.state !== 'running') {
                    showRunToast(bot, s);
                    // What the run read is on the page without a reload.
                    if (bot === 'claimlogs' && typeof loadSubmission === 'function') loadSubmission(true);
                    if (bot === 'surveillance' && typeof loadSurveillance === 'function') loadSurveillance(true);
                    if (bot === 'payerstatus' && typeof loadPayerStatus === 'function') loadPayerStatus(true);
                    if (bot === 'reimbursement' && typeof loadReimbursement === 'function') loadReimbursement(true);
                }
            }
            runPrev = runNow;
            renderRunStatus();
        }
        document.getElementById('bot-tabs').addEventListener('click', ev => {
            const tab = ev.target.closest('.subtab'); if (tab) markRunSeen(tab.dataset.bot);
        });
        loadRunStatus();
        setInterval(loadRunStatus, 5000);
    </script>
</body>
</html>
"""


@app.route('/')
def dashboard():
    return render_template_string(DASHBOARD_HTML,
        deployed=DEPLOYED,
        state_labels=STATE_LABELS,
        pipeline_stages=PIPELINE_STAGES,
        bot_novnc={k: v['novnc_port'] for k, v in BOT_ROUTING.items()},
        vnc_password=VNC_PASSWORD,
        bot_names={k: v['name'] for k, v in BOT_ROUTING.items()})


@app.route('/view')
def viewer_dashboard():
    """The same pages for people who only look: the tables, the numbers and
    the files (EOB, scan, HCFA, notes) — no run, no stop, no log, no screen."""
    return render_template_string(DASHBOARD_HTML,
        deployed=DEPLOYED,
        state_labels=STATE_LABELS,
        pipeline_stages=PIPELINE_STAGES,
        bot_novnc={k: v['novnc_port'] for k, v in BOT_ROUTING.items()},
        vnc_password='',
        viewer=True,
        bot_names={k: v['name'] for k, v in BOT_ROUTING.items()})


@app.route('/api/eob_pdf/<check>')
def api_eob_pdf(check):
    """The payer's EOB for one check, as the bot saved it from the portal."""
    import re
    if not re.match(r'^[0-9]{3,20}$', check or ''):
        return jsonify({'error': 'Invalid check number'}), 400
    try:
        table = dynamodb.Table('helixona-eobs')
        item = {}
        for key in dict.fromkeys([check, check.lstrip('0'), check.lstrip('0').zfill(10)]):
            item = table.get_item(Key={'check_eft': key}).get('Item') or {}
            if item.get('eob_pdf_s3_path'):
                break
        path = str(item.get('eob_pdf_s3_path') or '')
        m = re.match(r'^s3://([^/]+)/(.+)$', path)
        if not m:
            return jsonify({'error': 'No EOB is saved for this check yet'}), 404
        import boto3
        local = f'/tmp/eob_view_{check}.pdf'
        boto3.client('s3', region_name='us-west-2').download_file(m.group(1), m.group(2), local)
        resp = send_file(local, mimetype='application/pdf', download_name=f'EOB_{check}.pdf')
        resp.headers['Content-Disposition'] = f'inline; filename="EOB_{check}.pdf"'
        return resp
    except Exception as e:
        return jsonify({'error': f'EOB not available: {str(e)[:160]}'}), 404


@app.route('/client')
def client_dashboard():
    """Client-facing read-only dashboard showing claims submission status."""
    template_path = os.path.join(os.path.dirname(__file__), 'templates', 'client.html')
    with open(template_path, 'r') as f:
        html = f.read()
    return html


@app.route('/api/claims')
def api_claims():
    try:
        claims_table = dynamodb.Table('helixona-claims')
        tasks_table = dynamodb.Table('helixona-tasks')

        claims = scan_all(claims_table)
        tasks = [t for t in scan_all(tasks_table) if t.get('status') == 'Open']

        # Convert Decimal to int/float for JSON
        for c in claims:
            for k, v in c.items():
                if hasattr(v, 'real'):
                    c[k] = int(v)

        return jsonify({'claims': claims, 'tasks': tasks})
    except Exception as e:
        return jsonify({'claims': [], 'tasks': [], 'error': str(e)})


@app.after_request
def _gzip_large_responses(resp):
    """Compress big JSON and HTML on the way out.

    /api/claims is built in 0.6 s on the server and is 3.2 MB of JSON, which
    took ~50 s to cross the network uncompressed — longer than the 15 s poll,
    so the table was always a refresh behind and a tab switch kept showing the
    previous tab's claims. JSON of this shape compresses about tenfold.
    """
    try:
        if (resp.status_code == 200
                and resp.mimetype in ('application/json', 'text/html')
                and 'gzip' in request.headers.get('Accept-Encoding', '').lower()
                and 'Content-Encoding' not in resp.headers
                and not resp.direct_passthrough):
            data = resp.get_data()
            if len(data) > 2048:
                import gzip
                resp.set_data(gzip.compress(data, compresslevel=5))
                resp.headers['Content-Encoding'] = 'gzip'
                resp.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return resp


@app.route('/api/mfa-code', methods=['POST'])
def api_mfa_code():
    """Hand a Blue Shield 2-step code to whichever bot is waiting for one."""
    try:
        from src.utils.mfa_relay import post_manual_code
        payload = request.get_json(silent=True) or {}
        item = post_manual_code(dynamodb, payload.get('code', ''))
        return jsonify({'success': True, 'submitted_at': item['submitted_at']})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


def _folder_tree(items):
    """The SharePoint folder tree as the bot read it: every file it looked
    at, under the folder it was in, with the check number it read (or why it
    could not). Built from helixona-checks: one row per check read (its last
    file) plus one 'unreadable:<file>' row per file that gave no check."""
    def new():
        return {'children': {}, 'checks': [], 'unreadable': [], 'total_files': 0, 'total_checks': 0, 'total_unreadable': 0}
    tree = {}
    files = set()
    for it in items:
        path = str(it.get('copy_file') or '')
        if not path:
            continue
        files.add(path)
        parts = path.split('/')
        folders, name = parts[:-1], parts[-1]
        node_path = []
        cur = tree
        for f in folders:
            cur = cur.setdefault(f, new())
            node_path.append(cur)
            cur = cur['children']
        leaf = node_path[-1] if node_path else tree.setdefault('(root)', new())
        key = str(it.get('check_number', ''))
        if key.startswith('deposit:'):
            nums = [str(c) for c in (it.get('deposit_checks') or [])]
            leaf['checks'].append({'check_number': f"🏦 deposit of {len(nums)} checks · ${it.get('deposit_total') or '?'}: " + ', '.join(nums),
                                   'amount': str(it.get('deposit_total') or ''), 'file': name, 'url': it.get('copy_url', ''),
                                   'read_by': 'deposit slip', 'payer': '', 'verdict': ''})
            for n in node_path or [leaf]:
                n['total_files'] += 1
                n['total_checks'] += len(nums)
            continue
        if it.get('deposit_file'):
            continue   # its check rows hang off the deposit's file
        if key.startswith('unreadable:') or not it.get('has_copy'):
            leaf['unreadable'].append({'file': name, 'url': it.get('copy_url', ''), 'problem': str(it.get('copy_problem') or '')})
            for n in node_path or [leaf]:
                n['total_files'] += 1
                n['total_unreadable'] += 1
        else:
            leaf['checks'].append({'check_number': key, 'amount': str(it.get('copy_amount') or ''), 'file': name,
                                   'url': it.get('copy_url', ''), 'read_by': str(it.get('copy_read_by') or ''),
                                   'payer': str(it.get('copy_payer') or ''), 'verdict': str(it.get('verdict') or '')})
            for n in node_path or [leaf]:
                n['total_files'] += 1
                n['total_checks'] += 1

    def count(nodes):
        return sum(1 + count(n['children']) for n in nodes.values())
    return {'tree': tree, 'folders': count(tree), 'total_files': len(files),
            'total_checks': sum(n['total_checks'] for n in tree.values()),
            'total_unreadable': sum(n['total_unreadable'] for n in tree.values())}


@app.route('/api/checks/folders')
def api_checks_folders():
    """What was collected from SharePoint, folder by folder."""
    try:
        items = scan_all(dynamodb.Table('helixona-checks'))
        run = next((it for it in items if it.get('check_number') == '_run'), {})
        out = _folder_tree([it for it in items if not str(it.get('check_number', '')).startswith('_')])
        out['skipped'] = ['Insurance Check Tracker']
        out['last_run'] = str(run.get('updated_at') or '')
        return jsonify(json.loads(json.dumps(out, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'tree': {}, 'folders': 0, 'total_files': 0, 'total_checks': 0, 'total_unreadable': 0})


def _checks_rows():
    """The check rows, the counts over them (so the tiles always agree with
    the table, whatever the last run looked at), and the last run's trace."""
    from src.checks.reconcile import summarize
    table = dynamodb.Table('helixona-checks')
    items = scan_all(table)
    meta = next((it for it in items if it.get('check_number') == '_summary'), {})
    run = next((it for it in items if it.get('check_number') == '_run'), {})
    # Files the reader could not make a check out of live under
    # 'unreadable:<file>' and are not checks; they are counted separately.
    rows = [it for it in items if not str(it.get('check_number', '')).startswith(('_', 'unreadable:', 'deposit:'))]
    deposits = [it for it in items if str(it.get('check_number', '')).startswith('deposit:')]
    unreadable = [it for it in items if str(it.get('check_number', '')).startswith('unreadable:')]
    for r in rows:
        r['flags'] = list(r.get('flags') or [])
        # The number as printed on the check (zeros kept) when a copy was read; else the bare key.
        raw = str(r.get('copy_check_raw') or '')
        r['check_full'] = raw if raw.endswith(str(r['check_number'])) else str(r['check_number'])
    rows.sort(key=lambda r: (str(r.get('bs_date') or r.get('copy_date') or ''), str(r.get('check_number'))), reverse=True)
    # A deposit: the slip's total and the checks filed under it, each its own row.
    by_dep = {}
    for r in rows:
        if r.get('deposit_file'):
            by_dep.setdefault(str(r['deposit_file']), []).append(r)
    dep_rows = []
    for d in deposits:
        members = by_dep.get(str(d.get('copy_file') or ''), [])
        dep_rows.append({'file': str(d.get('copy_file') or ''), 'folder': str(d.get('copy_folder') or ''),
                         'url': str(d.get('copy_url') or ''), 'date': str(d.get('deposit_date') or ''),
                         # False: a batch scanned together with no deposit slip — the total is the sum of its checks.
                         'slip': d.get('deposit_slip', True) is not False,
                         'total': str(d.get('deposit_total') or ''), 'count': int(d.get('deposit_count') or len(members)),
                         'checks': [str(r['check_number']) for r in members],
                         'posted': sum(r.get('verdict') == 'posted' for r in members),
                         'problem': str(d.get('copy_problem') or ''),
                         'attention': sum(r.get('verdict') in ('not in eCW', 'unposted', 'unposted negative')
                                          or any(str(f).startswith(('amounts differ', 'possible misread')) for f in (r.get('flags') or []))
                                          for r in members)})
    summary = {**summarize(rows), 'unreadable': len(unreadable), 'deposits': dep_rows,
               'unreadable_files': [{'file': str(u.get('copy_file', '')), 'problem': str(u.get('copy_problem', ''))} for u in unreadable[:50]],
               **{k: meta[k] for k in ('since', 'reconciled_at', 'ecw_checked', 'run_rows') if k in meta},
               'last_run': {k: v for k, v in run.items() if k != 'check_number'}}
    return rows, summary


@app.route('/checks')
def checks_client_view():
    """The billing team's page: one screen, the checks that do not match and
    what to do about each. No bot controls, no logs. dashboard_checks.html
    next to this file; it reads /api/checks."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'dashboard_checks.html')
    with open(path, encoding='utf-8') as fh:
        resp = app.response_class(fh.read(), mimetype='text/html')
    # The page itself, not only its data: without this a browser kept serving
    # the copy it cached before a deploy, so a shipped change looked missing
    # (2026-09-20).
    resp.headers['Cache-Control'] = 'no-store, must-revalidate'
    return resp


@app.route('/api/run-status')
def api_run_status():
    """Running / finished, per bot, from the files the agents write
    (src/run_status.py). No patient data."""
    from src import run_status
    bots = run_status.read_all([b for b in BOT_ROUTING if BOT_ROUTING[b].get('runs_as', b) == b])
    for bot, routing in BOT_ROUTING.items():
        # A tab whose tasks run on another bot shows that bot's run — when
        # the run is one of its own tasks.
        host = routing.get('runs_as', bot)
        mine = ('reimbursement_review', 'reimbursement_check', 'b10_probe_era', 'b10_probe_uhc') if bot == 'reimbursement' else ('payer_status_review',) if bot == 'payerstatus' else ('claim_logs_sync', 'surveillance_probe', 'submission_probe', 'payer_status_probe')
        if host != bot and (bots.get(host) or {}).get('task') in mine:
            bots[bot] = bots[host]
    return jsonify({'bots': bots})


@app.route('/architecture')
def architecture_view():
    """The 3D map of the bots, the server and the systems each one touches
    (the operator, 2026-12-02). dashboard_architecture.html next to this
    file; a static page, no data, behind the PIN like the rest."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'dashboard_architecture.html')
    with open(path, encoding='utf-8') as fh:
        resp = app.response_class(fh.read(), mimetype='text/html')
    resp.headers['Cache-Control'] = 'no-store, must-revalidate'
    return resp


def _denials_rows():
    from src.denials.run import summarize as _sum
    table = dynamodb.Table('helixona-denials')
    items = scan_all(table)
    meta = next((it for it in items if it.get('claim_id') == '_summary'), {})
    run = next((it for it in items if it.get('claim_id') == '_run'), {})
    rows = [it for it in items if not str(it.get('claim_id', '')).startswith('_')]
    rows.sort(key=lambda r: (str(r.get('action_kind') == 'review'), str(r.get('dos') or '')), reverse=True)
    summary = {**_sum(rows), **{k: meta[k] for k in ('since', 'run_at', 'statuses', 'status_options', 'run_claims') if k in meta},
               'last_run': {k: v for k, v in run.items() if k != 'claim_id'}}
    return rows, summary


@app.route('/admin')
def admin_login():
    """One visit with the key sets the admin cookie; the page then shows the
    credits meter. A wrong key is a plain 403."""
    key = (request.args.get('key') or '').strip()
    if not key or not secrets.compare_digest(key, admin_key()):
        abort(403)
    resp = make_response(redirect('/'))
    resp.set_cookie(ADMIN_COOKIE, _admin_serializer().dumps(ADMIN_EMAIL), max_age=365 * 24 * 3600,
                    httponly=True, samesite='Lax')
    return resp


@app.route('/admin/logout')
def admin_logout():
    resp = make_response(redirect('/'))
    resp.delete_cookie(ADMIN_COOKIE)
    return resp


@app.route('/api/usage')
def api_usage():
    """The Claude credits meter — super admin only (403 to everyone else)."""
    who = admin_email()
    if not who:
        abort(403)
    out = claude_usage.read(dynamodb)
    out['admin'] = who
    resp = jsonify(out)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/usage/credits', methods=['POST'])
def api_usage_credits():
    who = admin_email()
    if not who:
        abort(403)
    body = request.get_json(silent=True) or {}
    try:
        balance = float(body.get('balance_usd'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'balance_usd must be a number'}), 400
    if balance < 0:
        return jsonify({'ok': False, 'error': 'balance_usd must be zero or more'}), 400
    claude_usage.ensure_table(dynamodb)
    item = claude_usage.set_credits(dynamodb, balance, who)
    return jsonify({'ok': True, 'balance_usd': float(item['balance_usd']), 'as_of': item['as_of']})


# ── B10: which payments are ready to be entered in eCW ────────────────────
def _post_queue():
    from src.eob.ready import load_policy, ready_queue, summarize as _sum
    rows = ready_queue(scan_all(dynamodb.Table('helixona-eobs')), scan_all(dynamodb.Table('helixona-checks')), load_policy())
    return rows, _sum(rows)


@app.route('/api/post-queue')
def api_post_queue():
    try:
        rows, summary = _post_queue()
        return jsonify(json.loads(json.dumps({'rows': rows, 'summary': summary}, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/post-queue.csv')
def api_post_queue_csv():
    import csv
    import io
    from flask import Response
    cols = ['stage', 'check_as_printed', 'payer', 'amount', 'approve_to_pay', 'check_date', 'in_tracker', 'tracker_received',
            'tracker_deposit', 'has_eob', 'claim_ids', 'patients', 'reason', 'last_mode', 'last_attempt', 'last_attempt_at', 'payment_id']
    try:
        rows, _ = _post_queue()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: (' '.join(map(str, r[k])) if isinstance(r.get(k), list) else r.get(k, '')) for k in cols})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="payments_to_enter.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


# ── B10: the bank statement against the checks, the 835s and eCW ──────────
BANK_TABLE = 'helixona-bank'


def _bank_table():
    """helixona-bank, created on first use: one item per bank transaction
    (key `id`), plus `_upload:<time>` items — the record of each statement."""
    if BANK_TABLE not in [t.name for t in dynamodb.tables.all()]:
        t = dynamodb.create_table(TableName=BANK_TABLE, KeySchema=[{'AttributeName': 'id', 'KeyType': 'HASH'}],
                                  AttributeDefinitions=[{'AttributeName': 'id', 'AttributeType': 'S'}], BillingMode='PAY_PER_REQUEST')
        t.wait_until_exists()
    return dynamodb.Table(BANK_TABLE)


def _bank_rows():
    from src.checks.bank import reconcile_bank
    items = scan_all(_bank_table())
    txns = [it for it in items if not str(it.get('id', '')).startswith('_')]
    uploads = sorted((it for it in items if str(it.get('id', '')).startswith('_upload:')), key=lambda it: str(it.get('at', '')))
    checks = scan_all(dynamodb.Table('helixona-checks'))
    rows, missing, summary = reconcile_bank(txns, checks)
    meta = next((c for c in checks if c.get('check_number') == '_summary'), {})
    summary['checks_reconciled_at'] = str(meta.get('reconciled_at') or '')
    if uploads:
        summary['last_upload'] = {k: str(uploads[-1].get(k, '')) for k in ('at', 'file', 'transactions', 'added', 'evidence')}
    return rows, missing, summary


@app.route('/api/bank')
def api_bank():
    try:
        rows, missing, summary = _bank_rows()
        return jsonify(json.loads(json.dumps({'rows': rows, 'missing': missing, 'summary': summary}, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'missing': [], 'summary': {}})


@app.route('/api/bank/upload', methods=['POST'])
def api_bank_upload():
    """A statement export (CSV or Excel) → bank transactions. Idempotent: a
    line already on file (same date, amount, words, reference) is not added
    twice, so overlapping statements can be uploaded freely. The file itself
    is kept in S3 as the evidence of what the bank said."""
    from src.checks.bank import parse_statement
    upload = request.files.get('file')
    if not upload or not upload.filename:
        return jsonify({'error': 'No file in request'}), 400
    data = upload.read()
    if len(data) > 10 * 1024 * 1024:
        return jsonify({'error': 'File larger than 10 MB'}), 400
    try:
        txns = parse_statement(data, upload.filename)
    except Exception as e:
        return jsonify({'error': f'could not be read as CSV or Excel: {str(e)[:120]}'}), 400
    if not txns:
        return jsonify({'error': 'no transactions found — the file needs a header row with a Date column and an Amount (or Credit/Debit) column'}), 400
    import time as _t
    now = _t.strftime('%Y-%m-%d %H:%M:%S UTC', _t.gmtime())
    table = _bank_table()
    known = {str(it.get('id')) for it in scan_all(table, ProjectionExpression='id')}
    added = 0
    for t in txns:
        if t['id'] in known:
            continue
        table.put_item(Item={**t, 'uploaded_at': now})
        added += 1
    evidence = ''
    if S3_BUCKET:
        try:
            import re as _re
            key = f"bank/statements/{now[:19].replace(' ', '_').replace(':', '')}_{_re.sub(r'[^A-Za-z0-9._-]', '_', upload.filename)[:80]}"
            session.client('s3').put_object(Bucket=S3_BUCKET, Key=key, Body=data, ServerSideEncryption='AES256')
            evidence = f's3://{S3_BUCKET}/{key}'
        except Exception as e:
            print(f'bank statement not kept in S3: {e}')
    table.put_item(Item={'id': f'_upload:{now}', 'at': now, 'file': upload.filename[:120], 'transactions': len(txns), 'added': added,
                         'evidence': evidence, 'from': min(t['date'] for t in txns), 'to': max(t['date'] for t in txns)})
    return jsonify({'ok': True, 'transactions': len(txns), 'added': added, 'evidence': evidence})


@app.route('/api/bank/review', methods=['POST'])
def api_bank_review():
    """A person's word on one bank line — who, when, what they found. The
    reconciliation itself never closes a line; this is the human checkpoint."""
    body = request.get_json(silent=True) or {}
    tid, who, note = str(body.get('id') or ''), str(body.get('by') or '').strip()[:80], str(body.get('note') or '').strip()[:500]
    if not tid or tid.startswith('_') or not who:
        return jsonify({'error': 'A bank line and a name are needed'}), 400
    import time as _t
    table = _bank_table()
    if 'Item' not in table.get_item(Key={'id': tid}):
        return jsonify({'error': 'No such bank line'}), 404
    table.update_item(Key={'id': tid},
                      UpdateExpression='SET resolved_at = :t, resolved_by = :w, resolved_note = :n, resolved_status = :s',
                      ExpressionAttributeValues={':t': _t.strftime('%Y-%m-%d %H:%M UTC', _t.gmtime()), ':w': who, ':n': note,
                                                 ':s': str(body.get('status') or '')[:40]})
    return jsonify({'ok': True})


@app.route('/api/bank.csv')
def api_bank_csv():
    import csv
    import io
    from flask import Response
    cols = ['date', 'desc', 'ref', 'kind', 'amount', 'status', 'rule', 'note', 'items', 'payers', 'variance', 'reason',
            'resolved_at', 'resolved_by', 'resolved_note', 'id']
    try:
        rows, missing, _ = _bank_rows()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: (' '.join(map(str, r[k])) if isinstance(r.get(k), list) else r.get(k, '')) for k in cols})
        for m in missing:
            w.writerow({'date': m['date'], 'desc': m['what'], 'amount': m['amount'], 'status': 'not in bank',
                        'items': ' '.join(m['items']), 'reason': m['reason'], 'variance': m['amount']})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="bank_reconciliation.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


def _reminder_rows():
    from src.reminders.run import summarize as _sum, REMINDERS_TABLE
    order = {'deadline passed': 0, 'to remind': 1, 'to verify': 1, 'reminded': 2, 'in the mail': 3, 'received': 4, 'cashed': 4, 'voided': 5}
    items = scan_all(dynamodb.Table(REMINDERS_TABLE))
    meta = next((it for it in items if it.get('check_number') == '_summary'), {})
    run = next((it for it in items if it.get('check_number') == '_run'), {})
    rows = [it for it in items if not str(it.get('check_number', '')).startswith('_')]
    for r in rows:
        r['reminders_sent'] = int(r.get('reminders_sent', 0) or 0)
    rows.sort(key=lambda r: (order.get(r.get('stage'), 9), str(r.get('deadline') or '9'), str(r.get('check_number'))))
    summary = {**_sum(rows), **{k: meta[k] for k in ('run_at', 'as_of', 'since', 'mode', 'due', 'sent', 'owed') if k in meta},
               'last_run': {k: v for k, v in run.items() if k != 'check_number'}}
    return rows, summary


@app.route('/api/reminders')
def api_reminders():
    try:
        rows, summary = _reminder_rows()
        return jsonify(json.loads(json.dumps({'rows': rows, 'summary': summary}, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/reminders/review.xlsx')
def api_reminders_review():
    """What the bot is about to send, to whom, with each message — one
    workbook for the people who approve the sending. Reads only."""
    from flask import Response
    from src.reminders.review import review_workbook
    from src.reminders.run import load_policy
    try:
        rows, _ = _reminder_rows()
        data = review_workbook(rows, load_policy())
        import time as _t
        name = f"patient_check_reminders_review_{_t.strftime('%Y-%m-%d', _t.gmtime())}.xlsx"
        return Response(data, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                        headers={'Content-Disposition': f'attachment; filename="{name}"'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/reminders.csv')
def api_reminders_csv():
    import csv
    import io
    from flask import Response
    cols = ['stage', 'check_number', 'check_date', 'amount', 'patient', 'dos', 'claim_ids', 'bs_status', 'cashed', 'cashed_date',
            'in_hand', 'in_hand_how', 'email', 'phone', 'card_on_file', 'reminders_sent', 'first_reminder_at', 'last_reminder_at', 'deadline', 'updated_at']
    try:
        rows, _ = _reminder_rows()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: (' '.join(r[k]) if isinstance(r.get(k), list) else r.get(k, '')) for k in cols})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="patient_checks.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


def _priority_rows():
    from src.priority.run import summarize as _sum, rank
    table = dynamodb.Table('helixona-priority')
    items = scan_all(table)
    meta = next((it for it in items if it.get('claim_id') == '_summary'), {})
    run = next((it for it in items if it.get('claim_id') == '_run'), {})
    rows = [it for it in items if not str(it.get('claim_id', '')).startswith('_')]
    for r in rows:
        r['days'] = int(r.get('days', -1) or -1)
        r['sla_days'] = int(r.get('sla_days', 30) or 30)
    rows.sort(key=rank)
    summary = {**_sum(rows), **{k: meta[k] for k in ('since', 'run_at', 'as_of', 'run_claims', 'create_claims') if k in meta},
               'last_run': {k: v for k, v in run.items() if k != 'claim_id'}}
    return rows, summary


_submission_cache = {'at': 0.0, 'data': None}
SUBMISSION_COLS = ['claim_id', 'dos', 'patient', 'payer', 'balance', 'status', 'closed', 'last_change_at', 'last_change_from', 'days_in_status',
                   'tat_text', 'tat_type', 'days_counted', 'overdue', 'days_over', 'submitted_at', 'submitted_first_at', 'ch_accepted_at',
                   'ch_accepted_first_at', 'sent_at', 'sent_first_at', 'sent_channel', 'sent_payer', 'sent_source', 'no_submission_log', 'submit_cycles', 'group', 'exceptions', 'logs_read_at']


def _submission_data(fresh=False):
    """The Submission tab (B02): every claim of helixona-claim-ledger with
    its days in status against the TAT, the most overdue first. The ledger
    is the claim-logs reader's; nothing here opens eCW. Kept a minute: it
    is thousands of rows."""
    import time as _t
    from datetime import date as _date
    from src.claimlogs.run import LEDGER_TABLE, load_snapshots
    from src.submission import status_rules as _rules
    if not fresh and _submission_cache['data'] is not None and _t.time() - _submission_cache['at'] < 60:
        return _submission_cache['data']
    table = dynamodb.Table(LEDGER_TABLE)

    def item(key):
        return {k: v for k, v in (table.get_item(Key={'item_id': key}).get('Item') or {}).items() if k != 'item_id'}

    tat = _rules.load_tat()
    known = _rules.known_statuses(tat)
    today = _rules.today_at(tat)        # the clinic's day, not the server's (UTC)
    rows = [_rules.assess(c, today, tat, known) for c in load_snapshots(table).values()]
    rows.sort(key=_rules.rank)
    data = json.loads(json.dumps({'rows': rows, 'summary': _rules.summarize(rows), 'last_run': item('_run'), 'reader': item('_summary'),
                                  'unparsed': item('_unparsed'),
                                  'as_of': today.isoformat(), 'timezone': tat['timezone'], 'tat_version': tat['version']}, default=str))
    _submission_cache.update(at=_t.time(), data=data)
    return data


_surveillance_cache = {'at': 0.0, 'data': None}
SURVEILLANCE_COLS = ['claim_id', 'patient', 'payer', 'status', 'category', 'owner', 'dos', 'claim_date', 'aging_dos', 'aging_claim', 'balance',
                     'last_note_at', 'last_note_by', 'notes', 'last_status_change_at', 'last_work_at', 'days_idle', 'days_counted', 'tat_text',
                     'tat_type', 'alert', 'days_over', 'due_in', 'times_alerted', 'first_alert_at', 'stale_days', 'flags']


def _surveillance_data(fresh=False):
    """The Surveillance tab (B04): every claim of helixona-claim-ledger, the
    open ones that need someone first. Nothing here opens eCW."""
    import time as _t
    from src.claimlogs.run import LEDGER_TABLE, load_snapshots
    from src.submission import status_rules as _base
    from src.surveillance import rules as _watch
    if not fresh and _surveillance_cache['data'] is not None and _t.time() - _surveillance_cache['at'] < 60:
        return _surveillance_cache['data']
    table = dynamodb.Table(LEDGER_TABLE)
    cfg = _watch.load()
    known = _base.known_statuses(cfg)
    today = _base.today_at(cfg)
    rows = [_watch.assess(c, today, cfg, known) for c in load_snapshots(table).values()]
    rows.sort(key=lambda r: _watch.rank(r, cfg['sort_by']))
    run = {k: v for k, v in (table.get_item(Key={'item_id': '_run'}).get('Item') or {}).items() if k != 'item_id'}
    data = json.loads(json.dumps({'rows': rows, 'summary': _watch.summarize(rows), 'last_run': run, 'as_of': today.isoformat(),
                                  'timezone': cfg['timezone'], 'sort_by': cfg['sort_by'], 'due_soon_days': cfg['due_soon_days']}, default=str))
    _surveillance_cache.update(at=_t.time(), data=data)
    return data


@app.route('/api/surveillance')
def api_surveillance():
    try:
        return jsonify(_surveillance_data(fresh=bool(request.args.get('fresh'))))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/surveillance.csv')
def api_surveillance_csv():
    """The open claims, alerts first. ?category=Payer for one owner's;
    ?all=1 to have the closed ones too."""
    import csv
    import io
    from flask import Response
    try:
        want = (request.args.get('category') or '').strip().lower()
        rows = [r for r in _surveillance_data()['rows'] if (r.get('open') or request.args.get('all'))
                and (not want or str(r.get('category') or '').lower() == want)]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=SURVEILLANCE_COLS, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: (' '.join(r.get(k) or []) if k == 'flags' else ('' if r.get(k) is None else r.get(k))) for k in SURVEILLANCE_COLS})
        name = 'surveillance' + ('_' + re.sub(r'[^a-z0-9]+', '_', want).strip('_') if want else '') + '.csv'
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': f'attachment; filename="{name}"'})
    except Exception as e:
        return jsonify({'error': str(e)})


_reimbursement_cache = {'at': 0.0, 'data': None}
REIMBURSEMENT_COLS = ['claim_id', 'payer', 'ecw_status', 'payment_in_ecw', 'dos', 'payer_claim', 'payer_status', 'processed', 'marks', 'billed', 'allowed', 'paid',
                      'pct_allowed', 'pct_paid', 'result', 'flags', 'why', 'rule1_pass', 'rule2_pass', 'rule3_pass', 'vitamin_c', 'j3490_lines', 'admin_present',
                      'admin_denied', 'data', 'human', 'decided_by', 'decided_at', 'verdict', 'checked_at']


def _reimbursement_data(fresh=False):
    """The Reimbursement tab (B09): every check in helixona-reimbursement,
    the claims to fight first. Amounts leave here in dollars. No patient's
    name: the table has none."""
    import time as _t
    from src.reimbursement import rules as _rb
    from src.reimbursement.run import TABLE, load_checks
    if not fresh and _reimbursement_cache['data'] is not None and _t.time() - _reimbursement_cache['at'] < 30:
        return _reimbursement_cache['data']
    cfg = _rb.load()
    try:
        table = dynamodb.Table(TABLE)
        checks = load_checks(table)
        run = {k: v for k, v in (table.get_item(Key={'item_id': '_run'}).get('Item') or {}).items() if k != 'item_id'}
    except Exception as e:
        if 'ResourceNotFound' not in str(type(e).__name__) + str(e):
            raise
        checks, run = {}, {}           # the table is made by the first run
    usd = lambda v: '' if v is None else f"{int(v) / 100:.2f}"
    mdy = lambda v: (lambda m: f'{m.group(2)}/{m.group(3)}/{m.group(1)}' if m else str(v or ''))(re.match(r'^(\d{4})-(\d{2})-(\d{2})$', str(v or '')))
    rows = []
    for cid, it in checks.items():
        it = json.loads(json.dumps(it, default=lambda v: int(v) if v == int(v) else float(v)))
        row = {k: it.get(k) for k in ('payer', 'ecw_status', 'payment_in_ecw', 'dos', 'payer_claim', 'payer_status', 'result', 'why', 'pct_allowed', 'pct_paid',
                                      'rule1', 'rule2', 'rule3', 'human', 'decided_by', 'decided_at', 'checked_at', 'b06_outcome')}
        num = lambda v: None if v in (None, '') else float(v)
        row['pct_allowed'], row['pct_paid'] = num(it.get('pct_allowed')), num(it.get('pct_paid'))
        if row.get('rule1'):
            row['rule1'] = {**row['rule1'], 'pct': num(row['rule1'].get('pct')), 'needs': num(row['rule1'].get('needs'))}
        row.update(claim_id=cid, processed=mdy(it.get('processed')), marks=' + '.join(it.get('marks') or []), flags=it.get('flags') or [], data=it.get('data') or [],
                   billed=usd(it.get('billed')), allowed=usd(it.get('allowed')), paid=usd(it.get('paid')), human=it.get('human') or '',
                   j3490=[{**j, 'billed': usd(j.get('billed')), 'allowed': usd(j.get('allowed')), 'paid': usd(j.get('paid')), 'pct_allowed': num(j.get('pct_allowed'))} for j in it.get('j3490') or []],
                   admin=[{**a, 'billed': usd(a.get('billed')), 'allowed': usd(a.get('allowed'))} for a in it.get('admin') or []],
                   not_worth=it.get('not_worth') or [])
        # What counts: the person's word where there is one, else the bot's.
        row['verdict'] = row['human'] or row['result']
        row['pile'] = 'other_payer' if row['result'] in (_rb.IN_NETWORK_SKIPPED, _rb.CIGNA_SKIPPED, _rb.OTHER_PAYER_SKIPPED) else \
            'no_data' if row['result'] in (_rb.NO_PAYER_DATA, _rb.NOT_FINALIZED, _rb.READ_INCOMPLETE) else row['verdict'].lower()
        for n in (1, 2, 3):
            row[f'rule{n}_pass'] = '' if not it.get(f'rule{n}') else ('yes' if it[f'rule{n}'].get('pass') else 'no')
        vit = [j for j in row['j3490'] if j.get('is') == _rb.VITAMIN_C]
        row['vitamin_c'] = '; '.join(f"line {j.get('line')}: billed {j['billed']} allowed {j['allowed']}" for j in vit)
        row['j3490_lines'] = '; '.join(f"{j.get('is')} {j['billed']}→{j['allowed']}" for j in row['j3490'])
        row['admin_present'] = ' '.join(sorted({a.get('code') for a in row['admin']}))
        row['admin_denied'] = ' '.join(sorted({a.get('code') for a in row['admin'] if a.get('denied')}))
        rows.append(row)
    order = {_rb.SHOULD_FIGHT: 0, _rb.NO_FIGHT: 1, _rb.FULL_DENIAL: 2}
    rows.sort(key=lambda r: (order.get(r['verdict'], 3), 1 if r['human'] else 0, float(r['pct_allowed']) if r['pct_allowed'] is not None else 999.0))
    count = lambda f: sum(1 for r in rows if f(r))
    judged = lambda r: r['result'] in (_rb.SHOULD_FIGHT, _rb.NO_FIGHT)
    summary = {'checked': len(rows), 'should_fight': count(lambda r: r['verdict'] == _rb.SHOULD_FIGHT), 'no_fight': count(lambda r: r['verdict'] == _rb.NO_FIGHT),
               'full_denial': count(lambda r: r['result'] == _rb.FULL_DENIAL and not r['human']), 'no_data': count(lambda r: r['pile'] == 'no_data'),
               'other_payer': count(lambda r: r['pile'] == 'other_payer'), 'to_look': count(lambda r: judged(r) and not r['human']),
               'decided': count(lambda r: judged(r) and bool(r['human'])), 'disagree': count(lambda r: bool(r['human']) and r['human'] != r['result'])}
    data = {'rows': rows, 'summary': summary, 'last_run': run, 'threshold': cfg['threshold'], 'basis': cfg['basis']}
    _reimbursement_cache.update(at=_t.time(), data=data)
    return data


@app.route('/api/reimbursement')
def api_reimbursement():
    try:
        return jsonify(_reimbursement_data(fresh=bool(request.args.get('fresh'))))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/reimbursement.csv')
def api_reimbursement_csv():
    """Every check. ?show=should_fight|no_fight|full_denial|no_data|other_payer for one pile."""
    import csv
    import io
    from flask import Response
    try:
        show = (request.args.get('show') or '').strip()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=REIMBURSEMENT_COLS, extrasaction='ignore')
        w.writeheader()
        for r in _reimbursement_data()['rows']:
            if not show or r['pile'] == show:
                w.writerow({k: (' '.join(r.get(k) or []) if k in ('flags', 'data') else ('' if r.get(k) is None else r.get(k))) for k in REIMBURSEMENT_COLS})
        name = 'reimbursement' + ('_' + show if show in ('should_fight', 'no_fight', 'full_denial', 'no_data', 'other_payer') else '') + '.csv'
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': f'attachment; filename="{name}"'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/reimbursement/decision', methods=['POST'])
def api_reimbursement_decision():
    """"Should fight", "No fight" or clear: a person's word on a check,
    recorded with who and when in the bot's own table. Nothing is queued and
    nothing is written in eCW or in the portal."""
    from src.reimbursement.run import TABLE, decide
    body = request.get_json(silent=True) or {}
    claim_id = str(body.get('claim_id') or '').strip()
    action = str(body.get('action') or '').strip()
    if not re.fullmatch(r'\d{1,9}', claim_id) or action not in ('should_fight', 'no_fight', 'clear'):
        return jsonify({'error': 'claim_id and action (should_fight, no_fight, clear) are needed'}), 400
    who = admin_email() or 'dashboard (PIN)'
    try:
        item = decide(dynamodb.Table(TABLE), claim_id, action, who, note=body.get('note'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    _reimbursement_cache['data'] = None
    return jsonify({'ok': True, 'claim_id': claim_id, 'human': item.get('human') or '', 'written_anywhere_else': False})


_payerstatus_cache = {'at': 0.0, 'data': None}
PAYERSTATUS_COLS = ['claim_id', 'payer', 'ecw_status', 'dos', 'balance', 'reviewed_at', 'outcome', 'why', 'payer_claim', 'payer_status', 'processed', 'marks',
                    'received', 'billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'resp', 'paid', 'check_date', 'line_count', 'denied_count',
                    'denied_reasons', 'proposed_status', 'decision', 'decided_by', 'decided_at', 'reject_reason', 'recheck_on', 'found_by', 'rule', 'note']
PAYERSTATUS_MONEY = ('billed', 'allowed', 'deductible', 'copay', 'coinsurance', 'resp', 'paid')


def _payerstatus_data(fresh=False):
    """The Payer Status tab (B06): every review in helixona-payer-status,
    the ones waiting for a person first. No patient's name: the table has
    none. Amounts leave here in dollars."""
    import time as _t
    from src.payerstatus import rules as _ps
    from src.payerstatus.run import TABLE, load_reviews, was_not_read as _was_not_read
    if not fresh and _payerstatus_cache['data'] is not None and _t.time() - _payerstatus_cache['at'] < 30:
        return _payerstatus_cache['data']
    cfg = _ps.load()
    try:
        table = dynamodb.Table(TABLE)
        reviews = load_reviews(table)
        run = {k: v for k, v in (table.get_item(Key={'item_id': '_run'}).get('Item') or {}).items() if k != 'item_id'}
    except Exception as e:
        if 'ResourceNotFound' not in str(type(e).__name__) + str(e):
            raise
        reviews, run = {}, {}          # the table is made by the first run
    rows = []
    for cid, it in reviews.items():
        if _was_not_read(it):
            continue                    # a search that never ran is not a review
        it = json.loads(json.dumps(it, default=lambda v: int(v) if v == int(v) else float(v)))
        row = {k: it.get(k) for k in ('claim_id', 'payer', 'ecw_status', 'dos', 'balance', 'reviewed_at', 'outcome', 'why', 'payer_claim', 'payer_status', 'processed',
                                      'received', 'check_date', 'check_status', 'line_count', 'denied_count', 'proposed_status', 'decision', 'decided_by', 'decided_at',
                                      'reject_reason', 'recheck_on', 'found_by', 'rule', 'mark', 'note_edited_by', 'note_edited_at')}
        row['claim_id'] = cid
        # Dates as the clinic writes them.
        mdy = lambda v: (lambda m: f'{m.group(2)}/{m.group(3)}/{m.group(1)}' if m else str(v or ''))(re.match(r'^(\d{4})-(\d{2})-(\d{2})$', str(v or '')))
        for k in ('processed', 'received', 'check_date', 'recheck_on'):
            row[k] = mdy(row.get(k))
        row['marks'] = ' + '.join(it.get('marks') or [])
        for k in PAYERSTATUS_MONEY:
            row[k] = '' if it.get(k) is None else f"{int(it[k]) / 100:.2f}"
        # A "|" is where the portal broke a line of the payer's reason:
        # shown as a space, also in the rows stored before 2026-12-18.
        bar = lambda t: re.sub(r' *[|] *', ' ', str(t or ''))
        row['bot_note'] = bar(it.get('note'))
        row['note'] = it.get('note_edited') or bar(it.get('note'))
        row['edited'] = bool(it.get('note_edited'))
        row['denied'] = [{**g, 'reason': bar(g.get('reason'))} for g in it.get('denied') or []]
        row['denied_reasons'] = '; '.join(f"{len(g.get('lines') or [])} line(s): {g.get('reason')}" for g in row['denied'])
        row['portal_rows'] = [{**r, **{k: ('' if r.get(k) is None else f"{int(r[k]) / 100:.2f}") for k in ('billed', 'paid', 'resp')},
                               'modified': mdy(r.get('modified'))} for r in it.get('portal_rows') or []]
        row['decision'] = row['decision'] or 'pending'
        row['exception'] = row['outcome'] in _ps.EXCEPTIONS
        row['history'] = len(it.get('history') or [])
        rows.append(row)
    order = {'pending': 0, 'approved': 1, 'rejected': 2}
    rows.sort(key=lambda r: (order.get(r['decision'], 3), 0 if r['outcome'] == _ps.DENIED else 1 if r['exception'] else 2, str(r.get('dos') or '')[6:] + str(r.get('dos') or '')[:5]))
    count = lambda f: sum(1 for r in rows if f(r))
    summary = {'reviewed': len(rows), 'to_review': count(lambda r: r['decision'] == 'pending' and r['outcome'] == _ps.DENIED),
               'denied': count(lambda r: r['outcome'] == _ps.DENIED), 'no_action': count(lambda r: r['outcome'] == _ps.NO_ACTION),
               'recheck': count(lambda r: r['outcome'] == _ps.RECHECK), 'needs_human': count(lambda r: r['exception']),
               'approved': count(lambda r: r['decision'] == 'approved'), 'rejected': count(lambda r: r['decision'] == 'rejected'), 'written': 0}
    data = {'rows': rows, 'summary': summary, 'last_run': run, 'writing': bool(cfg.get('writing')), 'payer': cfg.get('payer'),
            'proposed_status': cfg.get('proposed_status'), 'max_claims': cfg.get('max_claims'), 'recheck_days': cfg.get('recheck_days')}
    _payerstatus_cache.update(at=_t.time(), data=data)
    return data


@app.route('/api/payerstatus')
def api_payerstatus():
    try:
        return jsonify(_payerstatus_data(fresh=bool(request.args.get('fresh'))))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/payerstatus.csv')
def api_payerstatus_csv():
    """Every review. ?show=to_review|approved|rejected|needs_human for one pile."""
    import csv
    import io
    from flask import Response
    try:
        show = (request.args.get('show') or '').strip()
        pile = {'to_review': lambda r: r['decision'] == 'pending' and r['outcome'] == 'DENIED_LINES', 'approved': lambda r: r['decision'] == 'approved',
                'rejected': lambda r: r['decision'] == 'rejected', 'needs_human': lambda r: r['exception']}.get(show, lambda r: True)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=PAYERSTATUS_COLS, extrasaction='ignore')
        w.writeheader()
        for r in _payerstatus_data()['rows']:
            if pile(r):
                w.writerow({k: ('' if r.get(k) is None else r.get(k)) for k in PAYERSTATUS_COLS})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="payer_status.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/payerstatus/decision', methods=['POST'])
def api_payerstatus_decision():
    """Approve, reject, reopen, or keep an edited note. Phase A: this records
    the person's decision in the bot's own table and does nothing else —
    nothing is queued, nothing is written in eCW."""
    from src.payerstatus.run import TABLE, decide
    body = request.get_json(silent=True) or {}
    claim_id = str(body.get('claim_id') or '').strip()
    action = str(body.get('action') or '').strip()
    if not re.fullmatch(r'\d{1,9}', claim_id) or action not in ('approve', 'reject', 'reopen', 'edit'):
        return jsonify({'error': 'claim_id and action (approve, reject, reopen, edit) are needed'}), 400
    who = admin_email() or 'dashboard (PIN)'
    try:
        item = decide(dynamodb.Table(TABLE), claim_id, action, who, note=body.get('note'), reason=body.get('reason'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    _payerstatus_cache['data'] = None
    return jsonify({'ok': True, 'claim_id': claim_id, 'decision': item.get('decision') or 'pending', 'written_to_ecw': False})


@app.route('/api/submission')
def api_submission():
    try:
        return jsonify(_submission_data(fresh=bool(request.args.get('fresh'))))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/submission.csv')
def api_submission_csv():
    import csv
    import io
    from flask import Response
    try:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=SUBMISSION_COLS, extrasaction='ignore')
        w.writeheader()
        for r in _submission_data()['rows']:
            w.writerow({k: (' '.join(r.get(k) or []) if k == 'exceptions' else ('' if r.get(k) is None else r.get(k))) for k in SUBMISSION_COLS})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="submission_monitor.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


def _encounters_data():
    table = dynamodb.Table('helixona-encounters')

    def item(key):
        return {k: v for k, v in (table.get_item(Key={'item_id': key}).get('Item') or {}).items() if k != 'item_id'}

    listed = item('_list')
    return {'rows': listed.get('rows') or [], 'summary': item('_summary'), 'last_run': item('_run'),
            'history': item('_history').get('runs') or []}


@app.route('/api/encounters')
def api_encounters():
    try:
        return jsonify(json.loads(json.dumps(_encounters_data(), default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}, 'history': []})


@app.route('/api/encounters.csv')
def api_encounters_csv():
    import csv
    import io
    from flask import Response
    cols = ['service_date', 'patient', 'provider', 'resource', 'insurance']
    try:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in _encounters_data()['rows']:
            w.writerow({k: r.get(k, '') for k in cols})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="encounters_waiting.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/priority')
def api_priority():
    try:
        rows, summary = _priority_rows()
        return jsonify(json.loads(json.dumps({'rows': rows, 'summary': summary}, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/priority.csv')
def api_priority_csv():
    import csv
    import io
    from flask import Response
    cols = ['priority', 'overdue', 'claim_id', 'patient', 'dos', 'payer', 'era_payer', 'status', 'charges', 'paid', 'balance',
            'days', 'ref_date', 'ref_source', 'sla_days', 'snippet', 'reviewed_at']
    try:
        rows, _ = _priority_rows()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})
        return Response(buf.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename="priority.csv"'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/denials')
def api_denials():
    try:
        rows, summary = _denials_rows()
        return jsonify(json.loads(json.dumps({'rows': rows, 'summary': summary}, default=str)))
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/denials.csv')
def api_denials_csv():
    import csv
    import io
    from flask import Response
    cols = ['claim_id', 'patient', 'dos', 'payer', 'cpt', 'charges', 'paid', 'adjustment', 'balance', 'ecw_status', 'ecw_status_filter',
            'denial_codes', 'denial_text', 'nothing_posted', 'action_kind', 'sop_rows', 'action', 'reviewed_at']
    try:
        rows, _ = _denials_rows()
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: (' | '.join(map(str, r[k])) if isinstance(r.get(k), list) else r.get(k, '')) for k in cols})
        return Response(buf.getvalue(), mimetype='text/csv',
                        headers={'Content-Disposition': 'attachment; filename="denials.csv"'})
    except Exception as e:
        return Response(f'error,{e}', mimetype='text/csv')


@app.route('/api/checks')
def api_checks():
    """The check reconciliation: one row per check number, and the summary."""
    try:
        rows, summary = _checks_rows()
        resp = jsonify(json.loads(json.dumps({'rows': rows, 'summary': summary}, default=str)))
        resp.headers['Cache-Control'] = 'no-store'   # the team page polls this; never a stale copy
        return resp
    except Exception as e:
        return jsonify({'error': str(e), 'rows': [], 'summary': {}})


@app.route('/api/checks.csv')
def api_checks_csv():
    import csv
    import io
    from flask import Response
    cols = ['check_number', 'check_full', 'deposit_file', 'deposit_slip', 'deposit_total', 'copy_page', 'copy_claim', 'verdict', 'flags', 'has_copy', 'copy_amount', 'copy_file', 'copy_url', 'in_blue_shield',
            'bs_amount', 'bs_status', 'bs_date', 'cashed_date', 'bs_payee', 'bs_payee_kind', 'bs_paid_to_member', 'bs_patients', 'bs_bucket', 'in_ecw', 'ecw_payment_id', 'ecw_amount',
            'ecw_posted', 'ecw_unposted', 'in_era', 'era_amount', 'era_file', 'era_dated', 'era_payer',
            'in_tracker', 'tracker_received', 'tracker_deposit', 'tracker_amount', 'tracker_payer', 'tracker_posted',
            'tracker_sheet', 'tracker_claim', 'reconciled_at']
    try:
        rows, _summary = _checks_rows()
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([' | '.join(r['flags']) if c == 'flags' else str(r.get(c, '')) for c in cols])
    return Response(buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="checks.csv"'})


def _claim_needs_work(c):
    """Is the claim still short of what SympliSend needs? The submission
    gate decides — HCFA, IV Note and a verified subscriber ID; the Progress
    Note is attached when we hold it but never holds the packet back
    (2026-09-20, the operator: "si tienen el IV Note + HCFA ya estan listos").
    The page's needsWork() mirrors this."""
    return bool(evaluate_claim(c).get('blockers'))


@app.route('/api/claim-counts')
def api_claim_counts():
    """Just the hero numbers, per bot.

    /api/claims returns every field of every claim — around 3MB and 2-3
    seconds once the table passed a thousand rows. Polling that every 4s to
    move one counter meant the number lagged behind the bot that was updating
    it. This projects only what the counter needs, so the headline can refresh
    quickly while the full table refreshes on its own slower schedule.
    """
    try:
        table = dynamodb.Table('helixona-claims')
        items, kwargs = [], {
            'ProjectionExpression': '#st, submission_type, symplisend_submitted, eob_check_eft, hcfa_s3_path, '
                                    'prog_notes_s3_path, subscriber_id, subscriber_id_unverified, iv_note_patient_mismatch, '
                                    'cpt, ecw_visible',
            'ExpressionAttributeNames': {'#st': 'state'},
        }
        while True:
            resp = table.scan(**kwargs)
            items.extend(resp.get('Items', []))
            if 'LastEvaluatedKey' not in resp:
                break
            kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']

        submitted_states = set(PIPELINE_STAGES['submitted']['states'])

        def tally(rows):
            # The headline (2026-09-20): the claims still to send, and how many
            # of them have their packet complete — the same test the table uses.
            # A claim eCW no longer lists (ecw_visible False, written by the
            # bot's own sync) is not ours to send: it is kept for its history
            # but left out of the count — 2026-09-21, the dashboard said 95
            # where eCW's claim lookup found 74.
            total = len(rows)
            sent = [r for r in rows if int(r.get('state') or 0) in submitted_states or r.get('symplisend_submitted')]
            rest = [r for r in rows if r not in sent]
            archived = [r for r in rest if r.get('ecw_visible') is False]
            pending = [r for r in rest if r.get('ecw_visible') is not False]
            ready = sum(1 for r in pending if not _claim_needs_work(r))
            return {'submitted': len(sent), 'total': total, 'pending': len(pending),
                    'ready': ready, 'archived': len(archived)}

        is_resub = lambda r: 'resub' in str(r.get('submission_type', '')).lower()
        # Remittance's headline is not a slice of the submissions/resubmissions
        # partition: of the checks compared, how many the three sources agree on.
        try:
            check_rows, _sm = _checks_rows()
        except Exception:
            check_rows = []
        matching = [r for r in check_rows if r.get('verdict') == 'posted' and not r.get('flags')]
        return jsonify({
            'submissions': tally([r for r in items if not is_resub(r)]),
            'resubmissions': tally([r for r in items if is_resub(r)]),
            'eob': {'submitted': len(matching), 'total': len(check_rows)},
            'all': tally(items),
        })
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/logs')
def api_logs():
    """Live agent log tail.

    Query params:
      n      : max line count to return (default 50, capped at 5000).
      level  : 'problems' → only WARNING / ERROR / CRITICAL / Traceback /
                Exception / ❌ / ⛔ / ⚠️ lines (great for triage).
      since  : journalctl --since value (e.g. '2 hours ago'). Default '30 min ago'.
    """
    try:
        n = int(request.args.get('n', 50))
        n = max(1, min(n, 5000))
        level = request.args.get('level', '')
        since = request.args.get('since', '30 min ago')
        service = BOT_ROUTING[_bot_from_request()]['service']
        cmd = ['journalctl', '-u', service, '--since', since, '--no-pager', '--output=short']
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        lines = [l.strip() for l in result.stdout.strip().split('\n') if l.strip()]
        cleaned = []
        for line in lines:
            if 'python[' in line:
                parts = line.split('python[')
                if len(parts) > 1:
                    cleaned.append(parts[1].split(']: ', 1)[-1] if ']: ' in parts[1] else parts[1])
                else:
                    cleaned.append(line)
            else:
                cleaned.append(line)
        if level == 'problems':
            markers = ('WARNING', 'ERROR', 'CRITICAL', 'Traceback', 'Exception',
                       '❌', '⛔', '⚠️')
            cleaned = [l for l in cleaned if any(m in l for m in markers)]
        return jsonify({'logs': cleaned[-n:], 'total': len(cleaned)})
    except Exception as e:
        return jsonify({'logs': [f'Error fetching logs: {str(e)}']})


@app.route('/api/send-task', methods=['POST'])
def api_send_task():
    try:
        payload = request.get_json() or {}
        bot = (payload.pop('bot', None) or 'submissions')
        if bot not in BOT_ROUTING:
            bot = 'submissions'
        routing = BOT_ROUTING[bot]
        if not routing['queue_url']:
            return jsonify({'success': False, 'error': f'No queue URL configured for bot={bot}'})
        sqs.send_message(
            QueueUrl=routing['queue_url'],
            MessageBody=json.dumps(payload)
        )
        # Ensure the right agent service is running (in case it was stopped)
        subprocess.run(
            ['sudo', 'systemctl', 'start', routing['service']],
            capture_output=True, timeout=10
        )
        return jsonify({'success': True, 'bot': bot})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/bs-claims')
def api_bs_claims():
    """Serve scraped Blue Shield claims data from the agent."""
    try:
        bs_file = '/opt/helixona-agent/bs_claims.json'
        if os.path.exists(bs_file):
            with open(bs_file) as f:
                data = json.load(f)
            return jsonify(data)
        else:
            return jsonify({'raw_claims': [], 'total_found': 0, 'scraped_at': None})
    except Exception as e:
        return jsonify({'error': str(e), 'raw_claims': [], 'total_found': 0})


@app.route('/api/hcfa_pdf/<claim_id>')
def api_hcfa_pdf(claim_id):
    """Serve HCFA PDF for a claim from /tmp or S3."""
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400

    local_path = f'/tmp/hcfa_{claim_id}.pdf'
    if os.path.exists(local_path) and os.path.getsize(local_path) > 500:
        return send_file(local_path, mimetype='application/pdf',
                         download_name=f'hcfa_{claim_id}.pdf')

    try:
        import boto3
        s3 = boto3.client('s3', region_name='us-west-2')
        bucket = 'helixona-claims-docs-eb2f8e3c'
        s3_key = f'hcfa_forms/{claim_id}_hcfa.pdf'
        local_dl = f'/tmp/hcfa_{claim_id}_dl.pdf'
        s3.download_file(bucket, s3_key, local_dl)
        return send_file(local_dl, mimetype='application/pdf',
                         download_name=f'hcfa_{claim_id}.pdf')
    except Exception as e:
        return jsonify({'error': f'HCFA PDF not found: {str(e)}'}), 404


@app.route('/api/hcfa/<claim_id>/<view_type>')
def api_hcfa_screenshot(claim_id, view_type):
    """Serve HCFA screenshots from /tmp on the EC2.
    
    view_type: 'popup' → /tmp/hcfa_popup_{claim_id}.png
               'after_click' → /tmp/hcfa_after_click_{claim_id}.png
    """
    import re
    # Sanitize claim_id to prevent path traversal
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400

    file_map = {
        'popup': f'/tmp/hcfa_popup_{claim_id}.png',
        'after_click': f'/tmp/hcfa_after_click_{claim_id}.png',
    }

    file_path = file_map.get(view_type)
    if not file_path or not os.path.exists(file_path):
        return jsonify({'error': 'Screenshot not found'}), 404

    return send_file(file_path, mimetype='image/png')


@app.route('/api/prog_notes/<claim_id>')
def api_prog_notes_pdf(claim_id):
    """Serve Progress Notes PDF for a claim.
    
    First check /tmp for the local file, then fall back to S3.
    """
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400

    # Check local /tmp first
    local_path = f'/tmp/prog_notes_{claim_id}.pdf'
    if os.path.exists(local_path) and os.path.getsize(local_path) > 500:
        return send_file(local_path, mimetype='application/pdf',
                         download_name=f'prog_notes_{claim_id}.pdf')

    # Fall back to S3
    try:
        import boto3
        s3 = boto3.client('s3', region_name='us-west-2')
        bucket = 'helixona-claims-docs-eb2f8e3c'
        s3_key = f'prog_notes/{claim_id}_prog_notes.pdf'
        local_dl = f'/tmp/prog_notes_{claim_id}_dl.pdf'
        s3.download_file(bucket, s3_key, local_dl)
        return send_file(local_dl, mimetype='application/pdf',
                         download_name=f'prog_notes_{claim_id}.pdf')
    except Exception as e:
        return jsonify({'error': f'Progress Notes not found: {str(e)}'}), 404


@app.route('/api/encounter_file/<claim_id>')
@app.route('/api/encounter_file/<claim_id>/<int:idx>')
def api_encounter_file(claim_id, idx=None):
    """Serve Encounter File PDF for a claim.

    The agent uploads each matching encounter as a numbered file:
      encounter_files/{claim_id}_encounter_{n}.pdf
    DynamoDB stores the first one in `encounter_file_s3_path` and the full list
    in `encounter_files_s3_paths`. With no idx, returns the first; with idx=N
    (1-based), returns the N-th captured encounter for that claim.
    """
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400

    # Try local /tmp first — agent writes encounter_file_{cid}_{n}.pdf
    nth = idx if idx else 1
    for local_candidate in [
        f'/tmp/encounter_file_{claim_id}_{nth}.pdf',
        f'/tmp/encounter_file_{claim_id}.pdf',  # legacy single-file path
    ]:
        if os.path.exists(local_candidate) and os.path.getsize(local_candidate) > 500:
            return send_file(local_candidate, mimetype='application/pdf',
                             download_name=f'encounter_{claim_id}.pdf')

    # Read the actual S3 path from DynamoDB
    s3_uri = None
    try:
        item = dynamodb.Table('helixona-claims').get_item(Key={'claim_id': claim_id}).get('Item', {})
        if idx and item.get('encounter_files_s3_paths'):
            paths = item['encounter_files_s3_paths']
            if 1 <= idx <= len(paths):
                s3_uri = paths[idx - 1]
        if not s3_uri:
            s3_uri = item.get('encounter_file_s3_path')
    except Exception as ddb_err:
        return jsonify({'error': f'DynamoDB lookup failed: {ddb_err}'}), 500

    # Fall back to the legacy hardcoded key if DDB has no record
    if not s3_uri:
        s3_uri = f's3://helixona-claims-docs-eb2f8e3c/encounter_files/{claim_id}_encounter_1.pdf'

    try:
        import boto3
        s3 = boto3.client('s3', region_name='us-west-2')
        # Parse s3://bucket/key into bucket + key
        if s3_uri.startswith('s3://'):
            without_scheme = s3_uri[5:]
            bucket, s3_key = without_scheme.split('/', 1)
        else:
            bucket = 'helixona-claims-docs-eb2f8e3c'
            s3_key = s3_uri
        local_dl = f'/tmp/encounter_file_{claim_id}_{nth}_dl.pdf'
        s3.download_file(bucket, s3_key, local_dl)
        return send_file(local_dl, mimetype='application/pdf',
                         download_name=f'encounter_{claim_id}.pdf')
    except Exception as e:
        return jsonify({'error': f'Encounter file not found: {str(e)}'}), 404


@app.route('/api/encounter_files/<claim_id>/list')
def api_encounter_files_list(claim_id):
    """List all encounter file URLs + visit types for a claim (from DynamoDB)."""
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400
    try:
        item = dynamodb.Table('helixona-claims').get_item(Key={'claim_id': claim_id}).get('Item', {})
        paths = item.get('encounter_files_s3_paths', [])
        visit_types = item.get('encounter_files_visit_types', [])
        files = []
        for i, p in enumerate(paths, start=1):
            files.append({
                'idx': i,
                'visit_type': visit_types[i - 1] if i - 1 < len(visit_types) else '',
                'url': f'/api/encounter_file/{claim_id}/{i}',
                's3_path': p,
            })
        return jsonify({'claim_id': claim_id, 'count': len(files), 'files': files})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/encounter_file/<claim_id>/upload', methods=['POST'])
def api_encounter_file_upload(claim_id):
    """Manual upload of a Progress Note PDF for a claim the bot couldn't capture.
    Stores it at the same S3 key the bot would write (encounter_files/{cid}_encounter_1.pdf),
    updates DynamoDB so the claim is no longer flagged Not Found / Needs Review.
    """
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400
    if 'file' not in request.files:
        return jsonify({'error': 'No file in request'}), 400
    upload = request.files['file']
    if not upload.filename or not upload.filename.lower().endswith('.pdf'):
        return jsonify({'error': 'File must be a PDF'}), 400
    # Save to /tmp, then upload to S3
    local_path = f'/tmp/manual_upload_{claim_id}.pdf'
    try:
        upload.save(local_path)
        size = os.path.getsize(local_path)
        if size < 500:
            return jsonify({'error': f'File too small ({size} bytes)'}), 400
        import boto3
        s3 = boto3.client('s3', region_name='us-west-2')
        s3_key = f'encounter_files/{claim_id}_encounter_1.pdf'
        bucket = 'helixona-claims-docs-eb2f8e3c'
        s3.upload_file(local_path, bucket, s3_key)
        s3_uri = f's3://{bucket}/{s3_key}'
        # Update DynamoDB — clear Not Found / Needs Review state, mark manual upload.
        import time as _t
        now = _t.strftime('%Y-%m-%d %H:%M:%S UTC', _t.gmtime())
        dynamodb.Table('helixona-claims').update_item(
            Key={'claim_id': claim_id},
            UpdateExpression=(
                'SET encounter_file_s3_path = :p, encounter_files_s3_paths = :pl, '
                'encounter_files_count = :one, encounter_files_visit_types = :vt, '
                'encounter_file_captured_at = :now, encounter_revision_needed = :f, '
                'encounter_date_mismatch = :f, encounter_pick_strategy = :ms '
                'REMOVE encounter_capture_failed, encounter_capture_failed_at'
            ),
            ExpressionAttributeValues={
                ':p': s3_uri, ':pl': [s3_uri], ':one': 1, ':vt': ['MANUAL'],
                ':now': now, ':f': False, ':ms': 'manual_upload',
            },
        )
        try: os.remove(local_path)
        except Exception: pass
        return jsonify({'ok': True, 's3_path': s3_uri, 'size': size})
    except Exception as e:
        try: os.remove(local_path)
        except Exception: pass
        return jsonify({'error': str(e)}), 500


@app.route('/api/claim/<claim_id>/skip_progress_note', methods=['POST'])
def api_skip_progress_note(claim_id):
    """Manual override: flag this claim as not requiring a Progress Note so it
    becomes submittable without one. Used for claims like diagnostic-only or
    other CPT codes the reviewer knows don't need an encounter file.
    Body: {"skip": true|false}. true sets the flag, false removes it.
    """
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400
    body = request.get_json(silent=True) or {}
    skip = bool(body.get('skip'))
    try:
        if skip:
            # Set flag + clear the Needs Review state so the claim is submittable.
            dynamodb.Table('helixona-claims').update_item(
                Key={'claim_id': claim_id},
                UpdateExpression=(
                    'SET progress_note_not_required = :t, '
                    'encounter_revision_needed = :f '
                    'REMOVE encounter_capture_failed, encounter_capture_failed_at'
                ),
                ExpressionAttributeValues={':t': True, ':f': False},
            )
        else:
            dynamodb.Table('helixona-claims').update_item(
                Key={'claim_id': claim_id},
                UpdateExpression='REMOVE progress_note_not_required',
            )
        return jsonify({'ok': True, 'skip': skip})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/claim/<claim_id>/prog_note_date', methods=['POST'])
def api_edit_prog_note_date(claim_id):
    """Manually set the Progress Note Date (iv_note_rx_start_date) for a claim.
    Accepts JSON {"date": "MM/DD/YYYY"} or {"date": "YYYY-MM-DD"} or empty string to clear.
    Stored canonically as YYYY-MM-DD in DDB to match what the bot writes.
    """
    import re
    if not re.match(r'^[a-zA-Z0-9_-]+$', claim_id):
        return jsonify({'error': 'Invalid claim ID'}), 400
    body = request.get_json(silent=True) or {}
    raw = (body.get('date') or '').strip()
    # Empty string → remove the field entirely.
    if not raw:
        try:
            dynamodb.Table('helixona-claims').update_item(
                Key={'claim_id': claim_id},
                UpdateExpression='REMOVE iv_note_rx_start_date',
            )
            return jsonify({'ok': True, 'cleared': True})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    # Normalize: accept MM/DD/YYYY or YYYY-MM-DD
    m_us = re.match(r'^(\d{2})/(\d{2})/(\d{4})$', raw)
    m_iso = re.match(r'^(\d{4})-(\d{2})-(\d{2})$', raw)
    if m_us:
        mm, dd, yyyy = m_us.groups()
        iso = f'{yyyy}-{mm}-{dd}'
    elif m_iso:
        iso = raw
    else:
        return jsonify({'error': 'Date must be MM/DD/YYYY or YYYY-MM-DD'}), 400
    try:
        dynamodb.Table('helixona-claims').update_item(
            Key={'claim_id': claim_id},
            UpdateExpression='SET iv_note_rx_start_date = :d',
            ExpressionAttributeValues={':d': iso},
        )
        return jsonify({'ok': True, 'date': iso})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/stop-agent', methods=['POST'])
def api_stop_agent():
    """Emergency stop — kills browser processes and stops the agent."""
    try:
        bot = _bot_from_request()
        routing = BOT_ROUTING[bot]
        # Only THIS bot's browser. The pattern used to match every bot's
        # profile, so stopping one bot closed the browser of all seven in
        # the middle of whatever they were doing (found 2026-12-07). Each
        # bot has its own profile directory; the name must end there, or
        # "browser-profile" (Intake) would match all the others.
        from src.ecw.browser import profile_dir_for
        subprocess.run(
            ['pkill', '-f', 'user-data-dir=' + profile_dir_for(BOT_ROUTING.get(bot, {}).get('runs_as', bot)) + '( |$)'],
            capture_output=True, timeout=5
        )
        # Purge the bot's SQS queue to prevent re-processing the same task
        if routing['queue_url']:
            try:
                sqs.purge_queue(QueueUrl=routing['queue_url'])
            except Exception:
                pass
        # STOP the bot's agent service (not restart)
        result = subprocess.run(
            ['sudo', 'systemctl', 'stop', routing['service']],
            capture_output=True, text=True, timeout=15
        )
        return jsonify({
            'success': result.returncode == 0,
            'message': 'Agent stopped. SQS queue purged.',
            'output': result.stdout + result.stderr
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/delete-all-claims', methods=['POST'])
def api_delete_all_claims():
    """Delete all claims from DynamoDB for a fresh start."""
    try:
        table = dynamodb.Table('helixona-claims')
        scan = table.scan()
        delete_count = 0
        for item in scan.get('Items', []):
            cid = item['claim_id']
            table.delete_item(Key={'claim_id': cid})
            delete_count += 1
        return jsonify({'success': True, 'delete_count': delete_count, 'message': f'Deleted {delete_count} claims. Next pipeline run will rediscover from ECW.'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


# ──────────────────────────────────────────────────────────
# SUBMISSION AUDIT LOG
# ──────────────────────────────────────────────────────────
# One row per submission attempt, append-only, written by
# src/audit/submission_log.py. This is the record shown to a payer who
# disputes having received documentation.

AUDIT_COLUMNS = [
    ('submitted_date_pt', 'Date'),
    ('submitted_time_pt', 'Time (PT)'),
    ('method', 'Method'),
    ('submission_form_type', 'Form type'),
    ('claim_id', 'Claim #'),
    ('blueshield_claim_number', 'BS claim #'),
    ('dos', 'DOS'),
    ('patient_name', 'Patient'),
    ('subscriber_id', 'Subscriber ID'),
    ('documents_label', 'Documents submitted'),
    ('outcome', 'Outcome'),
    ('fln', 'FLN'),
    ('linkage_label', 'Attached to prior claim?'),
    ('notes', 'Notes'),
]

DOC_LABELS = {
    'hcfa': 'HCFA-1500',
    'prog_notes': 'IV Note',
    'encounter': 'Progress Note',
}


def _linkage_risk(row):
    """True when a replacement claim was transmitted as a brand-new one.

    The claim itself is coded as a replacement, but the packet went to the
    payer under a first-submission form type — so the payer opens a fresh
    claim instead of attaching the documents to the one being disputed. This
    is the single most useful thing the log can surface: it marks exactly the
    submissions a payer is likely to report as never received.
    """
    return (
        str(row.get('claim_submission_type', '')).strip().lower() == 'resubmission'
        and 'first submission' in str(row.get('submission_form_type', '')).lower()
    )


def _load_audit_rows():
    """Fetch and normalise every audit row, newest first."""
    rows = scan_all(dynamodb.Table('helixona-submissions'))

    out = []
    for r in rows:
        # Rows predating the audit log (written by the Stage 6 stub) lack the
        # timestamp fields. Skip them rather than render blank lines.
        if not r.get('submitted_at_utc'):
            continue
        for k, v in list(r.items()):
            if hasattr(v, 'real') and not isinstance(v, bool):
                r[k] = int(v)
        docs = r.get('documents') or []
        r['documents_label'] = ', '.join(
            DOC_LABELS.get(d.get('document', ''), d.get('document', '?')) for d in docs
        )
        r['linkage_risk'] = _linkage_risk(r)
        r['linkage_label'] = 'No — sent as a new claim' if r['linkage_risk'] else 'Yes'
        out.append(r)

    out.sort(key=lambda r: r.get('submitted_at_utc', ''), reverse=True)
    _mark_superseded(out)
    return out


def _mark_superseded(rows):
    """Flag failed attempts that a later successful submission resolved.

    A claim that failed at 15:24 and went out cleanly at 15:49 does not have a
    problem, and showing the failure alongside the success reads as though it
    does. The row is kept — an append-only log that quietly drops evidence is
    not an audit log — but it is marked so the default view can leave it out.

    Only *earlier* failures count. A failure after the last success is a live
    problem and stays visible.
    """
    latest_success = {}
    for r in rows:
        if r.get('outcome') == 'submitted':
            cid = str(r.get('claim_id', ''))
            when = r.get('submitted_at_utc', '')
            if when > latest_success.get(cid, ''):
                latest_success[cid] = when

    for r in rows:
        r['superseded'] = bool(
            r.get('outcome') != 'submitted'
            and r.get('submitted_at_utc', '')
            < latest_success.get(str(r.get('claim_id', '')), '')
        )


def _filter_audit_rows(rows):
    """Apply the ?q= quick search plus ?from= / ?to= / ?outcome= / ?flag= filters.

    ?q= is one box over everything a payer would quote back at you — patient
    name, either claim number, date of service, subscriber ID. Asking staff to
    know which field a number belongs to is a step they should not have to take.
    The older per-field ?claim= / ?patient= params still work.
    """
    q = (request.args.get('q') or '').strip().lower()
    claim = (request.args.get('claim') or '').strip()
    patient = (request.args.get('patient') or '').strip().lower()
    date_from = (request.args.get('from') or '').strip()
    date_to = (request.args.get('to') or '').strip()
    outcome = (request.args.get('outcome') or '').strip().lower()
    flag = (request.args.get('flag') or '').strip().lower()
    sub_type = (request.args.get('type') or '').strip().lower()
    # A failed attempt that a later submission resolved is hidden by default.
    show_superseded = (request.args.get('superseded') or '').strip() in ('1', 'true', 'yes')

    def keep(r):
        if r.get('superseded') and not show_superseded:
            return False
        if sub_type and sub_type not in str(r.get('claim_submission_type', '')).lower():
            return False
        if q:
            haystack = ' '.join(str(r.get(k, '')) for k in (
                'patient_name', 'claim_id', 'blueshield_claim_number',
                'dos', 'subscriber_id', 'fln')).lower()
            if q not in haystack:
                return False
        if claim and claim not in (str(r.get('claim_id', '')),
                                   str(r.get('blueshield_claim_number', ''))):
            return False
        if patient and patient not in str(r.get('patient_name', '')).lower():
            return False
        if date_from and str(r.get('submitted_date_pt', '')) < date_from:
            return False
        if date_to and str(r.get('submitted_date_pt', '')) > date_to:
            return False
        if outcome and str(r.get('outcome', '')).lower() != outcome:
            return False
        if flag == 'unlinked' and not r.get('linkage_risk'):
            return False
        if flag == 'no-fln' and str(r.get('fln', '')):
            return False
        return True

    return [r for r in rows if keep(r)]


@app.route('/api/audit-log')
def api_audit_log():
    try:
        rows = _filter_audit_rows(_load_audit_rows())
        return jsonify({'rows': rows, 'count': len(rows)})
    except Exception as e:
        return jsonify({'rows': [], 'count': 0, 'error': str(e)})


@app.route('/api/audit-log.csv')
def api_audit_log_csv():
    """CSV export — the artefact you actually hand to a payer or auditor."""
    import csv
    import io

    try:
        rows = _filter_audit_rows(_load_audit_rows())
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in AUDIT_COLUMNS])
    for r in rows:
        writer.writerow([r.get(key, '') for key, _ in AUDIT_COLUMNS])

    stamp = datetime.utcnow().strftime('%Y%m%d')
    return app.response_class(
        buf.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition':
                 f'attachment; filename=helixona-submission-audit-{stamp}.csv'},
    )

AUDIT_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Submission Audit Log — Helixona</title>
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;500;600;700&family=Inter:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#07070a;--bg2:#0c0c12;--panel:#0f0f16;--panel2:#15151e;--card:#14141c;--card2:#1a1a24;
  --bdr:#1f1f2b;--bdr2:#2a2a38;
  --accent:#CDB486;--accent2:#b09968;--accent-glow:rgba(205,180,134,.18);
  --success:#10b981;--warning:#f59e0b;--bad:#ef4444;--info:#3b82f6;
  --text-primary:#f1f5f9;--text-secondary:#94a3b8;--text-muted:#64748b;--text-dim:#475569;
}
*{margin:0;padding:0;box-sizing:border-box}
html,body{background:var(--bg);color:var(--text-primary);font-family:'Inter',sans-serif;font-size:13px;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
input,select,button{font-family:'Inter',sans-serif}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--bdr2);border-radius:3px}

.wrap{max-width:1500px;margin:0 auto;padding:22px 26px 70px}

/* ---------- header ---------- */
.top{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;flex-wrap:wrap;margin-bottom:20px}
h1{font-family:'Playfair Display',serif;font-size:26px;font-weight:600;color:var(--accent);letter-spacing:-.3px}
.sub{color:var(--text-secondary);font-size:13px;margin-top:5px;max-width:640px;line-height:1.5}
.back{font-size:12px;color:var(--text-muted);border:1px solid var(--bdr);padding:8px 13px;border-radius:8px;transition:all .15s;white-space:nowrap}
.back:hover{border-color:var(--accent);color:var(--accent)}

/* ---------- stat tiles ---------- */
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(178px,1fr));gap:12px;margin-bottom:20px}
.tile{background:linear-gradient(180deg,var(--panel) 0%,var(--bg2) 100%);border:1px solid var(--bdr);border-radius:13px;padding:15px 17px;position:relative;overflow:hidden}
.tile .k{font-size:10px;text-transform:uppercase;letter-spacing:.07em;color:var(--text-muted);font-weight:600;margin-bottom:7px;display:flex;align-items:center;gap:5px}
.tile .v{font-size:29px;font-weight:700;letter-spacing:-1px;line-height:1;color:var(--text-primary)}
.tile .v.sm{font-size:15px;font-weight:600;letter-spacing:-.2px;padding-top:7px}
.tile .n{font-size:11px;color:var(--text-muted);margin-top:6px;line-height:1.4}
.tile.hero .v{color:var(--accent);text-shadow:0 0 24px var(--accent-glow)}
.tile.warn{border-color:rgba(245,158,11,.32)}
.tile.warn .v{color:var(--warning)}
.tile.crit{border-color:rgba(239,68,68,.34)}
.tile.crit .v{color:var(--bad)}
.tile.act{cursor:pointer;transition:all .15s}
.tile.act:hover{border-color:var(--accent);transform:translateY(-1px)}
.tile.on{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent-glow)}
.dot{width:7px;height:7px;border-radius:50%;flex:none}
.dot.w{background:var(--warning)} .dot.c{background:var(--bad)} .dot.g{background:var(--success)}

/* ---------- controls ---------- */
.bar{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap;background:var(--panel);border:1px solid var(--bdr);border-radius:13px;padding:14px 16px;margin-bottom:16px}
.fld{display:flex;flex-direction:column;gap:5px}
.fld label{font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--text-muted);font-weight:600}
.fld input,.fld select{background:var(--bg2);border:1px solid var(--bdr);color:var(--text-primary);padding:9px 11px;border-radius:8px;font-size:12.5px;outline:none;transition:border-color .15s}
.fld input:focus,.fld select:focus{border-color:var(--accent)}
/* Native date controls default to the light theme: a near-black calendar icon
   on a near-black field, and a white popup. color-scheme:dark hands the whole
   native widget — icon and calendar — to the browser's dark rendering. */
.fld input[type=date]{color-scheme:dark;cursor:pointer}
.fld input[type=date]::-webkit-calendar-picker-indicator{cursor:pointer;opacity:.65;transition:opacity .15s}
.fld input[type=date]:hover::-webkit-calendar-picker-indicator{opacity:1}
.fld.grow{flex:1;min-width:250px}
.fld.grow input{width:100%}
.fld input::placeholder{color:var(--text-dim)}
.btn{padding:9px 15px;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;border:1px solid var(--bdr);background:var(--bg2);color:var(--text-secondary);transition:all .15s;white-space:nowrap}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn.gold{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#000;border-color:var(--accent)}
.btn.gold:hover{filter:brightness(1.08);color:#000}

/* ---------- table ---------- */
.count{color:var(--text-secondary);font-size:12px;margin-bottom:10px;display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.count b{color:var(--text-primary)}
.chip{background:var(--accent-glow);color:var(--accent);padding:3px 9px;border-radius:20px;font-size:11px;font-weight:600;cursor:pointer}
.chip:hover{background:rgba(205,180,134,.28)}
.panel{background:var(--panel);border:1px solid var(--bdr);border-radius:13px;overflow:hidden}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:900px}
th{background:var(--bg2);font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--text-muted);font-weight:600;text-align:left;padding:11px 14px;border-bottom:1px solid var(--bdr);position:sticky;top:0;z-index:2}
td{padding:11px 14px;border-bottom:1px solid var(--bdr);vertical-align:top;font-size:12.5px}
tr.row{cursor:pointer;transition:background .12s}
tr.row:hover{background:var(--card)}
tr.row.open{background:var(--card2)}
.mono{font-family:'JetBrains Mono','Monaco',monospace;font-size:11.5px;font-variant-numeric:tabular-nums}
.pt{color:var(--text-primary);font-weight:500}
.dim{color:var(--text-muted)}
.docs{color:var(--text-secondary);line-height:1.5}
.nowrap{white-space:nowrap}
.pill{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:20px;font-size:10.5px;font-weight:600;white-space:nowrap}
.pill.submitted{background:rgba(16,185,129,.13);color:var(--success)}
.pill.failed{background:rgba(239,68,68,.13);color:var(--bad)}
.pill.blocked{background:rgba(245,158,11,.13);color:var(--warning)}
.ty{display:inline-block;padding:2px 8px;border-radius:6px;font-size:10.5px;font-weight:600;white-space:nowrap}
.ty.first{background:rgba(74,222,128,.12);color:#4ade80}
.ty.resub{background:rgba(245,158,11,.13);color:var(--warning)}
.caret{color:var(--text-dim);font-size:10px;transition:transform .15s;display:inline-block;width:11px}
tr.row.open .caret{transform:rotate(90deg);color:var(--accent)}

/* ---------- detail ---------- */
.detail td{background:var(--bg2);padding:0;border-bottom:1px solid var(--bdr)}
.dwrap{padding:17px 20px 19px;display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:17px}
.dsec h4{font-size:10px;text-transform:uppercase;letter-spacing:.07em;color:var(--accent);font-weight:600;margin-bottom:9px}
.dl{display:flex;gap:9px;font-size:12px;padding:3px 0;line-height:1.5}
.dl .dt{color:var(--text-muted);min-width:96px;flex:none}
.dl .dd{color:var(--text-primary);word-break:break-word}
.doc{display:block;background:var(--card);border:1px solid var(--bdr);border-radius:8px;padding:9px 11px;margin-bottom:7px;color:inherit;text-decoration:none}
a.doc{transition:border-color .15s,background .15s;cursor:pointer}
a.doc:hover{border-color:var(--accent);background:var(--hover,var(--card))}
.doc .dn{display:block;font-weight:600;font-size:12px;color:var(--text-primary);margin-bottom:3px;transition:color .15s}
a.doc:hover .dn{color:var(--accent)}
.doc .dn .ext{font-weight:500;font-size:10.5px;color:var(--text-muted);margin-left:5px}
a.doc:hover .dn .ext{color:var(--accent)}
.doc .dm{font-size:10.5px;color:var(--text-muted);font-family:'JetBrains Mono','Monaco',monospace;word-break:break-all;line-height:1.5}
.empty{padding:52px 20px;text-align:center;color:var(--text-muted)}
.empty .big{font-size:15px;color:var(--text-secondary);margin-bottom:6px}
.more{padding:15px;text-align:center;border-top:1px solid var(--bdr)}
.loading{padding:52px;text-align:center;color:var(--text-muted)}
</style>
</head>
<body>
<div class="wrap">

  <div class="top">
    <div>
      <h1>Submission Audit Log</h1>
      <div class="sub">Every documentation packet sent to a payer — when it went, how, for which
      claim and date of service, and exactly which documents were included.</div>
    </div>
    <a class="back" href="/">&larr; Dashboard</a>
  </div>

  <div class="tiles" id="tiles"></div>

  <div class="bar">
    <div class="fld grow">
      <label>Search</label>
      <input id="q" placeholder="Patient, claim #, Blue Shield claim #, date of service, subscriber ID…" autocomplete="off">
    </div>
    <div class="fld"><label>From</label><input id="from" type="date"></div>
    <div class="fld"><label>To</label><input id="to" type="date"></div>
    <div class="fld"><label>Type</label>
      <select id="type">
        <option value="">All types</option>
        <option value="first time">New submission</option>
        <option value="resubmission">Resubmission</option>
      </select>
    </div>
    <div class="fld"><label>Outcome</label>
      <select id="outcome">
        <option value="">All</option>
        <option value="submitted">Submitted</option>
        <option value="failed">Failed</option>
        <option value="blocked">Blocked</option>
      </select>
    </div>
    <button class="btn" onclick="reset()">Clear</button>
    <a class="btn gold" id="csv" href="/api/audit-log.csv">Export CSV</a>
  </div>

  <div class="count" id="count">Loading…</div>
  <div class="panel">
    <div class="scroll">
      <table>
        <thead><tr>
          <th style="width:26px"></th>
          <th class="nowrap">Sent</th>
          <th>Patient</th>
          <th class="nowrap">Claim #</th>
          <th class="nowrap">Date of service</th>
          <th class="nowrap">Type</th>
          <th>Documents</th>
          <th class="nowrap">Status</th>
        </tr></thead>
        <tbody id="body"><tr><td colspan="8" class="loading">Loading submissions…</td></tr></tbody>
      </table>
    </div>
    <div class="more" id="more" style="display:none">
      <button class="btn" onclick="showMore()">Show more</button>
    </div>
  </div>
</div>

<script>
const PAGE = 60;
let ALL = [], SHOWN = [], limit = PAGE, flag = '', showSuperseded = false;

const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

const DOCN = {hcfa:'HCFA-1500', prog_notes:'IV Note', encounter:'Progress Note'};

function qs() {
  const p = new URLSearchParams();
  for (const id of ['q','from','to','type','outcome']) {
    const v = document.getElementById(id).value.trim();
    if (v) p.set(id, v);
  }
  if (flag) p.set('flag', flag);
  if (showSuperseded) p.set('superseded', '1');
  return p.toString();
}

function tiles() {
  // Tiles describe what is currently on screen, not a fixed global total —
  // filtering to one patient should answer "how many of THEIRS went out
  // unattached", which is the question being asked at that moment.
  const view = SHOWN;
  const n = view.length;
  const filtered = n !== ALL.length;
  const bad = view.filter(r => r.outcome !== 'submitted').length;
  const dates = view.map(r => r.submitted_date_pt).filter(Boolean).sort();
  const range = dates.length ? dates[0] + ' → ' + dates[dates.length - 1] : '—';

  document.getElementById('tiles').innerHTML = `
    <div class="tile hero">
      <div class="k">${filtered ? 'Submissions in this view' : 'Submissions on record'}</div>
      <div class="v">${n.toLocaleString()}</div>
      <div class="n">${filtered ? 'of ' + ALL.length.toLocaleString() + ' on record' : 'packets sent to a payer'}</div>
    </div>
    <div class="tile">
      <div class="k">Period covered</div>
      <div class="v sm">${esc(range)}</div>
      <div class="n">first to most recent</div>
    </div>
    <div class="tile ${bad?'warn':''}">
      <div class="k"><span class="dot ${bad?'w':'g'}"></span>Failed or blocked</div>
      <div class="v">${bad.toLocaleString()}</div>
      <div class="n">never reached the payer</div>
    </div>`;
}

function setFlag(f) { flag = (flag === f) ? '' : f; limit = PAGE; apply(); }
function toggleSuperseded() { showSuperseded = !showSuperseded; limit = PAGE; apply(); }
function reset() {
  for (const id of ['q','from','to','type','outcome']) document.getElementById(id).value = '';
  flag = ''; showSuperseded = false; limit = PAGE; apply();
}

function rowHtml(r, i) {
  const docs = (r.documents || []).length
    ? (r.documents || []).map(d => DOCN[d.document] || d.document).join(', ')
    : '<span class="dim">none</span>';
  const bs = r.blueshield_claim_number
    ? `<div class="dim mono" style="font-size:10.5px">BS ${esc(r.blueshield_claim_number)}</div>` : '';
  const t = String(r.claim_submission_type || '');
  const typeCell = /resub/i.test(t) ? '<span class="ty resub">Resubmission</span>'
                 : /first/i.test(t) ? '<span class="ty first">New submission</span>'
                 : '<span class="dim">—</span>';
  return `<tr class="row" data-i="${i}" onclick="toggle(${i})">
    <td><span class="caret">&#9654;</span></td>
    <td class="nowrap mono">${esc(r.submitted_date_pt)}<div class="dim" style="font-size:10.5px">${esc(r.submitted_time_pt)} PT</div></td>
    <td class="pt">${esc(r.patient_name) || '<span class="dim">—</span>'}</td>
    <td class="nowrap mono">${esc(r.claim_id)}${bs}</td>
    <td class="nowrap mono">${esc(r.dos) || '<span class="dim">—</span>'}</td>
    <td class="nowrap">${typeCell}</td>
    <td class="docs">${docs}</td>
    <td><span class="pill ${esc(r.outcome)}">${esc(r.outcome)}</span></td>
  </tr>
  <tr class="detail" id="d${i}" style="display:none"><td colspan="8"></td></tr>`;
}

function detailHtml(r) {
  // Each document opens the PDF the dashboard already serves for that claim.
  const DOC_URL = {
    hcfa:       id => `/api/hcfa_pdf/${encodeURIComponent(id)}`,
    prog_notes: id => `/api/prog_notes/${encodeURIComponent(id)}`,
    encounter:  id => `/api/encounter_file/${encodeURIComponent(id)}`,
  };
  const docs = (r.documents || []).length ? (r.documents || []).map(d => {
    const name = esc(DOCN[d.document] || d.document);
    const url = DOC_URL[d.document] ? DOC_URL[d.document](r.claim_id) : '';
    // The whole card is the link (the operator, 2026-09-25), not just the name.
    const title = url
      ? `<div class="dn">${name} <span class="ext">open PDF &#8599;</span></div>`
      : `<div class="dn">${name}</div>`;
    const meta = [
      d.filename ? esc(d.filename) + (d.bytes ? ' · ' + Number(d.bytes).toLocaleString() + ' bytes' : '') : '',
      d.sha256 ? 'sha256 ' + esc(d.sha256).slice(0, 32) + '…' : '',
      esc(d.s3_path || ''),
    ].filter(Boolean).join('<br>');
    return url
      ? `<a class="doc" href="${url}" target="_blank" rel="noopener" title="Open the PDF">${title}<div class="dm">${meta}</div></a>`
      : `<div class="doc">${title}<div class="dm">${meta}</div></div>`;
  }).join('') : '<div class="dim">No documents were attached to this attempt.</div>';

  return `<div class="dwrap">
    <div class="dsec">
      <h4>Submission</h4>
      <div class="dl"><span class="dt">Date &amp; time</span><span class="dd">${esc(r.submitted_date_pt)} ${esc(r.submitted_time_pt)} PT</span></div>
      <div class="dl"><span class="dt">UTC</span><span class="dd mono">${esc(r.submitted_at_utc)}</span></div>
      <div class="dl"><span class="dt">Method</span><span class="dd">${esc(r.method)}</span></div>
      <div class="dl"><span class="dt">Form type</span><span class="dd">${esc(r.submission_form_type) || '<span class="dim">not recorded</span>'}</span></div>
      <div class="dl"><span class="dt">Outcome</span><span class="dd">${esc(r.outcome)}</span></div>
      <div class="dl"><span class="dt">Payer ack (FLN)</span><span class="dd">${r.fln ? esc(r.fln) : '<span class="dim">not captured</span>'}</span></div>
    </div>
    <div class="dsec">
      <h4>Claim</h4>
      <div class="dl"><span class="dt">Patient</span><span class="dd">${esc(r.patient_name)}</span></div>
      <div class="dl"><span class="dt">Claim # (ECW)</span><span class="dd mono">${esc(r.claim_id)}</span></div>
      <div class="dl"><span class="dt">Prior BS claim #</span><span class="dd mono">${esc(r.blueshield_claim_number) || '<span class="dim">none on file</span>'}</span></div>
      <div class="dl"><span class="dt">Date of service</span><span class="dd mono">${esc(r.dos)}</span></div>
      <div class="dl"><span class="dt">Subscriber ID</span><span class="dd mono">${esc(r.subscriber_id)}</span></div>
      <div class="dl"><span class="dt">Our class.</span><span class="dd">${esc(r.claim_submission_type) || '<span class="dim">—</span>'}</span></div>
    </div>
    <div class="dsec">
      <h4>Documents (${(r.documents || []).length})</h4>
      ${docs}
    </div>
    ${r.error ? `
    <div class="dsec">
      <h4>Error</h4>
      <div class="dl"><span class="dd">${esc(r.error)}</span></div>
    </div>` : ''}
  </div>`;
}

function toggle(i) {
  const d = document.getElementById('d' + i);
  const row = document.querySelector(`tr.row[data-i="${i}"]`);
  const open = d.style.display !== 'none';
  if (open) { d.style.display = 'none'; row.classList.remove('open'); return; }
  d.querySelector('td').innerHTML = detailHtml(SHOWN[i]);
  d.style.display = '';
  row.classList.add('open');
}

function render() {
  const body = document.getElementById('body');
  if (!SHOWN.length) {
    body.innerHTML = `<tr><td colspan="8" class="empty">
      <div class="big">No submissions match this search.</div>
      <div>Try a surname, a claim number, or a date of service like 07/23/2026.</div></td></tr>`;
    document.getElementById('more').style.display = 'none';
    return;
  }
  const slice = SHOWN.slice(0, limit);
  body.innerHTML = slice.map((r, i) => rowHtml(r, i)).join('');
  document.getElementById('more').style.display = SHOWN.length > limit ? '' : 'none';

  const active = flag === 'unlinked' ? ' <span class="chip" onclick="setFlag(\\'unlinked\\')">not attached to prior claim &times;</span>'
              : flag === 'no-fln' ? ' <span class="chip" onclick="setFlag(\\'no-fln\\')">no payer acknowledgement &times;</span>' : '';
  // Retried attempts (a failure a later success made good) stay out of the
  // list, without a chip saying so (the operator, 2026-09-25: "hide this").
  // They are still in the export and in /api/audit-log?superseded=1.
  const supLabel = showSuperseded
    ? ` <span class="chip" onclick="toggleSuperseded()">including retried attempts &times;</span>` : '';
  const term = document.getElementById('q').value.trim().toLowerCase();
  const exactCount = term ? SHOWN.filter(r =>
      String(r.claim_id || '').toLowerCase() === term
      || String(r.blueshield_claim_number || '').toLowerCase() === term).length : 0;
  const exactNote = exactCount
    ? ` <span class="chip">${exactCount} exact claim-number match${exactCount === 1 ? '' : 'es'} first</span>` : '';
  document.getElementById('count').innerHTML =
    `Showing <b>${slice.length.toLocaleString()}</b> of <b>${SHOWN.length.toLocaleString()}</b> submissions${active}${supLabel}${exactNote}`;
}

function showMore() { limit += PAGE; render(); }

// Filtering happens in the browser over the rows already in memory.
//
// It used to re-query the server on every keystroke, which was both slow and
// wrong. Slow because each keystroke re-scanned the whole table and shipped up
// to 1.7MB back. Wrong because the responses could land out of order: clearing
// the box asked for all 1188 rows while a one-row response for the text just
// deleted was still in flight, and the small one arrived last and won — so an
// empty search box showed a single result.
//
// The server-side filters stay exactly as they were; the CSV export and the
// API still use them.
function matches(r) {
  // A failure a later submission already resolved is not a problem to show.
  if (r.superseded && !showSuperseded) return false;
  const q = document.getElementById('q').value.trim().toLowerCase();
  if (q) {
    const hay = [r.patient_name, r.claim_id, r.blueshield_claim_number,
                 r.dos, r.subscriber_id, r.fln].join(' ').toLowerCase();
    if (!hay.includes(q)) return false;
  }
  const from = document.getElementById('from').value.trim();
  const to = document.getElementById('to').value.trim();
  const d = r.submitted_date_pt || '';
  if (from && d < from) return false;
  if (to && d > to) return false;

  const ty = document.getElementById('type').value.trim().toLowerCase();
  if (ty && !String(r.claim_submission_type || '').toLowerCase().includes(ty)) return false;

  const oc = document.getElementById('outcome').value.trim().toLowerCase();
  if (oc && String(r.outcome || '').toLowerCase() !== oc) return false;

  if (flag === 'unlinked' && !r.linkage_risk) return false;
  if (flag === 'no-fln' && r.fln) return false;
  return true;
}

function apply() {
  const q = qs();
  document.getElementById('csv').href = '/api/audit-log.csv' + (q ? '?' + q : '');
  SHOWN = ALL.filter(matches);

  // Searching a claim number matches it as a substring everywhere — "13" hits
  // 485 rows through dates, subscriber IDs and longer claim numbers, and the
  // claim actually numbered 13 is lost among them. Exact matches come first.
  const term = document.getElementById('q').value.trim().toLowerCase();
  if (term) {
    const exact = r => (String(r.claim_id || '').toLowerCase() === term
                     || String(r.blueshield_claim_number || '').toLowerCase() === term) ? 0 : 1;
    SHOWN = SHOWN.slice().sort((a, b) => exact(a) - exact(b)
      || String(b.submitted_at_utc || '').localeCompare(String(a.submitted_at_utc || '')));
  }

  limit = PAGE;
  tiles();
  render();
}

for (const id of ['q','from','to','type','outcome']) {
  document.getElementById(id).addEventListener('input', apply);
}

// Clicking a date field anywhere — not just the small calendar glyph — opens
// the picker. Typing dd.mm.yyyy by hand is the slow path; the calendar is the
// one people actually want.
for (const id of ['from','to']) {
  const el = document.getElementById(id);
  el.addEventListener('click', () => {
    if (typeof el.showPicker === 'function') {
      try { el.showPicker(); } catch (e) { /* not user-activated; ignore */ }
    }
  });
}

// One fetch of the whole log, then everything is local. Reload the page to
// pick up submissions made since.
(async function init() {
  try {
    const res = await fetch('/api/audit-log?superseded=1');
    const data = await res.json();
    ALL = data.rows || [];
    if (data.error) {
      document.getElementById('body').innerHTML =
        `<tr><td colspan="8" class="empty"><div class="big">Could not load the audit log.</div>
         <div>${esc(data.error)}</div></td></tr>`;
      document.getElementById('count').textContent = '';
      return;
    }
  } catch (e) {
    document.getElementById('body').innerHTML =
      `<tr><td colspan="8" class="empty"><div class="big">Could not reach the server.</div>
       <div>${esc(e.message || e)}</div></td></tr>`;
    document.getElementById('count').textContent = '';
    return;
  }
  apply();
})();
</script>
</body>
</html>
"""
@app.route('/audit')
def audit_page():
    return AUDIT_HTML


if __name__ == '__main__':
    print("\n" + "="*50)
    print("  Helixona Dashboard — http://localhost:5050")
    print("  Audit log      — http://localhost:5050/audit")
    # The key itself is no longer printed: the log is shown by every deploy
    # and was pasted into a chat (2026-12-07). It also signs the PIN cookie.
    admin_key()
    print(f"  Super admin    — /admin?key=<the key in data/.admin_key>  ({ADMIN_EMAIL}; on the host: sudo cat {ADMIN_KEY_FILE})")
    print("="*50 + "\n")
    # Debug off (2026-12-07): this server faces the internet, and Flask's
    # debugger answers before the PIN is asked. DASHBOARD_DEBUG=1 turns it on
    # for work on a laptop only. Without the reloader a code change needs a
    # restart, which every deploy does.
    app.run(host='0.0.0.0', port=5050, debug=os.environ.get('DASHBOARD_DEBUG', '') == '1', threaded=True)
