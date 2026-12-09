"""workers.py - the local model as a coding sub-agent for Claude Code and Codex ("workers").

A worker is a Codex thread on the local model, run by the phone page's Codex engine (remote.py), so the user sees it
live in the Agent tab. The agent that hands the work out (Claude Code, Codex) plans and checks; the worker writes
the code. Driven through the scarlet MCP server (mcp_server.py) via POST /worker on server.py.

  start   a task in a folder: by default a git worktree on a branch qwen/<id> of that repository, so the user's
          checkout is never touched; returns at once with the id and a log file
  events  what the worker did since a cursor, waiting up to `wait` seconds for something new
  send    a message to the worker: steers the running turn, or starts the next one in the same thread
  status  phase, plan, files changed; diff: the changes so far; result: final message, diff and checks
  stop    interrupt; close: commit the changes onto the branch (optional) and remove the worktree; list

Checks (shell commands given at start, e.g. tests) are run by this server after each turn, outside the worker's
sandbox and under a memory cap, so the planner judges facts rather than the worker's own report.
One model: workers run one turn at a time, in order. A worker whose model is unloaded loads it, unless a game
runs or memory is short; then it waits and says why.
"""
import json
import os
import re
import subprocess
import threading
import time

import paths

HOME = os.path.expanduser("~")
ROOT = paths.WORKERS


def _busy_hook():
    """An optional script of the user that says whether the computer is busy (a game, a render): `<script> game`
    exits 75 when it is. Set SCARLET_BUSY_HOOK or "busy_hook" in engine.json; without it nothing is held."""
    try:
        with open(paths.ENGINE_CONF) as f:
            conf = json.load(f).get("busy_hook") or ""
    except (OSError, ValueError, AttributeError):
        conf = ""
    return os.path.expanduser(os.environ.get("SCARLET_BUSY_HOOK") or conf)


HOLD = _busy_hook()
MODEL_RAM_GIB = 18          # below this much available memory the model is not loaded for a worker
CHECK_TIMEOUT = 30 * 60
EFFORTS = {"low", "high", "xhigh"}
# Plugins of the Codex home a coding worker does not need: their tools and instructions only lengthen the local model's
# prompt (read at ~1,100 tok/s on every fresh turn). The in-app browser is among them; a worker gets a browser of its
# own later (roadmap: Playwright MCP).
HEAVY_PLUGINS = ["unified-computer-use@openai-bundled", "browser@openai-bundled", "visualize@openai-bundled",
                 "documents@openai-primary-runtime", "pdf@openai-primary-runtime", "spreadsheets@openai-primary-runtime",
                 "presentations@openai-primary-runtime"]

INSTRUCTIONS = """You are a worker: another agent (Claude Code or Codex) planned this task and will review what you do.
- Do the task as written, in this folder. Keep to its scope; if something outside it must change, say so instead.
- Keep the plan tool up to date (one step in progress) so the reviewer can follow you.
- Never commit, push, switch branches or run other git commands that write: the reviewer takes your changes from
  the working tree. Reading git (status, diff, log) is fine.
- Run the fast checks yourself (a single test, a type check). Heavy builds and full test suites are run for you
  after your turn; do not start them, and never run more than one heavy command at a time on this PC.
- Messages from the reviewer can arrive while you work: follow the newest one.
- End your turn with a short report: what you changed (files), what you ran and its result, what is left or
  uncertain. No summary of the task itself."""


def now():
    return time.time()


def short(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def run(cmd, cwd=None, timeout=60):
    try:
        out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return out.returncode, (out.stdout or "") + (out.stderr or "")
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)


