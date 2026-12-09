"""mcp_server.py - "scarlet": the user's local model (served by Scarlet) as a sub-agent for
Claude Code and Codex, over MCP stdio.

  ask(prompt, files?, thinking?)   a direct answer, no tools; files are read and attached as text
  research(question, thinking?)    an answer with web search, page reading and the user's memory
  task(task, cwd, minutes?)        a Codex agent run on the local model in a folder; returns its final message
  worker_*                         the local model as a real coding sub-agent: started at once in its own git
                                   worktree, watched (events, log file), steered mid-run, reviewed by diff and checks
                                   (workers.py, through remote.py POST /worker)

ask and research go through the Scarlet server (server.py, POST /local/ask), which queues them behind the
user's own phone chats: one model, the user first. task runs `codex exec` with Scarlet's Codex home.
Free to use (local), uncensored, ~60-80 tok/s, 256k context; weaker than frontier models at hard reasoning.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_base  # noqa: E402
import paths  # noqa: E402

HOME = os.path.expanduser("~")
REMOTE = os.environ.get("SCARLET_URL", "http://127.0.0.1:8087")
CODEX = paths.codex_bin()
FILE_LIMIT = 200_000   # characters per attached file
THINKING = {"type": "string", "enum": ["off", "low", "high"], "description": "how long the model thinks first (default low)"}

TOOLS = [
    {"name": "ask", "description": "Ask the user's local model (free, private, 256k context) for a "
                                   "direct answer without tools: drafting, summarising or translating long text, "
                                   "brainstorming, second opinions, boilerplate code. Attach files by path.",
     "inputSchema": {"type": "object", "properties": {
         "prompt": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}, "description": "absolute paths of text files to include"},
         "thinking": THINKING}, "required": ["prompt"]}},
    {"name": "research", "description": "Let the local model research a question on the web (it searches, reads pages and "
                                        "answers with links). Slower than ask; costs nothing.",
     "inputSchema": {"type": "object", "properties": {"question": {"type": "string"}, "thinking": THINKING}, "required": ["question"]}},
    {"name": "task", "description": "Run a coding agent (Codex) on the local model in a folder: it reads, edits and runs "
                                    "things there, then reports. Use for self-contained chores. Returns its final message.",
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string", "description": "the whole task, self-contained"},
         "cwd": {"type": "string", "description": "absolute path of the folder to work in"},
         "minutes": {"type": "integer", "description": "time limit, default 20"}}, "required": ["task", "cwd"]}},
]


WORKER_TOOLS = [
    {"name": "worker_start", "description": "Hand a coding task to the local Qwen worker and return at once with its id. "
        "It works in a new git worktree on branch qwen/<task>-<id> of the repository (the user's checkout is not "
        "touched), as a Codex agent on the local model. Give it a self-contained task, your plan, and checks (shell "
        "commands such as tests) that the server runs after each of its turns. Then watch it (worker_events, or follow "
        "the returned log file), steer it (worker_send) and review it (worker_result).",
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string", "description": "the whole task: goal, files, constraints, what done means"},
         "cwd": {"type": "string", "description": "absolute path of the folder (inside a git repository for a worktree)"},
         "plan": {"type": "string", "description": "your step-by-step plan for it"},
         "checks": {"type": "array", "items": {"type": "string"}, "description": "shell commands run in its folder after each turn (tests, lint); heavy builds go here, under a 7 GB cap"},
         "thinking": {"type": "string", "enum": ["low", "high", "xhigh"], "description": "how much it thinks before acting (default low). Keep low for a clear brief: high thought for 15,000+ tokens (minutes) before its first step in a test"},
         "minutes": {"type": "integer", "description": "time limit per turn, default 60"},
         "worktree": {"type": "boolean", "description": "default true; false works in cwd itself"},
         "auto_fix": {"type": "integer", "description": "turns it takes on its own when the checks fail, before you review (0-5, default 2)"}},
         "required": ["task", "cwd"]}},
    {"name": "worker_events", "description": "What the worker did since `after` (a cursor; 0 = from the start): its plan, "
        "commands with exit codes, edited files, messages, checks, state changes. Waits up to `wait` seconds (max 55) "
        "for something new, so call it in a loop instead of sleeping. Returns `next` for the following call.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "after": {"type": "integer"},
                                                      "wait": {"type": "integer", "description": "seconds, default 30"}}, "required": ["id"]}},
    {"name": "worker_send", "description": "Send the worker a message: while it works it is steered into the running "
        "turn (it reads it at its next step); after it finished, the message starts its next turn in the same thread "
        "with all its context. Use for corrections, answers, and review feedback.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "message": {"type": "string"}}, "required": ["id", "message"]}},
    {"name": "worker_status", "description": "The worker's state, its plan with progress, files changed so far and its log path.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "worker_diff", "description": "The worker's changes so far, as a unified diff against the commit it started from.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "worker_result", "description": "After a turn: the worker's final report, the files it changed, the output "
        "of the checks and the full diff. Review this, not its report alone.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "worker_stop", "description": "Interrupt the worker (or drop it from the queue).",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "worker_close", "description": "Finish with a worker: with `commit` (a commit message) its changes are "
        "committed on its branch first; the worktree is removed and the branch kept, for you to merge or cherry-pick.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "commit": {"type": "string"}}, "required": ["id"]}},
    {"name": "worker_list", "description": "All workers with their state.",
     "inputSchema": {"type": "object", "properties": {}}},
]
TOOLS += WORKER_TOOLS

GUIDE = """The user's own local model (a 35B mixture-of-experts model on their own GPU): free, private, ~60-80 tok/s, 256k context,
weaker than you at hard reasoning. ask / research: answers and web research. worker_*: use it as your coding sub-agent.

