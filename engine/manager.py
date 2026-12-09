#!/usr/bin/env python3
"""Scarlet's engine manager: one process that owns the local model. Started by bin/scarlet-engine.

It does three things on http://127.0.0.1:8086:
  /v1/...        the Codex proxy (codexproxy.py) in front of llama-server on port 8085
  /              the model panel (panel.html): what the model is doing, its context,
                 speed, memory, and the settings
  /qwen4/api/... the panel's data and actions

It starts llama-server itself, reads its log to know what the model is doing, and
restarts it when a setting that needs a restart is changed in the panel.
Settings live in ~/.config/scarlet/engine.json.
"""
import collections
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.argv = sys.argv[:1]
import codexproxy as proxy  # noqa: E402

HOME = os.path.expanduser("~")
SETTINGS_FILE = os.environ.get("SCARLET_ENGINE_CONF") or f"{HOME}/.config/scarlet/engine.json"
STRATA_DIR = os.environ.get("SCARLET_STRATA_DIR") or f"{HOME}/.local/state/scarlet/strata"   # run configs written for `strata serve`

# Where the model and its server live is machine-specific, so it is read from the engine config
# (~/.config/scarlet/engine.json; the keys are documented in docs/configuration.md), never from this file.
# PATH_KEYS are kept as they are when the panel saves the settings.
PATH_KEYS = {
    "llama_server": "",     # llama.cpp's llama-server binary (default: the one on PATH)
    "llama_libs": [],       # extra library folders for it (CUDA runtime), joined into LD_LIBRARY_PATH
    "gguf": "",             # the model file for llama.cpp (the first shard of a split model)
    "mtp_gguf": "",         # optional: a multi-token-prediction layer for llama.cpp's speculative decoding
    "mmproj": "",           # optional: the vision projector (also used by Strata's picture reader)
    "strata_bin": "",       # Strata's `strata` binary (default: the one on PATH)
    "strata_data": "",      # Strata's data folder for these weights (STRATA_DATA_DIR)
    "strata_vision": "",    # Strata's picture-reader binary (optional)
    "strata_profile": "",   # the run config `strata launch` wrote for these weights (template for `strata serve`)
    "alias": "qwen4-35b-a3b",   # the model name the servers announce
    "busy_hook": "",        # optional script: `<script> game` exits 75 while the computer is busy (workers wait then)
    "display_name": "",     # the name shown in the panel (default: the alias)
}
PORT = int(os.environ.get("QWEN4_PORT") or 8085)
PANEL_PORT = int(os.environ.get("QWEN4_PROXY_PORT") or 8086)
proxy.UPSTREAM = PORT


def _conf():
    try:
        with open(SETTINGS_FILE) as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def path_setting(key, s=None):
    """A path (or name) from the settings; the binaries fall back to PATH."""
    value = (s or _conf()).get(key) or PATH_KEYS[key]
    if not value and key == "llama_server":
        value = shutil.which("llama-server") or ""
    if not value and key == "strata_bin":
        value = shutil.which("strata") or ""
    return os.path.expanduser(value) if isinstance(value, str) else value


# ctx, vision, draft and ubatch are llama-server start options: changing them restarts
# the model. The rest is applied by the proxy to each request, at once.
# Vision is on by default: computer control and the browser hand the model screenshots,
# and llama-server refuses images without the projector.
# Memory profiles: "full" keeps the whole model in RAM (fastest); "cowork" leaves the computer room to work beside it:
# Strata pins only the experts in use (the rest stays on the SSD, readable on demand), the context is 64k and its
# memory 4-bit, and the picture reader is off (no screenshots or photos for the model). Measured: docs/configuration.md.
PROFILES = ("full", "cowork")
DEFAULTS = {"engine": "strata", "model": "default", "ctx": 262144, "vision": True, "draft": 2, "ubatch": 2048, "profile": "full",
            "effort": "codex", "temperature": None, "top_p": None, "max_output_tokens": 0, "live_view": True,
            "app_tools": False,   # the app's own 33 tools (threads, worktrees, automations): ~11k tokens
            "computer_tools": False,   # Codex's desktop control sees no windows on Wayland: 1.2k tokens for nothing
            "mode": "balanced", "keep_awake": True,
            "remote": True,       # the phone page (remote.py) is published in the user's tailnet
            **PATH_KEYS}

