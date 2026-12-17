#!/bin/bash
# Deploys what is on GitHub, on the host itself, without anyone typing a
# command (the operator, 2026-12-07: "deploy automatically"). A timer runs
# this every few minutes (helixona-autodeploy.timer).
#
# It does nothing unless the branch has a commit the host does not run. Then:
#   1. waits while any bot is in the middle of a run — a deploy restarts them;
#   2. runs the whole test suite on the new code, in a copy, with the host's
#      Python — a failing suite leaves everything as it is, and that commit is
#      not tried again;
#   3. copies the code in, installs the unit files, restarts the bots and the
#      dashboard.
# Pause it: touch /opt/helixona-agent/data/.deploy_pause   (remove to resume)
# Run it now: sudo systemctl start helixona-autodeploy
# What it did: journalctl -u helixona-autodeploy -n 40 --no-pager
set -uo pipefail
[ -f /etc/helixona-autodeploy.env ] && . /etc/helixona-autodeploy.env
LIVE=${LIVE:-/opt/helixona-agent}
SRC=${SRC:-/opt/helixona-src}
BRANCH=${BRANCH:-claude/beautiful-bardeen-l8d6qk}
PY=${PY:-$LIVE/venv/bin/python}
PIP=${PIP:-$LIVE/venv/bin/pip}
SYSTEMCTL=${SYSTEMCTL:-systemctl}
UNITS=${UNITS:-/etc/systemd/system}
STATE=$LIVE/data/auto_deploy.json
say() { echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') $*"; }
note() {   # commit · ok|failed|waiting · words — for the dashboard and for the next run
  mkdir -p "$LIVE/data"
  printf '{"commit": "%s", "result": "%s", "message": "%s", "at": "%s"}\n' "$1" "$2" "$3" "$(date -u '+%Y-%m-%d %H:%M UTC')" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}

[ -f "$LIVE/data/.deploy_pause" ] && { say "paused (data/.deploy_pause)"; exit 0; }
[ -d "$SRC/.git" ] || { say "no clone at $SRC — run setup_auto_deploy.sh"; exit 1; }
git -C "$SRC" fetch --quiet origin "$BRANCH" || { say "GitHub not reached; nothing changed"; exit 0; }
new=$(git -C "$SRC" rev-parse --short FETCH_HEAD)
running=$(head -1 "$LIVE/DEPLOYED" 2>/dev/null || echo none)
[ "$new" = "$running" ] && exit 0
if [ -f "$STATE" ] && grep -q "\"commit\": \"$new\", \"result\": \"failed\"" "$STATE"; then exit 0; fi   # its tests failed; wait for a new commit

# 1. Never under a bot that is working.
busy=$(python3 - "$LIVE/data/run_status" <<'PY'
import glob, json, os, sys
out = []
for f in glob.glob(os.path.join(sys.argv[1], '*.json')):
    try:
        s = json.load(open(f))
        if s.get('state') != 'running':
            continue
        try:
            os.kill(int(s.get('pid')), 0)
        except PermissionError:
            pass
        except Exception:
            continue
        out.append(s.get('role') or os.path.basename(f)[:-5])
    except Exception:
        pass
print(' '.join(sorted(out)))
PY
)
if [ -n "$busy" ]; then say "$new is waiting: running now — $busy"; note "$new" waiting "waiting for: $busy"; exit 0; fi

# 2. The tests, on the new code, before anything live is touched.
say "deploying $new (running: $running)"
stage=$(mktemp -d /tmp/helixona-stage.XXXXXX)
trap 'rm -rf "$stage"' EXIT
git -C "$SRC" archive FETCH_HEAD | tar -x -C "$stage" || { say "could not unpack $new"; exit 1; }
"$PIP" install -r "$stage/requirements.txt" --quiet 2>&1 | tail -2
if ! ( cd "$stage" && "$PY" run_tests.py > "$stage/tests.log" 2>&1 ); then
  tail -25 "$stage/tests.log"
  say "❌ tests failed on $new — NOT deployed; $running keeps running"
  note "$new" failed "tests failed — not deployed"
  exit 1
fi
say "tests passed: $(grep -E '^PASS' "$stage/tests.log" | tail -1)"

# 3. Live.
printf '%s\n%s\n%s\n' "$new" "$BRANCH" "$(date -u '+%Y-%m-%d %H:%M UTC')" > "$stage/DEPLOYED"
# Files only, never the folder's own permissions: the first automatic deploy
# (2026-12-07) carried the staging folder's 0700 root onto /opt/helixona-agent
# and the dashboard, which runs as another user, could not enter it.
mode_before=$(stat -c '%a' "$LIVE")
# Only what the commit holds, plus DEPLOYED — never what the test run left in
# the staging folder. A data/.admin_key made there replaced the host's on
# every deploy and signed everyone out of the dashboard (2026-12-17).
git -C "$SRC" ls-tree -r --name-only -z FETCH_HEAD > "$stage/.deploy_files" || { say "❌ could not list $new"; note "$new" failed "could not list files"; exit 1; }
printf 'DEPLOYED\0' >> "$stage/.deploy_files"
( cd "$stage" && tar -c --null -T .deploy_files ) | tar -x -C "$LIVE" --no-same-owner --no-same-permissions --no-overwrite-dir \
  || { say "❌ copy failed"; note "$new" failed "copy failed"; exit 1; }
chmod "$mode_before" "$LIVE" 2>/dev/null || true
case "$(stat -c '%a' "$LIVE")" in *5|*7) ;; *) chmod 755 "$LIVE";; esac
# The dashboard's user owns the tree, as the deploy from a laptop leaves it.
OWNER=${OWNER:-$($SYSTEMCTL show -p User --value helixona-dashboard 2>/dev/null || true)}
[ -n "${OWNER:-}" ] && id "$OWNER" >/dev/null 2>&1 && chown -R "$OWNER": "$LIVE" --no-dereference 2>/dev/null || true
for f in setup_denials_host.sh vnc_use_pin.sh auto_deploy.sh push_checks_to_dashboard.py; do [ -f "$stage/infra/$f" ] && cp "$stage/infra/$f" "$LIVE/$f"; done
for u in helixona-agent-eob helixona-agent-denials helixona-agent-priority helixona-agent-reminders helixona-agent-posting helixona-agent-encounters \
         helixona-unlocked-notes helixona-unlocked-notes-weekly helixona-check-reconcile-weekly helixona-checks-to-dashboard helixona-autodeploy; do
  [ -f "$stage/infra/$u.service" ] && cp "$stage/infra/$u.service" "$UNITS/$u.service"
  [ -f "$stage/infra/$u.timer" ] && cp "$stage/infra/$u.timer" "$UNITS/$u.timer"
