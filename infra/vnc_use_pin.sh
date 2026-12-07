#!/bin/bash
# One time, on the host: put the dashboard's PIN at the door of every bot
# screen, then take the VNC password off (the operator, 2026-12-07).
#
#   sudo bash /opt/helixona-agent/vnc_use_pin.sh
#
# Safe to run again. Order matters and is kept: the PIN goes on first and is
# proven to refuse a visitor without it on EVERY screen port; only then is a
# password removed, and only from a VNC that listens on localhost. Each unit
# file changed is kept as <name>.bak-pin. To undo: copy the .bak-pin files
# back, `systemctl daemon-reload`, restart the units.
set -uo pipefail
DIR=/opt/helixona-agent
CHECK=http://127.0.0.1:5050/api/pin-valid
OPTS="--auth-plugin vnc_pin_auth.PinCookie --auth-source $CHECK"
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
[ -f "$DIR/vnc_pin_auth.py" ] || { echo "❌ $DIR/vnc_pin_auth.py is missing — deploy first."; exit 1; }
WS=$(command -v websockify || echo /usr/bin/websockify)
"$WS" --help 2>&1 | grep -q -- '--auth-plugin' || { echo "❌ this websockify has no --auth-plugin; nothing changed."; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' "$CHECK" || true)
[ "$code" = 401 ] || { echo "❌ the dashboard did not answer 401 at $CHECK (got '$code') — deploy and start the dashboard first. Nothing changed."; exit 1; }
PYTHONPATH=$DIR python3 -c 'import vnc_pin_auth' || { echo "❌ the plugin does not import; nothing changed."; exit 1; }

# The running units of a unit file: itself, or every instance of a template
# (novnc@.service → novnc@6080.service …).
instances() {
  local u=$1
  if [[ $u == *@.service ]]; then
    systemctl list-units --type=service --all --no-legend --plain "${u%.service}*" 2>/dev/null | awk '{print $1}' | grep -v '@\.service$'
  else
    echo "$u"
  fi
}
restart_all() {
  local u i
  for u in "$@"; do
    for i in $(instances "$u"); do
      systemctl restart "$i" 2>/dev/null && echo "  ↻ $i" || echo "  ⚠️ could not restart $i"
    done
  done
}

echo "── 1. The PIN at each screen's door ──"
ws_units=()
for f in /etc/systemd/system/*.service; do
  grep -Eq '^ExecStart=.*websockify' "$f" || continue      # only units that START websockify
  u=$(basename "$f"); ws_units+=("$u")
  if grep -q 'vnc_pin_auth' "$f"; then echo "  = $u already asks for the PIN"; continue; fi
  cp -n "$f" "$f.bak-pin"
  sed -i -E "/^ExecStart=/ s#(websockify)( |\$)#\1 $OPTS #" "$f"
  grep -q '^Environment=PYTHONPATH=' "$f" || sed -i "s#^\[Service\]#[Service]\nEnvironment=PYTHONPATH=$DIR#" "$f"
  echo "  ✅ $u"
done
# Screens started by something other than a line with the word websockify
# (a wrapper script): shown, so they can be done by hand.
for f in /etc/systemd/system/*.service; do
  grep -q 'websockify\|novnc' "$f" || continue
  grep -Eq '^ExecStart=.*websockify' "$f" && continue
  grep -Eq '^ExecStart=.*(novnc|launch\.sh)' "$f" || continue
  echo "  ⚠️ $(basename "$f") starts noVNC through a wrapper — not edited: $(grep -m1 '^ExecStart=' "$f")"
done
systemctl daemon-reload
restart_all "${ws_units[@]}"
sleep 3

echo "── 2. Proof: every screen port refuses a visitor without the PIN ──"
ports=$(pgrep -af '[w]ebsockify' | grep -Eo '(^| |:)[0-9]{4,5}( |$)' | tr -d ' :' | sort -u)
# The first number on a websockify line is the port it listens on; the later
# one is the VNC port behind it, which only answers on localhost. Only the
# ports that speak HTTP are screens.
open=0; seen=0
for port in $ports; do
  got=$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
        -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "http://127.0.0.1:$port/websockify" 2>/dev/null || true)
  case "$got" in
    401|403) echo "  ✅ :$port refuses ($got)"; seen=$((seen+1));;
    000|"")  ;;                                   # not HTTP: a VNC port, not a screen door
    *)       echo "  ❌ :$port answered $got — NOT behind the PIN"; open=1; seen=$((seen+1));;
  esac
done
if [ "$open" != 0 ] || [ "$seen" = 0 ]; then
  echo "❌ Not every screen refuses a visitor without the PIN. The VNC password STAYS on all of them — nothing is less protected than before."
  echo "   Send this whole output to the developer, with the output of:"
  echo "   systemctl cat novnc@.service x11vnc@.service vnc-desktop.service; pgrep -af 'x11vnc|websockify'"
  exit 1
fi

echo "── 3. The VNC password comes off ──"
vnc_units=()
for f in /etc/systemd/system/*.service; do
  grep -Eq '^ExecStart=.*x11vnc' "$f" || continue
  u=$(basename "$f")
  grep -Eq '^ExecStart=.*-rfbauth' "$f" || { echo "  = $u has no password"; continue; }   # the start line only: a comment may still name it
  if ! grep -Eq '^ExecStart=.*-localhost' "$f"; then echo "  ⚠️ $u does not listen on localhost only — its password stays"; continue; fi
  cp -n "$f" "$f.bak-pin"
  sed -i -E '/^ExecStart=/ s# -rfbauth [^ ]+# -nopw#' "$f"
  vnc_units+=("$u"); echo "  ✅ $u"
done
if [ ${#vnc_units[@]} -gt 0 ]; then
  systemctl daemon-reload
  restart_all "${vnc_units[@]}"; sleep 2
  restart_all "${ws_units[@]}"
fi

echo "── 4. What is running now ──"
left=$(pgrep -af '[x]11vnc' | grep -c -- '-rfbauth' || true)
bare=$(pgrep -af '[w]ebsockify' | grep -vc 'vnc_pin_auth' || true)
echo "  x11vnc still with a password: $left · websockify without the PIN: $bare"
if [ "$left" = 0 ] && [ "$bare" = 0 ]; then
  echo "✅ Done. Remove the VNC_PASSWORD line from $DIR/.env and deploy."
else
  echo "⚠️ Some screens still carry their password (they stay protected by it). Send this output to the developer:"
  pgrep -af '[x]11vnc|[w]ebsockify' | sed 's/-rfbauth [^ ]*/-rfbauth …/; s/^/    /'
fi
