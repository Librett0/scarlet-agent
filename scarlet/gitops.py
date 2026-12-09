"""gitops.py - the git side of the PC app's review pane.

Look at changes of an agent task's folder, comment on lines, commit, push a
branch, open a pull request. Standard library only; git and gh are called
with subprocess.run (list arguments, never shell=True, timeout 30 s,
cwd=the repo), text=True.
"""

import json
import os
import re
import secrets
import subprocess
import time

REFUSE_BRANCHES = {"main", "master", "stage", "release"}
COMMENTS_FILE = "scarlet-comments.json"   # inside the repository's git folder (a worktree has its own)
UNTRACKED_LIMIT = 1_000_000                 # bytes of a new file shown as added lines


class GitError(Exception):
    """A git (or gh) command failed; message carries git's stderr."""


def _run(argv, cwd, env=None):
    """Run argv in cwd, return (stdout, stderr). Raises GitError on failure."""
    proc = subprocess.run(
        argv, cwd=cwd, env=env, timeout=30, text=True, capture_output=True
    )
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or proc.stdout.strip() or argv[-1])
    return proc.stdout, proc.stderr


def _git(args, cwd, env=None):
    out, _ = _run(["git"] + list(args), cwd, env)
    return out


def root(cwd):
    """Absolute path of the repository top level."""
    return _git(["rev-parse", "--show-toplevel"], cwd).strip()


def status(cwd):
    """{branch, upstream, ahead, behind, files: [{path, state, (from)}]}."""
    out = _git(["status", "--porcelain=v2", "--branch", "-z"], cwd)
    branch = ""
    upstream = None
    ahead = behind = 0
    files = []
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if rec == "":
            continue
        if rec.startswith("# branch.head "):
            branch = rec[len("# branch.head "):]
            if branch == "(detached)":
                branch = ""
        elif rec.startswith("# branch.upstream "):
            upstream = rec[len("# branch.upstream "):]
        elif rec.startswith("# branch.ab "):
            for tok in rec[len("# branch.ab "):].split():
                if tok.startswith("+"):
                    ahead = int(tok[1:])
                elif tok.startswith("-"):
                    behind = int(tok[1:])
        elif rec.startswith("1 ") or rec.startswith("2 "):
            # "1 XY sub mH mI mW hH hI path", "2 XY sub mH mI mW hH hI Xscore path": the path may hold spaces
            toks = rec.split(" ", 8 if rec.startswith("1 ") else 9)
            xy = toks[1]
            path = toks[-1]
            state = _xy_state(xy)
            if state is None:
                continue
            entry = {"path": path, "state": state}
            if rec.startswith("2 "):
                entry["from"] = fields[i]
                i += 1
            files.append(entry)
        elif rec.startswith("u "):
            path = rec.split(" ", 10)[-1]
            files.append({"path": path, "state": "conflicted"})
        elif rec.startswith("? "):
            files.append({"path": rec[2:], "state": "untracked"})
        elif rec.startswith("#"):
            pass
    return {
        "branch": branch,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "files": files,
    }


def _xy_state(xy):
    """Map a porcelain v2 XY pair to a state name (None when unchanged)."""
    x, y = xy[0], xy[1]
    if x == "D":
        return "deleted"
    if x == "A":
        return "added"
    if x == "R":
        return "renamed"
    if x == "C":
        return "added"
    if x == "U" or y == "U":
        return "conflicted"
    if y == "M":
        return "modified"
    if y == "D":
        return "deleted"
    if x == "M":
        return "modified"
    return None


def diff(cwd, path=None, staged=False):
    """Parse `git diff` into files with hunks and numbered lines."""
    argv = ["diff", "--no-color", "--no-ext-diff", "-U3"]
    if staged:
        argv.append("--cached")
    argv.append("--")
    if path:
        argv.append(path)
    cwd = root(cwd)   # paths are the repository's, whatever folder inside it was given
    out = _git(argv, cwd)
    files = _parse_diff(out)
    if not staged:
        for f in _untracked_diff(cwd):
            if path is None or f["path"] == path:
                files.append(f)
    return files


