"""github_tools.py - read-only GitHub for the local Qwen harness, through the gh CLI with the account picked on the
phone page (~/.config/scarlet/github.json: {"account": "<login>" | "off"}). Real files, issues, PRs and diffs of the
account's repositories, private ones included. Nothing here writes: only `gh api` GETs and `gh search`.

Imported by tools.py: SCHEMAS, FUNCTIONS (name -> callable), account(), accounts(), set_account().
"""
import base64
import json
import os
import re
import subprocess
import time
import urllib.parse

import paths

HOME = os.path.expanduser("~")
CONF = paths.GITHUB_CONF
DEFAULT = "off"   # GitHub tools stay off until an account is picked in the app (or github.json names one)
REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_tokens = {}


_known = {"list": None, "at": 0.0}


def accounts():
    """The GitHub logins gh knows on this computer (asked again after 5 minutes: `gh auth status` takes ~1 s)."""
    if _known["list"] is None or time.time() - _known["at"] > 300:
        out = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=20)
        _known.update(list=re.findall(r"Logged in to github\.com account (\S+)", out.stdout + out.stderr), at=time.time())
    return _known["list"]


def account():
    try:
        with open(CONF) as f:
            return json.load(f).get("account") or DEFAULT
    except (OSError, ValueError):
        return DEFAULT


def set_account(login):
    if login != "off" and login not in accounts():
        raise ValueError(f"gh has no account {login}")
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    with open(CONF + ".tmp", "w") as f:
        json.dump({"account": login}, f)
    os.replace(CONF + ".tmp", CONF)
    _tokens.clear()


def _token(login):
    hit = _tokens.get(login)
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    out = subprocess.run(["gh", "auth", "token", "--user", login], capture_output=True, text=True, timeout=20)
    if out.returncode != 0:
        raise RuntimeError(f"no token for {login}: {out.stderr.strip()[:200]}")
    _tokens[login] = (out.stdout.strip(), time.time())
    return _tokens[login][0]


def _gh(args, raw=False):
    login = account()
    if login == "off":
        raise RuntimeError("GitHub is switched off in the phone page settings")
    env = dict(os.environ, GH_TOKEN=_token(login), GH_PROMPT_DISABLED="1", NO_COLOR="1")
    out = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=45, env=env, stdin=subprocess.DEVNULL)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:400])
    return out.stdout if raw else json.loads(out.stdout or "null")


def _api(path, **params):
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return _gh(["api", "-X", "GET", path + ("?" + query if query else "")])


def _repo(repo):
    repo = str(repo).strip().removeprefix("https://github.com/").strip("/")
    if not REPO.match(repo):
        raise ValueError("repo must look like owner/name")
    return repo


def _path(path):
    path = str(path or "").strip().strip("/")
    if ".." in path.split("/"):
        raise ValueError("bad path")
    return urllib.parse.quote(path)


# ---- the tools -----------------------------------------------------------------------------------------
def github_repos(owner=""):
    args = ["repo", "list"] + ([str(owner)] if owner else []) + ["--limit", "60", "--json",
            "nameWithOwner,description,visibility,updatedAt,primaryLanguage,isArchived"]
    rows = _gh(args)
    if not rows:
        return "No repositories."
    lines = [f"Repositories ({'account ' + account() if not owner else owner}):"]
    for r in rows:
        lang = (r.get("primaryLanguage") or {}).get("name") or ""
        lines.append(f"- {r['nameWithOwner']} [{r['visibility'].lower()}{', archived' if r.get('isArchived') else ''}] {lang} "
                     f"updated {r['updatedAt'][:10]}" + (f" — {r['description']}" if r.get("description") else ""))
    return "\n".join(lines)


def github_repo(repo):
    repo = _repo(repo)
    info = _api(f"repos/{repo}")
    lines = [f"# {info['full_name']} ({'private' if info.get('private') else 'public'})", info.get("description") or "",
             f"default branch {info.get('default_branch')}, language {info.get('language')}, {info.get('stargazers_count')} stars, "
             f"{info.get('open_issues_count')} open issues/PRs, pushed {str(info.get('pushed_at'))[:10]}", info.get("html_url", ""), "", "Top level:"]
    for e in _api(f"repos/{repo}/contents"):
        lines.append(f"  {'dir ' if e['type'] == 'dir' else 'file'} {e['name']}" + (f" ({e['size']} B)" if e["type"] == "file" else ""))
    try:
        readme = base64.b64decode(_api(f"repos/{repo}/readme")["content"]).decode(errors="replace")
        lines += ["", "README (start):", readme[:3000]]
    except RuntimeError:
        pass
    return "\n".join(lines)


