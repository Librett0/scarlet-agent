# Scarlet Agent

Your own local AI, on your PC, on your phone and for other AIs, with one design: a chat with web search, files,
Python and memory; a coding agent (the Codex app-server underneath, pointed at your local model); and workers
that Claude Code or Codex hand coding tasks to, which you watch live. Everything runs on your machine; the model
is one you host yourself (Strata or llama.cpp).

![Chat](docs/img/chat.png)

## What it does, and how finished it is

| Part | What | Status |
|---|---|---|
| Chat | Streaming chat with tools: web search (SearXNG), page reading, Python in a sandbox, files you attach, long-term memory, shared folders, GitHub reading through `gh`; a plan the model keeps as a checklist, `/commands` and `@file` mentions with completion | works, used daily; plan and commands are new |
| Browser | A real browser the model drives itself: opens pages, reads them as an outline with numbered elements, clicks, types, scrolls, takes screenshots it can see. WebKitGTK started on the first call and closed after 5 idle minutes (~600 MB while open, nothing otherwise); in chats and for workers (MCP) | new |
| Agent | A Codex thread on the local model with approvals, plan, steering and goals; the lean Codex home (`engine/codex-home`) cuts the prompt from ~18k to ~2.5k tokens | works |
| Workers | Claude Code or Codex start coding tasks on the local model through the `scarlet` MCP server; each runs in its own git worktree, checks run after every turn, you watch and steer in the app | works |
| Review | An agent task's changes by file, comments on lines sent back to the agent, commit, branch, push and pull request (never to main, master, stage or release) | new |
| Terminal | Shells in the task's folder under the conversation (Ctrl+\`), tabs, a small built-in terminal emulator | new |
| Engine | A manager that loads and unloads the model, shows speed, context and memory, and fronts it with a Codex proxy; a Full and a Cowork memory profile (Cowork leaves the computer RAM to work beside the model) | works with Strata and llama.cpp; tuned on one NVIDIA 8 GB machine, other hardware is untested |
| PC window | The same page in a native WebKitGTK window (`scarlet app`) with its own title bar, a command palette (Ctrl+K), split chats, resizable zones, themes, accent colours, code colours and blur on or off | works on Linux; tested on KDE/Wayland only |
| Phone | The same page over Tailscale in a small Android WebView app | works; build it yourself, there are no store releases |
| Automations | Scheduled prompts and worker runs | works |
| Messengers | Read-only access to chats you import (Telegram Desktop and WhatsApp exports) and allow one by one; nothing is sent anywhere | works |
| OpenAI API | `/v1/chat/completions` on the local port for programs on this computer, with Scarlet's tools behind it | works |
| Voice, computer use, spaces | | planned, see [the roadmap](docs/2026-12-09-roadmap.md) |

It is a one-person project grown into something others may use: expect rough edges, Russian text in a few
panels, and defaults tuned for the author's hardware. Issues and pull requests are welcome.

## Screenshots

| | |
|---|---|
| ![A plan, the tools it used and the answer](docs/img/chat.png) | ![Python in the sandbox, a chart in the answer](docs/img/chart.png) |
| ![The review pane: comments on lines go back to the agent](docs/img/review.png) | ![Appearance: themes, accent, code colours, blur](docs/img/settings.png) |
| ![Ctrl+K: every chat, task and command](docs/img/palette.png) | ![The phone app](docs/img/phone.png) |

## Requirements

- Linux with Python 3.12 or newer (the server uses the standard library only).
- A local model server: Strata or [llama.cpp](https://github.com/ggml-org/llama.cpp)
  with a tool-calling model. The defaults assume a 35B mixture-of-experts model in 4-bit on a GPU with 8 GB and
  about 32 GB of RAM; smaller models work with a smaller context.
- [Codex CLI](https://github.com/openai/codex) for the agent and workers.
- Optional: WebKitGTK 6.0 (GTK 4; 4.1 with GTK 3 also works, at 60 fps) and PyGObject for the PC window, a C compiler
  for its 12 KB vblank shim, Tailscale for the phone, `uv` for the Python sandbox
  environment, `bubblewrap` for the sandbox, `gh` for GitHub tools.

## Quick start

    git clone <this repository> scarlet-agent && cd scarlet-agent
    deploy/install.sh                 # commands, menu entry, autostart, MCP for Claude Code and Codex
    $EDITOR ~/.config/scarlet/engine.json   # tell Scarlet where your model is (docs/configuration.md)
    scarlet start && scarlet load     # the server, then the model
    scarlet app                       # the PC window; or open http://127.0.0.1:8087

Details, step by step: [docs/install.md](docs/install.md). Every config file and key:
[docs/configuration.md](docs/configuration.md).

    scarlet start | stop | restart    the server (the model stays as it is)
    scarlet load | unload             the model
    scarlet app                       the PC window
    scarlet status | logs

## Layout

`scarlet/` server and harness (Python, standard library), `engine/` model manager and Codex proxy, `web/` the page
(PC and phone), `desktop/` the PC window, `android/` the phone app, `bin/` commands, `deploy/` install, `docs/`
design notes and roadmap, `dev/` developer scripts. Paths: `scarlet/paths.py`.

Run the tests: `SCARLET_OFFLINE=1 python3 -m unittest discover -s tests -q`.

## License

MIT, see [LICENSE](LICENSE). The files in `web/vendor/` are other projects' work under their own licenses (BSD,
MIT, Apache 2.0, SIL Open Font License); [web/vendor/THIRD-PARTY.md](web/vendor/THIRD-PARTY.md) lists each one.