class Worker:
    def __init__(self, wid, task, cwd, repo=None, branch=None, worktree=None, checks=None, effort="low", minutes=60, origin=""):
        self.id, self.task, self.cwd = wid, task, cwd
        self.origin = origin        # who handed it out: "Claude Code", "Codex", ...
        self.kind = "worker"        # or "ask": a question another AI asked the model (ask / research), shown the same way
        self.auto_fix = 2           # turns it may take on its own when the checks fail, before the reviewer looks
        self.repo, self.branch, self.worktree = repo, branch, worktree
        self.checks = checks or []
        self.effort = effort
        self.minutes = minutes
        self.thread = None
        self.turn = None
        self.state = "queued"       # queued, waiting, loading, running, checking, done, failed, stopped, closed
        self.why = ""               # what it waits for, or why it failed
        self.created = now()
        self.updated = now()
        self.turn_started = None
        self.events = []            # [{"n", "t", "kind", "text"}]
        self.plan = []
        self.diff = ""
        self.final = ""
        self.check_results = []     # [{"cmd", "exit", "tail"}]
        self.pending = []           # messages waiting for the next turn
        self.files = set()
        self.turn_done = threading.Event()
        self.turn_status = None
        self.cv = threading.Condition()
        self.log_path = os.path.join(ROOT, f"{wid}.log")

    # ---- events ------------------------------------------------------------------------------
    def event(self, kind, text):
        with self.cv:
            e = {"n": len(self.events) + 1, "t": round(now(), 1), "kind": kind, "text": text}
            self.events.append(e)
            self.updated = now()
            try:
                with open(self.log_path, "a") as f:
                    f.write(f"{time.strftime('%H:%M:%S')} [{self.id}] {kind}: {text}\n")
            except OSError:
                pass
            self.cv.notify_all()

    def wait_events(self, after, wait):
        deadline = now() + max(0, min(wait, 55))
        with self.cv:
            while len(self.events) <= after and self.state not in ("done", "failed", "stopped", "closed") and now() < deadline:
                self.cv.wait(max(0.1, deadline - now()))
            return self.events[after:]

    def summary(self):
        return {"id": self.id, "kind": self.kind, "state": self.state, "why": self.why, "task": short(self.task, 200), "cwd": self.cwd, "from": self.origin,
                "title": short(self.task.splitlines()[0] if self.task else "", 90),
                "branch": self.branch, "worktree": self.worktree, "repo": self.repo, "threadId": self.thread,
                "events": len(self.events), "log": self.log_path,
                "plan": [f"[{'x' if s.get('status') == 'completed' else '>' if s.get('status') == 'inProgress' else ' '}] {s.get('step')}" for s in self.plan],
                "files": sorted(self.files), "pending_messages": len(self.pending),
                "created": round(self.created), "updated": round(self.updated)}

    def save(self):
        data = self.summary()
        data.update(task=self.task, checks=self.checks, effort=self.effort, final=self.final, check_results=self.check_results)
        try:
            with open(os.path.join(ROOT, f"{self.id}.json"), "w") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
        except OSError:
            pass


