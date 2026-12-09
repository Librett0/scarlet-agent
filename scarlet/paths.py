"""paths.py - where Scarlet keeps everything. One place, so nothing else spells a path.

  code    this repository (scarlet/, engine/, web/)
  config  ~/.config/scarlet          settings the user changes (GitHub account, shared folders, engine settings)
  data    ~/.local/share/scarlet     chats, memory, uploads, the Python environments
  cache   ~/.cache/scarlet           sandbox boxes, workers and their worktrees, SearXNG's stamp
  state   ~/.local/state/scarlet     logs

Every one can be moved with an environment variable (tests use scratch folders): SCARLET_CONFIG, SCARLET_DATA,
SCARLET_CACHE, SCARLET_STATE, and the narrower SCARLET_CHATS, SCARLET_MEMORY, SCARLET_SANDBOX, SCARLET_WORKERS,
SCARLET_FOLDERS.
"""
import os

HOME = os.path.expanduser("~")
CODE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(CODE, "web")


def _env(name, default):
    return os.environ.get(name) or default


CONFIG = _env("SCARLET_CONFIG", f"{HOME}/.config/scarlet")
DATA = _env("SCARLET_DATA", f"{HOME}/.local/share/scarlet")
CACHE = _env("SCARLET_CACHE", f"{HOME}/.cache/scarlet")
STATE = _env("SCARLET_STATE", f"{HOME}/.local/state/scarlet")

CHATS = _env("SCARLET_CHATS", f"{DATA}/chats")
MEMORY = _env("SCARLET_MEMORY", f"{DATA}/memory")
UPLOADS = _env("SCARLET_UPLOADS", f"{DATA}/uploads")
VENV = f"{DATA}/venvs/reader"          # trafilatura, SearXNG
SANDBOX_VENV = f"{DATA}/venvs/sandbox"  # numpy, pandas, matplotlib, ... for run_python
SANDBOX = _env("SCARLET_SANDBOX", f"{CACHE}/sandbox")
WORKERS = _env("SCARLET_WORKERS", f"{CACHE}/workers")
SEARX_STAMP = f"{CACHE}/searx.last"
GITHUB_CONF = _env("SCARLET_GITHUB_CONF", f"{CONFIG}/github.json")
FOLDERS_CONF = _env("SCARLET_FOLDERS", f"{CONFIG}/folders.json")
ENGINE_CONF = _env("SCARLET_ENGINE_CONF", f"{CONFIG}/engine.json")
SEARXNG_SETTINGS = os.path.join(CODE, "searxng", "settings.yml")   # a template: @SECRET@ is filled in
SEARXNG_RUN = f"{CACHE}/searxng-settings.yml"                       # the copy SearXNG reads
SEARXNG_SECRET = f"{DATA}/searx.secret"
PIDS = f"{CACHE}/pids"
CODEX_HOME = _env("CODEX_HOME", f"{HOME}/.codex-local")   # the Codex engine's home (its config names the model server)


def codex_bin():
    """The Codex CLI: SCARLET_CODEX, else `codex` on PATH, else the copy the ChatGPT desktop app ships on Linux."""
    import shutil
    for found in (os.environ.get("SCARLET_CODEX"), shutil.which("codex"), "/usr/lib/chatgpt/resources/codex",
                  os.path.expanduser("~/.local/bin/codex")):
        if found and os.path.isfile(found) and os.access(found, os.X_OK):
            return found
    return "codex"
