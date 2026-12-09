#!/usr/bin/env python3
"""Scarlet: the server of the Scarlet Agent app (PC window, phone, other AIs), for the user's own local model.

Started by `codex-preset local` next to the app. It runs its own Codex engine
(`codex app-server`) with its own home (CODEX_HOME)
(CODEX_HOME=~/.codex-local), and serves one page, remote.html, that talks to it:
chats, sending and stopping, goals, approvals, work modes, the model's state.
Next to the agent chats it keeps plain chats with the same model (no tools, no
project): stored as JSON in ~/.local/share/scarlet/chats, streamed from the model server.

Who can open it:
  - this computer (http://127.0.0.1:8087);
  - your own devices in your tailnet, through `tailscale serve`, as
    https://<this computer>.<tailnet>.ts.net. Tailscale tells this server who is
    connecting; anyone but the owner of this computer is refused, and so is a request
    whose origin is another site.
The setting "remote" (Local model module: "Phone access") turns the tailnet side off.

Usage: server.py        SCARLET_PORT, CODEX_HOME, SCARLET_ENGINE_URL, SCARLET_SERVE=0 (paths: see paths.py)
"""
import base64
import datetime
import glob
import http.client
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402
import settings  # noqa: E402
import codexhome  # noqa: E402
import tools  # noqa: E402  (web search, pages, memory, chat search, Python, shared folders)
import browser  # noqa: E402  (the browser's live view)
import compose  # noqa: E402  (the plan tool, @file mentions, slash commands)
import gitops  # noqa: E402  (the review pane: diffs, line comments, commit, push, pull requests)
import terminal  # noqa: E402  (shells in a task's folder for the terminal panel)
import atexit  # noqa: E402
atexit.register(terminal.TERMINALS.close_all)   # shells end with the server
import sandbox  # noqa: E402  (the box Python and attached files run in)

HOME = os.path.expanduser("~")
HERE = paths.WEB   # the page and its vendored files
PORT = int(os.environ.get("SCARLET_PORT") or 8087)
CODEX_HOME = paths.CODEX_HOME
CODEX = paths.codex_bin()
MANAGER = os.environ.get("SCARLET_ENGINE_URL", "http://127.0.0.1:8086").rstrip("/")
SETTINGS_FILE = paths.ENGINE_CONF
SERVE = os.environ.get("SCARLET_SERVE", "1") != "0"   # tests run without touching Tailscale
UPLOADS = paths.UPLOADS
CHATS = paths.CHATS   # plain chats, one JSON file each (tests use their own)
MODEL_PORT = int(os.environ.get("SCARLET_MODEL_PORT") or 8085)   # the model server itself (Strata or llama-server)
HTTPS_PORT = "443"

# What the page may ask the engine for. Everything else is refused.
ALLOWED = {"thread/list", "thread/read", "thread/goal/get", "thread/goal/set", "thread/goal/clear", "thread/archive",
           "thread/name/set", "thread/compact/start", "model/list", "mcpServerStatus/list",
           # for the coding features (roadmap phase C): threads, sections, @file search, project files, review, skills
           "thread/fork", "thread/revert", "thread/delete", "thread/unarchive", "thread/metadata/update", "thread/turns/list",
           "thread/items/list", "threadSection/list", "threadSection/create", "threadSection/update", "threadSection/delete",
           "thread/section/move", "fuzzyFileSearch", "fs/readDirectory", "fs/readFile", "fs/getMetadata", "review/start",
           "skills/list", "hooks/list", "permissionProfile/list"}
# Notifications worth sending to the phone.
FORWARD = {"turn/started", "turn/completed", "item/started", "item/completed", "item/agentMessage/delta",
           "item/reasoning/summaryTextDelta", "item/reasoning/summaryPartAdded", "thread/status/changed",
           "thread/tokenUsage/updated", "thread/goal/updated", "thread/goal/cleared", "thread/name/updated",
           "thread/compacted", "thread/started", "error", "serverRequest/resolved"}
PERMISSIONS = {
    "ask": {"approvalPolicy": "on-request", "sandbox": "workspace-write"},
    "full": {"approvalPolicy": "never", "sandbox": "danger-full-access"},
}


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


# ---- the Codex engine --------------------------------------------------------------------
class Hub:
    """Events for every open page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients = set()

    def join(self):
        box = queue.Queue(maxsize=4000)
        with self.lock:
            self.clients.add(box)
        return box

    def leave(self, box):
        with self.lock:
            self.clients.discard(box)

    def send(self, event):
        data = json.dumps(event, ensure_ascii=False)
        with self.lock:
            for box in list(self.clients):
                try:
                    box.put_nowait(data)
                except queue.Full:
                    self.clients.discard(box)   # a page that stopped reading reconnects and reloads


HUB = Hub()


class Engine:
    """One `codex app-server` child, spoken to in JSON-RPC over its stdin and stdout."""

    def __init__(self, home=None, name="scarlet"):
        self.home = home or CODEX_HOME   # the Codex home (config, threads); workers get a lean one (codexhome.py)
        self.name = name
        self.lock = threading.Lock()
        self.starting = threading.Lock()
        self.process = None
        self.replies = {}
        self.waiting = {}
        self.number = 0
        self.requests = {}    # questions from the engine that wait for the user (approvals)
        self.loaded = set()   # chats this engine has open
        self.active = {}      # chat id -> id of the turn that is running here

    def start(self):
        with self.starting:
            if not self.alive():
                self.spawn()

    def spawn(self):
        if self.home != CODEX_HOME:
            codexhome.ensure(self.home)
        env = dict(os.environ, CODEX_HOME=self.home)
        self.process = subprocess.Popen([CODEX, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env, text=True, bufsize=1)
        self.requests.clear(); self.loaded.clear(); self.active.clear()
        threading.Thread(target=self.read, args=(self.process,), daemon=True).start()
        reply = self.call("initialize", {"clientInfo": {"name": self.name, "title": "Scarlet", "version": "1.0"},
                                         "capabilities": {"experimentalApi": True}}, started=True)
        self.write({"jsonrpc": "2.0", "method": "initialized"})
        log(f"{self.name} engine started" if reply and "result" in reply else f"{self.name} engine did not answer: {reply}")

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def write(self, message):
        with self.lock:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()

    def read(self, process):
        for line in process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "method" in message and "id" in message:        # the engine asks the user something
                self.requests[message["id"]] = message
                HUB.send({"kind": "request", "id": message["id"], "method": message["method"], "params": message.get("params")})
            elif "method" in message:
                self.note(message["method"], message.get("params") or {})
            elif message.get("id") in self.waiting:
                self.replies[message["id"]] = message
                self.waiting.pop(message["id"]).set()
        if process is self.process:
            log("engine stopped")
            HUB.send({"kind": "down"})

    def note(self, method, params):
        thread = params.get("threadId")
        if WORKERS is not None:
            try:
                WORKERS.note(method, params)
            except Exception as error:   # a worker's bookkeeping must never break the phone's events
                log(f"worker note failed: {error}")
        if method == "turn/started" and thread:
            self.active[thread] = (params.get("turn") or {}).get("id")
        elif method == "turn/completed" and thread:
            self.active.pop(thread, None)
        elif method == "serverRequest/resolved":
            self.requests.pop(params.get("requestId"), None)
        if method in FORWARD:
            if method in ("item/started", "item/completed") and isinstance(params.get("item"), dict):
                params = {**params, "item": slim_item(params["item"])}
            if method == "turn/completed" and isinstance(params.get("turn"), dict):
                params = {**params, "turn": {k: v for k, v in params["turn"].items() if k != "items"}}
            HUB.send({"kind": "note", "method": method, "params": params})

    def call(self, method, params=None, timeout=60, started=False):
        if not started and not self.alive():
            self.start()
        with self.lock:
            self.number += 1
            number = self.number
            done = self.waiting[number] = threading.Event()
        try:
            self.write({"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}})
        except (OSError, ValueError) as error:
            return {"error": {"message": f"the Codex engine is not running ({error})"}}
        if not done.wait(timeout):
            self.waiting.pop(number, None)
            return {"error": {"message": "the Codex engine did not answer in time"}}
        return self.replies.pop(number)

    def answer(self, number, result):
        if number not in self.requests:
            return False
        self.requests.pop(number, None)
        self.write({"jsonrpc": "2.0", "id": number, "result": result})
        HUB.send({"kind": "note", "method": "serverRequest/resolved", "params": {"requestId": number}})
        return True

    def stop(self):
        if self.alive():
            self.process.terminate()


ENGINE = Engine()
WORKERS = None   # workers.Workers, made once MODEL exists (below)


def slim_item(item):
    """Command output and patches can be megabytes; the phone gets the end of them."""
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    if kind == "commandExecution":
        out = item.get("aggregatedOutput") or ""
        if len(out) > 6000:
            item = {**item, "aggregatedOutput": "… " + out[-6000:]}
        item = {k: v for k, v in item.items() if k != "commandActions"}
    elif kind == "fileChange":
        changes = []
        for change in item.get("changes") or []:
            diff = change.get("diff") if isinstance(change, dict) else None
            changes.append({**change, "diff": diff[:6000] + "\n…" if isinstance(diff, str) and len(diff) > 6000 else diff} if isinstance(change, dict) else change)
        item = {**item, "changes": changes}
    elif kind in ("mcpToolCall", "dynamicToolCall", "functionCallOutput"):
        text = json.dumps(item, ensure_ascii=False)
        if len(text) > 8000:
            item = {k: v for k, v in item.items() if k not in ("result", "contentItems", "output")}
            item["truncated"] = True
    return item


def slim_thread(thread, turns=40):
    if not isinstance(thread, dict) or not isinstance(thread.get("turns"), list):
        return thread
    kept = thread["turns"][-turns:]
    return {**thread, "olderTurns": len(thread["turns"]) - len(kept),
            "turns": [{**t, "items": [slim_item(i) for i in t.get("items") or []]} for t in kept]}


# ---- this computer: settings, projects, Tailscale -----------------------------------------
def manager(path, data=None):
    request = urllib.request.Request(MANAGER + path, method="POST" if data is not None else "GET",
                                     data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Content-Type": "application/json", "X-Qwen4-Panel": "1"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def remote_enabled():
    try:
        with open(SETTINGS_FILE) as f:
            return bool(json.load(f).get("remote", True))
    except (OSError, ValueError):
        return True


def projects():
    """Folders the user has marked as trusted projects in Codex."""
    found = []
    try:
        with open(os.path.join(CODEX_HOME, "config.toml")) as f:
            for line in f:
                match = re.match(r'\[projects\."(.+)"\]\s*$', line)
                if match and os.path.isdir(match.group(1)):
                    found.append(match.group(1))
    except OSError:
        pass
    return found


def scratch_folder():
    """A chat without a project works in its own new folder, like in the desktop app."""
    path = os.path.join(HOME, "Documents", "Codex", datetime.date.today().isoformat(), "phone-" + time.strftime("%H%M%S"))
    os.makedirs(path, exist_ok=True)
    return path


class Tailnet:
    """Publishes the page inside the user's tailnet and knows who the owner is."""

    def __init__(self):
        self.owner = None      # login name of the user this computer belongs to
        self.url = None
        self.served = False

    def status(self):
        try:
            out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=8).stdout
            data = json.loads(out)
            me = data.get("Self") or {}
            user = (data.get("User") or {}).get(str(me.get("UserID"))) or {}
            name = (me.get("DNSName") or "").rstrip(".")
            return {"online": bool(me.get("Online")), "login": user.get("LoginName"), "name": name}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {"online": False, "login": None, "name": ""}

    def run(self):
        while True:
            want = SERVE and remote_enabled()
            info = self.status()
            self.owner = info["login"] or self.owner
            if want and info["online"] and info["name"] and not self.served:
                result = subprocess.run(["tailscale", "serve", "--bg", f"--https={HTTPS_PORT}", f"http://127.0.0.1:{PORT}"],
                                        capture_output=True, text=True, timeout=30)
                self.served = result.returncode == 0
                self.url = f"https://{info['name']}" if self.served else None
                log(f"tailnet address: {self.url}" if self.served else f"tailscale serve failed: {result.stderr.strip()[:200]}")
            elif not want and self.served:
                self.unserve()
            time.sleep(20)

    def unserve(self):
        if self.served:
            subprocess.run(["tailscale", "serve", f"--https={HTTPS_PORT}", "off"], capture_output=True, timeout=15)
            self.served, self.url = False, None
            log("tailnet address removed")