# Work modes, picked in the Local Codex window. A mode sets how long the model thinks and
# adds a short block to the instructions. "overnight" is meant to run next to a Codex goal
# (the window switches the composer to Goal), which keeps the agent going until it is done.
MODES = {
    "quick": {"effort": "low", "note": ""},
    "balanced": {"effort": None, "note": ""},
    "max": {"effort": "xhigh", "note": """# Work mode: Max
The user switched on Max mode: quality matters more than speed, and a long run is expected.
- Before acting, work out what a complete result is and plan the steps.
- Do the whole task, not a first version of it. Do not hand the work back half done and do not ask whether to continue.
- Verify everything you can by running it: the tests, the build, the command itself. Read your own changes again and fix what you find before you answer.
- When something fails, find the cause and try again instead of reporting the failure.
- In the final answer say what you verified and how, and what you could not verify."""},
    "overnight": {"effort": "high", "note": """# Work mode: Overnight
The user has left the computer and will read the result later. Nobody will answer questions before then.
- Never stop to ask a question or to wait for a confirmation: pick the most reasonable option, write the assumption down and continue. Do not call request_user_input.
- Keep working until the task is verifiably complete. If one approach is blocked, try another; if a step needs a permission you do not have, do every other part first and report that step at the end.
- Verify by running things: the tests, the build, the commands themselves. Fix what fails.
- After the context is compacted, check the real state first (the files, git status, test results) and then continue.
- Finish with a report: what was done, what was verified and how, what is left, and the assumptions you made."""},
}
RESTART_KEYS = ("engine", "model", "ctx", "vision", "draft", "ubatch", "profile")


def clean(raw):
    """Settings from the file or the panel -> valid settings."""
    s = dict(DEFAULTS)
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("engine") in ("strata", "llama"):
        s["engine"] = raw["engine"]
    if isinstance(raw.get("model"), str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw["model"]):
        s["model"] = raw["model"]   # a label for these weights; the files are the path settings
    for key, default in PATH_KEYS.items():
        value = raw.get(key, default)
        if key == "llama_libs":
            s[key] = [x for x in value if isinstance(x, str)] if isinstance(value, list) else []
        else:
            s[key] = value if isinstance(value, str) else default
    if raw.get("ctx") in (16384, 32768, 65536, 131072, 262144):
        s["ctx"] = raw["ctx"]
    if raw.get("profile") in PROFILES:
        s["profile"] = raw["profile"]
    if raw.get("ubatch") in (512, 1024, 2048):
        s["ubatch"] = raw["ubatch"]
    if isinstance(raw.get("draft"), int) and 0 <= raw["draft"] <= 3:
        s["draft"] = raw["draft"]
    s["vision"] = bool(raw.get("vision", True))
    s["live_view"] = bool(raw.get("live_view", True))
    s["app_tools"] = bool(raw.get("app_tools", False))
    s["keep_awake"] = bool(raw.get("keep_awake", True))
    s["computer_tools"] = bool(raw.get("computer_tools", False))
    s["remote"] = bool(raw.get("remote", True))
    if raw.get("mode") in MODES:
        s["mode"] = raw["mode"]
    if raw.get("effort") in ("codex", "none", "low", "high", "xhigh"):
        s["effort"] = raw["effort"]
    for key, top in (("temperature", 2.0), ("top_p", 1.0)):
        value = raw.get(key)
        s[key] = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= top else None
    limit = raw.get("max_output_tokens")
    s["max_output_tokens"] = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 <= limit <= 131072 else 0
    if s["profile"] == "cowork":
        s["ctx"] = min(s["ctx"], 65536)   # what the model gets in this profile, also what the apps are told
        s["vision"] = False   # the picture reader keeps ~0.9 GB of RAM; Full brings it back
    return s


# Video memory other programs were using when the model was last started, and whether the
# model has died with the large batch since (then the smaller one is used).
VRAM = {"others": None, "tight": False}