def _parse_diff(out):
    """Split unified-diff output into per-file dicts."""
    files = []
    current = None
    hunk = None
    old_line = new_line = 0
    lines = out.split("\n")
    for line in lines:
        if line.startswith("diff --git "):
            # diff --git a/old b/new  (paths may contain spaces; split on " b/")
            rest = line[len("diff --git "):]
            head, sep, tail = rest.rpartition(" b/")
            old_path = head[2:] if head.startswith("a/") else head
            new_path = tail if sep else old_path
            current = {
                "path": new_path or None,
                "old_path": old_path or None,
                "added": 0,
                "deleted": 0,
                "binary": False,
                "hunks": [],
            }
            files.append(current)
            hunk = None
            continue
        if current is None:
            continue
        if line.startswith("rename from ") or line.startswith("rename to "):
            continue
        if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current["binary"] = True
            continue
        if line.startswith("--- "):
            old = line[4:].split("\t")[0]
            current["old_path"] = old[2:] if old.startswith("a/") else old
            continue
        if line.startswith("+++ "):
            new = line[4:].split("\t")[0]
            current["path"] = new[2:] if new.startswith("b/") else new
            if current["path"] == "/dev/null":
                current["path"] = None
            continue
        if line.startswith("@@"):
            # @@ -old_start[,count] +new_start[,count] @@ [context]
            try:
                old_part = line.split("-")[1].split(" ")[0]
                new_part = line.split("+")[1].split(" ")[0]
                old_start = int(old_part.split(",")[0])
                new_start = int(new_part.split(",")[0])
            except (IndexError, ValueError):
                old_start = new_start = 0
            old_line, new_line = old_start, new_start
            hunk = {
                "header": line,
                "old_start": old_start,
                "new_start": new_start,
                "lines": [],
            }
            current["hunks"].append(hunk)
            continue
        if hunk is None:
            continue
        if line.startswith("+"):
            hunk["lines"].append(
                {"kind": "+", "text": line[1:], "old": None, "new": new_line}
            )
            new_line += 1
            current["added"] += 1
        elif line.startswith("-"):
            hunk["lines"].append(
                {"kind": "-", "text": line[1:], "old": old_line, "new": None}
            )
            old_line += 1
            current["deleted"] += 1
        elif line.startswith(" "):
            hunk["lines"].append(
                {"kind": " ", "text": line[1:], "old": old_line, "new": new_line}
            )
            old_line += 1
            new_line += 1
    for f in files:
        if f["path"] is None and f["old_path"]:
            f["path"] = f["old_path"]
    return [f for f in files if f["path"] is not None or f["old_path"] is not None]


def _untracked_diff(cwd):
    """Untracked files as all-added file diffs read from disk."""
    out = _git(["ls-files", "--others", "--exclude-standard", "-z"], cwd)
    result = []
    for rel in out.split("\0"):
        if not rel:
            continue
        full = os.path.join(cwd, rel)
        try:
            with open(full, "rb") as fh:
                data = fh.read(UNTRACKED_LIMIT + 1)
        except OSError:
            continue
        binary = b"\0" in data[:8192]
        if binary or len(data) > UNTRACKED_LIMIT:   # no lines for a binary or a huge new file, just its name
            result.append({"path": rel, "old_path": None, "added": 0, "deleted": 0, "binary": binary, "hunks": []})
            continue
        text = data.decode("utf-8", "replace")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        hunks = []
        if lines:
            header = "@@ -0,0 +1,%d @@" % len(lines)
            hunks.append(
                {
                    "header": header,
                    "old_start": 0,
                    "new_start": 1,
                    "lines": [
                        {"kind": "+", "text": t, "old": None, "new": n + 1}
                        for n, t in enumerate(lines)
                    ],
                }
            )
        result.append(
            {
                "path": rel,
                "old_path": None,
                "added": len(lines),
                "deleted": 0,
                "binary": binary,
                "hunks": hunks,
            }
        )
    return result


def _comments_path(cwd):
    # .git is a file in a worktree: ask git where its folder is
    return os.path.join(_git(["rev-parse", "--absolute-git-dir"], cwd).strip(), COMMENTS_FILE)


