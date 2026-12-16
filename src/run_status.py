"""What each bot is doing right now, for the dashboard.

The log scrolls away, so a person could not tell when a run had finished
(the operator, 2026-12-03). The agent writes one small file per bot when a
task starts and when it ends; the dashboard, on the same host, reads them.
No patient data goes in: the task type, a word or two about the mode, the
times, how many errors the log took and the last of them (the bot's own
words, which name checks and steps, not patients).
"""
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone

DIR = os.environ.get('RUN_STATUS_DIR') or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'run_status')


def _now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _path(role, directory=None):
    return os.path.join(directory or DIR, f'{role}.json')


def describe(body):
    """A word or two on how the task was asked to run. Flags only."""
    body = body or {}
    task = body.get('task_type')
    bits = []
    if task == 'eob_post':
        bits.append('real post' if body.get('post') else 'dry run')
    if task == 'patient_check_reminders':
        bits.append('test' if (body.get('ohmd_test') or body.get('test_to')) else 'send' if body.get('send') else 'drafts only')
    if task == 'claim_logs_sync':
        bits.append('named claims' if body.get('claims') else 'full pass' if body.get('full') else 'new and changed')
    if task == 'claim_priority' and body.get('create_claims'):
        bits.append('creating claims')
    if body.get('limit') or body.get('limit_checks') or body.get('check_eft') or body.get('claim_id'):
        bits.append('limited')
    return ' · '.join(bits)


def write(role, fields, directory=None):
    """Never raises: a status file must not be the reason a run fails."""
    try:
        d = directory or DIR
        os.makedirs(d, exist_ok=True)
        tmp = _path(role, d) + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(fields, fh)
        os.replace(tmp, _path(role, d))
        os.chmod(_path(role, d), 0o644)
    except Exception:
        pass


class _Errors(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0
        self.last = ''

    def emit(self, record):
        self.count += 1
        try:
            self.last = ' '.join(str(record.getMessage()).split())[:220]
        except Exception:
            pass


@contextmanager
def tracking(role, body, directory=None):
    """Wrap one task: 'running' on the way in, 'done' or 'failed' on the way out."""
    run = {'role': role, 'task': str((body or {}).get('task_type') or ''), 'detail': describe(body),
           'state': 'running', 'started_at': _now(), 'pid': os.getpid(), 'errors': 0}
    write(role, run, directory)
    errors = _Errors()
    logging.getLogger().addHandler(errors)
    t0 = time.time()
    try:
        yield run
        run['state'] = 'done'
    except BaseException:
        run['state'] = 'failed'
        raise
    finally:
        logging.getLogger().removeHandler(errors)
        if run['state'] == 'running':
            run['state'] = 'failed'
        run.update(finished_at=_now(), seconds=int(time.time() - t0),
                   errors=errors.count + (1 if run['state'] == 'failed' else 0), last_error=errors.last)
        write(role, run, directory)


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except Exception:
        return False


def _age(stamp):
    try:
        then = datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - then).total_seconds()))
    except Exception:
        return None


def read_all(roles, directory=None):
    """{role: status} for the dashboard. A run whose process is gone was cut
    short (the agent was stopped or redeployed): 'stopped', not 'running'."""
    out = {}
    for role in roles:
        try:
            with open(_path(role, directory), encoding='utf-8') as fh:
                s = json.load(fh)
        except Exception:
            continue
        if s.get('state') == 'running':
            if _alive(s.get('pid')):
                s['seconds'] = _age(s.get('started_at')) or 0
            else:
                s['state'] = 'stopped'
                s['finished_at'] = s.get('finished_at') or ''
        s['age_seconds'] = _age(s.get('finished_at') or s.get('started_at'))
        s.pop('pid', None)
        out[role] = s
    return out
