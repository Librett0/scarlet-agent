"""tools.py - the tools of the local Qwen harness (standard library only).

Used by remote.py (the plain chat on the phone page) and by the MCP servers (mcp_tools.py for the Codex agent,
mcp_local_qwen.py for Claude Code / Codex). Everything heavy runs only while it is needed:
  - web_search: SearXNG (~80 MB) is started on the first search and stopped after 10 idle minutes;
  - read_page: reader.py (trafilatura, Lightpanda for JavaScript pages) runs as a short-lived process;
  - memory and chat search: SQLite FTS5 built in memory per search from the files (no index to keep in sync).

Interface: SCHEMAS (OpenAI function tools), run(name, args) -> str, memory_index() -> str.
"""
import ctypes
import datetime
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import github_tools
import paths
import settings
import browser
import compose
import sandbox

HOME = os.path.expanduser("~")
VENV_PY = f"{paths.VENV}/bin/python"
MEMORY = paths.MEMORY
CHATS = paths.CHATS
SEARX_PORT = 8888
SEARX_IDLE = 600            # seconds without a search before SearXNG is stopped
SEARX_STAMP = paths.SEARX_STAMP
MAX_RESULT = 12000          # characters of one tool result the model gets
FOLDERS_FILE = paths.FOLDERS_CONF
SECRET = re.compile(r"(^|/)(\.env(\.|$)|\.ssh/|\.gnupg/|id_[a-z0-9]+$|[^/]*\.(pem|key|p12|pfx|kdbx)$|credentials|secrets?\.)", re.I)

