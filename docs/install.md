# Installing Scarlet Agent

Linux only. Everything installs for your user; nothing needs `sudo` except the system packages in step 1.
The commands below use dnf package names; on Debian or Ubuntu use the equivalents (for example
`gir1.2-webkit2-4.1`, `python3-gi`, `bubblewrap`).

## 1. System packages

    sudo dnf install python3 git curl bubblewrap ripgrep
    sudo dnf install python3-gobject webkitgtk6.0       # only for the PC window (`scarlet app`)
    sudo dnf install gh                                  # only for the GitHub tools

Python 3.12 or newer is required (`python3 --version`). The Scarlet server itself uses only the standard library.
The PC window runs on WebKitGTK **6.0** with GTK 4 (`desktop/scarlet-gtk4.py`) and falls back to WebKitGTK 4.1
with GTK 3 (`desktop/scarlet-desktop.py`) when 6.0 is missing. WebKit paces animations by the display's vblank; where
the graphics driver does not give that to applications (NVIDIA's), it falls back to 60 frames a second whatever the
monitor does. `scarlet app` then builds `desktop/vblank-shim.c` once with the system C compiler (no headers needed)
and loads it into the window only: it answers WebKit's vblank wait from the monitor's own mode, so a 260 Hz monitor
gets 260 frames. Measured on the reference machine: 260 fps, about 290 MB for the whole window.

## 2. Codex CLI

The agent and the workers run on the Codex app-server. Install the Codex CLI (see
<https://github.com/openai/codex>), for example:

    npm install -g @openai/codex        # Node through nvm or your package manager
    codex --version

Scarlet finds `codex` on your `PATH`, or at the path in `SCARLET_CODEX`. You do not need an OpenAI account: Scarlet
gives Codex its own home (`~/.local/share/scarlet/codex-home`) whose model provider is your local model.

## 3. A local model server

Scarlet talks to a model server through its engine manager (`bin/scarlet-engine`), which starts the server, watches
its log and puts a Codex proxy in front of it. The expected ports, all on 127.0.0.1:

| Port | What |
|---|---|
| 8085 | the model server itself (OpenAI-compatible `/v1`): Strata or `llama-server` |
| 8086 | the engine manager: `/v1` (the Codex proxy), `/` (the engine panel) |
| 8087 | the Scarlet server: the page, the API, the MCP backend |
| 8888 | SearXNG (started on the first search, stopped when idle) |

Pick one engine and say which in `~/.config/scarlet/engine.json` (step 5).

**llama.cpp.** Download a release build from <https://github.com/ggml-org/llama.cpp/releases> (CUDA build for NVIDIA)
or build it, and download a GGUF model with tool-calling support and a chat template (a Qwen-style model is what
Scarlet is tuned on). Note the path to `llama-server` and to the first shard of the `.gguf`, and, for pictures, the
model's `mmproj` file.

**Strata.** Install Strata, run `strata launch` once for your weights so it writes
a run config, and note: the `strata` binary, its data folder, the run config file, and (for pictures) its
`strata-vision` binary and the `mmproj`.

Any other OpenAI-compatible server on port 8085 also works for the chat; the engine panel and the Codex proxy are tuned
for the two above.

## 4. Scarlet

    git clone <this repository> ~/scarlet-agent
    cd ~/scarlet-agent
    deploy/install.sh

The script (idempotent, no sudo) links `scarlet` and `scarlet-engine` into `~/.local/bin`, adds an app menu entry
"Scarlet", starts the server at login (the model is never loaded at login), and registers the `scarlet` MCP server
with Claude Code and Codex when those commands exist. Make sure `~/.local/bin` is on your `PATH`.

### Python environments for the tools

The chat's tools run in two virtual environments made with [uv](https://docs.astral.sh/uv/):

    curl -LsSf https://astral.sh/uv/install.sh | sh
    uv venv ~/.local/share/scarlet/venvs/reader
    uv pip install --python ~/.local/share/scarlet/venvs/reader/bin/python trafilatura
    uv venv ~/.local/share/scarlet/venvs/sandbox
    uv pip install --python ~/.local/share/scarlet/venvs/sandbox/bin/python \
        numpy pandas matplotlib scipy sympy openpyxl pypdf python-docx

- `reader` reads web pages (trafilatura) and runs SearXNG for web search. Install SearXNG into it from its source
  (<https://github.com/searxng/searxng>, `uv pip install --no-build-isolation ...` after installing its
  requirements). Without it the web search tool reports that search is unavailable; everything else works.
- `sandbox` is what `run_python` uses, inside bubblewrap, without network access.
- Optional: [Lightpanda](https://github.com/lightpanda-io/browser) at `~/.local/opt/lightpanda/lightpanda` renders
  JavaScript pages for the reader.

## 5. Tell Scarlet where the model is

Create `~/.config/scarlet/engine.json` (all keys are documented in [configuration.md](configuration.md)). For
llama.cpp:

    {
     "engine": "llama",
     "ctx": 65536,
     "llama_server": "/home/you/llama.cpp/build/bin/llama-server",
     "gguf": "/home/you/models/my-model-00001-of-00002.gguf",
     "mmproj": "/home/you/models/mmproj-BF16.gguf",
     "alias": "qwen4-35b-a3b"
    }

For Strata:

    {
     "engine": "strata",
     "strata_bin": "/home/you/.local/opt/strata/terminal/bin/strata",
     "strata_data": "/home/you/.local/opt/strata/data",
     "strata_profile": "/home/you/.config/scarlet/strata-profile.json",
     "strata_vision": "/home/you/.local/share/strata/.../strata-vision",
     "mmproj": "/home/you/models/mmproj-BF16.gguf"
    }

`strata_profile` is the run config `strata launch` wrote; Scarlet copies it and sets the context size and the picture
reader from `engine.json`. Leave `strata_vision` and `mmproj` out to run without pictures.

## 6. Run it

    scarlet start        # the server
    scarlet load         # the model (the first load is slow)
    scarlet status
    scarlet app          # the PC window; or open http://127.0.0.1:8087 in a browser

The engine panel (speed, context, memory, settings) is at <http://127.0.0.1:8086/> while the model is loaded.
Logs: `scarlet logs`, and `~/.local/state/scarlet/`.

If the window opens blank or crashes, `scarlet app` retries on a software-rendering path and remembers it
(`safe_render` in `desktop.json`).

## 7. The phone (optional)

1. Install [Tailscale](https://tailscale.com/download) on the PC and the phone and sign in to the same tailnet. Enable
   HTTPS certificates for your tailnet (admin console, DNS page).
2. Start the server with `scarlet start`. It publishes itself with `tailscale serve` at
   `https://<pc-name>.<tailnet>.ts.net`; `scarlet status` prints the address. Only devices of your own tailnet (the
   owner of the computer) are accepted; everyone else is refused. Set `SCARLET_SERVE=0` to turn the publishing off.
3. Build and install the Android app (below), open it, and enter that address when it asks.

Without Tailscale you can use any address the phone can reach, for example `http://192.168.1.20:8087` after
exposing the port yourself; the server only trusts requests from this computer or through `tailscale serve`, so
use Tailscale unless you know what you are doing.

### Building the Android app

You need the Android SDK command-line tools with platform `android-36` and build-tools, plus JDK 17. No Gradle.

    export ANDROID_SDK=$HOME/Android/Sdk       # default
    export BUILD_TOOLS=37.0.0                   # a version you have installed
    export JAVA_HOME=/path/to/jdk-17
    android/build.sh                            # writes android/app.apk
    adb install -r android/app.apk              # or copy the file to the phone

The first build creates a debug signing key `android/debug.keystore` (ignored by git): keep it, updates must be
signed with the same key. On the first start the app asks for the server address and stores it on the phone; change
it later from the long-press menu of the app icon ("Server address") or the "Change address" link of the error
page. The app allows plain `http://` addresses as well as `https://`.

## 8. Updating, removing

Update: `git pull`, then `scarlet restart`. Remove: `scarlet stop`, delete the clone, `~/.local/bin/scarlet*`, the
two `scarlet.desktop` files in `~/.local/share/applications` and `~/.config/autostart`, and, if you want your chats
gone too, `~/.config/scarlet`, `~/.local/share/scarlet`, `~/.cache/scarlet`, `~/.local/state/scarlet`.

## Troubleshooting

- `scarlet load` fails at once: read `~/.local/state/scarlet/engine.log` and check the paths in `engine.json`.
- The model loads but the chat says it is unavailable: the engine panel at port 8086 shows the model state.
- Not enough memory: lower `ctx` (16384 to 262144), set `"draft": 0`, `"vision": false`, or use a smaller model;
  `SCARLET_ENGINE_MEM_MAX` (default `28G`) is the hard memory cap of the engine.
