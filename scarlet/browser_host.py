"""browser_host.py - the process that owns the browser: one WebKitGTK page in an offscreen window.

Codex's app keeps a whole Chromium for this. Scarlet uses the WebKitGTK 4.1 that is already installed, in its own
process (browser.py starts it on the first browser call and stops it after idle time, so nothing stays in RAM).
The window is a Gtk.OffscreenWindow, never shown on screen; it still needs a display connection (Wayland or X).

Protocol: JSON lines. stdin: {"id", "cmd", ...args}; stdout: {"id", "ok": true, ...} or {"id", "error": "..."}.
Commands: open, snapshot, click, type, select, scroll, back, forward, read, screenshot, close.
snapshot numbers every interactive element [ref=N]; the elements are kept in window.__scarlet.els in the page,
so click/type/select find them by number until the next snapshot renumbers them.

Memory (measured, 1280x800, after opening 4 pages): host process ~ 220 MB, WebKit web process ~ 300 MB,
network process ~ 90 MB (RSS), about 600 MB together. Hardware acceleration is off: software rendering is what makes offscreen
snapshots reliable and keeps the GPU (and its memory) free for the local model.
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gi  # noqa: E402
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, WebKit2  # noqa: E402
import paths  # noqa: E402

WIDTH, HEIGHT = 1280, 800
OPEN_LIMIT = 15       # seconds for open, load plus settle
ACTION_LIMIT = 8      # seconds to wait for a navigation after a click or a key
SETTLE_MS = 500       # quiet time after a load finished, for scripts that build the page

# Runs in the page. Builds the outline and keeps the elements for later commands.
SNAPSHOT_JS = r"""
(() => {
  const S = window.__scarlet = {els: []};
  const clip = (s, n) => { s = (s || '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
  const vh = innerHeight, vw = innerWidth;
  const visible = e => {
    const st = getComputedStyle(e), r = e.getBoundingClientRect();
    return st.visibility !== 'hidden' && st.display !== 'none' && (r.width > 0 || r.height > 0) && st.opacity !== '0';
  };
  const labelOf = e => {
    let t = e.getAttribute('aria-label') || '';
    if (!t && e.labels && e.labels.length) t = e.labels[0].innerText;
    if (!t && e.id) { const l = document.querySelector('label[for="' + CSS.escape(e.id) + '"]'); if (l) t = l.innerText; }
    return clip(t || e.placeholder || e.name || e.title || '', 60);
  };
  const items = [];
  const sel = 'h1,h2,h3,h4,a[href],button,input,select,textarea,[role=button],[role=link],[role=checkbox],[role=tab],[role=menuitem],p,li,td,th,pre,blockquote,figcaption,summary';
  const seen = new Set();
  for (const e of document.querySelectorAll(sel)) {
    if (!visible(e)) continue;
    const tag = e.tagName.toLowerCase(), role = e.getAttribute('role');
    const r = e.getBoundingClientRect();
    let line = null, ref = null;
    const interactive = () => { S.els.push(e); ref = S.els.length; return '[ref=' + ref + ']'; };
    if (/^h[1-4]$/.test(tag)) { const t = clip(e.innerText, 120); if (t) line = '#'.repeat(+tag[1]) + ' ' + t; }
    else if (tag === 'a' || role === 'link') { const t = clip(e.innerText || e.getAttribute('aria-label') || e.title || (e.querySelector('img') || {}).alt, 100); if (t) line = 'link "' + t + '" ' + interactive() + ' -> ' + clip(e.href || '', 100); }
    else if (tag === 'button' || role === 'button' || role === 'tab' || role === 'menuitem' || (tag === 'input' && /^(submit|button|reset|image)$/.test(e.type))) {
      const t = clip(e.innerText || e.value || e.getAttribute('aria-label') || e.title, 80); line = 'button "' + t + '" ' + interactive(); }
    else if (tag === 'input' && (e.type === 'checkbox' || e.type === 'radio')) line = e.type + ' "' + labelOf(e) + '" ' + (e.checked ? '[checked] ' : '[unchecked] ') + interactive();
    else if (role === 'checkbox') line = 'checkbox "' + clip(e.innerText, 60) + '" ' + (e.getAttribute('aria-checked') === 'true' ? '[checked] ' : '[unchecked] ') + interactive();
    else if (tag === 'input' && e.type !== 'hidden') line = 'input(' + (e.type || 'text') + ') "' + labelOf(e) + '" value="' + clip(e.type === 'password' ? (e.value ? '••••' : '') : e.value, 80) + '" ' + interactive();
    else if (tag === 'textarea') line = 'textarea "' + labelOf(e) + '" value="' + clip(e.value, 80) + '" ' + interactive();
    else if (tag === 'select') line = 'select "' + labelOf(e) + '" value="' + clip(e.options[e.selectedIndex] ? e.options[e.selectedIndex].text : '', 60) + '" options=[' + Array.from(e.options).slice(0, 15).map(o => clip(o.value || o.text, 30)).join(' | ') + '] ' + interactive();
    else {
      // plain text block: only leaf-ish ones, so a paragraph is not repeated through its parent
      if (e.querySelector('p,li,h1,h2,h3,h4,pre,blockquote,td')) continue;
      const t = clip(e.innerText, 240); if (t.length > 25) line = t;
    }
    if (line === null) continue;
    items.push({line, below: r.top >= vh, y: r.top + scrollY});
  }
  const head = items.filter(i => !i.below), tail = items.filter(i => i.below);
  const out = head.map(i => i.line);
  if (tail.length) out.push('--- below the fold (scroll down to reach) ---', ...tail.map(i => i.line));
  const total = Math.round(document.documentElement.scrollHeight / vh * 10) / 10;
  const pos = Math.round(scrollY / vh * 10) / 10;
  return JSON.stringify({text: out.join('\n'), scroll: 'viewport ' + pos + ' of ' + total + ' screens'});
})()
"""

READ_JS = r"""
(() => {
  const root = document.querySelector('article, main, [role=main]') || document.body;
  const drop = 'script,style,noscript,nav,header,footer,aside,form,svg,iframe,[aria-hidden=true]';
  const clone = root.cloneNode(true);
  if (root !== document.body) clone.querySelectorAll('script,style,noscript,svg,iframe').forEach(n => n.remove());
  else clone.querySelectorAll(drop).forEach(n => n.remove());
  let t = clone.innerText || clone.textContent || '';
  if (t.length < 300 && root !== document.body) t = document.body.innerText || '';
  return t.replace(/[ \t]+/g, ' ').replace(/\n\s*\n+/g, '\n\n').trim();
})()
"""


def js_literal(value):
    return json.dumps(value)


class Host:
    def __init__(self):
        self.out = os.fdopen(os.dup(1), "w")   # the protocol channel; anything WebKit prints goes to stderr
        os.dup2(2, 1)
        self.queue = []
        self.busy = False
        self.loading = False
        self.load_count = 0
        self.shots = 0
        self.window = Gtk.OffscreenWindow()
        self.window.set_default_size(WIDTH, HEIGHT)
        context = WebKit2.WebContext.new_ephemeral()      # no cookies or cache survive the process
        context.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
        settings = WebKit2.Settings()
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.NEVER)
        settings.set_media_playback_requires_user_gesture(True)   # no autoplay
        settings.set_enable_javascript(True)
        settings.set_user_agent_with_application_details("ScarletBrowser", "1.0")
        self.view = WebKit2.WebView.new_with_context(context)
        self.view.set_settings(settings)
        self.view.set_size_request(WIDTH, HEIGHT)
        self.view.connect("load-changed", self.on_load)
        self.view.connect("load-failed", self.on_failed)
        self.view.connect("decide-policy", self.on_policy)
        self.failed = None
        self.window.add(self.view)
        self.window.show_all()

    # ---- plumbing ----
    def reply(self, message):
        self.out.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.out.flush()

    def submit(self, command):
        self.queue.append(command)
        self.pump()

    def pump(self):
        if self.busy or not self.queue:
            return
        command = self.queue.pop(0)
        self.busy = True
        number = command.get("id")

        def done(result=None, error=None):
            if not self.busy:
                return
            self.busy = False
            self.reply({"id": number, "error": error} if error else {"id": number, "ok": True, **(result or {})})
            GLib.idle_add(self.pump)
        try:
            handler = getattr(self, "cmd_" + str(command.get("cmd")), None)
            if handler is None:
                done(error=f"unknown command {command.get('cmd')}")
            else:
                handler(command, done)
        except Exception as error:
            done(error=f"{type(error).__name__}: {error}")

    def on_load(self, view, event):
        if event == WebKit2.LoadEvent.STARTED:
            self.loading = True
            self.load_count += 1
            self.failed = None
        elif event == WebKit2.LoadEvent.FINISHED:
            self.loading = False

    def on_failed(self, view, event, uri, error):
        self.failed = error.message
        self.loading = False
        return False

    def on_policy(self, view, decision, kind):
        # a link that wants a new window loads in this one: there is only one page
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            action = decision.get_navigation_action()
            self.view.load_uri(action.get_request().get_uri())
            return True
        return False

    def script(self, source, callback, error_callback):
        def finished(view, result, _):
            try:
                value = view.run_javascript_finish(result).get_js_value()
                callback(value.to_string() if value is not None else "")
            except GLib.Error as error:
                error_callback(error.message)
        self.view.run_javascript(source, None, finished, None)

    def page_state(self):
        return {"title": self.view.get_title() or "", "url": self.view.get_uri() or ""}

    def after_action(self, done, before, extra=None):
        """Wait for a navigation started by the action (if any), then answer with the new state."""
        start = self.load_count
        state = {"waited": 0}

        def check():
            state["waited"] += 200
            started = self.load_count != start
            if state["waited"] < 400 and not started:
                return True                       # give a click time to start a navigation
            if self.loading and state["waited"] < ACTION_LIMIT * 1000:
                return True
            if started:                           # let scripts build the new page
                GLib.timeout_add(SETTLE_MS, lambda: finish(True) and False)
            else:
                finish(False)
            return False

        def finish(navigated):
            now = self.page_state()
            navigated = navigated or now["url"] != before
            done({**now, "navigated": navigated, **(extra or {})})
            return True
        GLib.timeout_add(200, check)

    # ---- commands ----
    def cmd_open(self, c, done):
        url = str(c.get("url") or "")
        if not url:
            return done(error="open needs a url")
        self.failed = None
        start = self.load_count
        state = {"waited": 0, "finished_at": None}
        self.view.load_uri(url)

        def check():
            state["waited"] += 100
            if self.load_count != start and not self.loading:
                if state["finished_at"] is None:
                    state["finished_at"] = state["waited"]
                if state["waited"] - state["finished_at"] >= SETTLE_MS:
                    return finish()
            if state["waited"] >= OPEN_LIMIT * 1000:
                return finish(timeout=True)
            return True

        def finish(timeout=False):
            if self.failed and not (self.view.get_uri() or "").startswith("http"):
                done(error=f"could not load {url}: {self.failed}")
            else:
                done({**self.page_state(), "loaded": not timeout, **({"note": self.failed} if self.failed else {})})
            return False
        GLib.timeout_add(100, check)

    def cmd_snapshot(self, c, done):
        def got(text):
            data = json.loads(text)
            body = data["text"]
            if len(body) > 12000:
                body = body[:12000].rsplit("\n", 1)[0] + "\n... (outline cut; scroll or use read for more)"
            done({**self.page_state(), "outline": body, "scroll": data["scroll"]})
        self.script(SNAPSHOT_JS, got, lambda m: done(error="snapshot failed: " + m))

    def element_action(self, c, done, body, extra_check=None):
        """Run `body` (JS using el) on the element with number c.ref, then report the new state."""
        try:
            ref = int(c.get("ref"))
        except (TypeError, ValueError):
            return done(error="ref must be a number from the last snapshot")
        before = self.view.get_uri() or ""
        source = ("(() => { const S = window.__scarlet; const el = S && S.els[%d - 1];"
                  " if (!el) return 'missing'; if (!el.isConnected) return 'gone'; " % ref) + body + "})()"

        def got(text):
            if text == "missing":
                return done(error=f"no element [ref={ref}]; take a snapshot first")
            if text == "gone":
                return done(error=f"[ref={ref}] is no longer on the page; take a new snapshot")
            if text.startswith("bad:"):
                return done(error=text[4:])
            self.after_action(done, before)
        self.script(source, got, lambda m: done(error="action failed: " + m))

    def cmd_click(self, c, done):
        self.element_action(c, done, "el.scrollIntoView({block:'center'}); el.focus && el.focus(); el.click(); return 'ok';")

    def cmd_type(self, c, done):
        text, submit = js_literal(str(c.get("text") if c.get("text") is not None else "")), bool(c.get("submit"))
        body = ("if (!/^(input|textarea)$/i.test(el.tagName) && !el.isContentEditable) return 'bad:[ref=%d] is not a text field';"
                "el.scrollIntoView({block:'center'}); el.focus();"
                "if (el.isContentEditable) { el.textContent = %s; } else {"
                " const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
                " Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, %s); }"
                "el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true}));"
                % (int(c.get("ref") or 0), text, text))
        if submit:
            body += ("const key = t => el.dispatchEvent(new KeyboardEvent(t, {key:'Enter', code:'Enter', keyCode:13, which:13, bubbles:true, cancelable:true}));"
                     "const go = key('keydown'); key('keypress'); key('keyup');"
                     "if (go && el.form) { if (el.form.requestSubmit) el.form.requestSubmit(); else el.form.submit(); }")
        self.element_action(c, done, body + "return 'ok';")

    def cmd_select(self, c, done):
        value = js_literal(str(c.get("value") if c.get("value") is not None else ""))
        body = ("if (el.tagName !== 'SELECT') return 'bad:this is not a select';"
                "const v = %s; const o = Array.from(el.options).find(o => o.value === v || o.text.trim() === v)"
                " || Array.from(el.options).find(o => o.text.toLowerCase().includes(v.toLowerCase()));"
                "if (!o) return 'bad:no option ' + v + '; options: ' + Array.from(el.options).map(o => o.value || o.text).join(' | ');"
                "el.value = o.value; el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true})); return 'ok';" % value)
        self.element_action(c, done, body)

    def cmd_scroll(self, c, done):
        direction = c.get("direction") or "down"
        if direction not in ("down", "up"):
            return done(error="direction must be down or up")
        amount = c.get("amount")
        sign = 1 if direction == "down" else -1
        pixels = int(float(amount) * HEIGHT) if amount and float(amount) <= 20 else int(amount or HEIGHT * 0.8)
        source = ("(() => { const b = scrollY; scrollBy(0, %d); return JSON.stringify({moved: Math.round(scrollY - b),"
                  " max: Math.round(document.documentElement.scrollHeight - innerHeight - scrollY)}); })()" % (sign * pixels))
        self.script(source, lambda t: self.after_action(done, self.view.get_uri() or "", json.loads(t)),
                    lambda m: done(error="scroll failed: " + m))

    def history(self, done, step):
        before = self.view.get_uri() or ""
        if not (self.view.can_go_back() if step < 0 else self.view.can_go_forward()):
            return done(error="there is no page to go " + ("back" if step < 0 else "forward") + " to")
        self.view.go_back() if step < 0 else self.view.go_forward()
        self.after_action(done, before)

    def cmd_back(self, c, done):
        self.history(done, -1)

    def cmd_forward(self, c, done):
        self.history(done, 1)

    def cmd_read(self, c, done):
        def got(text):
            done({**self.page_state(), "text": text[:20000] + ("\n... (cut)" if len(text) > 20000 else "")})
        self.script(READ_JS, got, lambda m: done(error="read failed: " + m))

    def cmd_screenshot(self, c, done):
        def finished(view, result, _):
            try:
                surface = view.get_snapshot_finish(result)
                folder = os.path.join(paths.CACHE, "browser")
                os.makedirs(folder, exist_ok=True)
                self.shots += 1
                path = os.path.join(folder, f"{os.getpid()}-{self.shots}.png")
                width, height = surface.get_width(), surface.get_height()
                if width > 1280:   # a scaled display doubles the pixels; the model reads the page as well at 1280
                    import cairo
                    k = 1280 / width
                    small = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1280, int(height * k))
                    ctx = cairo.Context(small)
                    ctx.scale(k, k)
                    ctx.set_source_surface(surface, 0, 0)
                    ctx.get_source().set_filter(cairo.FILTER_GOOD)
                    ctx.paint()
                    surface, width, height = small, 1280, int(height * k)
                surface.write_to_png(path)
                done({"path": path, "width": width, "height": height, **self.page_state()})
            except Exception as error:
                done(error=f"screenshot failed: {error}")
        self.view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, finished, None)

    def cmd_point(self, c, done):
        """Where element [ref] is (its centre, in page pixels of the 1280x800 view), after scrolling it into view:
        the live view moves the AI cursor there before the action."""
        try:
            ref = int(c.get("ref"))
        except (TypeError, ValueError):
            return done(error="ref must be a number")
        source = ("(() => { const S = window.__scarlet; const el = S && S.els[%d - 1]; if (!el || !el.isConnected) return '';"
                  " el.scrollIntoView({block:'center', inline:'center'}); const r = el.getBoundingClientRect();"
                  " return JSON.stringify({x: Math.round(r.left + Math.min(r.width / 2, 160)), y: Math.round(r.top + r.height / 2),"
                  " w: innerWidth, h: innerHeight}); })()" % ref)
        self.script(source, lambda t: done(json.loads(t) if t else {"x": None}), lambda m: done({"x": None}))

    def cmd_frame(self, c, done):
        """The visible page as a small JPEG for the live view (the user watching the agent): CACHE/browser/live."""
        path = str(c.get("path") or "")

        def finished(view, result, _):
            try:
                surface = view.get_snapshot_finish(result)
                import cairo
                width, height = surface.get_width(), surface.get_height()
                k = min(1.0, WIDTH / width)   # a scaled display doubles the pixels; the view shows it at most this wide
                w, h = int(width * k), int(height * k)
                flat = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)   # JPEG has no alpha: paint onto an opaque surface
                ctx = cairo.Context(flat)
                ctx.set_source_rgb(1, 1, 1)
                ctx.paint()
                ctx.scale(k, k)
                ctx.set_source_surface(surface, 0, 0)
                ctx.get_source().set_filter(cairo.FILTER_GOOD)
                ctx.paint()
                flat.flush()
                pixbuf = Gdk.pixbuf_get_from_surface(flat, 0, 0, w, h)
                pixbuf.savev(path + ".tmp", "jpeg", ["quality"], ["78"])
                os.replace(path + ".tmp", path)
                done({"path": path, "width": pixbuf.get_width(), "height": pixbuf.get_height(), **self.page_state()})
            except Exception as error:
                done(error=f"frame failed: {error}")
        self.view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, finished, None)

    def cmd_close(self, c, done):
        done({})
        GLib.idle_add(Gtk.main_quit)


def main():
    host = Host()

    def reader():
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except ValueError:
                continue
            GLib.idle_add(host.submit, command)
        GLib.idle_add(Gtk.main_quit)        # the parent went away
    threading.Thread(target=reader, daemon=True).start()
    host.reply({"ready": True, "pid": os.getpid()})
    Gtk.main()


if __name__ == "__main__":
    main()
