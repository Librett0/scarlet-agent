# Publishing checklist (maintainers)

This project was developed privately first. Before it became public the tree and the history were audited for
anything personal. This page records what was found and what was done, and how to keep it clean.

## Findings

| Category | Where | What was done |
|---|---|---|
| Server address of one machine (a Tailscale host name) | `android/.../MainActivity.java`, a design note | The app asks for the address on first start (stored in SharedPreferences, changeable from the icon's long-press menu); the note was deleted |
| Absolute `/home/<user>` paths | `engine/strata/*.json`, `engine/manager.py` (model, MTP, Strata, vision paths) | Paths moved to `~/.config/scarlet/engine.json` (keys in `docs/configuration.md`); the machine-specific Strata run configs were removed from the tree (`strata_profile` names yours) |
| Names of the maintainer and of his accounts, employers and personal projects | `engine/codex-home/AGENTS.md`, `scarlet/workers.py`, `scarlet/mcp_server.py`, `scarlet/github_tools.py` (default account), `dev/offscreen.sh`, the web page's GitHub account sheet, the server's error text | Generic wording; the GitHub default is `off`; the maintainer's extra rules live in his own `~/.config/scarlet/agent-rules.md`, appended by `scarlet/codexhome.py` |
| A path to a personal build-lock script | `scarlet/workers.py`, `scarlet/server.py` | Replaced by an optional `busy_hook` in `engine.json` |
| A signing key | `android/debug.keystore` | Never tracked (ignored); `build.sh` creates a local one. The `android` store password in `build.sh` is the Android debug-key convention, not a secret |
| A SearXNG secret key | `searxng/settings.yml` | Now a `@SECRET@` placeholder; a random key is generated per machine into `~/.local/share/scarlet/searx.secret` |
| Path of one machine's Codex binary | `scarlet/mcp_server.py`, `dev/prompt_probe.py`, `scarlet/server.py` | `SCARLET_CODEX` or `codex` on `PATH` |
| Design notes and plans that name people and projects | `docs/history/` (three files), `deploy/migrate-from-qwen4.sh` | Removed from the tree |
| Notes with measurements of a model | `docs/qwen-as-agent.md`, the roadmap | Kept; personal references rewritten neutrally |
| E-mail addresses | git history only (author lines) | Not in files. The public repository starts from one new commit (`dev/export-public.sh`) |
| Tokens and passwords | none in files or history (the word `token` is LLM tokens; `secret` is test data) | nothing to do |
| Chats, memory, data | none tracked (data lives outside the repository) | nothing to do |

The old history also contains all of the above, so it must never be pushed.

## Before every publication

1. Put one forbidden string per line (names, accounts, host names, e-mail domains, paths) into the untracked file
   `~/.config/scarlet/private-words.txt`.
2. `dev/check-public.sh` fails when any of them appears in a tracked file or file name, and also on secret-like strings,
   foreign `/home/<user>/` paths and e-mail addresses.
3. Export a clean single-commit copy:

       dev/export-public.sh master /tmp/scarlet-public "Scarlet Agent contributors" noreply@example.com

   Review it, add the GitHub remote yourself and push. The script never pushes.
4. After the first publication, commit normally in the public repository (the private history stays private).
