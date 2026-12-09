"""scarlet-gtk4.py - the Scarlet window on GTK 4 and WebKitGTK 6.0 (the same engine as scarlet-desktop.py, its GTK 4 port).

Why a second window: under GTK 3, WebKit cannot learn which connector a monitor is on, finds no display vblank and
falls back to a 60 Hz timer, so a 260 Hz monitor sees every animation at 60 frames. GTK 4 names the connector
(gdk_monitor_get_connector) and WebKit follows the monitor's refresh rate. The memory is the same (a few hundred
MB), unlike a Chromium-based window. `scarlet app` starts this one when WebKitGTK 6.0 is installed
(the webkitgtk6.0 package), the GTK 3 window otherwise.

The page draws its own title bar and asks the window, through the "scarlet" script message handler, to move,
resize, minimise, maximise or close; the window answers with window.scarletWindow({maximized, frameless}).
Window size, maximized state and zoom are kept in ~/.config/scarlet/desktop.json.
Keys: Ctrl+R reload, Ctrl+Q quit, F11 fullscreen, Ctrl+plus / minus / 0 zoom.
"""
import json
import os
import sys

if os.environ.get("SCARLET_SAFE_RENDER") == "1":
    # GPU drawing stays; only the finished frames reach the window through shared memory instead of dmabuf, which
    # NVIDIA's Wayland driver refused (protocol error 71)
    os.environ.setdefault("WEBKIT_DMABUF_RENDERER_FORCE_SHM", "1")
    os.environ.setdefault("SCARLET_RENDER", "gpu, frames through shared memory")

# the vblank shim (bin/scarlet) is already loaded into this process; WebKit's helper processes run sandboxed where
# its path does not exist and do not need it
if "vblank-shim" in os.environ.get("LD_PRELOAD", ""):
    os.environ["LD_PRELOAD"] = ":".join(p for p in os.environ["LD_PRELOAD"].split(":") if "vblank-shim" not in p)
    if not os.environ["LD_PRELOAD"]:
        del os.environ["LD_PRELOAD"]

# GTK's GL renderer: on NVIDIA it held 260 fps where the Vulkan one dropped frames, and keeps ~13 MB less
os.environ.setdefault("GSK_RENDERER", "gl")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gdk, Gio, GLib, Gtk, WebKit  # noqa: E402

BASE = os.environ.get("SCARLET_URL", "http://127.0.0.1:8087").rstrip("/")
URL = BASE + "/?app=desktop" + os.environ.get("SCARLET_OPEN", "")
CONFIG_DIR = os.environ.get("SCARLET_CONFIG") or os.path.expanduser("~/.config/scarlet")
CONFIG_FILE = os.path.join(CONFIG_DIR, "desktop.json")
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.5, 2.0, 0.1
FRAMELESS = os.environ.get("SCARLET_FRAME") != "1"
EDGES = {"n": Gdk.SurfaceEdge.NORTH, "s": Gdk.SurfaceEdge.SOUTH, "e": Gdk.SurfaceEdge.EAST, "w": Gdk.SurfaceEdge.WEST,
         "ne": Gdk.SurfaceEdge.NORTH_EAST, "nw": Gdk.SurfaceEdge.NORTH_WEST, "se": Gdk.SurfaceEdge.SOUTH_EAST,
         "sw": Gdk.SurfaceEdge.SOUTH_WEST}
STARTING = """<!doctype html><html><head><meta charset="utf-8"><title>Scarlet</title></head>
<body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#050505;color:#d6d6d6;font-family:sans-serif;">Scarlet is starting…</body></html>"""