def vram_used():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout
        return float(out.strip().splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def effective(s):
    """What actually fits in 8 GB of video memory (measured on this card, 2026-12-06).

    Prompt batch 2048 reads prompts at ~600 tok/s, 1024 at ~350, 1536 no faster than 1024.
    With the image projector and a 65k context the model then takes ~6.5 GB, so 2048 is
    used only while other programs hold less than 1.4 GB of video memory.
    """
    e = dict(s)
    if e["engine"] == "strata":
        return e   # Strata sizes its own buffers and expert cache to the free video memory
    e["ctx"] = min(e["ctx"], 131072)
    if e["ctx"] > 65536:
        e["ubatch"] = min(e["ubatch"], 512)    # 131k context next to a 2048 batch does not fit
    elif e["vision"] and (VRAM["tight"] or (VRAM["others"] or 0) > 1400):
        e["ubatch"] = min(e["ubatch"], 1024)
    return e


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return clean(json.load(f))
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save_settings(s):
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
        f.write("\n")
    os.replace(tmp, SETTINGS_FILE)


def apply_live(s):
    for key in ("effort", "temperature", "top_p", "max_output_tokens", "live_view"):
        proxy.OPTIONS[key] = s[key]
    mode = MODES[s["mode"]]
    if mode["effort"]:
        proxy.OPTIONS["effort"] = mode["effort"]   # the mode decides, whatever the Thinking setting says
    proxy.OPTIONS["mode_note"] = mode["note"]
    proxy.OPTIONS["tool_groups"] = {"mcp__codex_app": s["app_tools"], "mcp__cua_repl": s["computer_tools"]}


def sync_catalog(s):
    """Codex learns the context size from its model catalog; keep it equal to the real one."""
    path = f"{HOME}/.codex/local/models.json"
    if os.environ.get("QWEN4_LLAMA_CMD"):
        return  # a test run must not touch the real catalog
    try:
        with open(path) as f:
            catalog = json.load(f)
        entry = catalog["models"][0]
        modalities = ["text", "image"] if s["vision"] else ["text"]
        if entry.get("context_window") == s["ctx"] and entry.get("input_modalities") == modalities:
            return
        entry["context_window"] = s["ctx"]
        entry["input_modalities"] = modalities   # the app refuses attached images otherwise
        with open(path + ".tmp", "w") as f:
            json.dump(catalog, f, indent=1)
        os.replace(path + ".tmp", path)
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass


def strata_profile(s):
    """The run config `strata serve` gets: the template `strata launch` wrote for these weights, with the
    context and the picture reader from the settings."""
    template = path_setting("strata_profile", s)
    if not template:
        raise RuntimeError("engine.json: set strata_profile (the run config `strata launch` wrote), or use engine llama")
    with open(template) as f:
        cfg = json.load(f)
    args = list(cfg["args"])
    i = args.index("--max-context")
    cowork = s.get("profile") == "cowork"
    args[i + 1] = str(min(s["ctx"], 65536) if cowork else s["ctx"])
    if cowork and "--kv" in args:
        args[args.index("--kv") + 1] = "q4_0"   # half the conversation memory
    cfg["args"] = cfg["args_written"] = args
    cfg.pop("vision", None)
    if s["vision"] and path_setting("strata_vision", s) and path_setting("mmproj", s):   # on the processor: 5 s for a screenshot, no video memory taken from the experts
        cfg["vision"] = {"exe": path_setting("strata_vision", s), "mmproj": path_setting("mmproj", s), "model": args[args.index("--native") + 1],
                         "gpu": False, "max_tokens": 300, "threads": 8}
    cfg["log"] = f"{HOME}/.local/state/scarlet/engine-strata.log"
    os.makedirs(STRATA_DIR, exist_ok=True)
    path = f"{STRATA_DIR}/run-{s['model']}.json"
    with open(path + ".tmp", "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(path + ".tmp", path)
    return path


def model_env(s):
    env = dict(os.environ)
    if s["engine"] == "strata":
        if path_setting("strata_data", s):
            env["STRATA_DATA_DIR"] = path_setting("strata_data", s)
        # A checkpoint before the last short message: a new Codex chat reuses the warmed head
        # (tools + instructions, ~16k tokens) and starts in 0.2-0.6 s instead of ~14 s.
        env["STRATA_CACHE_MESSAGE_BOUNDARY"] = "1"
        if s.get("profile") == "cowork":
            env["STRATA_PIN_BY_NEED"] = "1"   # pin the experts in use, not the whole model
    else:
        libs = [os.path.expanduser(x) for x in s.get("llama_libs") or []]
        env["LD_LIBRARY_PATH"] = ":".join(libs + ([env["LD_LIBRARY_PATH"]] if env.get("LD_LIBRARY_PATH") else []))
    return env


def llama_command(s):
    override = os.environ.get("QWEN4_LLAMA_CMD")  # for tests: a JSON list
    if override:
        return json.loads(override)
    if s["engine"] == "strata":
        return [path_setting("strata_bin", s) or "strata", "serve", "--profile", strata_profile(s), "--host", "127.0.0.1", "--port", str(PORT)]
    if not path_setting("gguf", s):
        raise RuntimeError("engine.json: set gguf (the model file) for engine llama")
    cmd = [path_setting("llama_server", s) or "llama-server", "-m", path_setting("gguf", s),
           "--alias", s.get("alias") or "qwen4-35b-a3b",
           "--host", "127.0.0.1", "--port", str(PORT),
           "-c", str(s["ctx"]), "-np", "1", "-ctk", "q8_0", "-ctv", "q8_0",
           "-b", "2048", "-ub", str(s["ubatch"]), "--cache-ram", "2048",
           "-ngl", "99", "--n-cpu-moe", "99", "--moe-cache-mib", "0",
           "--load-mode", "mmap", "--lazy-mode", "on", "-ot", "per_layer_token_embd=CPU",
           "--temp", "1.0", "--top-p", "0.95", "--top-k", "20", "--min-p", "0.0"]
    if s["draft"]:
        cmd += ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(s["draft"])]
        mtp = path_setting("mtp_gguf", s)
        if mtp and os.path.exists(mtp):   # a separate MTP layer, its experts in RAM
            cmd += ["-md", mtp, "--cpu-moe-draft"]
    if s["vision"] and path_setting("mmproj", s):
        cmd += ["--mmproj", path_setting("mmproj", s)]
    return cmd


class Monitor:
    """Everything the panel shows, gathered from llama-server's log, /slots and the proxy."""

    def __init__(self):
        self.lock = threading.Lock()
        self.model = {"state": "starting", "since": time.time(), "error": "", "pid": None, "applied": dict(DEFAULTS)}
        self.slot = self.fresh_slot()
        self.ctx_used = 0
        self.last = None
        self.history = collections.deque(maxlen=40)
        self.live = {"id": 0, "thinking": "", "answer": "", "tool": "", "kind": "", "active": False, "started": 0}
        self.requests = 0
        self.resources = {}
        self.log = collections.deque(maxlen=300)
        self.errors = collections.deque(maxlen=6)
        self.panel_seen = 0.0

    @staticmethod
    def fresh_slot():
        return {"busy": False, "task": None, "since": 0, "progress": 0.0, "prompt_done": 0, "prompt_total": 0,
                "read_tps": 0.0, "decoded": 0, "gen_tps": 0.0, "cancelled": False,
                "prompt_n": 0, "prompt_tps": 0.0, "gen_n": 0, "final_gen_tps": 0.0, "draft": None}

    # -- llama-server's log --------------------------------------------------------
    PATTERNS = [(name, re.compile(rx)) for name, rx in (
        ("launch", r"launch_slot_: id +\d+ \| task (\d+) \| processing task"),
        ("reading", r"prompt processing, n_tokens = +(\d+), progress = ([\d.]+), t = +[\d.]+ s / ([\d.]+) tokens per second"),
        ("writing", r"n_gen = +(\d+), tg = +([\d.]+) t/s"),
        ("read_done", r"prompt eval time = +[\d.]+ ms / +(\d+) tokens .*?([\d.]+) tokens per second"),
        ("write_done", r" eval time = +[\d.]+ ms / +(\d+) tokens .*?([\d.]+) tokens per second"),
        ("draft", r"draft acceptance = ([\d.]+)"),
        ("cancel", r"cancel task"),
        ("release", r"stop processing: n_tokens = (\d+)"),
        ("loaded", r"model loaded|server is listening|listening on http|^ready: http"),
        # Strata's `serve` (the engine's own log goes to its file)
        ("s_reading", r"\[strata\] reading the prompt: ([\d,]+) of ([\d,]+) tokens, (\d+) s so far"),
        ("writing", r"\[strata\] answering: (\d+) of max \d+ tokens, ([\d.]+) tok/s"),
        ("s_done", r"\[strata\] done: (\d+) tokens in [\d.]+ s \((?:([\d.]+) tok/s|no speed)\)"),
    )]

    def parse(self, line):
        with self.lock:
            self.log.append(line.rstrip("\n")[:400])
            if " E " in line[:24] or "error" in line.lower()[:80]:
                self.errors.append(line.strip()[:300])
            for name, rx in self.PATTERNS:
                found = rx.search(line)
                if found:
                    getattr(self, "on_" + name)(*found.groups())
                    break

    def on_s_reading(self, done, total, seconds):
        done, total = int(done.replace(",", "")), int(total.replace(",", ""))
        if not self.slot["busy"]:
            self.slot.update(busy=True, since=time.time(), task=self.requests)
        self.slot.update(prompt_done=done, prompt_total=total, progress=done / total if total else 0.0,
                         read_tps=done / max(1, int(seconds)))

    def on_s_done(self, tokens, tps):
        slot = self.slot
        if slot["task"] is None:
            slot["task"] = self.requests
        if slot["prompt_total"] and not slot["prompt_n"]:
            slot["prompt_n"] = slot["prompt_total"]
        self.on_write_done(tokens, tps or 0)
        self.on_release(str((slot["prompt_total"] or 0) + int(tokens)))

    def on_launch(self, task):
        self.slot = self.fresh_slot()
        self.slot.update(busy=True, task=int(task), since=time.time())

    def on_reading(self, done, progress, tps):
        self.slot.update(busy=True, prompt_done=int(done), progress=float(progress), read_tps=float(tps))

    def on_writing(self, decoded, tps):
        self.slot.update(busy=True, progress=1.0, decoded=max(self.slot["decoded"], int(decoded)), gen_tps=float(tps))

    def on_read_done(self, tokens, tps):
        self.slot.update(prompt_n=int(tokens), prompt_tps=float(tps), progress=1.0)

    def on_write_done(self, tokens, tps):
        self.slot.update(gen_n=int(tokens), final_gen_tps=float(tps))

    def on_draft(self, rate):
        self.slot["draft"] = float(rate)

    def on_cancel(self):
        self.slot["cancelled"] = True

    def on_release(self, tokens):
        slot = self.slot
        self.ctx_used = int(tokens)
        if slot["task"] is not None:
            entry = {"time": time.time(), "seconds": round(time.time() - slot["since"], 1) if slot["since"] else 0,
                     "prompt_n": slot["prompt_n"] or slot["prompt_done"], "prompt_tps": slot["prompt_tps"] or slot["read_tps"],
                     "gen_n": slot["gen_n"] or slot["decoded"], "gen_tps": slot["final_gen_tps"] or slot["gen_tps"],
                     "draft": slot["draft"], "ctx": int(tokens), "cancelled": slot["cancelled"]}
            self.last = entry
            self.history.appendleft(entry)
        self.slot = self.fresh_slot()

    def on_loaded(self):
        if self.model["state"] in ("starting", "loading", "restarting"):
            self.model.update(state="ready", since=time.time(), error="")
            threading.Thread(target=warm_up, daemon=True).start()

    # -- /slots: finer numbers while a request runs --------------------------------
    def poll_slots(self):
        while True:
            time.sleep(1.0)
            with self.lock:
                wanted = self.model["state"] == "ready" and (self.slot["busy"] or time.time() - self.panel_seen < 20)
            if not wanted:
                continue
            try:
                import http.client
                conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=2)
                conn.request("GET", "/slots")
                slots = json.loads(conn.getresponse().read())
                conn.close()
            except Exception:
                continue
            for slot in slots if isinstance(slots, list) else []:
                with self.lock:
                    if slot.get("is_processing"):
                        if not self.slot["busy"]:
                            self.slot.update(busy=True, since=time.time())
                        if slot.get("n_prompt_tokens"):
                            self.slot["prompt_total"] = int(slot["n_prompt_tokens"])
                        if self.slot["task"] is None:
                            self.slot["task"] = self.requests
                        token = slot.get("next_token")
                        token = token[0] if isinstance(token, list) and token else token if isinstance(token, dict) else {}
                        self.slot["decoded"] = max(self.slot["decoded"], int(token.get("n_decoded") or 0))
                break

    def prompt_progress(self):
        """For the proxy's "Читаю запрос" step: (tokens read, tokens in the prompt) or None."""
        with self.lock:
            slot = self.slot
            if slot["busy"] and slot["prompt_total"] and 0 < slot["progress"] <= 1 and not slot["decoded"]:
                return int(slot["progress"] * slot["prompt_total"]), slot["prompt_total"]
        return None

    # -- the proxy's view of a Codex request ---------------------------------------
    def begin(self, request):
        fmt = (request.get("text") or {}).get("format") if isinstance(request.get("text"), dict) else None
        side = isinstance(fmt, dict) and fmt.get("type") in ("json_schema", "json_object")  # chat titles and the like
        with self.lock:
            self.requests += 1
            if not side:
                self.live = {"id": self.requests, "thinking": "", "answer": "", "tool": "", "kind": "",
                             "active": True, "started": time.time()}
        return Watch(self, self.requests, side)

    # -- video memory, RAM ----------------------------------------------------------
    def sample_resources(self):
        while True:
            time.sleep(2.0)
            with self.lock:
                if time.time() - self.panel_seen > 20:
                    continue
                pid = self.model["pid"]
            res = {}
            try:
                out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu",
                                      "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=4).stdout
                used, total, util = [float(x) for x in out.strip().splitlines()[0].split(",")]
                res.update(vram_used=used, vram_total=total, gpu_util=util)
            except Exception:
                pass
            try:
                info = dict(line.split(":", 1) for line in open("/proc/meminfo"))
                kb = lambda key: int(info[key].split()[0])  # noqa: E731
                res.update(ram_total=kb("MemTotal") / 1024, ram_avail=kb("MemAvailable") / 1024,
                           swap_total=kb("SwapTotal") / 1024, swap_used=(kb("SwapTotal") - kb("SwapFree")) / 1024)
            except Exception:
                pass
            try:
                status = dict(line.split(":", 1) for line in open(f"/proc/{pid}/status"))
                res["model_ram"] = (int(status["RssFile"].split()[0]) + int(status["RssAnon"].split()[0])) / 1024
            except Exception:
                pass
            with self.lock:
                self.resources = res

    # -- one JSON for the panel -----------------------------------------------------
    def state(self, settings):
        with self.lock:
            self.panel_seen = time.time()
            slot, model, live = self.slot, self.model, self.live
            if model["state"] != "ready":
                phase = model["state"]
            elif not slot["busy"]:
                phase = "idle"
            elif not slot["decoded"] and slot["progress"] < 1:
                phase = "reading"
            else:
                phase = live["kind"] if live["active"] and live["kind"] else "writing"
            applied, wanted = model["applied"], effective(settings)
            prompt_total = slot["prompt_total"] or 0
            used = (prompt_total + slot["decoded"]) if slot["busy"] and prompt_total else self.ctx_used
            return {
                "now": time.time(),
                "model": {"state": model["state"], "since": model["since"], "error": model["error"],
                          "name": applied.get("display_name") or applied.get("alias") or "local model",
                          "file": os.path.basename(path_setting("gguf", applied) or ""), "engine": applied.get("engine"), "applied": applied,
                          "restart_needed": any(applied.get(k) != wanted.get(k) for k in RESTART_KEYS)},
                "activity": {"phase": phase, "since": slot["since"], "progress": slot["progress"],
                             "prompt_total": prompt_total, "decoded": slot["decoded"],
                             "read_tps": slot["read_tps"], "gen_tps": slot["gen_tps"]},
                "context": {"size": applied.get("ctx", 0), "used": used},
                "live": {"id": live["id"], "active": live["active"], "kind": live["kind"], "started": live["started"],
                         "thinking": live["thinking"][-20000:], "answer": live["answer"][-20000:], "tool": live["tool"][-20000:]},
                "last": self.last, "history": list(self.history)[:15],
                "resources": self.resources, "errors": list(self.errors)[-3:],
                "settings": settings, "effective": wanted, "defaults": DEFAULTS,
                "awake": AWAKE.held(),
            }