class Workers:
    """All workers; one turn on the model at a time. `engine` is remote.ENGINE, `model` remote.MODEL."""

    def __init__(self, engine, model, log):
        self.engine, self.model, self.log = engine, model, log
        self.lock = threading.RLock()
        self.all = {}           # id -> Worker
        self.by_thread = {}     # thread id -> Worker
        self.queue = []         # workers whose next turn waits for the model
        self.running = None     # the worker whose turn runs now
        self.wake = threading.Event()
        os.makedirs(ROOT, exist_ok=True)
        self.load_history()
        threading.Thread(target=self.loop, daemon=True).start()

    def load_history(self):
        """Workers of earlier runs of the server, from their saved state and log: shown, never resumed."""
        for name in sorted(os.listdir(ROOT)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(ROOT, name)) as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            w = Worker(d["id"], d.get("task", ""), d.get("cwd", ""), d.get("repo"), d.get("branch"), d.get("worktree"),
                       d.get("checks"), d.get("effort", "low"), 60, d.get("from", ""))
            w.thread, w.final, w.check_results = d.get("threadId"), d.get("final", ""), d.get("check_results") or []
            w.created, w.updated = d.get("created") or 0, d.get("updated") or 0
            w.state = d.get("state") or "stopped"
            if w.state in ("queued", "waiting", "loading", "running", "checking"):
                w.state, w.why = "stopped", "the server restarted while it worked"
            w.plan = [{"step": line[4:], "status": "completed" if line.startswith("[x]") else "pending"} for line in d.get("plan") or []]
            try:
                day = time.strftime("%Y-%m-%d", time.localtime(w.created or os.path.getmtime(w.log_path)))
                with open(w.log_path) as f:
                    for line in f:
                        m = re.match(r"(\d\d:\d\d:\d\d) \[[^\]]+\] (\w+): (.*)", line.rstrip("\n"))
                        if m:
                            t = time.mktime(time.strptime(day + " " + m.group(1), "%Y-%m-%d %H:%M:%S"))
                            w.events.append({"n": len(w.events) + 1, "t": t, "kind": m.group(2), "text": m.group(3)})
            except (OSError, ValueError):
                pass
            self.all[w.id] = w
            if w.thread:
                self.by_thread[w.thread] = w

    # ---- the API (remote.py POST /worker) ------------------------------------------------------
    def handle(self, data):
        op = data.get("op")
        if op == "start":
            return self.start(data)
        if op == "list":
            return {"workers": [w.summary() for w in sorted(self.all.values(), key=lambda w: w.created)]}
        w = self.all.get(str(data.get("id") or ""))
        if not w:
            return {"error": "no such worker; worker_list shows them"}
        if op == "events":
            after = max(0, int(data.get("after") or 0))
            got = w.wait_events(after, float(data.get("wait") or 0))
            return {"id": w.id, "state": w.state, "why": w.why, "events": got, "next": after + len(got)}
        if op == "status":
            return {**w.summary(), "files": self.changed_files(w)}
        if op == "diff":
            return {"id": w.id, "diff": self.current_diff(w)}
        if op == "result":
            return self.result(w)
        if op == "send":
            return self.send(w, str(data.get("message") or "").strip())
        if op == "stop":
            return self.stop(w)
        if op == "close":
            return self.close(w, str(data.get("commit") or "").strip())
        return {"error": f"unknown op {op}"}

    def start(self, data):
        task = str(data.get("task") or "").strip()
        cwd = os.path.realpath(str(data.get("cwd") or ""))
        if not task:
            return {"error": "empty task"}
        if not os.path.isdir(cwd):
            return {"error": f"no such folder: {cwd}"}
        checks = [str(c) for c in (data.get("checks") or []) if str(c).strip()][:8]
        effort = data.get("thinking") if data.get("thinking") in EFFORTS else "low"
        minutes = max(5, min(int(data.get("minutes") or 60), 600))
        wid = time.strftime("%m%d-%H%M%S") + "-" + os.urandom(2).hex()
        repo = branch = worktree = None
        work = cwd
        if data.get("worktree", True):
            code, top = run(["git", "-C", cwd, "rev-parse", "--show-toplevel"])
            if code == 0:
                repo = top.strip()
                rel = os.path.relpath(cwd, repo)
                slug = re.sub(r"[^a-z0-9]+", "-", task.lower())[:32].strip("-") or "task"
                branch = f"qwen/{slug}-{wid[-4:]}"
                worktree = os.path.join(ROOT, "wt", wid)
                code, out = run(["git", "-C", repo, "worktree", "add", "-b", branch, worktree, "HEAD"], timeout=300)
                if code != 0:
                    return {"error": f"could not make a worktree: {short(out, 400)}"}
                work = os.path.normpath(os.path.join(worktree, rel))
        w = Worker(wid, task, work, repo, branch, worktree, checks, effort, minutes, str(data.get("from") or "")[:60])
        if isinstance(data.get("auto_fix"), int) and not isinstance(data.get("auto_fix"), bool):
            w.auto_fix = max(0, min(data["auto_fix"], 5))
        if data.get("plan"):
            w.task = task + "\n\nPlan from the reviewer:\n" + str(data["plan"]).strip()
        if checks:
            w.task += "\n\nAfter your turn these checks are run for you: " + "; ".join(checks)
        with self.lock:
            self.all[wid] = w
        w.event("start", f"{short(task, 160)} | in {work}" + (f" (worktree of {repo} on {branch})" if worktree else ""))
        dirty = ""
        if repo:
            code, st = run(["git", "-C", repo, "status", "--porcelain"])
            if code == 0 and st.strip():
                dirty = "The source checkout has uncommitted changes; the worktree starts from HEAD without them."
                w.event("note", dirty)
        self.enqueue(w)
        w.save()
        return {"id": wid, "state": w.state, "cwd": work, "branch": branch, "worktree": worktree, "log": w.log_path, "note": dirty}

    def send(self, w, message):
        if not message:
            return {"error": "empty message"}
        if w.state == "closed":
            return {"error": "this worker is closed"}
        if w.kind == "ask":
            return {"error": "this was a question another AI asked; it has no conversation to continue"}
        running = self.engine.active.get(w.thread) if w.thread else None
        if running and w is self.running:
            reply = self.engine.call("turn/steer", {"threadId": w.thread, "expectedTurnId": running,
                                                    "input": [{"type": "text", "text": message, "text_elements": []}]})
            if "result" in reply:
                w.event("you", "steered: " + short(message, 300))
                return {"id": w.id, "sent": "steered into the running turn"}
        w.pending.append(message)
        w.event("you", "queued for the next turn: " + short(message, 300))
        if w.state in ("done", "failed", "stopped"):
            w.state, w.why = "queued", ""
            self.enqueue(w)
        return {"id": w.id, "sent": "queued; it starts the next turn"}

    def stop(self, w):
        with self.lock:
            if w in self.queue:
                self.queue.remove(w)
        if w.thread and self.engine.active.get(w.thread):
            self.engine.call("turn/interrupt", {"threadId": w.thread, "turnId": self.engine.active[w.thread]})
        w.state, w.why = "stopped", "stopped by the reviewer"
        w.event("state", "stopped")
        w.save()
        return {"id": w.id, "state": w.state}

    def close(self, w, commit):
        if w.state in ("running", "checking", "loading"):
            return {"error": "stop it first (worker_stop)"}
        out = {"id": w.id}
        if w.worktree and os.path.isdir(w.worktree):
            if commit:
                run(["git", "-C", w.worktree, "add", "-A"])
                code, text = run(["git", "-C", w.worktree, "commit", "-q", "-m", commit])
                out["commit"] = short(text, 300) if code else "committed on " + w.branch
            code, text = run(["git", "-C", w.repo, "worktree", "remove", "--force", w.worktree], timeout=120)
            out["worktree"] = "removed" if code == 0 else short(text, 300)
            out["branch"] = w.branch + " (kept)"
        w.state = "closed"
        w.event("state", "closed")
        w.save()
        return out

    # ---- questions other AIs ask (ask / research): not workers, but watched the same way -----------
    def ask_begin(self, origin, prompt, research):
        wid = time.strftime("%m%d-%H%M%S") + "-" + os.urandom(2).hex()
        w = Worker(wid, prompt, "", origin=origin)
        w.kind, w.state = "ask", "running"
        with self.lock:
            self.all[wid] = w
        w.event("start", ("research: " if research else "asks: ") + short(prompt, 300))
        return w

    def ask_event(self, w, event):
        if event.get("tool"):
            w.event("tool", event["tool"].get("label") or event["tool"].get("name"))
        elif event.get("tool_done") and not event["tool_done"].get("ok"):
            w.event("error", short(event["tool_done"].get("result"), 200))

    def ask_end(self, w, answer, error=""):
        w.final = answer or ""
        w.state, w.why = ("failed", error) if error else ("done", "")
        w.event("state", ("failed: " + error) if error else "answered")
        w.save()

    # ---- diffs and results ---------------------------------------------------------------------
    def current_diff(self, w):
        base = w.worktree or None
        if base:
            run(["git", "-C", w.worktree, "add", "-N", "."])   # new files show in the diff
            code, text = run(["git", "-C", w.worktree, "diff", "HEAD"], timeout=120)
            if code == 0:
                return text[:200_000] or "(no changes)"
        return (w.diff or "(no changes reported yet)")[:200_000]

    def changed_files(self, w):
        """Files changed so far: from git when there is a worktree (edits made by shell commands count too)."""
        if w.worktree and os.path.isdir(w.worktree):
            run(["git", "-C", w.worktree, "add", "-N", "."])
            code, text = run(["git", "-C", w.worktree, "diff", "HEAD", "--stat=200"])
            if code == 0:
                return [line.strip() for line in text.splitlines() if line.strip()]
        return sorted(w.files)

    def result(self, w):
        return {"id": w.id, "state": w.state, "why": w.why, "final": w.final, "files": self.changed_files(w),
                "checks": w.check_results, "diff": self.current_diff(w), "branch": w.branch, "worktree": w.worktree,
                "threadId": w.thread}

    # ---- the engine's notifications ------------------------------------------------------------
    def note(self, method, params):
        w = self.by_thread.get(params.get("threadId"))
        if not w:
            return
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        kind = item.get("type")
        if method == "turn/plan/updated":
            w.plan = params.get("plan") or []
            w.event("plan", " | ".join(f"[{'x' if s.get('status') == 'completed' else '>' if s.get('status') == 'inProgress' else ' '}] {short(s.get('step'), 80)}" for s in w.plan))
        elif method == "turn/diff/updated":
            w.diff = params.get("diff") or ""
        elif method == "item/started" and kind == "commandExecution":
            w.event("run", "$ " + short(item.get("command"), 240))
        elif method == "item/completed" and kind == "commandExecution":
            tail = (item.get("aggregatedOutput") or "").strip().splitlines()[-1:] or [""]
            w.event("ran", f"exit {item.get('exitCode')}: {short(item.get('command'), 160)}" + (f" -> {short(tail[0], 160)}" if tail[0] else ""))
        elif method == "item/completed" and kind == "fileChange":
            paths = [c.get("path") for c in item.get("changes") or [] if isinstance(c, dict)]
            w.files.update(p for p in paths if p)
            w.event("edit", ", ".join(os.path.relpath(p, w.cwd) if p and p.startswith("/") else str(p) for p in paths))
        elif method == "item/completed" and kind == "agentMessage":
            w.final = item.get("text") or w.final
            w.event("says", short(item.get("text"), 400))
        elif method == "item/completed" and kind == "reasoning":
            text = " ".join(str(s) for s in item.get("summary") or [])
            if text.strip():
                w.event("thinks", short(text, 240))
        elif method == "item/completed" and kind in ("mcpToolCall", "dynamicToolCall", "webSearch"):
            w.event("tool", short(item.get("tool") or item.get("query") or kind, 160))
        elif method == "error" and not params.get("willRetry"):
            w.event("error", short((params.get("error") or {}).get("message"), 300))
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if not w.turn or turn.get("id") in (None, w.turn):
                w.turn_status = turn.get("status")
                w.turn_done.set()

    # ---- the runner ----------------------------------------------------------------------------
    def enqueue(self, w):
        with self.lock:
            if w not in self.queue:
                self.queue.append(w)
        self.wake.set()

    def loop(self):
        while True:
            self.wake.wait(30)
            self.wake.clear()
            while True:
                with self.lock:
                    w = self.queue[0] if self.queue else None
                if not w:
                    break
                if not self.ready_model(w):
                    break        # waits for the model; tried again on the next wake (30 s)
                with self.lock:
                    if self.queue and self.queue[0] is w:
                        self.queue.pop(0)
                    else:
                        continue
                try:
                    self.run_turn(w)
                except Exception as error:   # a worker must never take the server down
                    w.state, w.why = "failed", f"{type(error).__name__}: {error}"
                    w.event("error", w.why)
                    self.log(f"worker {w.id} failed: {w.why}")
                finally:
                    self.running = None
                    w.save()

    def ready_model(self, w):
        state = self.model.state()
        if state == "ready":
            if hasattr(self.model, "touch"):
                self.model.touch()
            return True
        if state == "off":
            busy = self.model.busy() if hasattr(self.model, "busy") else self.busy()
            if busy:
                if w.why != busy:
                    w.state, w.why = "waiting", busy
                    w.event("wait", busy)
                return False
            w.state, w.why = "loading", "loading the model"
            w.event("model", "loading the model (about a minute)")
            self.model.load()
        for _ in range(60):          # up to 5 minutes for the model to be ready
            if self.model.state() == "ready":
                w.event("model", "the model is ready")
                return True
            time.sleep(5)
        w.state, w.why = "waiting", "the model did not get ready in 5 minutes"
        w.event("wait", w.why)
        return False

    def busy(self):
        if HOLD and os.path.exists(HOLD):
            code, out = run([HOLD, "game"], timeout=20)
            if code == 75:
                return "a game is running; the model is not loaded while it runs"
        try:
            with open("/proc/meminfo") as f:
                avail = int(re.search(r"MemAvailable:\s+(\d+)", f.read()).group(1)) / 1024 / 1024
        except (OSError, AttributeError, ValueError):
            return ""
        if avail < MODEL_RAM_GIB:
            return f"only {avail:.1f} GiB of memory available; the model needs about {MODEL_RAM_GIB}"
        return ""

    def run_turn(self, w):
        self.running = w
        if not w.thread:
            reply = self.engine.call("thread/start", {
                "cwd": w.cwd, "approvalPolicy": "never", "sandbox": "workspace-write",
                "developerInstructions": INSTRUCTIONS})
            if "result" not in reply:
                raise RuntimeError((reply.get("error") or {}).get("message", "the thread did not start"))
            w.thread = reply["result"]["thread"]["id"]
            self.by_thread[w.thread] = w
            self.engine.loaded.add(w.thread)
            self.engine.call("thread/name/set", {"threadId": w.thread, "name": "Worker: " + short(w.task.splitlines()[0], 60)})
            text = w.task
        else:
            text = "\n\n".join(w.pending) or "Continue."
        w.pending = []
        sandbox = {"type": "workspaceWrite", "networkAccess": True, "writableRoots": [w.worktree or w.cwd]}
        w.turn_done.clear()
        w.turn_status = None
        reply = self.engine.call("turn/start", {"threadId": w.thread, "approvalPolicy": "never", "sandboxPolicy": sandbox,
                                                "effort": w.effort,
                                                "input": [{"type": "text", "text": text, "text_elements": []}]})
        if "result" not in reply:
            raise RuntimeError((reply.get("error") or {}).get("message", "the turn did not start"))
        w.turn = ((reply["result"] or {}).get("turn") or {}).get("id")
        w.state, w.why = "running", ""
        w.turn_started = now()
        w.event("state", "running")
        limit = w.turn_started + w.minutes * 60
        while not w.turn_done.wait(5):
            if not self.engine.alive():
                raise RuntimeError("the Codex engine stopped")
            if now() > limit:
                self.engine.call("turn/interrupt", {"threadId": w.thread, "turnId": w.turn})
                w.event("error", f"stopped after {w.minutes} minutes (the time limit)")
                w.turn_done.wait(60)
                break
            if w.state == "stopped":
                w.turn_done.wait(60)
                return
        status = w.turn_status or "interrupted"
        w.event("turn", f"turn {status} after {round((now() - w.turn_started) / 60, 1)} min")
        if status == "failed":
            w.state, w.why = "failed", "the turn failed; worker_events shows the error"
            return
        if w.state == "stopped":
            return
        if w.pending:                # messages that came after the turn ended: the next turn takes them
            w.state = "queued"
            self.enqueue(w)
            return
        if w.checks:
            self.run_checks(w)
            failed = [c for c in w.check_results if c.get("exit") not in (0, None)]
            if failed and w.auto_fix > 0:
                # the checks failed: the worker gets their output and another turn on its own, a few times at most
                w.auto_fix -= 1
                w.pending.append("The checks failed after your turn. Fix the cause, then end with your report.\n\n" + "\n\n".join(
                    f"$ {c['cmd']}\nexit {c['exit']}\n{c['tail'][-2500:]}" for c in failed))
                w.event("auto", f"checks failed: sent back to the worker ({w.auto_fix} more automatic tries)")
                w.state = "queued"
                self.enqueue(w)
                return
        w.state, w.why = "done", ""
        w.event("state", "done: worker_result has the report, the diff and the checks")

    def run_checks(self, w):
        w.state = "checking"
        w.check_results = []
        for cmd in w.checks:
            w.event("check", "$ " + short(cmd, 200))
            # Only a game holds a check: the memory rule of hold-if-busy ("build") would always hold it, since the
            # model itself holds most of the RAM. The 7 GB cap below keeps a runaway check from taking the PC; heavy
            # heavy builds can go through the user's own wrapper scripts, which wait by themselves.
            hold = subprocess.run([HOLD, "game"], capture_output=True, text=True) if HOLD and os.path.exists(HOLD) else None
            if hold is not None and hold.returncode == 75:
                w.check_results.append({"cmd": cmd, "exit": None, "tail": "HELD: a game is running"})
                w.event("check", "held: a game is running")
                continue
            code, out = run(["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=7G", "-p", "MemorySwapMax=0",
                             "bash", "-lc", cmd], cwd=w.cwd, timeout=CHECK_TIMEOUT)
            w.check_results.append({"cmd": cmd, "exit": code, "tail": out[-4000:]})
            w.event("check", f"exit {code}: {short(cmd, 120)}" + ("" if code == 0 else " -> " + short(out.strip().splitlines()[-1] if out.strip() else "", 200)))