def _load_comments(cwd):
    try:
        p = _comments_path(cwd)
    except GitError:   # not a repository: no comments
        return []
    if not os.path.exists(p):
        return []
    with open(p, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _save_comments(cwd, comments_list):
    p = _comments_path(cwd)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(comments_list, fh, ensure_ascii=False)
    os.replace(tmp, p)


def add_comment(cwd, path, line, text, side="new"):
    """Add a review comment; returns the comment dict."""
    comments_list = _load_comments(cwd)
    comment = {
        "id": secrets.token_hex(4),
        "path": path,
        "line": line,
        "side": side,
        "text": text,
        "time": time.time(),
        "resolved": False,
    }
    comments_list.append(comment)
    _save_comments(cwd, comments_list)
    return comment


def comments(cwd, path=None, all=False):
    """List comments for path (None for all); only unresolved unless all=True."""
    comments_list = _load_comments(cwd)
    if path is not None:
        comments_list = [c for c in comments_list if c["path"] == path]
    if not all:
        comments_list = [c for c in comments_list if not c["resolved"]]
    return comments_list


def resolve_comment(cwd, id):
    """Mark a comment resolved; True when it existed and was resolved."""
    comments_list = _load_comments(cwd)
    found = False
    for c in comments_list:
        if c["id"] == id:
            c["resolved"] = True
            found = True
    if found:
        _save_comments(cwd, comments_list)
    return found


def review_prompt(cwd):
    """Unresolved comments as a message to the agent; '' when none."""
    unresolved = comments(cwd)
    if not unresolved:
        return ""
    groups = {}
    order = []
    for c in unresolved:
        if c["path"] not in groups:
            groups[c["path"]] = []
            order.append(c["path"])
        groups[c["path"]].append(c)
    parts = ["Review comments on your changes:"]
    for path in order:
        parts.append(path + ":")
        for c in groups[path]:
            parts.append("- line %s: %s" % (c["line"], c["text"]))
    return "\n".join(parts)


def commit(cwd, message, paths=None):
    """Stage paths (or everything), commit; returns {sha, summary}."""
    message = (message or "").strip()
    if not message:
        raise GitError("empty commit message")
    if paths:
        _git(["add", "--"] + list(paths), cwd)
    else:
        _git(["add", "-A"], cwd)
    staged = _git(["diff", "--cached", "--name-only"], cwd)
    if not staged.strip():
        raise GitError("nothing to commit")
    out = _git(["commit", "-m", message], cwd)
    # first line looks like: [main (root-commit) abc1234] summary
    m = re.search(r"\[[^\]]*\s([0-9a-f]{7,40})\]", out)
    sha = m.group(1) if m else ""
    summary = message.splitlines()[0]
    return {"sha": sha, "summary": summary}


def branch(cwd, name):
    """Create and switch to a new branch; returns the branch name."""
    _git(["check-ref-format", "--branch", name], cwd)
    _git(["switch", "-c", name], cwd)
    return name


def current_branch(cwd):
    """Current branch name, '' when detached."""
    name = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd).strip()
    return "" if name == "HEAD" else name


def _refuse_if_main(cwd):
    name = current_branch(cwd)
    if name in REFUSE_BRANCHES:
        raise GitError(
            "refusing to push on %s; create a feature branch first" % name
        )
    if not name:
        raise GitError("detached HEAD; create a branch first")
    return name


def push(cwd, remote="origin"):
    """Push the current branch with an explicit refspec and -u; returns stdout."""
    name = _refuse_if_main(cwd)
    out, _ = _run(
        ["git", "push", "-u", remote, "refs/heads/%s:refs/heads/%s" % (name, name)],
        cwd,
    )
    return out


def pull_request(cwd, title, body, base=None, account=None):
    """Open a pull request with gh pr create; returns the PR URL."""
    _refuse_if_main(cwd)
    env = None
    if account:
        out, _ = _run(["gh", "auth", "token", "--user", account], cwd)
        env = dict(os.environ)
        env["GH_TOKEN"] = out.strip()
    argv = ["gh", "pr", "create", "--title", title, "--body", body]
    if base:
        argv += ["--base", base]
    out, _ = _run(argv, cwd, env)
    return out.strip()