def github_tree(repo, path="", ref="", recursive=False):
    repo = _repo(repo)
    if recursive:
        ref = ref or _api(f"repos/{repo}")["default_branch"]
        tree = _api(f"repos/{repo}/git/trees/{urllib.parse.quote(str(ref))}", recursive="1")
        prefix = str(path or "").strip("/")
        items = [t for t in tree.get("tree", []) if t["type"] == "blob" and (not prefix or t["path"].startswith(prefix + "/"))]
        shown = items[:500]
        return "\n".join(f"{t['path']} ({t.get('size', 0)} B)" for t in shown) + (f"\n… {len(items) - 500} more files" if len(items) > 500 else "")
    entries = _api(f"repos/{repo}/contents/{_path(path)}", ref=ref)
    if isinstance(entries, dict):
        return f"{path} is a file ({entries.get('size')} B): read it with github_file"
    return "\n".join(f"{'dir ' if e['type'] == 'dir' else 'file'} {e['path']}" + (f" ({e['size']} B)" if e["type"] == "file" else "") for e in entries) or "(empty)"


def github_file(repo, path, ref="", start_line=1, end_line=0):
    repo = _repo(repo)
    if not str(path or "").strip():
        raise ValueError("path is needed")
    query = "?" + urllib.parse.urlencode({"ref": ref}) if ref else ""
    text = _gh(["api", "-X", "GET", "-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/{_path(path)}{query}"], raw=True)
    if "\x00" in text[:4000]:
        return f"{path} is a binary file ({len(text)} bytes)"
    lines = text.splitlines()
    start = max(1, int(start_line or 1))
    end = int(end_line or 0) or min(len(lines), start + 399)
    body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, min(end, len(lines)) + 1))
    more = f"\n… lines {start}-{min(end, len(lines))} of {len(lines)}; ask for start_line={end + 1} to go on" if end < len(lines) else ""
    return f"{repo}/{path}{' @' + ref if ref else ''} ({len(lines)} lines)\n{body}{more}"


def github_issue(repo, number, diff=False):
    repo = _repo(repo)
    n = int(number)
    issue = _api(f"repos/{repo}/issues/{n}")
    is_pr = "pull_request" in issue
    lines = [f"# {'PR' if is_pr else 'Issue'} #{n}: {issue['title']} [{issue['state']}] by {issue['user']['login']} {issue['created_at'][:10]}",
             issue.get("html_url", ""), "", (issue.get("body") or "(no description)")[:6000]]
    comments = _api(f"repos/{repo}/issues/{n}/comments", per_page="50")
    for c in comments:
        lines += ["", f"--- {c['user']['login']} {c['created_at'][:10]}:", (c.get("body") or "")[:3000]]
    if is_pr:
        files = _api(f"repos/{repo}/pulls/{n}/files", per_page="100")
        lines += ["", f"Changed files ({len(files)}):"] + [f"  {f['status']} {f['filename']} +{f['additions']} -{f['deletions']}" for f in files]
        if diff:
            lines += ["", _gh(["pr", "diff", str(n), "-R", repo], raw=True)[:20000]]
    return "\n".join(lines)