done
# With the PIN at the screens' door, the old VNC password line has no use.
if grep -qs vnc_pin_auth "$UNITS"/novnc*.service; then sed -i '/^VNC_PASSWORD=/d' "$LIVE/.env" 2>/dev/null || true; fi
$SYSTEMCTL daemon-reload
# Timers that are new on this host are switched on once: the weekly check reconciliation (Sundays 6 pm California)
# and the daily hand-over of its result to the company dashboard.
for t in helixona-check-reconcile-weekly helixona-checks-to-dashboard; do
  [ -f "$UNITS/$t.timer" ] || continue
  $SYSTEMCTL is-enabled --quiet "$t.timer" 2>/dev/null || $SYSTEMCTL enable --now "$t.timer" || say "⚠️ could not switch on $t.timer"
done
for s in helixona-agent helixona-agent-resub helixona-agent-eob helixona-agent-denials helixona-agent-priority \
         helixona-agent-reminders helixona-agent-posting helixona-agent-encounters helixona-dashboard; do
  $SYSTEMCTL restart "$s" || say "⚠️ could not restart $s"
done
# Said only once it is true: every service must be up after the restart.
sleep 4
down=""
for s in helixona-dashboard helixona-agent helixona-agent-resub helixona-agent-eob helixona-agent-denials helixona-agent-priority \
         helixona-agent-reminders helixona-agent-posting helixona-agent-encounters; do
  [ "$($SYSTEMCTL is-active "$s" 2>/dev/null)" = active ] || down="$down $s"
done
if [ -n "$down" ]; then
  note "$new" ok "deployed, but not running:$down"
  say "❌ $new was copied, but these did not come up:$down — see: journalctl -u <name> -n 20"
  exit 1
fi
note "$new" ok "deployed"
say "✅ $new is live"
