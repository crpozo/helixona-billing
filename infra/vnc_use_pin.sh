#!/bin/bash
# One time, on the host: put the dashboard's PIN at the door of every bot
# screen, then take the VNC password off (the operator, 2026-12-07).
#
#   sudo bash /opt/helixona-agent/vnc_use_pin.sh
#
# Safe to run again. Order matters and is kept: the PIN goes on first and is
# proven to refuse a visitor without it; only then is a password removed,
# and only from a VNC that listens on localhost. Each unit file changed is
# kept as <name>.bak-pin. To undo: copy the .bak-pin files back,
# `systemctl daemon-reload`, restart the units.
set -euo pipefail
DIR=/opt/helixona-agent
CHECK=http://127.0.0.1:5050/api/pin-valid
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
[ -f "$DIR/vnc_pin_auth.py" ] || { echo "❌ $DIR/vnc_pin_auth.py is missing — deploy first."; exit 1; }
WS=$(command -v websockify || echo /usr/bin/websockify)
"$WS" --help 2>&1 | grep -q -- '--auth-plugin' || { echo "❌ this websockify has no --auth-plugin; nothing changed."; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' "$CHECK" || true)
[ "$code" = 401 ] || { echo "❌ the dashboard did not answer 401 at $CHECK (got '$code') — deploy and start the dashboard first. Nothing changed."; exit 1; }
PYTHONPATH=$DIR python3 -c 'import vnc_pin_auth' || { echo "❌ the plugin does not import; nothing changed."; exit 1; }

echo "── 1. The PIN at each screen's door ──"
ws_units=()
for f in /etc/systemd/system/*.service; do
  grep -q 'websockify' "$f" || continue
  u=$(basename "$f"); ws_units+=("$u")
  if grep -q 'vnc_pin_auth' "$f"; then echo "  = $u already asks for the PIN"; continue; fi
  if ! grep -Eq '^ExecStart=[^ ]*websockify ' "$f"; then echo "  ⚠️ $u starts websockify in a way this script does not edit — do it by hand"; continue; fi
  cp -n "$f" "$f.bak-pin"
  sed -i -E "s#^(ExecStart=[^ ]*websockify) #\1 --auth-plugin vnc_pin_auth.PinCookie --auth-source $CHECK #" "$f"
  grep -q '^Environment=PYTHONPATH=' "$f" || sed -i "s#^\[Service\]#[Service]\nEnvironment=PYTHONPATH=$DIR#" "$f"
  echo "  ✅ $u"
done
[ ${#ws_units[@]} -gt 0 ] || { echo "❌ no websockify unit found under /etc/systemd/system; nothing changed."; exit 1; }
systemctl daemon-reload
systemctl restart "${ws_units[@]}"
sleep 2

echo "── 2. Proof: a visitor without the PIN is refused ──"
open=0
for u in "${ws_units[@]}"; do
  port=$(grep -Eo 'websockify .*' "/etc/systemd/system/$u" | grep -Eo ' [0-9]{4,5} ' | head -1 | tr -d ' ')
  [ -n "$port" ] || continue
  got=$(curl -s -o /dev/null -w '%{http_code}' -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
        -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' "http://127.0.0.1:$port/websockify" || true)
  if [ "$got" = 401 ] || [ "$got" = 403 ]; then echo "  ✅ :$port refuses ($got)"; else echo "  ❌ :$port answered $got — NOT protected"; open=1; fi
done
[ "$open" = 0 ] || { echo "❌ Not every screen refuses a visitor without the PIN. The VNC password stays. Send this output to the developer."; exit 1; }

echo "── 3. The VNC password comes off ──"
vnc_units=()
for f in /etc/systemd/system/*.service; do
  grep -q 'x11vnc ' "$f" || continue
  u=$(basename "$f")
  grep -q -- '-rfbauth' "$f" || { echo "  = $u has no password"; continue; }
  if ! grep -q -- '-localhost' "$f"; then echo "  ⚠️ $u does not listen on localhost only — its password stays"; continue; fi
  cp -n "$f" "$f.bak-pin"
  sed -i -E 's# -rfbauth [^ ]+# -nopw#' "$f"
  vnc_units+=("$u"); echo "  ✅ $u"
done
if [ ${#vnc_units[@]} -gt 0 ]; then systemctl daemon-reload; systemctl restart "${vnc_units[@]}"; sleep 2; systemctl restart "${ws_units[@]}"; fi

echo "── 4. What is running now ──"
left=$(pgrep -af '[x]11vnc' | grep -c -- '-rfbauth' || true)
bare=$(pgrep -af '[w]ebsockify' | grep -vc 'vnc_pin_auth' || true)
echo "  x11vnc still with a password: $left · websockify without the PIN: $bare"
[ "$left" = 0 ] && [ "$bare" = 0 ] && echo "✅ Done. Remove the VNC_PASSWORD line from $DIR/.env and restart the dashboard (or deploy)." \
  || echo "⚠️ Some screens are started outside these unit files. Send this output to the developer:" && pgrep -af '[x]11vnc|[w]ebsockify' | sed 's/^/    /'
