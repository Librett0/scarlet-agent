"""browser.py - the client of browser_host.py: a browser the local model can see and drive, loaded only when needed.

The host (WebKitGTK in an offscreen window, a few hundred MB) is started on the first call, restarted if it died,
and stopped after `idle` seconds without calls. Calls are serialized. Interface like tools.py: SCHEMAS (OpenAI
function tools) and run(name, args) -> text for the model (errors start with "error:").
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse

import paths

HOST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_host.py")
TIMEOUTS = {"open": 40, "screenshot": 30}   # seconds per command; the rest use DEFAULT
# The live view: what the browser shows and where the AI cursor goes, for the app's browser pane. Each browser writes
# LIVE/<pid>.json (+ <pid>.jpg frames); the Scarlet server lists them. Frames are only taken while someone watches
# (the server touches WATCHED while the pane is open), so an unwatched browser costs nothing extra.
LIVE = os.path.join(paths.CACHE, "browser", "live")
WATCHED = os.path.join(LIVE, "watched")
GLIDE = 0.6          # seconds the cursor travels to an element before the action, while watched
FRAME_EVERY = 0.7    # seconds between frames of a watched, idle page (loading, animations)
ACTION_LABEL = {"open": "Opening", "click": "Clicking", "type": "Typing", "select": "Choosing", "scroll": "Scrolling",
                "back": "Going back", "forward": "Going forward", "read": "Reading", "snapshot": "Looking at the page",
                "screenshot": "Taking a screenshot"}


def watched():
    try:
        return time.time() - os.path.getmtime(WATCHED) < 3
    except OSError:
        return False
DEFAULT_TIMEOUT = 25
START_TIMEOUT = 30


def _public_url(url):
    import tools   # the same rule read_page uses
    tools._public_url(url)


class Browser:
    def __init__(self, idle=300, allow_local=False):
        self.idle = idle
        self.allow_local = allow_local
        self.lock = threading.RLock()
        self.process = None
        self.counter = 0
        self.last = 0.0
        self.timer = None
        self.state = {"pid": os.getpid(), "seq": 0, "clicks": 0, "open": False, "url": "", "title": "", "action": "",
                      "pointer": None, "frame": 0, "width": 1280, "height": 800}
        self.frame_at = 0.0

    # ---- the host process ----
    def alive(self):
        return self.process is not None and self.process.poll() is None

    def start(self):
        env = dict(os.environ)
        env.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")
        if not env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
            # started by a program that passes a short environment (Codex gives MCP servers only a few variables):
            # use the user's Wayland session if there is one
            run = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            sockets = sorted(n for n in os.listdir(run) if n.startswith("wayland-") and not n.endswith(".lock")) if os.path.isdir(run) else []
            if sockets:
                env.update(XDG_RUNTIME_DIR=run, WAYLAND_DISPLAY=sockets[0])
        self.process = subprocess.Popen([sys.executable, HOST], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
        line = self.readline(START_TIMEOUT)
        if not line or not json.loads(line).get("ready"):
            self.stop()
            raise RuntimeError("the browser did not start (is there a display?)")
        if self.timer is None:
            self.timer = threading.Thread(target=self.watch, name="scarlet-browser-idle", daemon=True)
            self.timer.start()

    def readline(self, timeout):
        """One line from the host, or "" after `timeout` seconds or when it died."""
        box = []
        reader = threading.Thread(target=lambda: box.append(self.process.stdout.readline()), daemon=True)
        reader.start()
        reader.join(timeout)
        return box[0].strip() if box else ""

    def stop(self):
        with self.lock:
            process, self.process = self.process, None
        if process is None:
            return
        self.publish(open=False, action="Closed", pointer=None)
        try:
            process.stdin.write('{"cmd": "close"}\n')
            process.stdin.flush()
            process.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()      # by the PID we started
            process.wait()
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass

    def watch(self):
        while True:
            time.sleep(min(FRAME_EVERY, max(0.05, self.idle / 5)))
            if not self.lock.acquire(timeout=0.05):
                continue   # a call is running; it takes its own frames
            try:
                if self.alive() and time.time() - self.last >= self.idle:
                    self.stop()
                elif self.alive() and watched() and time.time() - self.frame_at >= FRAME_EVERY:
                    self.frame()
            finally:
                self.lock.release()

    # ---- the live view ----
    def publish(self, **changes):
        self.state.update(changes, seq=self.state["seq"] + 1, time=time.time())
        try:
            os.makedirs(LIVE, exist_ok=True)
            path = os.path.join(LIVE, f"{os.getpid()}.json")
            with open(path + ".tmp", "w") as f:
                json.dump(self.state, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass

    def frame(self):
        """A frame of the page for the live view (only while watched; the lock is held by the caller)."""
        self.frame_at = time.time()
        if not watched() or not self.alive():
            return
        used = self.last   # a frame is not use: watching must not keep an idle browser open
        try:
            r = self._send("frame", path=os.path.join(LIVE, f"{os.getpid()}.jpg"))
            self.last = used
            self.publish(frame=self.state["frame"] + 1, url=r.get("url", ""), title=r.get("title", ""),
                         width=r.get("width", 1280), height=r.get("height", 800), open=True)
        except RuntimeError:
            pass

    def act(self, cmd, ref, **args):
        """An action on an element: while watched the cursor first travels to it (GLIDE), then clicks."""
        with self.lock:
            if not self.alive():
                self.start()
            label = ACTION_LABEL.get(cmd, cmd)
            if watched():
                p = self._send("point", ref=ref)
                if p.get("x") is not None:
                    self.frame()
                    self.publish(action=label, pointer={"x": p["x"], "y": p["y"]}, open=True)
                    time.sleep(GLIDE)
                    self.publish(clicks=self.state["clicks"] + 1)
            answer = self._send(cmd, ref=ref, **args)
            self.publish(action=label, url=answer.get("url", ""), title=answer.get("title", ""), open=True)
            self.frame()
            return answer

    close_now = stop

    # ---- calls ----
    def call(self, cmd, **args):
        with self.lock:
            if not self.alive():
                self.start()
            if cmd in ACTION_LABEL:
                self.publish(action=ACTION_LABEL[cmd], open=True)
            answer = self._send(cmd, **args)
            if cmd in ACTION_LABEL:
                self.publish(url=answer.get("url", self.state["url"]), title=answer.get("title", self.state["title"]))
                self.frame()
            return answer

    def _send(self, cmd, **args):
        """One command to the host and its answer (the lock is held by the caller)."""
        with self.lock:
            if not self.alive():
                self.start()
            self.counter += 1
            number = self.counter
            try:
                self.process.stdin.write(json.dumps({"id": number, "cmd": cmd, **args}) + "\n")
                self.process.stdin.flush()
                deadline = time.time() + TIMEOUTS.get(cmd, DEFAULT_TIMEOUT)
                while True:
                    line = self.readline(max(0.1, deadline - time.time()))
                    if not line:
                        self.stop()     # stuck or dead: a fresh host answers the next call
                        raise RuntimeError(f"the browser did not answer {cmd} in time and was restarted")
                    answer = json.loads(line)
                    if answer.get("id") == number:
                        break
            finally:
                self.last = time.time()
        if answer.get("error"):
            raise RuntimeError(answer["error"])
        return answer

    def check(self, url):
        parts = urllib.parse.urlsplit(str(url).strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("only http(s) links can be opened")
        if not self.allow_local:
            _public_url(url)

    def open(self, url):
        url = str(url).strip()
        self.check(url)
        return self.call("open", url=url)

    def snapshot(self): return self.call("snapshot")
    def click(self, ref): return self.act("click", ref)
    def type(self, ref, text, submit=False): return self.act("type", ref, text=text, submit=bool(submit))
    def select(self, ref, value): return self.act("select", ref, value=value)
    def scroll(self, direction="down", amount=None): return self.call("scroll", direction=direction, amount=amount)
    def back(self): return self.call("back")
    def forward(self): return self.call("forward")
    def read(self): return self.call("read")
    def screenshot(self): return self.call("screenshot")

    def close(self):
        self.stop()
        return {}

    # ---- text for the model ----
    def run(self, name, args):
        args = args or {}
        try:
            return self.dispatch(name, args)
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            return f"error: {error}"

    def dispatch(self, name, args):
        if name == "browser_close":
            self.close()
            return "Browser closed."
        if name == "browser_open":
            r = self.open(args["url"])
            return f"Opened: {r['title'] or '(no title)'}\n{r['url']}" + ("\n(the page was still loading after 15 s)" if not r.get("loaded", True) else "") \
                + (f"\n(note: {r['note']})" if r.get("note") else "") + "\nNow call browser_snapshot to see it."
        if name == "browser_snapshot":
            r = self.snapshot()
            return f"{r['title']}\n{r['url']}\n[{r['scroll']}]\n\n{r['outline']}"
        if name == "browser_read":
            r = self.read()
            return f"# {r['title']}\n{r['url']}\n\n{r['text']}"
        if name == "browser_screenshot":
            r = self.screenshot()
            return f"Screenshot: {r['path']} ({r['width']}x{r['height']} PNG of the visible part of {r['url']})"
        if name == "browser_click":
            r = self.click(int(args["ref"]))
        elif name == "browser_type":
            r = self.type(int(args["ref"]), str(args.get("text", "")), args.get("submit"))
        elif name == "browser_select":
            r = self.select(int(args["ref"]), str(args["value"]))
        elif name == "browser_scroll":
            r = self.scroll(args.get("direction") or "down", args.get("amount"))
        elif name == "browser_back":
            r = self.back()
        elif name == "browser_forward":
            r = self.forward()
        else:
            raise ValueError(f"no browser tool {name}")
        text = f"Done. Page: {r['title'] or '(no title)'}\n{r['url']}\n"
        if "moved" in r:
            text += f"Scrolled {r['moved']} px; {r['max']} px left below. "
        text += "The page changed (new page): take a new snapshot." if r["navigated"] else "Same page: snapshot again to see what changed."
        return text


def _function(name, description, properties=None, required=()):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": list(required)}}}


_REF = {"type": "integer", "description": "the number N from [ref=N] in the latest browser_snapshot"}
SCHEMAS = [
    _function("browser_open", "Open a web page in a real browser (JavaScript runs, so apps and logged-out sites work). "
              "Use it when read_page is not enough: pages you must click through, fill in or search inside. Workflow: "
              "browser_open, then browser_snapshot, then act by ref number (browser_click / browser_type / "
              "browser_select), then browser_snapshot again. Only public http(s) addresses.",
              {"url": {"type": "string", "description": "full address, https://..."}}, ["url"]),
    _function("browser_snapshot", "Show what the open page contains as text: headings, links, buttons, fields and text, "
              "each clickable thing numbered [ref=N]. Take one after every open, and after any action that changed the "
              "page; refs of an older snapshot may be wrong."),
    _function("browser_click", "Click a link, button or checkbox by its ref number from the latest snapshot.",
              {"ref": _REF}, ["ref"]),
    _function("browser_type", "Type text into an input or textarea by ref (replaces its content). Set submit to true to "
              "press Enter afterwards, e.g. in a search box.",
              {"ref": _REF, "text": {"type": "string"}, "submit": {"type": "boolean", "description": "press Enter after typing"}},
              ["ref", "text"]),
    _function("browser_select", "Choose an option in a select (drop-down) by ref; value is the option's value or visible text.",
              {"ref": _REF, "value": {"type": "string"}}, ["ref", "value"]),
    _function("browser_scroll", "Scroll the page. Items below the fold appear in the snapshot after the marker, but "
              "scrolling loads more on endless pages.",
              {"direction": {"type": "string", "enum": ["down", "up"]},
               "amount": {"type": "number", "description": "screens (e.g. 1) or pixels if above 20; default 0.8 screen"}}),
    _function("browser_back", "Go back to the previous page."),
    _function("browser_read", "Read the main text of the open page, cleaned (up to 20000 characters). Use it for an "
              "article or long text instead of the snapshot outline."),
    _function("browser_screenshot", "Take a PNG picture of the visible part of the page and return its file path. Only "
              "when how the page looks matters (layout, images, charts); the snapshot is cheaper for everything else."),
    _function("browser_close", "Close the browser and free its memory. It also closes by itself after a few idle minutes."),
]

_default = Browser()


def run(name, args):
    return _default.run(name, args)
