#!/bin/bash
# deploy_code.sh — Pushes the Billing Agent code to the EC2 instance
# Usage: ./deploy_code.sh <EC2_IP>
#
# The test suite gates the deploy twice: once here before anything is copied,
# and once on the host after dependencies install but BEFORE services restart.
# The second run is the one that matters — it means a failing suite leaves the
# currently-running bots untouched rather than restarting into a broken one.

set -e

if [ -z "$1" ]; then
    echo "Usage: ./deploy_code.sh <EC2_STATIC_IP>"
    exit 1
fi

EC2_IP=$1
KEY_FILE="infra/helixona-agent-key.pem"
REMOTE_DIR="/opt/helixona-agent"

# SKIP_LOCAL_TESTS=1 skips the first run only — a laptop without the bot's
# dependencies can hang or fail on import. The run on the host still gates
# the restart, so nothing broken can go live this way.
if [ -n "$SKIP_LOCAL_TESTS" ]; then
    echo "─── Skipping local tests (SKIP_LOCAL_TESTS set); the host run still gates the restart ───"
else
    echo "─── Running tests locally ───"
    python3 run_tests.py || {
        echo "❌ Tests failed. Nothing was deployed."
        exit 1
    }
fi

# On a Mac whose Desktop syncs with iCloud, a file can be "in the cloud":
# the first read of it is cancelled while it downloads ("scp: read local
# ...: Operation canceled", 2026-12-07, twice) and the deploy stopped half
# way, code copied and nothing restarted. Read every file scp will send
# first, a few times if need be, so they are on disk before anything moves.
for attempt in 1 2 3 4 5; do
    if cat infra/*.service infra/*.timer infra/*.sh > /dev/null 2>&1; then break; fi
    echo "  (waiting for iCloud to hand over infra/ — try $attempt)"
    sleep 3
    if [ "$attempt" = 5 ]; then
        echo "❌ infra/ could not be read from this disk. Nothing was deployed. Run the command again."
        exit 1
    fi
done

echo
echo "Deploying Helixona Billing Agent to $EC2_IP..."

# A version marker travels with the code: .git is excluded, so without this
# the dashboard cannot say which commit is running and a shipped change looks
# like it never landed (2026-09-21).
printf '%s\n%s\n%s\n' \
    "$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" \
    "$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)" \
    "$(date -u '+%Y-%m-%d %H:%M UTC')" > DEPLOYED

# The bots run as root and write under /opt/helixona-agent (data/, the
# tracker copy, screenshots), which leaves root-owned files the ubuntu user
# of rsync cannot replace ("mkstemp ... Permission denied"). Hand the tree
# back to ubuntu first; root keeps reading and writing it regardless.
ssh -i $KEY_FILE -o StrictHostKeyChecking=no ubuntu@$EC2_IP \
    "sudo chown -R ubuntu:ubuntu $REMOTE_DIR --no-dereference 2>/dev/null; sudo chmod -R u+rwX $REMOTE_DIR/data $REMOTE_DIR/docs 2>/dev/null || true"

# Sync source code.
# .git and .claude are excluded deliberately: they can carry worktrees and
# local scratch that have no business on a host holding patient data.
rsync -avz -e "ssh -i $KEY_FILE -o StrictHostKeyChecking=no" \
    --exclude='venv' \
    --exclude='.env' \
    --exclude='.env.*' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.git' \
    --exclude='.claude' \
    --exclude='infra/' \
    --exclude='setup_*.py' \
    ./ ubuntu@$EC2_IP:$REMOTE_DIR/

# Copy .env securely — when this checkout has one. A fresh clone has none
# (.env is git-ignored) and the host keeps the .env from the last deploy.
if [ -f .env ]; then
    scp -i $KEY_FILE -o StrictHostKeyChecking=no \
        .env ubuntu@$EC2_IP:$REMOTE_DIR/.env
else
    echo "(no local .env — the host keeps the one it has)"
fi

# Copy the systemd units for the bots that run today. The IV corrections bot
# was retired (its unit stays on the host, disabled) and is not touched here.
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-eob.service ubuntu@$EC2_IP:/tmp/helixona-agent-eob.service
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-denials.service ubuntu@$EC2_IP:/tmp/helixona-agent-denials.service
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-priority.service ubuntu@$EC2_IP:/tmp/helixona-agent-priority.service
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-reminders.service ubuntu@$EC2_IP:/tmp/helixona-agent-reminders.service
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-posting.service ubuntu@$EC2_IP:/tmp/helixona-agent-posting.service
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-agent-encounters.service ubuntu@$EC2_IP:/tmp/helixona-agent-encounters.service
# The Denials bot's one-time host setup (display :103, noVNC 6084, its queue);
# infra/ is not synced, so the script travels on its own. Run it once on the
# host: sudo bash /opt/helixona-agent/setup_denials_host.sh
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/setup_denials_host.sh ubuntu@$EC2_IP:$REMOTE_DIR/setup_denials_host.sh
# One time on the host: the PIN at the door of the bots' screens, the VNC
# password off. sudo bash /opt/helixona-agent/vnc_use_pin.sh
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/vnc_use_pin.sh ubuntu@$EC2_IP:$REMOTE_DIR/vnc_use_pin.sh
# The host deploying by itself (docs/auto_deploy.md). One time on the host:
# sudo bash /opt/helixona-agent/setup_auto_deploy.sh
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/auto_deploy.sh infra/setup_auto_deploy.sh ubuntu@$EC2_IP:$REMOTE_DIR/
# The unlocked-notes timers: weekday notices and the Monday summary (docs/unlocked_notes.md).
scp -i $KEY_FILE -o StrictHostKeyChecking=no \
    infra/helixona-unlocked-notes.service infra/helixona-unlocked-notes.timer \
    infra/helixona-unlocked-notes-weekly.service infra/helixona-unlocked-notes-weekly.timer ubuntu@$EC2_IP:/tmp/

# Install deps, verify, then restart the agent services
ssh -i $KEY_FILE -o StrictHostKeyChecking=no ubuntu@$EC2_IP << 'ENDSSH'
set -e
cd /opt/helixona-agent
source venv/bin/activate
pip install -r requirements.txt --quiet

echo "─── Running tests on the host ───"
if ! python3 run_tests.py; then
    echo "❌ Tests failed ON THE HOST. Services were NOT restarted —"
    echo "   the previously deployed code is still running."
    exit 1
fi

echo
echo "─── Restarting services ───"
sudo mv /tmp/helixona-agent-eob.service /etc/systemd/system/helixona-agent-eob.service
sudo mv /tmp/helixona-agent-denials.service /etc/systemd/system/helixona-agent-denials.service
sudo mv /tmp/helixona-agent-priority.service /etc/systemd/system/helixona-agent-priority.service
sudo mv /tmp/helixona-agent-reminders.service /etc/systemd/system/helixona-agent-reminders.service
sudo mv /tmp/helixona-agent-posting.service /etc/systemd/system/helixona-agent-posting.service
sudo mv /tmp/helixona-agent-encounters.service /etc/systemd/system/helixona-agent-encounters.service
sudo cp /tmp/helixona-unlocked-notes.service /tmp/helixona-unlocked-notes.timer \
        /tmp/helixona-unlocked-notes-weekly.service /tmp/helixona-unlocked-notes-weekly.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now helixona-unlocked-notes.timer helixona-unlocked-notes-weekly.timer
sudo systemctl enable helixona-agent-eob
# The Denials bot needs SQS_QUEUE_URL_DENIALS in .env and display :103 (see
# docs/denials.md); until then it starts, finds no queue, and idles.
sudo systemctl enable helixona-agent-denials
# Priority bot: ROLE=priority bash /opt/helixona-agent/setup_denials_host.sh 104 6085 once (docs/priority.md).
sudo systemctl enable helixona-agent-priority
# Reminders bot: ROLE=reminders bash /opt/helixona-agent/setup_denials_host.sh 105 6086 once (docs/reminders.md).
sudo systemctl enable helixona-agent-reminders
# Posting bot (B10): ROLE=posting bash /opt/helixona-agent/setup_denials_host.sh 106 6087 once (docs/b10_posting.md).
sudo systemctl enable helixona-agent-posting
# Encounters bot (B00): ROLE=encounters bash /opt/helixona-agent/setup_denials_host.sh 107 6088 once (docs/encounters.md).
sudo systemctl enable helixona-agent-encounters
# With the PIN at the screens' door, the old VNC password line has no use.
if grep -qs vnc_pin_auth /etc/systemd/system/novnc*.service; then sudo sed -i '/^VNC_PASSWORD=/d' /opt/helixona-agent/.env || true; fi
sudo systemctl restart helixona-agent
sudo systemctl restart helixona-agent-resub
sudo systemctl restart helixona-agent-eob
sudo systemctl restart helixona-agent-denials
sudo systemctl restart helixona-agent-priority
sudo systemctl restart helixona-agent-reminders
sudo systemctl restart helixona-agent-posting
sudo systemctl restart helixona-agent-encounters
sudo systemctl restart helixona-dashboard
sleep 2
sudo systemctl status helixona-agent --no-pager
sudo systemctl status helixona-agent-resub --no-pager
sudo systemctl status helixona-agent-eob --no-pager
sudo systemctl status helixona-agent-denials --no-pager || true
sudo systemctl status helixona-agent-priority --no-pager || true
sudo systemctl status helixona-agent-reminders --no-pager || true
sudo systemctl status helixona-agent-posting --no-pager || true
sudo systemctl status helixona-agent-encounters --no-pager || true
sudo systemctl status helixona-dashboard --no-pager
echo "Deploy complete."
ENDSSH

echo "✅ Agent deployed and running on $EC2_IP"
