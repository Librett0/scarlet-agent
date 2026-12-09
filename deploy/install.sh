#!/bin/sh
# Install Scarlet from this repository for the current user (idempotent; no sudo).
#   commands    ~/.local/bin/scarlet, scarlet-engine
#   desktop     app menu entry "Scarlet" (scarlet app), autostart of the server (not the model) at login
#   MCP         "scarlet" for Claude Code (user scope) and Codex, when those commands are installed
set -e
root="$(cd "$(dirname "$0")/.." && pwd)"
bin="$HOME/.local/bin"; apps="$HOME/.local/share/applications"; auto="$HOME/.config/autostart"
icons="$HOME/.local/share/icons/hicolor/256x256/apps"; scalable="$HOME/.local/share/icons/hicolor/scalable/apps"
mkdir -p "$bin" "$apps" "$auto" "$icons" "$scalable"
ln -sfn "$root/bin/scarlet" "$bin/scarlet"
ln -sfn "$root/bin/scarlet-engine" "$bin/scarlet-engine"
cp "$root/web/icon.png" "$icons/scarlet.png"
cp "$root/web/logo.svg" "$scalable/scarlet.svg"
cat > "$apps/scarlet.desktop" <<EOD
[Desktop Entry]
Type=Application
Name=Scarlet
Comment=Your own local AI: chat, coding agent and workers
Exec=$bin/scarlet app
Icon=scarlet
Terminal=false
Categories=Development;Utility;
StartupWMClass=scarlet
EOD
cat > "$auto/scarlet.desktop" <<EOD
[Desktop Entry]
Type=Application
Name=Scarlet server
Comment=Scarlet's server for the PC window, the phone and other AIs; the model itself stays unloaded until loaded
Exec=$bin/scarlet start
Icon=scarlet
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
EOD
# MCP for Claude Code (user scope)
if command -v claude >/dev/null; then
  claude mcp remove scarlet -s user >/dev/null 2>&1 || true
  claude mcp add scarlet -s user -- python3 "$root/scarlet/mcp_server.py" >/dev/null && echo "Claude Code: MCP scarlet added"
fi
# MCP for Codex
if command -v codex >/dev/null; then
  codex mcp remove scarlet >/dev/null 2>&1 || true
  codex mcp add scarlet -- python3 "$root/scarlet/mcp_server.py" >/dev/null 2>&1 && echo "Codex: MCP scarlet added" \
    || echo "Codex: could not add the MCP server; add it by hand (docs/install.md)"
fi
case ":$PATH:" in *":$bin:"*) ;; *) echo "note: $bin is not on your PATH; add it to use the scarlet command" ;; esac
echo "installed from $root"
