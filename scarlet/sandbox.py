"""sandbox.py - Python for the local model, and reading the files the user sends, in a box.

run_python(code, key): the code runs in bubblewrap with no network, the system read-only, and one writable folder
per chat (~/.cache/scarlet/sandbox/<key>, seen inside as /work; files the user attached are in /work/in). A systemd
scope caps it at 2 GB of RAM and a timeout at 60 s (up to 300). numpy, pandas, matplotlib, scipy, sympy, openpyxl,
pypdf and python-docx are installed (sandbox-venv). Files it writes to /work are served to the page at
/sandbox/<key>/<name>, so a chart shows in the chat.

extract(path): the text of an attached file (PDF, DOCX, XLSX, CSV, text, code), made in the same box, because a
document from anywhere is not trusted.
"""
import json
import os
import re
import shutil
import subprocess
import time

import paths

HOME = os.path.expanduser("~")
VENV = paths.SANDBOX_VENV
BOXES = paths.SANDBOX
KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
OUT_LIMIT = 8000
FONTS = os.environ.get("SCARLET_CHART_FONTS") or f"{HOME}/.local/share/fonts/scarlet"   # TTF fonts charts use (Commissioner looks like the page)
SHOWN = {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}


def _python_home():
    try:
        out = subprocess.run([f"{VENV}/bin/python", "-c", "import sys; print(sys.base_prefix)"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        return out or None
    except (OSError, subprocess.SubprocessError):
        return None


_BASE = None


def box(key):
    """The chat's folder (made if needed)."""
    if not KEY.match(str(key or "")):
        key = "scratch"
    path = os.path.join(BOXES, key)
    os.makedirs(os.path.join(path, "in"), exist_ok=True)
    return path


def _bwrap(work, argv, timeout, memory="2G"):
    global _BASE
    if _BASE is None:
        _BASE = _python_home() or ""
    cmd = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session",
           "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
           "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
           "--ro-bind", "/etc/fonts", "/etc/fonts", "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
           "--ro-bind-try", "/etc/localtime", "/etc/localtime",
           "--ro-bind", VENV, VENV]
    if _BASE:
        cmd += ["--ro-bind", _BASE, _BASE]
    cmd += ["--bind", work, "/work"]
    if os.path.isdir(FONTS):
        cmd += ["--ro-bind", FONTS, "/work/.local/share/fonts/page"]
    cmd += ["--chdir", "/work", "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev",
            "--clearenv", "--setenv", "HOME", "/work", "--setenv", "PATH", f"{VENV}/bin:/usr/bin",
            "--setenv", "MPLBACKEND", "Agg", "--setenv", "MPLCONFIGDIR", "/work/.mpl", "--setenv", "MATPLOTLIBRC", f"{VENV}/matplotlibrc", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "PYTHONUNBUFFERED", "1", "--setenv", "LANG", "C.UTF-8"] + argv
    capped = ["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={memory}", "-p", "MemorySwapMax=0",
              "timeout", "-k", "5", str(timeout)] + cmd
    try:
        run = subprocess.run(capped, capture_output=True, text=True, timeout=timeout + 30)
        return run.returncode, run.stdout, run.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as error:
        return 1, "", str(error)


def _snapshot(work):
    seen = {}
    for base, _dirs, names in os.walk(work):
        for name in names:
            p = os.path.join(base, name)
            try:
                seen[p] = os.stat(p).st_mtime_ns
            except OSError:
                pass
    return seen


def run_python(code, key="scratch", timeout=60):
    """Runs code; returns (text for the model, [{"name", "url", "size"}] of the files it made or changed)."""
    work = box(key)
    timeout = max(5, min(int(timeout or 60), 300))
    script = os.path.join(work, ".run.py")
    with open(script, "w") as f:
        f.write(str(code))
    before = _snapshot(work)
    began = time.time()
    code_, out, err = _bwrap(work, [f"{VENV}/bin/python", "/work/.run.py"], timeout)
    took = time.time() - began
    after = _snapshot(work)
    made = []
    for p, mtime in sorted(after.items()):
        rel = os.path.relpath(p, work)
        if rel.startswith(".") or rel.startswith("in/") or before.get(p) == mtime:
            continue
        made.append({"name": rel, "url": f"/sandbox/{os.path.basename(work)}/{rel}", "size": os.path.getsize(p)})
    text = (out or "") + (("\n[stderr]\n" + err) if err.strip() else "")
    if len(text) > OUT_LIMIT:
        text = text[: OUT_LIMIT // 2] + f"\n…[{len(text) - OUT_LIMIT} characters cut]…\n" + text[-OUT_LIMIT // 2:]
    status = ("timed out after %d s" % timeout) if code_ == 124 else ("killed (most likely over the 2 GB memory limit)" if code_ in (137, 143, -9, -15) else f"exit {code_}")
    lines = [f"{status} in {took:.1f} s", text.strip() or "(no output)"]
    if made:
        lines.append("Files written: " + ", ".join(f"{m['name']} ({m['url']})" for m in made))
        pics = [m for m in made if os.path.splitext(m["name"])[1].lower() in SHOWN]
        if pics:
            lines.append("Show a picture in your answer with Markdown: " + " ".join(f"![{m['name']}]({m['url']})" for m in pics)
                         + ". This picture is the chart: do not draw the same data again as a widget.")
    return "\n".join(lines), made


EXTRACT = r'''
import json, os, sys
path = sys.argv[1]; ext = os.path.splitext(path)[1].lower(); out = []; meta = {}
try:
    if ext == ".pdf":
        from pypdf import PdfReader
        r = PdfReader(path); meta["pages"] = len(r.pages)
        for i, p in enumerate(r.pages, 1):
            out.append(f"[page {i}]\n" + (p.extract_text() or ""))
    elif ext == ".docx":
        import docx
        d = docx.Document(path)
        out += [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                out.append(" | ".join(c.text for c in row.cells))
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        for ws in wb.worksheets:
            out.append(f"[sheet {ws.title}]")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 400: out.append("…"); break
                out.append(" | ".join("" if v is None else str(v) for v in row))
    elif ext in (".csv", ".tsv"):
        import pandas as pd
        df = pd.read_csv(path, sep="\t" if ext == ".tsv" else None, engine="python")
        meta["rows"], meta["columns"] = int(df.shape[0]), int(df.shape[1])
        out.append(f"{df.shape[0]} rows x {df.shape[1]} columns: {', '.join(map(str, df.columns))}")
        out.append(df.head(60).to_csv(index=False))
        if df.shape[0] > 60: out.append(f"… {df.shape[0] - 60} more rows")
    else:
        with open(path, "rb") as f: raw = f.read(2_000_000)
        if b"\0" in raw[:4096]: raise ValueError("a binary file")
        out.append(raw.decode("utf-8", "replace"))
except Exception as e:
    print(json.dumps({"error": f"{type(e).__name__}: {e}"})); sys.exit()
print(json.dumps({"text": "\n".join(out), **meta}))
'''


def extract(path, key="scratch"):
    """{"text", "pages"?, "rows"?} or {"error"} for an attached file; the file is copied to the chat's /work/in."""
    work = box(key)
    name = os.path.basename(path)
    inside = os.path.join(work, "in", name)
    if not os.path.exists(inside):
        shutil.copyfile(path, inside)
    cache = path + ".extract.json"
    try:
        with open(cache) as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    code, out, err = _bwrap(work, [f"{VENV}/bin/python", "-c", EXTRACT, f"/work/in/{name}"], 90, memory="1G")
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        data = {"error": (err or out or f"exit {code}").strip()[:300]}
    try:
        with open(cache, "w") as f:
            json.dump(data, f)
    except OSError:
        pass
    return data


def attach(path, key):
    """Makes sure an attached file is in the chat's /work/in (a chat made after the upload gets it later)."""
    inside = os.path.join(box(key), "in", os.path.basename(path))
    if os.path.exists(path) and not os.path.exists(inside):
        shutil.copyfile(path, inside)