def load_state():
    try:
        with open(CONFIG_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(**changes):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        state = load_state()   # keeps what the launcher wrote (safe_render)
        state.update(changes)
        with open(CONFIG_FILE + ".tmp", "w") as fh:
            json.dump(state, fh)
        os.replace(CONFIG_FILE + ".tmp", CONFIG_FILE)
    except OSError:
        pass


def launch_browser(uri):
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error:
        pass


def build_webview():
    # the page's process drops its caches when it passes 300 MB (above half that, gently); it is never killed for it
    pressure = WebKit.MemoryPressureSettings.new()
    pressure.set_memory_limit(300)
    pressure.set_strict_threshold(0.8)          # before the conservative one, which must stay below it
    pressure.set_conservative_threshold(0.5)
    pressure.set_kill_threshold(0)
    context = WebKit.WebContext(memory_pressure_settings=pressure)
    context.set_cache_model(WebKit.CacheModel.DOCUMENT_VIEWER)   # little memory for a page that is not browsed deep
    webview = WebKit.WebView(web_context=context)
    settings = webview.get_settings()
    if os.environ.get("SCARLET_DEVTOOLS") == "1":
        settings.set_enable_developer_extras(True)
    settings.set_user_agent((settings.get_user_agent() or "") + " ScarletDesktop/1.0")
    # follow the monitor's refresh rate, not WebKit's default of about 60 frames a second
    features = WebKit.Settings.get_all_features()
    for i in range(features.get_length()):
        feature = features.get(i)
        if feature.get_identifier() == "PreferPageRenderingUpdatesNear60FPS":
            settings.set_feature_enabled(feature, False)
    background = Gdk.RGBA()
    background.parse("#050505")
    webview.set_background_color(background)   # no white flash before the page paints
    return webview


class ScarletApp(Gtk.Application):

    def __init__(self, smoke=False):
        super().__init__(application_id="dev.scarlet.Agent")
        self.smoke = smoke
        self.window = None
        self.webview = None
        self.zoom = 1.0
        self.failed = False
        self.alt_pending = False
        self.retry_id = None
        self.smoke_ok = False

    def do_startup(self):
        Gtk.Application.do_startup(self)
        for name, keys in (("reload", ["<Primary>r"]), ("quit", ["<Primary>q"]), ("fullscreen", ["F11"]),
                           ("zoom-in", ["<Primary>plus", "<Primary>equal"]), ("zoom-out", ["<Primary>minus"]),
                           ("zoom-reset", ["<Primary>0"])):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", getattr(self, "_action_" + name.replace("-", "_")))
            self.add_action(action)
            self.set_accels_for_action("app." + name, keys)

    def do_activate(self):
        if self.window is not None:   # a second launch: show the open window
            self.window.present()
            return
        state = load_state()
        self.zoom = min(ZOOM_MAX, max(ZOOM_MIN, float(state.get("zoom", 1.0))))
        self.webview = build_webview()
        self.webview.set_zoom_level(self.zoom)
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)
        self.webview.connect("decide-policy", self._on_decide_policy)
        self.webview.connect("permission-request", self._on_permission_request)
        self.webview.connect("create", self._on_create)
        manager = self.webview.get_user_content_manager()
        manager.register_script_message_handler("scarlet", None)
        manager.connect("script-message-received::scarlet", self._on_page_message)
        self.window = Gtk.ApplicationWindow(application=self, title="Scarlet")
        self.window.set_icon_name("scarlet")
        self.window.set_default_size(int(state.get("width", 1280)), int(state.get("height", 860)))
        if FRAMELESS:
            # an empty title bar keeps GTK's own frame (shadow, resize edges) without its bar: the page draws one
            self.window.set_titlebar(Gtk.Box())
        self.window.set_child(self.webview)
        self.window.connect("close-request", self._on_close)
        self.window.connect("notify::maximized", lambda *_: self._tell_state())
        self.window.connect("notify::fullscreened", lambda *_: self._tell_state())
        if state.get("maximized"):
            self.window.maximize()
        self.webview.load_uri(URL)
        if self.smoke:
            GLib.timeout_add_seconds(20, self._smoke_timeout)
        self.window.present()

    # ---- the page ----
    def _on_page_message(self, manager, value):
        try:
            message = json.loads(value.to_string())
        except (ValueError, AttributeError):
            return
        do, window = message.get("do"), self.window
        surface = window.get_surface() if window else None
        if surface is None:
            return
        seat = Gdk.Display.get_default().get_default_seat()
        pointer = seat.get_pointer() if seat else None
        # a move or resize starts while the button is still held: GDK takes the press from the pointer's last grab
        if do == "move" and pointer:
            surface.begin_move(pointer, 1, 0, 0, Gdk.CURRENT_TIME)
        elif do == "resize" and pointer and message.get("edge") in EDGES and not window.is_maximized():
            surface.begin_resize(EDGES[message["edge"]], pointer, 1, 0, 0, Gdk.CURRENT_TIME)
        elif do == "minimize":
            window.minimize()
        elif do == "maximize":
            window.unmaximize() if window.is_maximized() else window.maximize()
        elif do == "close":
            window.close()
        elif do == "state":
            self._tell_state()
        elif do == "fps":   # the page's frame measurement at start, for the log
            print(f"frames: {message.get('fps')} fps, median {message.get('median')} ms, worst {message.get('worst')} ms, monitor {self._refresh()} Hz, "
                  f"render gtk4 {os.environ.get('SCARLET_RENDER', 'gpu')}", flush=True)

    def _refresh(self):
        try:
            monitor = Gdk.Display.get_default().get_monitor_at_surface(self.window.get_surface())
            return round(monitor.get_refresh_rate() / 1000)
        except (AttributeError, TypeError):
            return 0

    def _tell_state(self):
        if self.window is None or self.webview is None:
            return
        full = self.window.is_maximized() or self.window.is_fullscreen()
        script = "window.scarletWindow && window.scarletWindow(%s)" % json.dumps({"maximized": full, "frameless": FRAMELESS})
        self.webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def _on_load_changed(self, webview, event):
        if event == WebKit.LoadEvent.STARTED and not self.alt_pending:
            self.failed = False
        if event != WebKit.LoadEvent.FINISHED:
            return
        if self.alt_pending:
            self.alt_pending = False
            return
        if self.failed:
            return
        if self.retry_id is not None:
            GLib.source_remove(self.retry_id)
            self.retry_id = None
        self._tell_state()
        if self.smoke:
            print("loaded", flush=True)
            self.smoke_ok = True
            self.quit()

    def _on_load_failed(self, webview, event, uri, error):
        self.failed = True
        self.alt_pending = True
        webview.load_alternate_html(STARTING, URL, None)
        if self.retry_id is None:
            self.retry_id = GLib.timeout_add_seconds(2, self._retry)
        return True

    def _retry(self):
        self.webview.load_uri(URL)
        return True

    def _smoke_timeout(self):
        print("failed", flush=True)
        self.quit()
        return GLib.SOURCE_REMOVE

    def _on_decide_policy(self, webview, decision, decision_type):
        if decision_type == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            if uri and not uri.startswith(BASE):
                launch_browser(uri)   # the system browser takes it, the view stays put
                decision.ignore()
                return True
        return False

    def _on_permission_request(self, webview, request):
        if isinstance(request, WebKit.NotificationPermissionRequest):
            request.allow()
        else:
            request.deny()
        return True

    def _on_create(self, webview, navigation_action):
        request = navigation_action.get_request() if navigation_action is not None else None
        if request is not None and request.get_uri():
            launch_browser(request.get_uri())
        return None

    # ---- the window ----
    def _on_close(self, window):
        if window.is_maximized():
            save_state(maximized=True, zoom=self.zoom)
        else:
            save_state(width=window.get_width(), height=window.get_height(), maximized=False, zoom=self.zoom)
        return False

    def _zoom(self, value):
        self.zoom = round(min(ZOOM_MAX, max(ZOOM_MIN, value)), 2)
        if self.webview:
            self.webview.set_zoom_level(self.zoom)

    def _action_reload(self, *_):
        if self.webview:
            self.webview.reload()

    def _action_quit(self, *_):
        if self.window:
            self.window.close()
        self.quit()

    def _action_fullscreen(self, *_):
        if self.window:
            self.window.unfullscreen() if self.window.is_fullscreen() else self.window.fullscreen()

    def _action_zoom_in(self, *_):
        self._zoom(self.zoom + ZOOM_STEP)

    def _action_zoom_out(self, *_):
        self._zoom(self.zoom - ZOOM_STEP)

    def _action_zoom_reset(self, *_):
        self._zoom(1.0)


def main():
    GLib.set_prgname("scarlet")
    GLib.set_application_name("Scarlet")
    app = ScarletApp(smoke="--smoke" in sys.argv)
    app.run([])
    if app.smoke:
        sys.exit(0 if app.smoke_ok else 1)


if __name__ == "__main__":
    main()