How to use the worker (you plan and review, it writes the code):
- Delegate the bulk of clear work: implementing a planned change, mechanical edits across files, tests, boilerplate,
  ports, fixes with a known cause. Keep for yourself: architecture and design, subtle bugs, security, anything visual
  that needs judging by eye, and the final review. If the task is smaller than writing its brief, do it yourself.
- Brief it like a capable junior who has not seen the code: the goal, the files and functions involved, the exact
  interfaces and values, constraints, and what done means. Pass your plan in `plan` and real checks in `checks`
  (tests, type check, lint); a task without checks is reviewed only by reading the diff.
- Watch it: follow the log file from worker_start (e.g. `tail -f` in a background monitor) or call worker_events in a
  loop with wait. Steer early with worker_send when it goes off course; do not wait for the end.
- Review every result: read worker_result (diff + check output), not just its report. Send concrete feedback with
  worker_send (file, line, what is wrong, what to do) and repeat until it is right, or fix small things yourself.
- Finish with worker_close(commit=...) and merge or cherry-pick branch qwen/... yourself. Never claim its work as
  verified unless the checks passed and you read the diff.
- One model: workers run one turn at a time, queued. If the model is unloaded the worker loads it, unless a game runs
  or memory is short; then it waits and its events say why. The user watches every worker live in the Scarlet app
  (Workers, on the PC and the phone), with your name as the one who started it, and can message or stop it there."""


def worker_call(data, timeout=90):
    request = urllib.request.Request(REMOTE + "/worker", data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json", "X-Scarlet-Local": "1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.URLError as error:
        return {"error": f"the Scarlet server is not reachable ({error}); start it with: scarlet start"}


def worker_text(name, args):
    op = name[len("worker_"):]
    if op == "events":
        data = worker_call({"op": "events", "id": args.get("id"), "after": args.get("after") or 0,
                            "wait": 30 if args.get("wait") is None else args.get("wait")})
        if data.get("error"):
            return "error: " + data["error"], True
        lines = [f"{e['n']:>4} {time.strftime('%H:%M:%S', time.localtime(e['t']))} {e['kind']}: {e['text']}" for e in data["events"]]
        state = data["state"] + (f" ({data['why']})" if data.get("why") else "")
        return "\n".join(lines or ["(nothing new)"]) + f"\n\nstate: {state}; next: {data['next']}", False
    if op == "start":   # who handed the task out, shown in the Scarlet app next to the worker
        args = {**args, "from": mcp_base.CLIENT.get("title") or mcp_base.CLIENT.get("name") or "another AI"}
    data = worker_call({**args, "op": op}, timeout=600 if op in ("start", "close") else 90)
    if data.get("error"):
        return "error: " + data["error"], True
    if op == "diff":
        return data["diff"], False
    if op == "result":
        checks = "\n".join(f"$ {c['cmd']}\nexit {c['exit']}\n{c['tail'][-1500:]}" for c in data.get("checks") or []) or "(no checks given)"
        return (f"state: {data['state']}{' (' + data['why'] + ')' if data.get('why') else ''}; branch: {data.get('branch')}; "
                f"worktree: {data.get('worktree')}\n\n## Its report\n{data.get('final') or '(no report)'}\n\n## Files\n"
                + "\n".join(data.get("files") or ["(none)"]) + f"\n\n## Checks\n{checks}\n\n## Diff\n{data.get('diff')}"), False
    return json.dumps(data, ensure_ascii=False, indent=1), False


def remote_ask(prompt, use_tools, thinking):
    body = json.dumps({"prompt": prompt, "tools": use_tools, "effort": thinking if thinking in ("off", "low", "high") else "low",
                       "from": mcp_base.CLIENT.get("title") or mcp_base.CLIENT.get("name") or ""}).encode()
    request = urllib.request.Request(REMOTE + "/local/ask", data=body, headers={"Content-Type": "application/json", "X-Scarlet-Local": "1"})
    try:
        with urllib.request.urlopen(request, timeout=3600) as response:
            data = json.load(response)
    except urllib.error.URLError as error:
        return f"error: the local model is not reachable ({error}). Load it in the Scarlet app or with: scarlet load", True
    if data.get("error"):
        return "error: " + data["error"], True
    steps = data.get("steps") or []
    used = ("\n\n[tools used: " + "; ".join(s.get("label", s.get("name", "")) for s in steps) + "]") if steps else ""
    return (data.get("content") or "(empty answer)").strip() + used, False


def call(name, args):
    if name.startswith("worker_"):
        return worker_text(name, args)
    if name == "ask":
        prompt = str(args.get("prompt") or "")
        for path in args.get("files") or []:
            try:
                with open(path, errors="replace") as f:
                    text = f.read(FILE_LIMIT + 1)
            except OSError as error:
                return f"error: cannot read {path}: {error}", True
            cut = "\n[file cut]" if len(text) > FILE_LIMIT else ""
            prompt += f"\n\n--- {path} ---\n{text[:FILE_LIMIT]}{cut}"
        return remote_ask(prompt, False, args.get("thinking"))
    if name == "research":
        return remote_ask(str(args.get("question") or ""), True, args.get("thinking"))
    if name == "task":
        cwd = str(args.get("cwd") or "")
        if not os.path.isdir(cwd):
            return f"error: no such folder: {cwd}", True
        minutes = max(1, min(int(args.get("minutes") or 20), 240))
        with tempfile.NamedTemporaryFile("r", suffix=".txt") as last:
            env = dict(os.environ, CODEX_HOME=os.environ.get("CODEX_HOME") or f"{HOME}/.codex-local")
            try:
                run = subprocess.run([CODEX, "exec", "--skip-git-repo-check", "-C", cwd, "-s", "workspace-write",
                                      "--output-last-message", last.name, str(args.get("task") or "")],
                                     env=env, capture_output=True, text=True, timeout=minutes * 60, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                return f"error: the local agent did not finish in {minutes} minutes", True
            final = last.read().strip()
        if run.returncode != 0 and not final:
            return f"error: the local agent failed (exit {run.returncode}): {run.stderr.strip()[-800:]}", True
        return final or "(the agent finished without a final message)", False
    return f"error: no tool {name}", True


if __name__ == "__main__":
    mcp_base.serve("scarlet", "3.0", TOOLS, call, instructions=GUIDE)
