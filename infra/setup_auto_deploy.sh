#!/bin/bash
# One time, on the host: let the host fetch the code from GitHub and deploy
# it by itself.   sudo bash /opt/helixona-agent/setup_auto_deploy.sh
#
# Run it twice. The first run makes a key for this host and shows it: add it
# in GitHub (the repository → Settings → Deploy keys → Add deploy key, leave
# "Allow write access" OFF). The second run, with the key in place, fetches
# the code and starts the timer. The key can only READ this one repository.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
LIVE=/opt/helixona-agent
SRC=/opt/helixona-src
REPO=${REPO:-git@github.com:crpozo/helixona-billing.git}
BRANCH=${BRANCH:-claude/beautiful-bardeen-l8d6qk}
KEY=/root/.ssh/helixona_deploy
command -v git >/dev/null || apt-get install -y git >/dev/null
mkdir -p /root/.ssh && chmod 700 /root/.ssh
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -C "helixona-host-deploy" -f "$KEY"
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
if ! git ls-remote "$REPO" "$BRANCH" >/dev/null 2>&1; then
  echo "GitHub does not know this host yet. Add this key, then run this script again:"
  echo
  echo "  GitHub → crpozo/helixona-billing → Settings → Deploy keys → Add deploy key"
  echo "  Title: helixona-host    ·    Allow write access: OFF"
  echo
  cat "$KEY.pub"
  echo
  exit 0
fi
if [ ! -d "$SRC/.git" ]; then git clone --quiet --branch "$BRANCH" "$REPO" "$SRC"; fi
git -C "$SRC" config core.sshCommand "$GIT_SSH_COMMAND"
printf 'BRANCH=%s\n' "$BRANCH" > /etc/helixona-autodeploy.env
for f in helixona-autodeploy.service helixona-autodeploy.timer; do
  if [ -f "$SRC/infra/$f" ]; then cp "$SRC/infra/$f" /etc/systemd/system/$f; fi
done
[ -f "$LIVE/auto_deploy.sh" ] || cp "$SRC/infra/auto_deploy.sh" "$LIVE/auto_deploy.sh"
systemctl daemon-reload
systemctl enable --now helixona-autodeploy.timer
echo "✅ The host now deploys branch $BRANCH by itself, within about 3 minutes of a push,"
echo "   after the tests pass and when no bot is running."
echo "   Pause: touch $LIVE/data/.deploy_pause   ·   Now: sudo systemctl start helixona-autodeploy"
echo "   Log:   journalctl -u helixona-autodeploy -n 40 --no-pager"
systemctl list-timers helixona-autodeploy.timer --no-pager | head -3
