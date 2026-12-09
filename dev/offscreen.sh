#!/usr/bin/env bash
# Run a command against an invisible virtual Wayland output, so nothing opens on the user's
# screen or grabs the cursor. KWin runs in its own D-Bus session, apart from the desktop.
# Usage: [OFFSCREEN_SIZE=1920x1080] tools/offscreen.sh <command...>   (WAYLAND_DISPLAY is set)
set -uo pipefail
SOCK="scarlet-offscreen-$$"
SIZE="${OFFSCREEN_SIZE:-2560x1440}"
export OFF_W="${SIZE%x*}" OFF_H="${SIZE#*x}"
dbus-run-session --config-file="$(dirname "$0")/dbus-isolated.conf" -- bash -c '
  sock="$1"; shift
  kwin_wayland --virtual --width "$OFF_W" --height "$OFF_H" --socket "$sock" >/dev/null 2>&1 &
  kw=$!
  for i in $(seq 100); do [ -S "$XDG_RUNTIME_DIR/$sock" ] && break; sleep 0.05; done
  WAYLAND_DISPLAY="$sock" DISPLAY= "$@" </dev/null
  rc=$?
  kill "$kw" 2>/dev/null; sleep 0.5; kill -9 "$kw" 2>/dev/null
  exit $rc
' _ "$SOCK" "$@"
rc=$?
# The desktop's document portal must survive our runs (Flatpak apps need it).
if ! grep -q ' /run/user/1000/doc ' /proc/self/mountinfo; then
  echo "offscreen.sh: WARNING /run/user/1000/doc is gone — run: systemctl --user restart xdg-document-portal.service" >&2
fi
exit $rc