def github_list(repo, what="issues", state="open", limit=20):
    repo = _repo(repo)
    limit = max(1, min(int(limit or 20), 100))
    if what in ("issues", "prs"):
        rows = _api(f"repos/{repo}/{'pulls' if what == 'prs' else 'issues'}", state=state or "open", per_page=str(limit))
        rows = [r for r in rows if what == "prs" or "pull_request" not in r]
        return "\n".join(f"#{r['number']} [{r['state']}] {r['title']} — {r['user']['login']} {r['updated_at'][:10]}" for r in rows) or f"No {state} {what}."
    if what == "commits":
        rows = _api(f"repos/{repo}/commits", per_page=str(limit))
        return "\n".join(f"{r['sha'][:8]} {r['commit']['author']['date'][:10]} {r['commit']['author']['name']}: {r['commit']['message'].splitlines()[0]}" for r in rows)
    if what == "releases":
        rows = _api(f"repos/{repo}/releases", per_page=str(limit))
        return "\n".join(f"{r['tag_name']} {str(r.get('published_at'))[:10]} {r.get('name') or ''}" for r in rows) or "No releases."
    if what == "branches":
        rows = _api(f"repos/{repo}/branches", per_page=str(limit))
        return "\n".join(r["name"] for r in rows)
    raise ValueError("what must be issues, prs, commits, releases or branches")


def github_search(query, kind="code", limit=10):
    limit = str(max(1, min(int(limit or 10), 30)))
    kind = kind if kind in ("code", "repos", "issues", "prs", "commits") else "code"
    if kind == "code":
        rows = _gh(["search", "code", str(query), "--limit", limit, "--json", "path,repository,textMatches"])
        out = []
        for r in rows:
            frag = " … ".join(m.get("fragment", "").strip().replace("\n", " ⏎ ")[:200] for m in r.get("textMatches") or [])[:400]
            out.append(f"{r['repository']['nameWithOwner']}/{r['path']}\n   {frag}")
        return "\n".join(out) or "No code found."
    if kind == "repos":
        rows = _gh(["search", "repos", str(query), "--limit", limit, "--json", "fullName,description,stargazersCount,updatedAt"])
        return "\n".join(f"{r['fullName']} ★{r['stargazersCount']} {r['updatedAt'][:10]} — {r.get('description') or ''}" for r in rows) or "No repositories found."
    if kind in ("issues", "prs"):
        rows = _gh(["search", kind, str(query), "--limit", limit, "--json", "repository,number,title,state,updatedAt"])
        return "\n".join(f"{r['repository']['nameWithOwner']}#{r['number']} [{r['state']}] {r['title']} {r['updatedAt'][:10]}" for r in rows) or "Nothing found."
    rows = _gh(["search", "commits", str(query), "--limit", limit, "--json", "repository,sha,commit"])
    return "\n".join(f"{r['repository']['fullName']} {r['sha'][:8]} {r['commit']['message'].splitlines()[0]}" for r in rows) or "No commits found."


FUNCTIONS = {f.__name__: f for f in (github_repos, github_repo, github_tree, github_file, github_issue, github_list, github_search)}
S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
SCHEMAS = [{"type": "function", "function": {"name": n, "description": d, "parameters": {"type": "object", "properties": p, "required": r}}} for n, d, p, r in (
    ("github_repos", "List GitHub repositories of the user's selected account (or of another owner/org).", {"owner": S}, []),
    ("github_repo", "Overview of a GitHub repo (owner/name): description, branch, top-level files, README.", {"repo": S}, ["repo"]),
    ("github_tree", "List files in a repo folder; recursive=true lists every file path (to find files).",
     {"repo": S, "path": S, "ref": {"type": "string", "description": "branch, tag or sha"}, "recursive": B}, ["repo"]),
    ("github_file", "Read a file from a GitHub repo with line numbers (400 lines per call; use start_line for more).",
     {"repo": S, "path": S, "ref": S, "start_line": I, "end_line": I}, ["repo", "path"]),
    ("github_issue", "Read an issue or pull request with its comments; for a PR also the changed files, and the diff when diff=true.",
     {"repo": S, "number": I, "diff": B}, ["repo", "number"]),
    ("github_list", "List a repo's issues, prs, commits, releases or branches.",
     {"repo": S, "what": {"type": "string", "enum": ["issues", "prs", "commits", "releases", "branches"]}, "state": {"type": "string", "enum": ["open", "closed", "all"]}, "limit": I}, ["repo"]),
    ("github_search", "Search GitHub: code (exact text in files), repos, issues, prs or commits. Code search syntax works, e.g. 'useState repo:owner/name'.",
     {"query": S, "kind": {"type": "string", "enum": ["code", "repos", "issues", "prs", "commits"]}, "limit": I}, ["query"]),
)]
