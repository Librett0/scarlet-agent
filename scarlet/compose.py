"""compose.py - the server side of three chat features (standard library only):
  - a plan the model keeps (the update_plan tool),
  - @file mentions with their text (mentions, mention_text),
  - slash commands (/plan, /research, ...) with completion (COMMANDS, slash, suggest).

tools.py imports this module; SECRET lives in tools.py, so it is imported inside the functions that need it
(no circular import at module level).
"""
import os
import re
import time

PLAN_SCHEMA = {"type": "function", "function": {
    "name": "update_plan",
    "description": "Keep the user's plan up to date. Use it for tasks of 3 or more steps: call it first with every step "
                   "listed and the first one in_progress, then call it again whenever a step finishes. At most one step "
                   "may be in_progress. Do nothing else until the plan is set.",
    "parameters": {"type": "object", "properties": {
        "explanation": {"type": "string", "description": "optional: why the plan looks this way, one short sentence"},
        "plan": {"type": "array", "description": "all steps of the plan, in order", "items": {"type": "object", "properties": {
            "step": {"type": "string", "description": "what the step is, one short line"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}},
            "required": ["step", "status"]}},
        "required": ["plan"]}}}}


def plan_run(args):
    """Validate one update_plan call -> 'plan updated: N steps, M done' or an 'error: ...' string."""
    if not isinstance(args, dict):
        return "error: bad arguments (expected a JSON object)"
    plan = args.get("plan")
    if not isinstance(plan, list) or not plan:
        return "error: plan must be a non-empty list of steps"
    if len(plan) > 12:
        return "error: plan has more than 12 steps"
    in_progress = 0
    done = 0
    for item in plan:
        if not isinstance(item, dict):
            return "error: each step must be an object with 'step' and 'status'"
        step = item.get("step")
        if not isinstance(step, str) or not step.strip() or len(step) >= 200:
            return "error: each step must be a non-empty string under 200 characters"
        status = item.get("status")
        if status not in ("pending", "in_progress", "completed"):
            return "error: status must be pending, in_progress or completed"
        if status == "in_progress":
            in_progress += 1
        elif status == "completed":
            done += 1
    if in_progress > 1:
        return "error: at most one step may be in_progress"
    return f"plan updated: {len(plan)} steps, {done} done"


def _secret():
    # tools.py is loaded as "tools" (the server puts scarlet/ on the path); importing it as scarlet.tools would run
    # the module a second time
    import tools
    return tools.SECRET


def _inside(real, folder):
    base = os.path.realpath(folder)
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:
        return False


def mentions(text, folders):
    """The @file mentions in text (an '@' at the start or after whitespace) -> up to 8 existing, non-secret
    absolute paths, in order of first mention, without duplicates. Relative paths are tried under each folder."""
    secret = _secret()
    out = []
    for found in re.finditer(r"(?:^|\s)@(\S+)", str(text or "")):
        token = found.group(1).rstrip(".,;:!?").strip()
        if not token or token.startswith("@"):
            continue
        token = os.path.expanduser(token)
        if os.path.isabs(token):
            candidates = [token]
        else:
            candidates = [os.path.join(f, token) for f in folders]
        for candidate in candidates:
            real = os.path.realpath(candidate)
            if not os.path.isfile(real) or secret.search(real):
                continue
            if not any(_inside(real, f) for f in folders):
                continue
            if real not in out:
                out.append(real)
            break
        if len(out) >= 8:
            break
    return out[:8]


def mention_text(paths, limit=40000):
    """The content of the mentioned files as one string: '[file: <path>]' blocks with fenced content.
    Binary files (a NUL byte in the first 4096 bytes) are marked instead of shown. At most `limit`
    characters; the file that reaches the limit ends with '[... cut]'."""
    cut = "\n[... cut]"
    parts = []
    total = 0
    for path in paths:
        with open(path, "rb") as f:
            head = f.read(4096)
        if b"\0" in head:
            block = f"[file: {path}] (binary, not shown)"
        else:
            with open(path, errors="replace") as f:
                content = f.read()
            block = f"\n\n[file: {path}]\n```\n{content}\n```"
        if total + len(block) > limit:   # the first file is cut too: one huge file must not pass whole
            keep = limit - total - len(cut)
            parts.append((block[:max(keep, 0)] + cut) if keep > 0 else cut)
            return "".join(parts)
        parts.append(block)
        total += len(block)
    return "".join(parts)


COMMANDS = [
    {"name": "plan", "hint": "Make a plan first",
     "prompt": "Call the update_plan tool with the steps of the task before doing anything else, then work through "
               "them and update the plan as steps finish."},
    {"name": "research", "hint": "Search the web and cite sources",
     "prompt": "Search the web for the answer, read the best sources, and cite them (links) in your answer."},
    {"name": "python", "hint": "Answer by running Python",
     "prompt": "Answer by writing and running Python with the run_python tool; print what you need to see."},
    {"name": "short", "hint": "Answer in a few sentences",
     "prompt": "Answer in a few sentences, without extra detail."},
    {"name": "explain", "hint": "Explain step by step",
     "prompt": "Explain step by step: start from what is known, then each step that follows from it."},
]


def slash(text):
    """('/<command>', remaining text stripped) when text starts with a known command, else (None, text)."""
    text = str(text or "")
    found = re.match(r"/(\w+)(?=\s|$)", text)
    if not found:
        return None, text
    command = next((c for c in COMMANDS if c["name"] == found.group(1)), None)
    if command is None:
        return None, text
    return command, text[len(found.group(0)):].strip()


_SKIP_DIRS = {".git", "node_modules", "target", "__pycache__", ".venv", "venv", "build", "dist"}


def suggest(query, folders, limit=20):
    """Completion for the composer: [{'kind', 'value', 'hint'}] for '/...' (commands) and '@...' (files under
    the shared folders whose relative path contains every part of the query, shortest first), else []."""
    query = str(query or "")
    if query.startswith("/"):
        prefix = query[1:].lower()
        return [{"kind": "command", "value": f"/{c['name']}", "hint": c["hint"]}
                for c in COMMANDS if c["name"].startswith(prefix)][:limit]
    if not query.startswith("@"):
        return []
    parts = [p.lower() for p in query[1:].split() if p]
    deadline = time.monotonic() + 0.5
    visited = 0
    hits = []
    stack = [(os.path.realpath(folder), os.path.realpath(folder)) for folder in folders]
    while stack and visited < 20000 and time.monotonic() <= deadline:
        base, root = stack.pop()
        try:
            with os.scandir(root) as entries:
                entries = list(entries)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                    continue
                stack.append((base, entry.path))
                continue
            visited += 1
            rel = os.path.relpath(entry.path, base)
            if all(part in rel.lower() for part in parts):
                hits.append((rel.count(os.sep), len(rel), rel, base))
    hits.sort()
    return [{"kind": "file", "value": rel, "hint": os.path.basename(base)} for _, _, rel, base in hits[:limit]]
