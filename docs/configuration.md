# Configuration

Scarlet keeps four kinds of files, each in its own place (`scarlet/paths.py`):

| Place | Default | Holds |
|---|---|---|
| config | `~/.config/scarlet` | what you change (this document) |
| data | `~/.local/share/scarlet` | chats, memory, uploads, the Python environments, the Codex home |
| cache | `~/.cache/scarlet` | sandbox boxes, workers and their worktrees, PIDs |
| state | `~/.local/state/scarlet` | logs |

## Files in `~/.config/scarlet`

### `engine.json`: the model and its server

Read by `engine/manager.py`. The engine panel (port 8086) and the app's settings write the settings keys back to this
file; the path keys are kept as they are. Change a "restart" key and the model reloads.

Settings:

| Key | Default | Meaning |
|---|---|---|
| `engine` | `strata` | `strata` or `llama` (restart) |
| `model` | `default` | a label for these weights, letters, digits, `.`, `_`, `-`; names the generated Strata run config (restart) |
| `ctx` | `262144` | context size: 16384, 32768, 65536, 131072 or 262144 (restart) |
| `vision` | `true` | load the picture reader; needs `mmproj` (restart) |
| `draft` | `2` | speculative decoding depth 0-3 (restart) |
| `ubatch` | `2048` | prompt batch 512, 1024 or 2048; lowered automatically when video memory is tight (restart) |
| `effort` | `codex` | thinking effort: `codex` (as Codex asks), `none`, `low`, `high`, `xhigh` |
| `temperature`, `top_p` | `null` | override sampling for every request (`null` keeps the model's own) |
| `max_output_tokens` | `0` | cap on one answer, 0 = no cap |
| `live_view` | `true` | show the model's thinking and progress as notes in the chat |
| `app_tools` | `false` | give the agent the Codex app's own 33 tools (about 11k tokens of prompt) |
| `computer_tools` | `false` | give the agent Codex's desktop-control tools |
| `mode` | `balanced` | work mode: `quick`, `balanced`, `max`, `overnight` |
| `keep_awake` | `true` | keep the computer from sleeping while a task runs |
| `remote` | `true` | publish the page in your tailnet through `tailscale serve` |

Paths and names (all optional; `~` is expanded; nothing is guessed except the binaries on `PATH`):

| Key | Used by | Meaning |
|---|---|---|
| `gguf` | llama | the model file (first shard of a split model) |
| `llama_server` | llama | `llama-server` binary (default: `llama-server` on `PATH`) |
| `llama_libs` | llama | list of library folders added to `LD_LIBRARY_PATH` (for example the CUDA runtime) |
| `mtp_gguf` | llama | a separate multi-token-prediction layer for speculative decoding |
| `mmproj` | both | the vision projector |
| `strata_bin` | strata | the `strata` binary (default: on `PATH`) |
| `strata_data` | strata | Strata's data folder for these weights, passed as `STRATA_DATA_DIR` |
| `strata_profile` | strata | the run config `strata launch` wrote; Scarlet copies it to `~/.local/state/scarlet/strata/run-<model>.json` and sets the context size, the log and the picture reader |
| `strata_vision` | strata | Strata's picture-reader binary |
| `alias` | llama | the model name the server announces (default `qwen4-35b-a3b`) |
| `display_name` | panel | the name shown in the panel (default: `alias`) |
| `profile` | strata | memory profile, `full` (default) or `cowork`; set in the app (Settings, Model, Memory) and applied at the next load. See below |
| `vocab` | chat | the tokenizer's `vocab.json` for the ban on stray Chinese characters (default: the first pack under `strata_data`) |
| `busy_hook` | workers | script of yours: `<script> game` exits 75 while the computer is busy (a game, a render); workers then wait instead of loading the model. Also `SCARLET_BUSY_HOOK` |

#### Memory profiles

`full` keeps the whole model resident in RAM. `cowork` is for working beside the model: Strata pins only the experts in
use (`STRATA_PIN_BY_NEED=1`, the rest is read from the SSD when needed), the context is 64k and its memory 4-bit,
and the picture reader is off.
Measured on the reference machine (Qwen4 35B-A3B IQ4_XS, 32 GB RAM, RTX 3070 8 GB; one 500-token answer without
thinking, after a warm-up):

| | full | cowork |
|---|---|---|
| model process resident | 21.8 GB | 19.7 GB |
| RAM left for the computer | 1.6 GB | 3.9 GB |
| generation | 64 tok/s | 66 tok/s |
| prompt reading | 92-103 tok/s | 99-113 tok/s |
| context | 256k | 64k |
| picture reader (screenshots, photos) | on, ~0.9 GB more | off |

The first rows were measured with the picture reader on in both; Cowork now also turns it off.

### `github.json`

`{"account": "<gh login>"}`. The `gh` account whose token the GitHub tools use, or `"off"`. Default `off`; pick an
account in the app's settings (the list comes from `gh auth status`). Tokens are never stored by Scarlet.

### `folders.json`

`{"folders": ["/home/you/projects/x", ...]}`. Folders the chat may search and read (read-only; files named like secrets,
`.env`, keys and `.ssh` are always refused). Changed from the app's settings.

### `settings.json`

`auto_load` (true): load the model when something needs it. `idle_unload_min` (20): unload after this many idle
minutes, 0 = never.

### `desktop.json`

The PC window's remembered state: `width`, `height`, `maximized`, `zoom`, `safe_render`.

### `schedules.json`

Automations (scheduled prompts and worker runs), written by the app. Rules: `every 30m`, `daily 09:00`,
`weekly mon,thu 18:30`, or an RFC 5545 subset.

### `agent-rules.md` (optional)

Your own rules for the coding agent and the workers, in Markdown: your build commands, your habits, what it must
never touch. The generic rules in `engine/codex-home/AGENTS.md` come first and this file is appended under the heading
"The user's own rules" each time the Codex home is written. Keep it short: every line is read by the model on every
task. `SCARLET_AGENT_RULES` points elsewhere.

### `strata-profile.json` (a name of your choice)

The run config written by `strata launch`; referenced by `strata_profile`.

## Environment variables

| Variable | Meaning |
|---|---|
| `SCARLET_CHART_FONTS` | a folder of TTF fonts the Python sandbox's charts can use (default `~/.local/share/fonts/scarlet`) |
| `SCARLET_CONFIG`, `SCARLET_DATA`, `SCARLET_CACHE`, `SCARLET_STATE` | move the four places |
| `SCARLET_CHATS`, `SCARLET_MEMORY`, `SCARLET_UPLOADS`, `SCARLET_SANDBOX`, `SCARLET_WORKERS`, `SCARLET_FOLDERS`, `SCARLET_GITHUB_CONF`, `SCARLET_ENGINE_CONF`, `SCARLET_SCHEDULES` | move one thing |
| `SCARLET_PORT` (8087), `SCARLET_ENGINE_URL` (`http://127.0.0.1:8086`), `SCARLET_MODEL_PORT` (8085) | ports and addresses |
| `SCARLET_SERVE` | `0` stops the server from publishing itself through `tailscale serve` |
| `SCARLET_CODEX` | path of the `codex` binary (default: on `PATH`) |
| `SCARLET_CODEX_HOME`, `CODEX_HOME` | the lean Codex home of the workers; the Codex home of the Agent tab (default `~/.codex-local`) |
| `SCARLET_AGENT_RULES`, `SCARLET_BUSY_HOOK`, `SCARLET_STRATA_DIR` | see above |
| `SCARLET_ENGINE_MEM_MAX` | hard memory cap of the engine (default `28G`) |
| `SCARLET_SAFE_RENDER`, `SCARLET_DEVTOOLS` | the PC window: software rendering, web inspector |
| `SCARLET_OFFLINE` | tests: nothing touches the network |