def warm_up():
    """Right after the model has loaded, read the constant head of a Codex chat into it
    (see proxy.warm), so that the first message reads only what follows the head."""
    if os.environ.get("QWEN4_LLAMA_CMD"):
        return   # a test run
    proxy._warm["key"] = None   # a new model process remembers nothing
    try:
        with open(proxy.WARMUP) as f:
            head = json.load(f)
        time.sleep(1.0)
        proxy.warm(head)
    except (OSError, ValueError):
        pass


class Awake:
    """Keeps the computer from going to sleep while the model works (setting "keep_awake").

    Holds a `systemd-inhibit --what=sleep` lock from the first request until the model has
    been idle for ten minutes; the screen may still turn off and lock.
    """
    LINGER = 600

    def __init__(self, monitor):
        self.monitor = monitor
        self.process = None
        self.last_busy = 0.0

    def held(self):
        return bool(self.process and self.process.poll() is None)

    def release(self):
        if self.held():
            self.process.terminate()
        self.process = None

    def run(self):
        while True:
            with self.monitor.lock:
                busy = self.monitor.slot["busy"] and self.monitor.model["state"] == "ready"
            if busy:
                self.last_busy = time.time()
            want = load_settings()["keep_awake"] and time.time() - self.last_busy < self.LINGER
            if want and not self.held():
                try:
                    self.process = subprocess.Popen(
                        ["systemd-inhibit", "--what=sleep", "--mode=block", "--who=Local Codex",
                         "--why=The local model is working",
                         "sh", "-c", f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 5; done"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    self.process = None
            elif not want:
                self.release()
            time.sleep(5)


class Watch:
    """What the proxy tells the panel about one request."""

    def __init__(self, monitor, number, side):
        self.monitor, self.number, self.side = monitor, number, side

    def text(self, kind, text):
        if self.side:
            return
        with self.monitor.lock:
            live = self.monitor.live
            if live["id"] == self.number:
                live["kind"] = kind
                live[kind] = (live[kind] + text)[-60000:]

    def end(self):
        with self.monitor.lock:
            if self.monitor.live["id"] == self.number:
                self.monitor.live["active"] = False


class Model:
    """Starts, stops and restarts llama-server."""

    def __init__(self, monitor):
        self.monitor = monitor
        self.lock = threading.Lock()
        self.process = None
        self.stopping = False

    def start(self):
        with self.lock:
            VRAM["others"] = vram_used()   # the model is not loaded at this point
            settings = effective(load_settings())
            env = model_env(settings)
            self.stopping = False
            sync_catalog(settings)
            with self.monitor.lock:
                self.monitor.model.update(state="loading", since=time.time(), error="", applied=settings)
                self.monitor.slot = Monitor.fresh_slot()
                self.monitor.ctx_used = 0
                self.monitor.errors.clear()
            try:
                self.process = subprocess.Popen(llama_command(settings), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                text=True, bufsize=1, env=env, errors="replace",
                                                start_new_session=True)   # its own group: the engine and the picture reader stop with it
            except (OSError, RuntimeError, ValueError) as error:
                with self.monitor.lock:
                    self.monitor.model.update(state="failed", error=str(error))
                return
            with self.monitor.lock:
                self.monitor.model["pid"] = self.process.pid
            threading.Thread(target=self.read, args=(self.process,), daemon=True).start()

    def read(self, process):
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            self.monitor.parse(line)
        code = process.wait()
        with self.monitor.lock:
            if process is not self.process:
                return
            if self.stopping:
                self.monitor.model.update(state="stopped", since=time.time())
            else:
                errors = " | ".join(list(self.monitor.errors)[-2:])
                self.monitor.model.update(state="failed", since=time.time(),
                                          error=errors or f"llama-server exited with code {code}")
                # Died with the large prompt batch (most likely video memory ran out while
                # another program took some): come back by itself with the smaller batch.
                applied = self.monitor.model["applied"]
                if applied.get("engine") != "strata" and applied.get("ubatch", 0) > 1024 and not VRAM["tight"]:
                    VRAM["tight"] = True
                    threading.Thread(target=self.restart, daemon=True).start()
            self.monitor.slot = Monitor.fresh_slot()

    def stop(self):
        with self.lock:
            process, self.stopping = self.process, True
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
        if process:
            try:   # whatever the server started (Strata's engine, the picture reader) goes with it
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    def restart(self):
        with self.monitor.lock:
            self.monitor.model.update(state="restarting", since=time.time(), error="")
        self.stop()
        self.start()

    def wait_ready(self, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline:
            with self.monitor.lock:
                state = self.monitor.model["state"]
            if state not in ("starting", "loading", "restarting"):
                return state == "ready"
            time.sleep(0.5)
        return False


MONITOR = Monitor()
MODEL_PROCESS = Model(MONITOR)
AWAKE = Awake(MONITOR)
proxy.OBSERVER = MONITOR
proxy.PROGRESS = MONITOR.prompt_progress


class Handler(proxy.Proxy):
    """The Codex proxy plus the panel and its API."""

    def local(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "[::1]")

    def send_json(self, data, status=200):
        self.reply(status, json.dumps(data).encode())

    def send_page(self, name):
        try:
            with open(os.path.join(HERE, name), "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json({"error": name + " is missing"}, 500)
        self.replied = True
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Only the Codex window (app://) and the panel itself may show these pages in a frame.
        self.send_header("Content-Security-Policy", "frame-ancestors 'self' app:")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/panel", "/panel/", "/index.html", "/pill"):
            if not self.local():
                return self.send_json({"error": "local only"}, 403)
            return self.send_page("pill.html" if path == "/pill" else "panel.html")
        if path.startswith("/qwen4/"):
            if not self.local():
                return self.send_json({"error": "local only"}, 403)
            if path == "/qwen4/api/state":
                return self.send_json(MONITOR.state(load_settings()))
            if path == "/qwen4/api/log":
                with MONITOR.lock:
                    return self.send_json({"lines": list(MONITOR.log)})
            return self.send_json({"error": "not found"}, 404)
        super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        if not path.startswith("/qwen4/"):
            # A request that arrives while the model loads waits for it instead of failing.
            MODEL_PROCESS.wait_ready(300)
            return super().do_POST()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        # Only the panel itself may change things: a page on another site cannot set this header.
        if not self.local() or self.headers.get("X-Qwen4-Panel") != "1":
            return self.send_json({"error": "forbidden"}, 403)
        if path == "/qwen4/api/settings":
            try:
                incoming = json.loads(raw)
                # Only the keys that were sent change; the rest stays as saved.
                settings = clean({**load_settings(), **(incoming if isinstance(incoming, dict) else {})})
            except ValueError:
                return self.send_json({"error": "bad json"}, 400)
            save_settings(settings)
            apply_live(settings)
            return self.send_json({"ok": True, "settings": settings})
        if path == "/qwen4/api/restart":
            threading.Thread(target=MODEL_PROCESS.restart, daemon=True).start()
            return self.send_json({"ok": True})
        return self.send_json({"error": "not found"}, 404)


def main():
    apply_live(load_settings())

    def leave(*_):
        threading.Thread(target=lambda: (AWAKE.release(), MODEL_PROCESS.stop(), os._exit(0)), daemon=True).start()

    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    threading.Thread(target=MONITOR.poll_slots, daemon=True).start()
    threading.Thread(target=MONITOR.sample_resources, daemon=True).start()
    threading.Thread(target=AWAKE.run, daemon=True).start()
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    for _ in range(15):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", PANEL_PORT), Handler)
            break
        except OSError:
            time.sleep(1.0)
    else:
        sys.exit(f"qwen4 manager: port {PANEL_PORT} is busy")
    MODEL_PROCESS.start()
    server.serve_forever()


if __name__ == "__main__":
    main()