SCHEMAS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the internet. Returns titles, links and snippets. Use it for anything recent, prices, "
                       "news, docs, or facts you are not sure about; then read_page the best links. Write the query in "
                       "the language of the primary source (usually English), not in the language of the chat.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "the search query, usually in English"},
            "language": {"type": "string", "description": "result language: 'en' (default), or e.g. 'bg', 'de' for local "
                                                          "matters of that country, 'all' for any"},
            "max_results": {"type": "integer", "description": "1-10, default 8"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_page",
        "description": "Read one web page as clean text (JavaScript pages are rendered). Use links from web_search or "
                       "from the user.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "memory_save",
        "description": "Remember a durable fact about the user for future chats: preferences, projects, hardware, "
                       "people, decisions. One fact per call. Saving with an existing title replaces it. Do it on your "
                       "own when you learn something lasting, and whenever the user asks you to remember.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "short name of the fact, e.g. 'PC hardware'"},
            "text": {"type": "string", "description": "the fact, self-contained, 1-5 sentences"}}, "required": ["title", "text"]}}},
    {"type": "function", "function": {
        "name": "memory_search",
        "description": "Search what you remember about the user (the saved facts, full text).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "memory_forget",
        "description": "Delete a remembered fact by its title, when it is wrong or the user asks to forget it.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}}},
    {"type": "function", "function": {
        "name": "chat_search",
        "description": "Search the user's earlier chats with you (text of questions and answers).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
]
SCHEMAS += [
    {"type": "function", "function": {
        "name": "run_python",
        "description": "Run Python 3.12 in a sandbox (no internet, 2 GB, 60 s by default) with numpy, pandas, matplotlib, "
                       "scipy, sympy, openpyxl, pypdf and python-docx. Use it for any calculation (never do arithmetic "
                       "in your head), data analysis, charts and file conversion. Files the user attached are in in/ "
                       "(e.g. in/data.csv). Charts already match the page (dark, its font and colours); save them with "
                       "plt.savefig('name.png') and give a line drawn over bars its own color='#e8e8e8'; "
                       "files you save are kept for this chat and the result tells you how to show them. Print what you "
                       "need to see.",
        "parameters": {"type": "object", "properties": {
            "code": {"type": "string", "description": "the whole program"},
            "timeout": {"type": "integer", "description": "seconds, 5-300, default 60"}}, "required": ["code"]}}},
    {"type": "function", "function": {
        "name": "files_search",
        "description": "Search the text of files in the folders the user shared with you (ripgrep, case-smart). "
                       "Returns matching lines with paths. With names=true it matches file names instead.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "words or a regular expression"},
            "folder": {"type": "string", "description": "one of the shared folders or a folder inside one; default all"},
            "glob": {"type": "string", "description": "limit to files like '*.py' or '*.md'"},
            "names": {"type": "boolean", "description": "match file names, not contents"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "file_read",
        "description": "Read a text file from the shared folders, with line numbers (use files_search to find it).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "absolute path"},
            "start": {"type": "integer", "description": "first line, default 1"},
            "lines": {"type": "integer", "description": "how many lines, default 250, max 800"}}, "required": ["path"]}}},
]
FILE_TOOLS = {"files_search", "file_read"}
SCHEMAS += [compose.PLAN_SCHEMA]
SCHEMAS += browser.SCHEMAS   # a real browser, started on the first call and stopped when idle (browser.py)
BROWSER_TOOLS = {s["function"]["name"] for s in browser.SCHEMAS}
SCHEMAS += github_tools.SCHEMAS
try:   # the user's messenger chats (messages.py): offered only while at least one chat is allowed
    import messages
    SCHEMAS += messages.SCHEMAS
    MESSAGE_TOOLS = {s["function"]["name"] for s in messages.SCHEMAS}
except ImportError:
    messages, MESSAGE_TOOLS = None, set()
_messages = {"store": None}


def message_store():
    if messages and _messages["store"] is None:
        _messages["store"] = messages.Store()
    return _messages["store"]


def messages_allowed():
    try:
        return bool(message_store() and message_store().chats(only_allowed=True))
    except Exception:
        return False
NAMES = {s["function"]["name"] for s in SCHEMAS}


def schemas():
    """The tools to offer right now: GitHub only while an account is picked on the phone page, the file tools only
    while at least one folder is shared."""
    hidden = set()
    if github_tools.account() == "off":
        hidden |= set(github_tools.FUNCTIONS)
    if not folders():
        hidden |= FILE_TOOLS
    if MESSAGE_TOOLS and not messages_allowed():
        hidden |= MESSAGE_TOOLS
    if not settings.get().get("browser", True):
        hidden |= BROWSER_TOOLS
    return [s for s in SCHEMAS if s["function"]["name"] not in hidden]


_local = threading.local()


def last_files():
    """Files the last run_python in this thread wrote: [{"name", "url", "size"}]."""
    return getattr(_local, "files", [])


def run(name, args, box="scratch"):
    """One tool call -> its result as text (errors start with "error:"), never raises. `box` is the chat's sandbox."""
    _local.files = []
    if name not in NAMES:
        return f"error: no tool called {name}"
    if not isinstance(args, dict):
        return "error: bad arguments (expected a JSON object)"
    if name in MESSAGE_TOOLS:
        try:
            out = messages.run(name, args, store=message_store())
        except Exception as error:   # a tool must never break the chat
            return f"error: {type(error).__name__}: {error}"[:500]
        return out if len(out) <= MAX_RESULT else out[:MAX_RESULT] + "\n…[cut]"
    if name == "update_plan":
        return compose.plan_run(args)
    if name in BROWSER_TOOLS:
        out = browser.run(name, args)
        if name == "browser_screenshot" and not out.startswith("error:"):
            found = re.search(r"(/\S+\.png)", out)
            shot = found.group(1) if found else ""
            if shot and os.path.isfile(shot):   # into the chat's box, so the chat shows it; the server lets the model see it
                work = sandbox.box(box)
                name = "browser-" + os.path.basename(shot)
                shutil.copyfile(shot, os.path.join(work, name))
                _local.files = [{"name": name, "url": f"/sandbox/{os.path.basename(work)}/{name}", "size": os.path.getsize(shot), "path": shot, "image": True}]
        return out if len(out) <= MAX_RESULT else out[:MAX_RESULT] + "\n…[cut]"
    try:
        fn = github_tools.FUNCTIONS.get(name) or globals()["_" + name]
        kwargs = {k: v for k, v in args.items() if isinstance(k, str)}
        if name == "run_python":
            kwargs["box"] = box
        out = fn(**kwargs)
    except TypeError as error:
        return f"error: bad arguments: {error}"
    except Exception as error:   # a tool must never break the chat
        return f"error: {type(error).__name__}: {error}"[:500]
    return out if len(out) <= MAX_RESULT else out[:MAX_RESULT] + f"\n…[cut: {len(out) - MAX_RESULT} more characters]"


# ---- web search: SearXNG on demand ----------------------------------------------------------------------
_searx = {"process": None, "lock": threading.Lock(), "starter": None}


def _spawn(argv, **kw):
    """Popen from one thread that lives as long as this process. PR_SET_PDEATHSIG follows the *thread* that
    forked: started from a request thread, SearXNG was killed as soon as that request finished."""
    if _searx["starter"] is None:
        jobs = _searx["starter"] = queue.Queue()

        def starter():
            while True:
                job = jobs.get()
                try:
                    job["process"] = subprocess.Popen(job["argv"], preexec_fn=_die_with_parent, **job["kw"])
                except OSError as error:
                    job["error"] = error
                job["done"].set()
        threading.Thread(target=starter, name="scarlet-starter", daemon=True).start()
    job = {"argv": argv, "kw": kw, "done": threading.Event()}
    _searx["starter"].put(job)
    job["done"].wait(15)
    if "error" in job or "process" not in job:
        raise RuntimeError(f"could not start {argv[0]}: {job.get('error')}")
    return job["process"]


def _die_with_parent():
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG: SearXNG goes when its starter goes
    except OSError:
        pass


def _searx_settings():
    """SearXNG's settings with this computer's own random secret key (made once, never in the repository)."""
    try:
        with open(paths.SEARXNG_SECRET) as f:
            secret = f.read().strip()
    except OSError:
        secret = ""
    if not secret:
        os.makedirs(os.path.dirname(paths.SEARXNG_SECRET), exist_ok=True)
        secret = secrets.token_hex(24)
        fd = os.open(paths.SEARXNG_SECRET, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secret)
    with open(paths.SEARXNG_SETTINGS) as f:
        text = f.read().replace("@SECRET@", secret)
    os.makedirs(os.path.dirname(paths.SEARXNG_RUN), exist_ok=True)
    with open(paths.SEARXNG_RUN, "w") as f:
        f.write(text)
    return paths.SEARXNG_RUN


def _searx_up():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{SEARX_PORT}/healthz", timeout=1.5) as r:
            return r.status == 200
    except OSError:
        return False


def _searx_touch():
    os.makedirs(os.path.dirname(SEARX_STAMP), exist_ok=True)
    with open(SEARX_STAMP, "w") as f:
        f.write(str(time.time()))


def _searx_ensure():
    _searx_touch()
    if _searx_up():
        return
    with _searx["lock"]:
        if _searx_up():
            return
        env = dict(os.environ, SEARXNG_SETTINGS_PATH=_searx_settings(), PYTHONWARNINGS="ignore")
        # cwd "/": a folder named like a package in the caller's directory must not shadow SearXNG's own
        _searx["process"] = _spawn([VENV_PY, "-m", "searx.webapp"], env=env, cwd="/", stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        threading.Thread(target=_searx_reaper, args=(_searx["process"],), daemon=True).start()
        for _ in range(80):
            if _searx_up():
                return
            if _searx["process"].poll() is not None:
                raise RuntimeError("the search engine (SearXNG) did not start")
            time.sleep(0.25)
        raise RuntimeError("the search engine (SearXNG) did not start in 20 s")


def _searx_reaper(process):
    while process.poll() is None:
        time.sleep(30)
        try:
            idle = time.time() - float(open(SEARX_STAMP).read())
        except (OSError, ValueError):
            idle = SEARX_IDLE + 1
        if idle > SEARX_IDLE:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()


def _web_search(query, max_results=8, language="en"):
    query = str(query).strip()
    if not query:
        return "error: empty query"
    _searx_ensure()
    lang = str(language or "en").strip().lower()
    lang = lang if re.match(r"^(all|[a-z]{2}(-[a-z]{2})?)$", lang) else "en"
    url = f"http://127.0.0.1:{SEARX_PORT}/search?" + urllib.parse.urlencode({"q": query, "format": "json", "language": lang})
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.load(r)
    results = data.get("results") or []
    if not results:
        return f"No results for: {query}"
    lines = []
    for i, item in enumerate(results[:max(1, min(int(max_results or 8), 10))], 1):
        snippet = re.sub(r"\s+", " ", item.get("content") or "").strip()
        date = (item.get("publishedDate") or "")[:10]
        lines.append(f"{i}. {item.get('title', '').strip()}\n   {item.get('url')}" + (f"  ({date})" if date else "")
                     + (f"\n   {snippet[:300]}" if snippet else ""))
    return "\n".join(lines)


# ---- one page ------------------------------------------------------------------------------------------
def _public_url(url):
    """Only public http(s) addresses: the model must not read this computer's own services."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("only http(s) links can be read")
    for info in socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError("this address is on the local network, it cannot be read")


def _read_page(url):
    url = str(url).strip()
    _public_url(url)
    out = subprocess.run([VENV_PY, "-W", "ignore", os.path.join(paths.CODE, "scarlet", "reader.py"), url], capture_output=True, text=True, timeout=60)
    try:
        page = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return f"error: the page could not be read ({out.stderr.strip()[-200:]})"
    if page.get("error"):
        return "error: " + page["error"]
    return f"# {page.get('title') or page['url']}\n{page['url']}\n\n{page['text']}"


# ---- memory: Markdown files, searched with FTS5 ------------------------------------------------------
def _slug(title):
    s = re.sub(r"[^\w]+", "-", str(title).strip().lower(), flags=re.U).strip("-")
    return s[:60] or "fact"


def _memories():
    found = []
    try:
        names = sorted(os.listdir(MEMORY))
    except OSError:
        return found
    for name in names:
        if name.endswith(".md"):
            try:
                with open(os.path.join(MEMORY, name)) as f:
                    raw = f.read()
            except OSError:
                continue
            head, _, body = raw.partition("\n")
            found.append({"file": name, "title": head.lstrip("# ").strip(), "text": body.strip()})
    return found


def _memory_save(title, text):
    title, text = str(title).strip(), str(text).strip()
    if not title or not text:
        return "error: title and text are both needed"
    os.makedirs(MEMORY, exist_ok=True)
    path = os.path.join(MEMORY, _slug(title) + ".md")
    existed = os.path.exists(path)
    with open(path + ".tmp", "w") as f:
        f.write(f"# {title}\n{text}\n\n_saved {datetime.date.today().isoformat()}_\n")
    os.replace(path + ".tmp", path)
    return ("Updated" if existed else "Saved") + f": {title}"


def _memory_forget(title):
    path = os.path.join(MEMORY, _slug(title) + ".md")
    if not os.path.exists(path):
        hits = [m for m in _memories() if m["title"].lower() == str(title).strip().lower()]
        if not hits:
            return f"error: nothing remembered under '{title}'"
        path = os.path.join(MEMORY, hits[0]["file"])
    os.remove(path)
    return f"Forgot: {title}"


def _fts_query(text):
    """Free text -> an FTS5 OR query; long words match by their stem (Russian endings vary)."""
    words = [w for w in re.findall(r"\w+", str(text).lower(), flags=re.U) if len(w) > 1][:12]
    terms = []
    for w in words:
        terms.append('"' + w[:max(4, len(w) * 2 // 3)] + '"*' if len(w) >= 6 else '"' + w + '"')
    return " OR ".join(terms)


def _rank(rows, query, limit):
    """rows: [(key, title, text)] -> best matches [(key, title, snippet)]."""
    q = _fts_query(query)
    if not q or not rows:
        return []
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(key UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2')")
    db.executemany("INSERT INTO t VALUES (?,?,?)", rows)
    try:
        return db.execute("SELECT key, title, snippet(t, 2, '**', '**', ' … ', 24) FROM t WHERE t MATCH ? "
                          "ORDER BY bm25(t, 0, 3.0, 1.0) LIMIT ?", (q, limit)).fetchall()
    except sqlite3.OperationalError:
        return []


def _memory_search(query):
    facts = _memories()
    hits = _rank([(m["file"], m["title"], m["text"]) for m in facts], query, 8)
    if not hits:
        return "Nothing remembered about that." if facts else "Nothing is remembered yet."
    by_file = {m["file"]: m for m in facts}
    return "\n\n".join(f"## {by_file[k]['title']}\n{by_file[k]['text']}" for k, _, _ in hits)


# ---- Python and the user's files ---------------------------------------------------------------------------------
def _run_python(code, box="scratch", timeout=60):
    text, made = sandbox.run_python(code, box, timeout)
    _local.files = made
    return text


def folders():
    """The folders the user shared with the chat (gear sheet on the phone page)."""
    try:
        with open(FOLDERS_FILE) as f:
            return [p for p in json.load(f).get("folders", []) if os.path.isdir(p)]
    except (OSError, ValueError, AttributeError):
        return []


def set_folders(paths):
    keep = []
    for p in paths:
        p = os.path.realpath(os.path.expanduser(str(p)))
        if not os.path.isdir(p) or p in ("/", HOME) or SECRET.search(p + "/"):
            raise ValueError(f"not a folder that can be shared: {p}")
        keep.append(p)
    os.makedirs(os.path.dirname(FOLDERS_FILE), exist_ok=True)
    with open(FOLDERS_FILE, "w") as f:
        json.dump({"folders": sorted(set(keep))}, f, indent=1)
    return folders()


def _shared(path):
    """The real path if it lies inside a shared folder and is not a secret, else None."""
    real = os.path.realpath(os.path.expanduser(str(path)))
    for base in folders():
        if (real == base or real.startswith(base + "/")) and not SECRET.search(real):
            return real
    return None


def _files_search(query, folder=None, glob=None, names=False):
    roots = folders()
    if not roots:
        return "error: no folders are shared (the user shares them in the gear sheet)"
    if folder:
        one = _shared(folder)
        if not one:
            return f"error: {folder} is not inside a shared folder; shared: {', '.join(roots)}"
        roots = [one]
    common = ["--hidden", "-g", "!.git", "-g", "!node_modules", "-g", "!target", "-g", "!*venv*", "-g", "!__pycache__", "-g", "!site-packages",
              "-g", "!*.lock", "-g", "!.env*", "-g", "!*.pem", "-g", "!*.key", "--max-filesize", "2M"]
    if glob:
        common += ["-g", str(glob)]
    if names:
        out = subprocess.run(["rg", "--files", *common, *roots], capture_output=True, text=True, timeout=30).stdout
        rx = re.compile(re.escape(str(query)), re.I)
        hits = [line for line in out.splitlines() if rx.search(os.path.basename(line))][:120]
        return "\n".join(hits) or "no file names match"
    out = subprocess.run(["rg", "-n", "-S", "--max-count", "6", "--max-columns", "240", "--max-columns-preview",
                          *common, "--", str(query), *roots], capture_output=True, text=True, timeout=30).stdout
    lines = [l for l in out.splitlines() if not SECRET.search(l.split(":", 1)[0])]
    if not lines:
        return "nothing found"
    more = f"\n…[{len(lines) - 150} more lines; narrow the search]" if len(lines) > 150 else ""
    return "\n".join(lines[:150]) + more


def _file_read(path, start=1, lines=250):
    real = _shared(path)
    if not real:
        return f"error: {path} is not inside a shared folder ({', '.join(folders()) or 'none shared'})"
    if not os.path.isfile(real):
        return f"error: not a file: {real}"
    start, lines = max(1, int(start or 1)), max(1, min(int(lines or 250), 800))
    with open(real, "rb") as f:
        head = f.read(4096)
    if b"\0" in head:
        return "error: a binary file"
    out = []
    with open(real, errors="replace") as f:
        for n, line in enumerate(f, 1):
            if n >= start + lines:
                out.append(f"…[more lines after {n - 1}]")
                break
            if n >= start:
                out.append(f"{n:>5}  {line.rstrip()}")
    return f"{real}\n" + ("\n".join(out) or "(empty, or start is past the end)")


def memory_index(limit=60):
    """The titles of what is remembered, for the start of every chat."""
    facts = _memories()
    if not facts:
        return ""
    lines = [f"- {m['title']}: {m['text'].splitlines()[0][:110]}" for m in facts[:limit]]
    more = f"\n(+{len(facts) - limit} more, use memory_search)" if len(facts) > limit else ""
    return "What you remember about the user (memory_search for details):\n" + "\n".join(lines) + more


# ---- earlier chats ---------------------------------------------------------------------------------------
def _chat_search(query):
    rows = []
    try:
        names = os.listdir(CHATS)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(CHATS, name)) as f:
                chat = json.load(f)
        except (OSError, ValueError):
            continue
        day = datetime.date.fromtimestamp(chat.get("updated") or 0).isoformat()
        for i, m in enumerate(chat.get("messages") or []):
            if m.get("content"):
                rows.append((f"{chat.get('id')}:{i}", f"{chat.get('title', '')} ({day}, {m['role']})", m["content"]))
    hits = _rank(rows, query, 8)
    if not hits:
        return "No earlier chat mentions that."
    return "\n\n".join(f"- {title}: {snippet}" for _, title, snippet in hits)
