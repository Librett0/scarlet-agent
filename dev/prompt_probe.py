"""prompt_probe.py - how big is the prompt Codex sends the local model, for a given Codex home and thread settings?

Starts `codex app-server` with a copy of a Codex home whose model provider points at a fake model server on this
machine. The fake server records the first agent request and never answers; the probe then prints its size by part
(base instructions, developer messages, AGENTS.md, tools). Nothing reaches the real model.

  python3 dev/prompt_probe.py [--home ~/.codex-local] [--config '{"features": {...}}'] [--base FILE] [--dev FILE]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scarlet"))
import paths  # noqa: E402

CODEX = paths.codex_bin()
PORT = 18999
GOT = {}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(404); self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            data = json.loads(body)
        except ValueError:
            data = {}
        if data.get("tools") and "body" not in GOT:
            GOT["body"] = data
        self.send_response(500); self.end_headers()   # no answer: Codex gives up, the probe has what it needs


def est(text):
    return round(len(text) / 3.6)


def report(b):
    tools = b.get("tools") or []
    sizes = sorted(((t.get("name") or t.get("type"), est(json.dumps(t))) for t in tools), key=lambda x: -x[1])
    total = est(json.dumps(b.get("tools") or [])) + est(b.get("instructions") or "")
    print(f"instructions: ~{est(b.get('instructions') or '')}")
    print(f"tools: {len(tools)}, ~{sum(s for _, s in sizes)}  {sizes[:10]}")
    for i, item in enumerate(b.get("input") or []):
        text = "".join(p.get("text", "") for p in item.get("content") or [] if isinstance(p, dict)) if isinstance(item.get("content"), list) else ""
        total += est(text)
        heads = [l for l in text.splitlines() if re.match(r"^(#|<[a-z_]+>)", l)][:6]
        print(f"input[{i}] {item.get('role')}: ~{est(text)}  {heads}")
    print(f"TOTAL ~{total} tokens")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=os.path.expanduser("~/.codex-local"))
    ap.add_argument("--config", default="{}", help="thread/start config overrides, JSON")
    ap.add_argument("--base", help="file with baseInstructions")
    ap.add_argument("--dev", help="file with developerInstructions")
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--catalog", help="model catalog JSON to use instead of the home's")
    a = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tempfile.mkdtemp(prefix="scarlet-probe-")
    for name in os.listdir(a.home):
        src = os.path.join(a.home, name)
        if name in ("config.toml", "AGENTS.md", "skills", "models.json") or name.endswith(".json"):
            (shutil.copytree if os.path.isdir(src) else shutil.copyfile)(os.path.realpath(src), os.path.join(home, name))
    cfg = os.path.join(home, "config.toml")
    if os.path.exists(cfg):
        text = re.sub(r'base_url = "http://127\.0\.0\.1:\d+/v1"', f'base_url = "http://127.0.0.1:{PORT}/v1"', open(cfg).read())
        if a.catalog:
            text = re.sub(r'model_catalog_json = "[^"]*"', f'model_catalog_json = "{os.path.abspath(a.catalog)}"', text)
        open(cfg, "w").write(text)
    p = subprocess.Popen([CODEX, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         text=True, env=dict(os.environ, CODEX_HOME=home))
    n = [0]

    def call(method, params=None, wait=True):
        n[0] += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        while wait:
            m = json.loads(p.stdout.readline())
            if m.get("id") == n[0]:
                return m

    try:
        call("initialize", {"clientInfo": {"name": "probe", "version": "1"}, "capabilities": {"experimentalApi": True}})
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n"); p.stdin.flush()
        params = {"cwd": a.cwd, "approvalPolicy": "never", "sandbox": "workspace-write", "config": json.loads(a.config)}
        if a.base:
            params["baseInstructions"] = open(a.base).read()
        if a.dev:
            params["developerInstructions"] = open(a.dev).read()
        r = call("thread/start", params)
        if "result" not in r:
            raise SystemExit(f"thread/start: {r.get('error')}")
        call("turn/start", {"threadId": r["result"]["thread"]["id"], "input": [{"type": "text", "text": "hi", "text_elements": []}]}, wait=False)
        end = time.time() + 40
        while "body" not in GOT and time.time() < end:
            time.sleep(0.2)
        if "body" not in GOT:
            raise SystemExit("no agent request arrived in 40 s")
        report(GOT["body"])
        with open(os.path.join(tempfile.gettempdir(), "scarlet-probe-last.json"), "w") as f:
            json.dump(GOT["body"], f)
    finally:
        p.terminate()
        server.shutdown()
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