TAILNET = Tailnet()


# ---- the model itself: loaded and unloaded from the phone ----------------------------------
# The page starts with the computer; the model (~7 GB of video memory, ~24 GB of RAM) only when the user loads it,
# so the PC stays free for work. The model's manager (bin/scarlet-engine -> engine/manager.py, port 8086) owns it:
# stopping the manager stops the engine with it.
def _is_manager_cmd(cmdline):
    """A model manager's command line: Scarlet's engine/manager.py, or the old qwen4 one still running."""
    return b"engine/manager.py" in cmdline or b"qwen4/manager.py" in cmdline


class Model:
    PIDFILE = os.environ.get("SCARLET_ENGINE_PID") or f"{paths.PIDS}/engine.pid"   # shared with the scarlet CLI
    SERVER = os.environ.get("SCARLET_ENGINE") or os.path.join(paths.CODE, "bin", "scarlet-engine")   # tests use a stand-in

    RAM_GIB = 18          # below this much available memory the model is not loaded on its own

    def __init__(self):
        self.lock = threading.Lock()
        self.asked = 0.0      # when a load was asked for: the manager needs a moment to listen
        self.leaving = 0.0    # when an unload was asked for
        self.used = time.time()   # the last time something used the model (idle unloading counts from here)

    def touch(self):
        self.used = time.time()

    @staticmethod
    def busy():
        """Why the model must not load on its own now ("" = it may): a game runs, or memory is short."""
        hold = workers.HOLD   # the user's own "is the computer busy" script (engine.json busy_hook), if any
        if hold and os.path.exists(hold):
            try:
                if subprocess.run([hold, "game"], capture_output=True, timeout=20).returncode == 75:
                    return "a game is running; the model is not loaded while you play"
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            with open("/proc/meminfo") as f:
                avail = int(re.search(r"MemAvailable:\s+(\d+)", f.read()).group(1)) / 1024 / 1024
        except (OSError, AttributeError, ValueError):
            return ""
        return f"only {avail:.1f} GiB of memory is free; the model needs about {Model.RAM_GIB}" if avail < Model.RAM_GIB else ""

    def ensure(self, wait=300):
        """Make the model ready for a request: "" when it is, else why not (unloaded and not allowed to load,
        busy, or it did not get ready in time). Loads it when the settings allow."""
        self.touch()
        state = self.state()
        if state == "off":
            if not settings.get()["auto_load"]:
                return UNLOADED
            reason = self.busy()
            if reason:
                return "The model is unloaded and was not loaded: " + reason + "."
            self.load()
        deadline = time.time() + wait
        while time.time() < deadline:
            if self.state() == "ready":
                self.touch()
                return ""
            time.sleep(2)
        return "The model did not get ready in time."

    def idle_watch(self, at_work):
        """Unloads the model after the idle time in the settings. at_work() says whether anything still uses it."""
        while True:
            time.sleep(60)
            limit = settings.get()["idle_unload_min"]
            if not limit or self.state() != "ready":
                continue
            try:
                phase = ((manager("/qwen4/api/state") or {}).get("activity") or {}).get("phase")
            except (OSError, ValueError):
                phase = None
            if (phase and phase != "idle") or at_work():
                self.touch()
                continue
            if time.time() - self.used > limit * 60:
                log(f"the model was idle for {limit} minutes: unloading it")
                self.unload()

    @staticmethod
    def is_manager(pid):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return _is_manager_cmd(f.read())
        except OSError:
            return False

    def pid(self):
        """The manager's process: from the pid file, else whoever listens on its port (another launcher started it)."""
        try:
            with open(self.PIDFILE) as f:
                pid = int(f.read().strip())
            if self.is_manager(pid):
                return pid
        except (OSError, ValueError):
            pass
        port = urllib.parse.urlsplit(MANAGER).port or 8086
        try:
            out = subprocess.run(["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        for pid in re.findall(r"pid=(\d+)", out):
            if self.is_manager(int(pid)):
                return int(pid)
        return None

    def state(self):
        """"off", "loading", "ready" or "unloading"."""
        if self.leaving:
            return "unloading"
        try:
            model = manager("/qwen4/api/state").get("model") or {}
        except (OSError, ValueError):
            model = None
        if model is None:
            return "loading" if time.time() - self.asked < 60 and self.pid() else "off"
        return "ready" if model.get("state") == "ready" else "loading"

    def load(self):
        with self.lock:
            if self.state() != "off":
                return {"ok": True, "state": self.state()}
            logs = paths.STATE
            os.makedirs(logs, exist_ok=True)
            os.makedirs(os.path.dirname(self.PIDFILE), exist_ok=True)
            with open(f"{logs}/engine.log", "w") as out:
                proc = subprocess.Popen([self.SERVER], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                        start_new_session=True, close_fds=True)
            threading.Thread(target=proc.wait, daemon=True).start()   # reaped when it ends
            with open(self.PIDFILE, "w") as f:
                f.write(str(proc.pid))
            self.asked = time.time()
            log(f"the model is loading (pid {proc.pid}), asked from the page")
            return {"ok": True, "state": "loading"}

    def unload(self):
        with self.lock:
            pid = self.pid()
            if not pid:
                return {"ok": True, "state": "off"}
            for stop in list(STOPS.values()):   # answers being written end now and are saved as they are
                stop.set()
            os.kill(pid, signal.SIGTERM)
            self.leaving, self.asked = time.time(), 0.0
            log(f"the model is unloading (pid {pid}), asked from the page")

            def gone():
                for _ in range(40):
                    if not self.is_manager(pid):
                        break
                    time.sleep(0.5)
                else:
                    os.kill(pid, signal.SIGKILL)
                try:
                    os.remove(self.PIDFILE)
                except OSError:
                    pass
                self.leaving = 0.0
            threading.Thread(target=gone, daemon=True).start()
            return {"ok": True, "state": "unloading"}


MODEL = Model()
import workers  # noqa: E402  (the local model as a coding sub-agent for Claude Code and Codex)
# Workers run on a Codex engine of their own, with the lean home made for the local model (~2.5k tokens of prompt
# instead of ~18.5k): started on the first worker, not with the server.
WORKER_ENGINE = Engine(codexhome.HOME, "scarlet-workers")
WORKERS = workers.Workers(WORKER_ENGINE, MODEL, log)
UNLOADED = "The model is unloaded. Load it first: tap the button next to the message field, or the gear."


# ---- plain chats ---------------------------------------------------------------------------
CHAT_ID = re.compile(r"^[0-9a-f]{16}$")
STOPS = {}   # chat id -> threading.Event of the answer being written
LIVE = {}    # chat id -> {"events": [...], "cv": Condition, "done": bool}: an answer being written, so that a phone
             # that lost the stream (the app went to the background) can pick it up again from the start


def chat_path(chat_id):
    return os.path.join(CHATS, chat_id + ".json") if isinstance(chat_id, str) and CHAT_ID.match(chat_id) else None


def chat_load(chat_id):
    path = chat_path(chat_id)
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


def chat_save(chat):
    os.makedirs(CHATS, exist_ok=True)
    path = chat_path(chat["id"])
    with open(path + ".tmp", "w") as f:
        json.dump(chat, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def chat_list():
    found = []
    try:
        names = os.listdir(CHATS)
    except OSError:
        return found
    for name in names:
        if name.endswith(".json"):
            chat = chat_load(name[:-5])
            if chat:
                last = (chat.get("messages") or [{}])[-1]
                found.append({"id": chat["id"], "title": chat.get("title") or "Chat", "updated": chat.get("updated", 0),
                              "preview": plain_text(str(last.get("content") or ""))[:120]})
    return sorted(found, key=lambda c: -c["updated"])


def plain_text(markdown):
    """A one-line preview of a Markdown answer: no table pipes, markers or code fences."""
    text = re.sub(r"```.*?(```|$)", " ", markdown, flags=re.S)
    text = re.sub(r"^\s*\|?\s*:?-{2,}.*$", " ", text, flags=re.M)          # table rules
    text = re.sub(r"[|#>*_`~]+", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def upload_path(path):
    """An upload by its file name, wherever an older chat recorded it (uploads moved to ~/.local/share/scarlet)."""
    if not isinstance(path, str):
        return None
    here = os.path.join(UPLOADS, os.path.basename(path))
    return here if os.path.exists(here) else None


def image_url(path):
    kind = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(os.path.splitext(path)[1], "image/png")
    with open(path, "rb") as f:
        return f"data:{kind};base64," + base64.b64encode(f.read()).decode()


FILE_TEXT = 40000   # characters of one attached file the model reads in the chat; the whole file is in its sandbox


def browser_live():
    """Live browsers (this server's and the workers' MCP ones): their state files; asking marks them as watched, so
    they start sending frames and slow the cursor down to be seen."""
    os.makedirs(browser.LIVE, exist_ok=True)
    with open(browser.WATCHED, "a"):
        os.utime(browser.WATCHED)
    out = []
    for name in os.listdir(browser.LIVE):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(browser.LIVE, name)) as f:
                state = json.load(f)
            os.kill(int(state["pid"]), 0)
        except ProcessLookupError:   # its process is gone: so are its files
            for ext in (".json", ".jpg"):
                try:
                    os.remove(os.path.join(browser.LIVE, name[:-5] + ext))
                except OSError:
                    pass
            continue
        except (OSError, ValueError, KeyError):
            continue
        if state.get("open") or time.time() - state.get("time", 0) < 30:
            out.append(state)
    return sorted(out, key=lambda x: -x.get("time", 0))


def engine_profile():
    try:
        with open(paths.ENGINE_CONF) as f:
            return json.load(f).get("profile") or "full"
    except (OSError, ValueError, AttributeError):
        return "full"


def set_engine_profile(profile):
    """Writes the profile into engine.json (keeping every other key); it applies at the next load. Full gives back
    the long context Cowork cut to 64k."""
    try:
        with open(paths.ENGINE_CONF) as f:
            conf = json.load(f)
    except (OSError, ValueError):
        conf = {}
    if profile == "full" and conf.get("profile") == "cowork" and conf.get("ctx", 65536) <= 65536:
        conf["ctx"] = 262144
    conf["profile"] = profile
    os.makedirs(os.path.dirname(paths.ENGINE_CONF), exist_ok=True)
    with open(paths.ENGINE_CONF + ".tmp", "w") as f:
        json.dump(conf, f, indent=2)
    os.replace(paths.ENGINE_CONF + ".tmp", paths.ENGINE_CONF)


def term_op(data):
    op = data.get("op")
    try:
        if op == "open":
            cwd = os.path.realpath(os.path.expanduser(str(data.get("cwd") or HOME)))
            if cwd != HOME and not cwd.startswith(HOME + os.sep):
                return {"error": "not a folder in your home"}
            terminal.TERMINALS.reap()
            return {"id": terminal.TERMINALS.open(cwd, int(data.get("cols") or 100), int(data.get("rows") or 30))}
        if op == "write":
            terminal.TERMINALS.write(str(data.get("id")), str(data.get("data") or "")[:65536])
            return {"ok": True}
        if op == "resize":
            terminal.TERMINALS.resize(str(data.get("id")), int(data.get("cols") or 100), int(data.get("rows") or 30))
            return {"ok": True}
        if op == "close":
            terminal.TERMINALS.close(str(data.get("id")))
            return {"ok": True}
        if op == "list":
            return {"terminals": terminal.TERMINALS.list()}
    except KeyError:
        return {"error": "no such terminal", "gone": True}
    except (ValueError, TypeError, OSError) as error:
        return {"error": str(error)[:300]}
    return {"error": f"unknown action {op}"}


def git_op(data):
    """One review-pane action on a task's folder (inside the home folder only); errors come back as {"error"}."""
    cwd = os.path.realpath(os.path.expanduser(str(data.get("cwd") or "")))
    if not cwd.startswith(HOME + os.sep) or not os.path.isdir(cwd):
        return {"error": "not a folder in your home"}
    op = data.get("op")
    try:
        if op == "status":
            return {"status": gitops.status(cwd), "root": gitops.root(cwd), "comments": gitops.comments(cwd)}
        if op == "diff":
            return {"files": gitops.diff(cwd, data.get("path") or None)}
        if op == "comment":
            return {"comment": gitops.add_comment(cwd, str(data["path"]), int(data["line"]), str(data["text"])[:4000], data.get("side") or "new")}
        if op == "resolve":
            return {"ok": gitops.resolve_comment(cwd, str(data.get("id")))}
        if op == "prompt":
            return {"prompt": gitops.review_prompt(cwd)}
        if op == "commit":
            return {"commit": gitops.commit(cwd, str(data.get("message") or ""), data.get("paths") or None)}
        if op == "branch":
            return {"branch": gitops.branch(cwd, str(data.get("name") or ""))}
        if op == "push":
            return {"out": gitops.push(cwd)}
        if op == "pr":
            account = tools.github_tools.account()
            return {"url": gitops.pull_request(cwd, str(data.get("title") or ""), str(data.get("body") or ""),
                                               data.get("base") or None, None if account == "off" else account)}
    except gitops.GitError as error:
        return {"error": str(error)[:600]}
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        return {"error": f"{type(error).__name__}: {error}"[:300]}
    return {"error": f"unknown action {op}"}


def folder_offer():
    """Folders the settings offer to share: the home folder's own, and the folders inside the ones already shared
    (projects usually live one level down)."""
    found = []
    for base in [HOME] + tools.folders():
        try:
            for name in sorted(os.listdir(base), key=str.lower):
                p = os.path.join(base, name)
                if not name.startswith(".") and os.path.isdir(p):
                    found.append(p)
        except OSError:
            pass
    return found


def files_text(files, chat_id):
    """Attached files as the model reads them: their text (made in the sandbox), cut if long."""
    parts = []
    for f in files:
        path, name = upload_path(f.get("path")), f.get("name") or os.path.basename(str(f.get("path")))
        if not path:
            continue
        sandbox.attach(path, chat_id)
        got = sandbox.extract(path, chat_id)
        where = f"in/{os.path.basename(path)}"
        if got.get("error"):
            parts.append(f"\n\n[Attached file {name}: its text could not be read ({got['error']}); the file is at {where} for run_python]")
            continue
        text = got.get("text") or ""
        size = f", {got['pages']} pages" if got.get("pages") else (f", {got['rows']} rows" if got.get("rows") is not None else "")
        cut = f"\n[… cut: {len(text) - FILE_TEXT} more characters; the whole file is at {where} for run_python]" if len(text) > FILE_TEXT else ""
        parts.append(f"\n\n[Attached file {name}{size}; also at {where} for run_python]\n{text[:FILE_TEXT]}{cut}")
    return "".join(parts)


def model_messages(chat):
    """The chat as the model reads it: earlier thinking is left out, pictures go as data URLs."""
    out = [{"role": "system", "content": system_text()}]
    for m in chat["messages"]:
        if m["role"] == "user" and m.get("command"):
            command, rest = compose.slash(m.get("content") or "")
            if command:
                m = {**m, "content": command["prompt"] + ("\n\n" + rest if rest else "")}
        if m["role"] == "user" and m.get("mentions"):
            try:
                m = {**m, "content": (m.get("content") or "") + compose.mention_text([p for p in m["mentions"] if os.path.isfile(p)])}
            except OSError:
                pass
        if m["role"] == "user" and m.get("files"):
            m = {**m, "content": (m.get("content") or "") + files_text(m["files"], chat["id"])}
        if m["role"] == "user" and m.get("images"):
            parts = [{"type": "text", "text": m.get("content") or ""}]
            for p in m["images"]:
                try:
                    parts.append({"type": "image_url", "image_url": {"url": image_url(upload_path(p) or p)}})
                except OSError:
                    pass
            out.append({"role": "user", "content": parts})
        elif m.get("content"):
            out.append({"role": m["role"], "content": m["content"]})
    return out


EFFORTS = {"off", "low", "high", "xhigh"}
# Nothing about who the model is or how to behave: only what it cannot know (the date). Qwen's habit of slipping
# Chinese characters into Russian is stopped at the source instead: those tokens are banned (cjk_bias).
SYSTEM = "Today is {date}. Write without emoji or decorative symbols, in headings too."
def _vocab():
    """The model's tokenizer vocabulary, for the CJK ban: engine.json "vocab", else the first pack under "strata_data"."""
    try:
        with open(paths.ENGINE_CONF) as f:
            conf = json.load(f)
    except (OSError, ValueError):
        return ""
    if conf.get("vocab"):
        return os.path.expanduser(conf["vocab"])
    found = sorted(glob.glob(os.path.join(os.path.expanduser(conf.get("strata_data") or "/nonexistent"), "packs", "*", "tokenizer", "vocab.json")))
    return found[0] if found else ""


VOCAB = _vocab()


def _alias():
    try:
        with open(paths.ENGINE_CONF) as f:
            return json.load(f).get("alias") or "local"
    except (OSError, ValueError):
        return "local"


MODEL_ALIAS = _alias()   # the name the model server answers to (engine.json "alias")
CJK_CACHE = f"{paths.CACHE}/cjk-ban.json"
_cjk = {}


def is_cjk(ch):
    o = ord(ch)
    return 0x2E80 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFF60 or 0x20000 <= o <= 0x2FFFF


def cjk_bias():
    """logit_bias that excludes every token with Chinese, Japanese or Korean text (66.5k of Qwen4's 248k; measured:
    no speed cost, the stray characters gone). Built once from the tokenizer, kept in ~/.cache/scarlet."""
    if "bias" in _cjk:
        return _cjk["bias"]
    ids = None
    try:
        with open(CJK_CACHE) as f:
            ids = json.load(f)
    except (OSError, ValueError):
        try:
            with open(VOCAB) as f:
                vocab = json.load(f)
            bs = list(range(33, 127)) + list(range(161, 173)) + list(range(174, 256))
            cs, n = bs[:], 0
            for b in range(256):
                if b not in bs:
                    bs.append(b)
                    cs.append(256 + n)
                    n += 1
            u2b = {chr(c): b for b, c in zip(bs, cs)}   # GPT-2 byte-level BPE: token text -> bytes
            ids = []
            for token, number in vocab.items():
                try:
                    raw = bytes(u2b[c] for c in token)
                except KeyError:
                    continue
                if any(0xE3 <= x <= 0xED for x in raw) or any(is_cjk(c) for c in raw.decode("utf-8", "ignore")):
                    ids.append(number)
            os.makedirs(os.path.dirname(CJK_CACHE), exist_ok=True)
            with open(CJK_CACHE, "w") as f:
                json.dump(ids, f)
        except (OSError, ValueError):
            ids = []
    _cjk["bias"] = {str(i): -100 for i in ids}
    return _cjk["bias"]


def wants_cjk(messages):
    """The user writes Chinese, Japanese or Korean themselves: then nothing is banned."""
    for m in messages:
        if m.get("role") == "user":
            content = m.get("content")
            text = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content or [] if isinstance(p, dict))
            if any(is_cjk(c) for c in text):
                return True
    return False
# What the tools cannot say for themselves: how to make a widget, and that remembering is the model's own job.
WIDGETS = ("To show something interactive (a chart, a calculator, a sortable table, a timer, a small app), write a "
           "fenced code block with the language `widget` holding plain HTML and JS; it is shown live in the chat. The "
           "page already styles h1-h3, p, label, input (range too), select, button (.on = selected), table and the "
           "classes card, row, grid, big, muted, accent, and Chart.js is loaded with matching colours: add only the CSS "
           "you really need. No emoji, no gradients or glow, one accent colour (var(--accent)) for the key figure, "
           "sentence-case short labels in the user's language. Write it straight away, it needs no searching. "
           "Save lasting facts about the user with memory_save without being asked.")
MAX_ROUNDS = 10
LAST_CALL = ("(You have used all your tool calls for this answer. Answer the user now from what you found; "
             "say plainly what you could not find.)")


def system_text():
    parts = [SYSTEM.format(date=datetime.date.today().isoformat()), WIDGETS]
    login = tools.github_tools.account()
    if login != "off":
        parts.append(f"GitHub: the github_* tools read real repositories, files, issues and PRs as the user's account "
                     f"{login} (private ones too). For code and repos prefer them over web search.")
    memory = tools.memory_index()
    if memory:
        parts.append(memory)
    return "\n\n".join(parts)


class Gate:
    """One model, one request at a time: the phone goes first, Claude Code / Codex (the scarlet MCP) wait."""
    PHONE, AGENT = 0, 1

    def __init__(self):
        self.cv = threading.Condition()
        self.busy = False
        self.waiting = [0, 0]

    def enter(self, who):
        with self.cv:
            self.waiting[who] += 1
            while self.busy or (who == self.AGENT and self.waiting[self.PHONE]):
                self.cv.wait()
            self.waiting[who] -= 1
            self.busy = True

    def leave(self):
        with self.cv:
            self.busy = False
            self.cv.notify_all()


GATE = Gate()


def tool_label(name, args):
    """What a step says in the chat."""
    a = args if isinstance(args, dict) else {}
    host = urllib.parse.urlsplit(str(a.get("url", ""))).hostname or a.get("url", "")
    return {"web_search": f"Searched “{a.get('query', '')}”", "read_page": f"Read {host}",
            "memory_save": f"Remembered: {a.get('title', '')}", "memory_search": f"Looked in memory: {a.get('query', '')}",
            "memory_forget": f"Forgot: {a.get('title', '')}", "chat_search": f"Searched old chats: {a.get('query', '')}",
            "github_repos": f"Listed repositories{' of ' + a['owner'] if a.get('owner') else ''}",
            "github_repo": f"Opened {a.get('repo', '')}", "github_tree": f"Listed {a.get('repo', '')}/{a.get('path', '')}".rstrip("/"),
            "github_file": f"Read {a.get('repo', '')}/{a.get('path', '')}", "github_issue": f"Read #{a.get('number', '')} in {a.get('repo', '')}",
            "github_list": f"Listed {a.get('what', 'issues')} in {a.get('repo', '')}", "github_search": f"Searched GitHub “{a.get('query', '')}”",
            "run_python": "Ran Python", "files_search": f"Searched files “{a.get('query', '')}”",
            "file_read": f"Read {os.path.basename(str(a.get('path', '')))}", "update_plan": "Updated the plan",
            "browser_open": f"Opened {host}", "browser_snapshot": "Looked at the page", "browser_click": "Clicked",
            "browser_type": "Typed", "browser_select": "Picked an option", "browser_scroll": "Scrolled", "browser_back": "Went back",
            "browser_read": "Read the page", "browser_screenshot": "Took a screenshot", "browser_close": "Closed the browser",
            }.get(name, name)


def answer_loop(messages, effort, stop, emit, who=Gate.PHONE, use_tools=True, answer=None, box="scratch"):
    """The model answers, calling tools as it needs (at most MAX_ROUNDS). emit(event) gets "think", "text",
    "tool" and "tool_done" events; the finished answer (content, thinking, steps, stats) is returned."""
    if answer is None:   # the caller may pass its own, so that a broken connection still keeps what was written
        answer = {"role": "assistant", "content": "", "thinking": "", "time": time.time(), "effort": effort}
    answer.setdefault("steps", [])
    began, timings = time.time(), {}
    GATE.enter(who)
    try:
        for round_no in range(MAX_ROUNDS + 1):
            last = round_no == MAX_ROUNDS
            if last:   # out of tool rounds: one more pass without tools, so that there is always an answer
                messages.append({"role": "user", "content": LAST_CALL})
            calls, said = [], ""
            for kind, piece in model_stream(messages, effort, stop, tools.schemas() if use_tools and not last else None,
                                            None if wants_cjk(messages) else cjk_bias()):
                if kind == "think":
                    answer["thinking"] += piece
                    emit({"think": piece})
                elif kind == "text":
                    answer["content"] += piece
                    said += piece
                    emit({"text": piece})
                elif kind == "tools":
                    calls = piece
                elif kind == "done":
                    timings = piece or {}
            if stop.is_set() or not calls:
                break
            messages.append({"role": "assistant", "content": said, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]})
            for c in calls:
                try:
                    args = json.loads(c["arguments"] or "{}")
                except ValueError:
                    args = None
                step = {"id": c["id"], "name": c["name"], "label": tool_label(c["name"], args), "args": args}
                emit({"tool": step})
                result = tools.run(c["name"], args, box=box) if args is not None else "error: bad arguments (not JSON)"
                step.update(result=result[:4000], ok=not result.startswith("error:"))
                if tools.last_files():
                    step["files"] = tools.last_files()
                answer["steps"].append(step)
                emit({"tool_done": {"id": c["id"], "result": step["result"], "ok": step["ok"], "files": step.get("files")}})
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            # a screenshot is text for the tool message; the model (it has vision) sees the picture in the next turn
            shots = [f for st in answer["steps"][-len(calls):] for f in st.get("files") or [] if f.get("image") and f.get("path")]
            for f in shots[-1:]:
                try:
                    messages.append({"role": "user", "content": [{"type": "text", "text": "The browser screenshot you took:"},
                                                                 {"type": "image_url", "image_url": {"url": image_url(f["path"])}}]})
                except OSError:
                    pass
            if answer["content"] and not answer["content"].endswith("\n"):
                answer["content"] += "\n\n"   # text written before a tool call stays above what follows
    finally:
        GATE.leave()
    answer["stats"] = {"seconds": round(time.time() - began, 1), "tokens": timings.get("predicted_n"),
                       "tps": round(timings.get("predicted_per_second") or 0, 1), "read": timings.get("prompt_n"),
                       # the whole conversation as the model holds it now: what the composer shows as context
                       "ctx": (timings.get("cache_n") or 0) + (timings.get("prompt_n") or 0) + (timings.get("predicted_n") or 0)}
    if stop.is_set():
        answer["stopped"] = True
    return answer


CHAT_THINKING_BUDGET = {"low": 3072, "high": 12288, "xhigh": 32768}


def model_stream(messages, effort, stop, tool_schemas=None, bias=None):
    """Yields ("think"|"text", piece) from the model server, ("tools", [{id, name, arguments}]) when it calls
    tools, then ("done", timings)."""
    body = {"model": MODEL_ALIAS, "messages": messages, "stream": True, "stream_options": {"include_usage": True}}
    if tool_schemas:
        body["tools"] = tool_schemas
    if bias:
        body["logit_bias"] = bias
    # Sampling chosen by measurement (~/.cache/qwen4-proxy-test/mix, Russian answers over English tool results):
    # min_p 0.1 cuts the stray English words by a third with thinking on; with thinking off, Strata's default
    # presence penalty 1.5 pushed the model into English synonyms (11.4 vs 4.1 per 1,000 words), so it is 0.
    if effort in CHAT_THINKING_BUDGET:   # thinking closes at the budget, then the answer (Strata)
        body["reasoning_budget_tokens"] = CHAT_THINKING_BUDGET[effort]
    if effort == "off":
        body["chat_template_kwargs"] = {"enable_thinking": False}
        body.update(temperature=0.7, top_p=0.8, top_k=20, min_p=0.1, presence_penalty=0.0)
    else:
        body["reasoning_effort"] = effort
        body["chat_template_kwargs"] = {"reasoning_effort": effort}
        body.update(temperature=1.0, top_p=0.95, top_k=20, min_p=0.1)
    conn = http.client.HTTPConnection("127.0.0.1", MODEL_PORT, timeout=900)
    try:
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise OSError(f"the model answered {response.status}: {response.read()[:300].decode(errors='replace')}")
        timings, calls = {}, {}
        for raw in response:
            if stop.is_set():
                break
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except ValueError:
                continue
            if isinstance(event.get("timings"), dict):
                timings = event["timings"]
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("reasoning_content"):
                    yield "think", delta["reasoning_content"]
                if delta.get("content"):
                    yield "text", delta["content"]
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or ""
                    slot["arguments"] += fn.get("arguments") or ""
        if calls and not stop.is_set():
            yield "tools", [dict(c, id=c["id"] or f"call_{i}") for i, c in sorted(calls.items())]
        yield "done", timings
    finally:
        conn.close()


# ---- the web side ------------------------------------------------------------------------
SCHEDULES = None   # schedule.Schedules, when the scheduler is installed (main)


def start_scheduled(item):
    """What a schedule does when it is due: a chat with its prompt, or a task for a worker in its folder."""
    if item.get("kind") == "worker":
        got = WORKERS.handle({"op": "start", "task": item["prompt"], "cwd": item.get("cwd") or "", "thinking": "low",
                              "from": "Scheduled: " + item.get("title", "")})
        return ("error: " + got["error"]) if got.get("error") else "worker " + got["id"]
    chat_id, error = headless_chat(item["prompt"], "Scheduled: " + item.get("title", ""))
    return ("error: " + error) if error else "chat " + chat_id


def headless_chat(prompt, title, effort="low"):
    """A chat run with nobody watching (a scheduled task): saved like any chat, the answer appears in the list."""
    why = MODEL.ensure()
    chat = {"id": os.urandom(8).hex(), "title": title[:70] or prompt.splitlines()[0][:70], "created": time.time(),
            "messages": [{"role": "user", "content": prompt, "images": [], "files": [], "time": time.time()}], "scheduled": True}
    answer = {"role": "assistant", "content": "", "thinking": "", "time": time.time(), "effort": effort}
    if why:
        answer["error"] = why
    else:
        try:
            answer_loop(model_messages(chat), effort, threading.Event(), lambda event: None, who=Gate.AGENT, answer=answer, box=chat["id"])
        except (OSError, http.client.HTTPException) as error:
            answer["error"] = str(error)[:300]
    chat["messages"].append(answer)
    chat["updated"] = time.time()
    chat_save(chat)
    return chat["id"], answer.get("error") or ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def allowed(self):
        """This computer itself, or the owner's device coming through `tailscale serve`."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        if self.headers.get("X-Forwarded-For") or self.headers.get("Tailscale-User-Login") or self.headers.get("X-Forwarded-Host"):
            login = self.headers.get("Tailscale-User-Login")
            return bool(remote_enabled() and login and TAILNET.owner and login == TAILNET.owner)
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "[::1]")

    def same_site(self):
        """A POST must come from this page, not from another site open in the browser."""
        if self.headers.get("X-Scarlet") != "1":
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        return origin.split("://", 1)[-1] == host

    def send(self, status, body, kind="application/json", boxed=False):
        body = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + ("; charset=utf-8" if "text" in kind or "json" in kind else ""))
        if boxed:   # a file the model made: shown as a picture or downloaded, never run as a page of this site
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox")
            self.send_header("Content-Disposition", "inline" if kind.startswith("image/") and kind != "image/svg+xml" else "attachment")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 12 * 1024 * 1024:
            return None
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        if not self.allowed():
            return self.send(403, {"error": "This page is for the owner of this computer only."})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    page = f.read()
            except OSError:
                return self.send(500, {"error": "index.html is missing"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'self'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(page)
        if path == "/manifest.json":
            return self.send(200, {"name": "Scarlet", "short_name": "Scarlet", "display": "standalone", "start_url": "/",
                                   "background_color": "#050505", "theme_color": "#050505",
                                   "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]}, "application/manifest+json")
        if path == "/browser/live":   # the browsers the model drives right now, for the app's browser pane
            return self.send(200, {"browsers": browser_live()})
        if path.startswith("/browser/frame/"):
            name = path[len("/browser/frame/"):]
            if not re.fullmatch(r"\d+\.jpg", name):
                return self.send(404, {"error": "not found"})
            try:
                with open(os.path.join(browser.LIVE, name), "rb") as f:
                    body = f.read()
            except OSError:
                return self.send(404, {"error": "no frame"})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/term/"):   # a terminal's output since `after`, waiting up to `wait` seconds for more
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                return self.send(200, terminal.TERMINALS.read(path[len("/term/"):], int((query.get("after") or ["0"])[0] or 0),
                                                              min(25.0, float((query.get("wait") or ["0"])[0] or 0))))
            except KeyError:
                return self.send(200, {"error": "no such terminal", "gone": True})
        if path in ("/icon.png", "/logo.svg", "/term.js"):
            try:
                with open(os.path.join(HERE, path[1:]), "rb") as f:
                    return self.send(200, f.read(), {".png": "image/png", ".svg": "image/svg+xml", ".js": "text/javascript"}[os.path.splitext(path)[1]])
            except OSError:
                return self.send(404, {"error": "no icon"})
        if path == "/state":
            return self.send(200, self.state())
        if path == "/suggest":   # the composer's completion: /commands and @files in the shared folders
            q = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("q") or [""])[0]
            return self.send(200, {"items": compose.suggest(q[:200], tools.folders(), limit=12)})
        if path == "/plain":
            return self.send(200, {"chats": chat_list()})
        if path == "/github":
            try:
                return self.send(200, {"accounts": tools.github_tools.accounts(), "current": tools.github_tools.account()})
            except (OSError, subprocess.SubprocessError) as error:
                return self.send(200, {"accounts": [], "current": "off", "error": str(error)})
        if path == "/app.apk":   # the Android app (android/, build.sh)
            try:
                with open(os.path.join(paths.CODE, "android", "app.apk"), "rb") as f:
                    body = f.read()
            except OSError:
                return self.send(404, {"error": "the app is not built"})
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Disposition", 'attachment; filename="Scarlet.apk"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/vendor/"):
            name = path[len("/vendor/"):]
            kind = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2"}.get(os.path.splitext(name)[1])
            if not kind or not re.match(r"^[\w.-]+$", name):
                return self.send(404, {"error": "not found"})
            try:
                with open(os.path.join(HERE, "vendor", name), "rb") as f:
                    body = f.read()
            except OSError:
                return self.send(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", kind + ("" if kind.startswith("font/") else "; charset=utf-8"))
            self.send_header("Content-Length", str(len(body)))
            if kind.startswith("font/"):   # widgets run in sandboxed frames (origin "null") and use the page's fonts
                self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(body)
        if path.startswith("/img/"):
            name = path[len("/img/"):]
            kind = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(os.path.splitext(name)[1])
            if not kind or not re.match(r"^[\w.-]+$", name):
                return self.send(404, {"error": "not found"})
            try:
                with open(os.path.join(UPLOADS, name), "rb") as f:
                    return self.send(200, f.read(), kind)
            except OSError:
                return self.send(404, {"error": "not found"})
        if path.startswith("/sandbox/"):   # what run_python wrote in a chat's box (charts and files)
            parts = path[len("/sandbox/"):].split("/", 1)
            if len(parts) != 2 or not sandbox.KEY.match(parts[0]):
                return self.send(404, {"error": "not found"})
            base = os.path.realpath(os.path.join(sandbox.BOXES, parts[0]))
            real = os.path.realpath(os.path.join(base, urllib.parse.unquote(parts[1])))
            if not real.startswith(base + "/") or not os.path.isfile(real):
                return self.send(404, {"error": "not found"})
            kind = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
                    ".svg": "image/svg+xml", ".csv": "text/csv", ".txt": "text/plain",
                    ".json": "application/json", ".pdf": "application/pdf"}.get(os.path.splitext(real)[1].lower(), "application/octet-stream")
            with open(real, "rb") as f:
                return self.send(200, f.read(), kind, boxed=True)
        if path == "/folders":
            return self.send(200, {"shared": tools.folders(), "offer": folder_offer()})
        if path == "/v1/models":
            import openai_api
            return self.send(200, openai_api.Bridge(None, None).models())
        if path == "/messages":   # the messenger store: what is imported, which chats the AI may read
            store = tools.message_store()
            if not store:
                return self.send(200, {"error": "the message store is not installed"})
            return self.send(200, {"stats": store.stats(), "chats": store.chats(only_allowed=False)})
        if path == "/schedules":   # automations: what runs when, and what the last runs did
            return self.send(200, {"schedules": SCHEDULES.list() if SCHEDULES else [], "installed": bool(SCHEDULES)})
        if path == "/workers":   # the workers other AIs started, for the Workers view
            return self.send(200, WORKERS.handle({"op": "list"}))
        if path.startswith("/workers/"):
            wid, _, what = path[len("/workers/"):].partition("/")
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if what == "events":
                return self.send(200, WORKERS.handle({"op": "events", "id": wid, "after": int((query.get("after") or ["0"])[0] or 0),
                                                      "wait": float((query.get("wait") or ["0"])[0] or 0)}))
            if what == "diff":
                return self.send(200, WORKERS.handle({"op": "diff", "id": wid}))
            got = WORKERS.handle({"op": "result", "id": wid})
            if not got.get("error"):
                got.pop("diff", None)
                got.update({k: v for k, v in WORKERS.handle({"op": "status", "id": wid}).items() if k not in got})
            return self.send(200, got)
        if path.startswith("/plain/live/"):
            return self.plain_live(path[len("/plain/live/"):])
        if path.startswith("/plain/"):
            chat = chat_load(path[len("/plain/"):])
            return self.send(200, chat) if chat else self.send(404, {"error": "no such chat"})
        if path == "/events":
            return self.events()
        self.send(404, {"error": "not found"})

    def state(self):
        try:
            model = manager("/qwen4/api/state")
            for key in ("history", "live", "defaults", "errors"):
                model.pop(key, None)
        except (OSError, ValueError):
            model = None
        return {"model": model, "engine": MODEL.state(), "settings": settings.get(), "profile": engine_profile(), "projects": projects(), "loaded": sorted(ENGINE.loaded), "active": ENGINE.active,
                "requests": [{"id": k, "method": v["method"], "params": v.get("params")} for k, v in ENGINE.requests.items()],
                "url": TAILNET.url}

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        box = HUB.join()
        try:
            self.wfile.write(b"retry: 2000\n\ndata: {\"kind\":\"hello\"}\n\n")
            self.wfile.flush()
            while True:
                try:
                    data = box.get(timeout=15)
                    self.wfile.write(b"data: " + data.encode() + b"\n\n")
                except queue.Empty:
                    self.wfile.write(b": keep\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            HUB.leave(box)

    def do_POST(self):
        raw = self.body()   # read first, so that a refused request leaves nothing on the connection
        if raw is None:
            self.close_connection = True
            return self.send(413, {"error": "too large"})
        path = self.path.split("?")[0]
        if path == "/local/ask":
            return self.local_ask(raw)
        if path == "/worker":
            return self.worker(raw)
        if path == "/v1/chat/completions":   # the OpenAI-compatible API (openai_api.py), for programs on this PC
            return self.openai_chat(raw)
        if not self.allowed() or not self.same_site():
            return self.send(403, {"error": "forbidden"})
        if path == "/upload":
            return self.upload(raw)
        if path == "/app-crash":   # the Android app's crash report
            os.makedirs(paths.STATE, exist_ok=True)
            with open(os.path.join(paths.STATE, "app-crash.log"), "a") as f:
                f.write(f"==== {time.strftime('%Y-%m-%d %H:%M:%S')}\n{raw.decode(errors='replace')[:20000]}\n")
            log("the Android app sent a crash report")
            return self.send(200, {"ok": True})
        if path == "/engine":   # load or unload the model
            try:
                action = json.loads(raw or b"{}").get("action")
            except (ValueError, AttributeError):
                return self.send(400, {"error": "bad json"})
            if action not in ("load", "unload"):
                return self.send(400, {"error": "action is load or unload"})
            try:
                return self.send(200, MODEL.load() if action == "load" else MODEL.unload())
            except OSError as error:
                return self.send(200, {"error": f"could not {action} the model: {error}"})
        if path == "/engine-profile":   # the memory profile the model loads with next (engine.json "profile")
            try:
                profile = json.loads(raw or b"{}").get("profile")
            except (ValueError, AttributeError):
                return self.send(400, {"error": "bad json"})
            if profile not in ("full", "cowork"):
                return self.send(400, {"error": "profile is full or cowork"})
            try:
                set_engine_profile(profile)
            except OSError as error:
                return self.send(200, {"error": str(error)})
            return self.send(200, {"profile": profile, "reload": MODEL.state() == "ready"})
        if path == "/plain/send":
            if MODEL.state() == "off":
                why = UNLOADED if not settings.get()["auto_load"] else MODEL.busy()
                if why:
                    return self.send(409, {"error": why if why == UNLOADED else "The model is unloaded and was not loaded: " + why + "."})
            try:
                return self.plain_send(json.loads(raw or b"{}"))
            except ValueError:
                return self.send(400, {"error": "bad json"})
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        try:
            if path == "/rpc":
                return self.rpc(data)
            if path == "/send":
                why = MODEL.ensure()
                if why:
                    return self.send(200, {"error": why})
                return self.send(200, self.send_message(data))
            if path == "/stop":
                turn = ENGINE.active.get(data.get("threadId"))
                if not turn:
                    return self.send(200, {"error": "Nothing is running in this chat on the phone side."})
                return self.send(200, ENGINE.call("turn/interrupt", {"threadId": data["threadId"], "turnId": turn}))
            if path == "/github":
                try:
                    tools.github_tools.set_account(str(data.get("account") or ""))
                except ValueError as error:
                    return self.send(200, {"error": str(error)})
                return self.send(200, {"ok": True, "current": tools.github_tools.account()})
            if path.startswith("/workers/") and path.endswith(("/send", "/stop")):
                wid, _, what = path[len("/workers/"):].partition("/")
                return self.send(200, WORKERS.handle({"op": what, "id": wid, "message": str(data.get("message") or "")}))
            if path == "/plain/stop":
                stop = STOPS.get(data.get("id"))
                if stop:
                    stop.set()
                return self.send(200, {"ok": bool(stop)})
            if path == "/plain/delete":
                p = chat_path(data.get("id"))
                if p and os.path.exists(p):
                    os.remove(p)
                    shutil.rmtree(os.path.join(sandbox.BOXES, data["id"]), ignore_errors=True)   # its Python files go too
                return self.send(200, {"ok": bool(p)})
            if path.startswith("/schedules/") and SCHEDULES:
                op = path[len("/schedules/"):]
                try:
                    if op == "add":
                        return self.send(200, {"schedule": SCHEDULES.add(str(data.get("title") or "")[:80], data.get("kind") or "chat",
                                                                        str(data.get("prompt") or ""), str(data.get("rule") or ""),
                                                                        cwd=data.get("cwd") or None, only_idle=bool(data.get("only_idle")))})
                    if op == "update":
                        changes = {k: v for k, v in data.items() if k in ("title", "prompt", "rule", "enabled", "cwd", "only_idle")}
                        return self.send(200, {"schedule": SCHEDULES.update(str(data.get("id")), **changes)})
                    if op == "remove":
                        return self.send(200, {"ok": SCHEDULES.remove(str(data.get("id")))})
                    if op == "run":
                        return self.send(200, {"schedule": SCHEDULES.run_now(str(data.get("id")))})
                except (ValueError, KeyError) as error:
                    return self.send(200, {"error": str(error)})
                return self.send(404, {"error": "unknown action"})
            if path.startswith("/messages/"):
                return self.send(200, self.messages_action(path[len("/messages/"):], data))
            if path == "/term":   # terminals: open in a folder of the home, type, resize, close, list
                return self.send(200, term_op(data))
            if path == "/git":   # the review pane of an agent task: its folder's changes, comments, commit, push, PR
                return self.send(200, git_op(data))
            if path == "/scarlet-settings":
                try:
                    return self.send(200, {"settings": settings.update(data)})
                except ValueError as error:
                    return self.send(200, {"error": str(error)})
            if path == "/folders":
                try:
                    return self.send(200, {"shared": tools.set_folders(data.get("folders") or []), "offer": folder_offer()})
                except ValueError as error:
                    return self.send(200, {"error": str(error)})
            if path == "/respond":
                return self.send(200, {"ok": ENGINE.answer(data.get("id"), data.get("result"))})
            if path == "/settings":
                allowed = {k: v for k, v in data.items() if k in ("mode", "effort", "keep_awake")}
                if "mode" not in (manager("/qwen4/api/state").get("settings") or {}):
                    # A model manager from before work modes existed would drop the mode
                    # and reset the other settings.
                    return self.send(200, {"error": "the model manager is from an older version; restart it (scarlet unload, then load)"})
                return self.send(200, manager("/qwen4/api/settings", allowed))
        except (urllib.error.URLError, OSError) as error:
            return self.send(200, {"error": f"not available: {error}"})
        self.send(404, {"error": "not found"})

    def rpc(self, data):
        method, params = data.get("method"), data.get("params") or {}
        if method not in ALLOWED:
            return self.send(403, {"error": "this request is not allowed from the phone"})
        engine = WORKER_ENGINE if data.get("engine") == "workers" else ENGINE   # a worker's thread lives on the workers' engine
        if engine is WORKER_ENGINE and not method.startswith("thread/"):
            return self.send(403, {"error": "only thread reads on the workers' engine"})
        reply = engine.call(method, params)
        result = reply.get("result")
        if method == "thread/read" and isinstance(result, dict):
            reply = {**reply, "result": {**result, "thread": slim_thread(result.get("thread"))}}
        self.send(200, reply)

    def local_ask(self, raw):
        """The scarlet MCP (mcp_server.py): Claude Code or Codex asks the model. Only programs on this computer:
        nothing that came through Tailscale or from a browser page. Waits behind the user's phone chats."""
        if (self.client_address[0] not in ("127.0.0.1", "::1") or self.headers.get("X-Scarlet-Local") != "1"
                or self.headers.get("Origin") or self.headers.get("X-Forwarded-For") or self.headers.get("Tailscale-User-Login")):
            return self.send(403, {"error": "forbidden"})
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            return self.send(400, {"error": "empty prompt"})
        why = MODEL.ensure()   # loads it when the settings allow and the PC is free
        if why:
            return self.send(200, {"error": why + " (load it in the Scarlet app, or: scarlet load)"})
        use_tools = bool(data.get("tools"))
        effort = data.get("effort") if data.get("effort") in EFFORTS else "low"
        system = system_text() if use_tools else SYSTEM.format(date=datetime.date.today().isoformat())
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        seen = WORKERS.ask_begin(str(data.get("from") or "")[:60], prompt, use_tools)   # shown in Workers, live
        try:
            answer = answer_loop(messages, effort, threading.Event(), lambda event: WORKERS.ask_event(seen, event), who=Gate.AGENT,
                                 use_tools=use_tools, box="mcp")
        except (OSError, http.client.HTTPException) as error:
            WORKERS.ask_end(seen, "", str(error)[:200])
            return self.send(200, {"error": f"the model server failed: {error}"})
        WORKERS.ask_end(seen, answer["content"])
        return self.send(200, {"content": answer["content"], "stats": answer.get("stats"),
                               "steps": [{"name": st["name"], "label": st["label"]} for st in answer.get("steps", [])]})

    def messages_action(self, what, data):
        """Allow or exclude a chat, import an export the user uploaded, remove a connector (the gear's Messengers)."""
        store = tools.message_store()
        if not store:
            return {"error": "the message store is not installed"}
        if what == "allow":
            store.set_allowed(str(data.get("chat")), bool(data.get("allowed")))
        elif what == "exclude":
            store.set_excluded(str(data.get("chat")), bool(data.get("excluded")))
        elif what == "import":
            path = upload_path(data.get("path"))
            if not path:
                return {"error": "upload the export first"}
            kind = data.get("kind")
            if kind == "telegram":
                chat, added = tools.messages.import_telegram_json(store, path)
            elif kind == "whatsapp":
                chat, added = tools.messages.import_whatsapp_txt(store, path, str(data.get("title") or "WhatsApp chat")[:80])
            else:
                return {"error": "kind is telegram or whatsapp"}
            return {"chat": chat, "added": added, "stats": store.stats()}
        elif what == "remove":
            store.remove_connector(str(data.get("connector")))
        else:
            return {"error": "unknown action"}
        return {"ok": True, "stats": store.stats()}

    def program_on_this_pc(self):
        """A program on this computer, not a browser page and nothing that came through Tailscale."""
        return (self.client_address[0] in ("127.0.0.1", "::1") and not self.headers.get("Origin")
                and not (self.headers.get("X-Forwarded-For") or self.headers.get("Tailscale-User-Login")))

    def openai_chat(self, raw):
        if not self.program_on_this_pc():
            return self.send(403, {"error": {"message": "only programs on this computer may use this API", "type": "forbidden"}})
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": {"message": "bad json", "type": "invalid_request_error"}})
        seen = None

        def answer(messages, effort, stop, emit, use_tools):
            nonlocal seen
            last = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "")
            last = last if isinstance(last, str) else " ".join(p.get("text", "") for p in last if isinstance(p, dict))
            seen = WORKERS.ask_begin("API · " + (self.headers.get("User-Agent") or "a program")[:40], last, use_tools)
            if not any(m.get("role") == "system" for m in messages):
                messages = [{"role": "system", "content": system_text() if use_tools else SYSTEM.format(date=datetime.date.today().isoformat())}] + messages

            def both(event):
                WORKERS.ask_event(seen, event)
                emit(event)
            got = answer_loop(list(messages), effort, stop, both, who=Gate.AGENT, use_tools=use_tools, box="api")
            WORKERS.ask_end(seen, got.get("content", ""))
            return got

        import openai_api
        bridge = openai_api.Bridge(answer, MODEL.ensure)
        if body.get("stream") is True:
            started = []

            def write(data):
                if not started:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    started.append(1)
                self.wfile.write(data)
                self.wfile.flush()
            status, out = bridge.complete(body, write)
            if not started:   # refused before the stream began
                return self.send(status, out or {})
            return
        status, out = bridge.complete(body)
        return self.send(status, out)

    def local_only(self):
        """Only programs on this computer: nothing that came through Tailscale or from a browser page."""
        return (self.client_address[0] in ("127.0.0.1", "::1") and self.headers.get("X-Scarlet-Local") == "1"
                and not (self.headers.get("Origin") or self.headers.get("X-Forwarded-For") or self.headers.get("Tailscale-User-Login")))

    def worker(self, raw):
        """The scarlet MCP's worker tools (mcp_server.py): the local model as a coding sub-agent."""
        if not self.local_only():
            return self.send(403, {"error": "forbidden"})
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        return self.send(200, WORKERS.handle(data))

    def plain_send(self, data):
        """One message of a plain chat; the answer is streamed back as server-sent events."""
        text = str(data.get("text") or "").strip()
        images = [p for p in data.get("images") or [] if isinstance(p, str) and os.path.dirname(p) == UPLOADS]
        files = [{"path": f["path"], "name": str(f.get("name") or os.path.basename(f["path"]))[:120], "size": os.path.getsize(f["path"])}
                 for f in data.get("files") or [] if isinstance(f, dict) and isinstance(f.get("path"), str)
                 and os.path.dirname(f["path"]) == UPLOADS and os.path.exists(f["path"])]
        again = bool(data.get("again"))   # "answer again": the last answer is replaced, no new message
        if not text and not images and not files and not again:
            return self.send(400, {"error": "empty message"})
        effort = data.get("effort") if data.get("effort") in EFFORTS else "low"
        chat = chat_load(data.get("id")) if data.get("id") else None
        if again and (chat is None or not chat["messages"]):
            return self.send(400, {"error": "nothing to answer again"})
        if chat is None:
            named = compose.slash(text)[1] or text   # a /command is not the chat's name
            chat = {"id": os.urandom(8).hex(), "title": (named or (files[0]["name"] if files else "Picture")).splitlines()[0][:70], "created": time.time(), "messages": []}
        if chat["id"] in STOPS:
            return self.send(409, {"error": "this chat is still answering"})
        edit = data.get("edit")
        if isinstance(edit, int) and not isinstance(edit, bool):
            # an edited message: it and everything after it are replaced by the new text and a new answer
            if not (0 <= edit < len(chat["messages"]) and chat["messages"][edit]["role"] == "user"):
                return self.send(400, {"error": "that message cannot be edited"})
            chat["messages"] = chat["messages"][:edit]
            if edit == 0:   # the first message names the chat
                chat["title"] = (text or "Picture").splitlines()[0][:70]
        if again:
            while chat["messages"] and chat["messages"][-1]["role"] == "assistant":
                chat["messages"].pop()
        else:
            message = {"role": "user", "content": text, "images": images, "files": files, "time": time.time()}
            command, _ = compose.slash(text)
            if command:
                message["command"] = command["name"]
            mentioned = compose.mentions(text, tools.folders())   # only files inside the folders the user shared
            if mentioned:
                message["mentions"] = mentioned
            chat["messages"].append(message)
        chat["updated"] = time.time()
        chat_save(chat)
        stop = STOPS[chat["id"]] = threading.Event()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        answer = {"role": "assistant", "content": "", "thinking": "", "time": time.time(), "effort": effort}

        def emit(event):
            try:
                self.wfile.write(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
                self.wfile.flush()
            except OSError:
                pass   # the phone went away: the answer is still written and saved

        live = LIVE[chat["id"]] = {"events": [], "cv": threading.Condition(), "done": False}
        phone = emit

        def emit(event):
            with live["cv"]:
                live["events"].append(event)
                live["cv"].notify_all()
            phone(event)

        emit({"id": chat["id"], "title": chat["title"]})
        try:
            if MODEL.state() != "ready":   # loading on send: the page says so while it waits
                emit({"loading": True})
                why = MODEL.ensure()
                if why:
                    raise OSError(why)
            MODEL.touch()
            answer_loop(model_messages(chat), effort, stop, emit, answer=answer, box=chat["id"])
            MODEL.touch()
            emit({"done": answer["stats"], "stopped": bool(answer.get("stopped"))})
        except (OSError, http.client.HTTPException) as error:
            answer["error"] = str(error)[:300]
            emit({"error": answer["error"]})
        finally:
            STOPS.pop(chat["id"], None)
            chat["messages"].append(answer)
            chat["updated"] = time.time()
            chat_save(chat)
            with live["cv"]:
                live["done"] = True
                live["cv"].notify_all()
            threading.Timer(120, lambda: LIVE.pop(chat["id"], None) if LIVE.get(chat["id"]) is live else None).start()

    def plain_live(self, chat_id):
        """The answer being written in a chat, replayed from its first event and then followed to the end."""
        live = LIVE.get(chat_id)
        if not live:
            return self.send(404, {"done": True})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        sent = 0
        try:
            while True:
                with live["cv"]:
                    while sent >= len(live["events"]) and not live["done"]:
                        if not live["cv"].wait(15):
                            break
                    batch, finished = live["events"][sent:], live["done"] and sent + len(live["events"][sent:]) >= len(live["events"])
                if batch:
                    self.wfile.write(b"".join(b"data: " + json.dumps(e, ensure_ascii=False).encode() + b"\n\n" for e in batch))
                    sent += len(batch)
                else:
                    self.wfile.write(b": keep\n\n")
                self.wfile.flush()
                if finished:
                    return
        except OSError:
            return

    def upload(self, raw):
        """A picture (sent to the model as an image) or any other file (its text is read in the sandbox)."""
        kind = (self.headers.get("Content-Type") or "").split(";")[0]
        name = urllib.parse.unquote(self.headers.get("X-File-Name") or "")
        name = re.sub(r"[^\w.() -]+", "_", os.path.basename(name)).strip(" .")[:100] or "file"
        if not raw:
            return self.send(400, {"error": "empty file"})
        os.makedirs(UPLOADS, exist_ok=True)
        stem = time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex()
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(kind)
        if ext:
            path = os.path.join(UPLOADS, stem + ext)
            with open(path, "wb") as f:
                f.write(raw)
            return self.send(200, {"path": path, "kind": "image", "name": name})
        path = os.path.join(UPLOADS, stem + "-" + name)
        with open(path, "wb") as f:
            f.write(raw)
        self.send(200, {"path": path, "kind": "file", "name": name, "size": len(raw)})

    def send_message(self, data):
        """Start a chat or continue one: open it in this engine if needed, set the goal, send."""
        text = str(data.get("text") or "").strip()
        images = [p for p in data.get("images") or [] if isinstance(p, str) and os.path.dirname(p) == UPLOADS]
        if not text and not images:
            return {"error": "empty message"}
        permission = PERMISSIONS.get(data.get("permission"), PERMISSIONS["ask"])
        thread = data.get("threadId")
        if not thread:
            cwd = data.get("cwd") if data.get("cwd") in projects() else scratch_folder()
            reply = ENGINE.call("thread/start", {"cwd": cwd, **permission})
            if "result" not in reply:
                return {"error": (reply.get("error") or {}).get("message", "the chat did not start")}
            thread = reply["result"]["thread"]["id"]
            ENGINE.loaded.add(thread)
        elif thread not in ENGINE.loaded:
            reply = ENGINE.call("thread/resume", {"threadId": thread, "excludeTurns": True, **permission})
            if "result" not in reply:
                return {"error": (reply.get("error") or {}).get("message", "the chat did not open")}
            ENGINE.loaded.add(thread)
        if data.get("goal") and text:
            reply = ENGINE.call("thread/goal/set", {"threadId": thread, "objective": text, "status": "active"})
            if "result" not in reply:
                return {"threadId": thread, "error": (reply.get("error") or {}).get("message", "the goal was not set")}
        items = [{"type": "text", "text": text, "text_elements": []}] if text else []
        items += [{"type": "localImage", "path": p} for p in images]
        running = ENGINE.active.get(thread)
        if running:   # a turn is running: the message steers it
            reply = ENGINE.call("turn/steer", {"threadId": thread, "expectedTurnId": running, "input": items})
        else:
            sandbox = {"type": "dangerFullAccess"} if permission["sandbox"] == "danger-full-access" else None
            params = {"threadId": thread, "input": items, "approvalPolicy": permission["approvalPolicy"]}
            if sandbox:
                params["sandboxPolicy"] = sandbox
            reply = ENGINE.call("turn/start", params)
        if "result" not in reply:
            return {"threadId": thread, "error": (reply.get("error") or {}).get("message", "the message was not sent")}
        return {"threadId": thread, "turnId": ((reply["result"] or {}).get("turn") or {}).get("id") or running}


def main():
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    for _ in range(30):   # the copy from the previous run of the app may still be leaving
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            time.sleep(1.0)
    else:
        sys.exit(f"local codex remote: port {PORT} is busy")

    def leave(*_):
        ENGINE.stop()
        WORKER_ENGINE.stop()
        TAILNET.unserve()
        os._exit(0)

    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    threading.Thread(target=TAILNET.run, daemon=True).start()
    global SCHEDULES
    try:
        import schedule
        SCHEDULES = schedule.Schedules()
        # "only when idle" schedules wait while a game runs, memory is short or an answer is being written
        schedule.Runner(SCHEDULES, start_scheduled, idle=lambda: not MODEL.busy() and not STOPS and not WORKERS.running).start()
    except ImportError:
        log("no scheduler (scarlet/schedule.py) installed")
    threading.Thread(target=MODEL.idle_watch, args=(lambda: bool(STOPS or ENGINE.active or WORKERS.running or WORKERS.queue),),
                     daemon=True).start()
    threading.Thread(target=ENGINE.start, daemon=True).start()
    log(f"listening on http://127.0.0.1:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
