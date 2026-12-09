"""scarlet-desktop.py - the Scarlet window on this PC: the Scarlet web page in a native window.

Started by `scarlet app`, which starts the server first if it is not running. The page is served by the
Scarlet server at http://127.0.0.1:8087/; closing the window quits this window only, the server keeps
running. Window size, maximized state and zoom level are remembered in ~/.config/scarlet/desktop.json.

Keys:
    Ctrl+R            reload the page
    Ctrl+Q            quit
    F11               toggle fullscreen
    Ctrl+plus/equal   zoom in (steps of 0.1, range 0.5 to 2.0)
    Ctrl+minus        zoom out
    Ctrl+0            zoom back to 100%

The window has no system frame: the page draws its own title bar (window buttons, navigation, search, the model) and
asks this window, through the "scarlet" script message handler, to move, resize, minimise, maximise or close. The
window tells the page whether it is maximised (window.scarletWindow({maximized})), so the page can drop its resize
edges and change the maximise button. SCARLET_FRAME=1 brings the system frame back.
"""
import json
import os
import sys

# WebKitGTK draws on the GPU through dmabuf; blur and springs need it to run smoothly. Where it fails (a virtual
# display without a GPU ended the window with a Wayland protocol error), bin/scarlet restarts the window with
# SCARLET_SAFE_RENDER=1 and remembers it in desktop.json ("safe_render"); the shared-memory path draws the same page.
if os.environ.get("SCARLET_SAFE_RENDER") == "1":
    # still drawn on the GPU (Skia in the web process); only the finished frames reach the window through shared
    # memory instead of dmabuf, which NVIDIA's Wayland driver refused (error 71). Turning the dmabuf renderer off
    # altogether, as before, painted on the processor: the lag on a 260 Hz screen.
    os.environ.setdefault("WEBKIT_DMABUF_RENDERER_FORCE_SHM", "1")
    os.environ.setdefault("SCARLET_RENDER", "gpu, frames through shared memory")

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")  # both GTK3 and GTK4 exist here; pin Gdk before Gtk's typelib pulls it in
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gio, Gdk, Gtk, WebKit2  # noqa: E402

BASE = os.environ.get("SCARLET_URL", "http://127.0.0.1:8087").rstrip("/")   # another server for tests
URL = BASE + "/?app=desktop" + os.environ.get("SCARLET_OPEN", "")   # e.g. "#chat/<id>" (tests, links)
CONFIG_DIR = os.environ.get("SCARLET_CONFIG") or os.path.expanduser("~/.config/scarlet")
CONFIG_FILE = os.path.join(CONFIG_DIR, "desktop.json")
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.5, 2.0, 0.1

ALTERNATE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Scarlet</title></head>
<body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#050505;color:#d6d6d6;font-family:sans-serif;">Scarlet is starting…</body></html>"""


def load_state():
    try:
        with open(CONFIG_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(width, height, maximized, zoom):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        state = load_state()   # keeps what the launcher wrote (safe_render)
        state.update(width=width, height=height, maximized=bool(maximized), zoom=zoom)
        with open(CONFIG_FILE, "w") as fh:
            json.dump(state, fh)
    except OSError:
        pass


def launch_browser(uri):
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error:
        pass


# the edges the page reports for resizing, by name
EDGES = {"n": Gdk.WindowEdge.NORTH, "s": Gdk.WindowEdge.SOUTH, "e": Gdk.WindowEdge.EAST, "w": Gdk.WindowEdge.WEST,
         "ne": Gdk.WindowEdge.NORTH_EAST, "nw": Gdk.WindowEdge.NORTH_WEST, "se": Gdk.WindowEdge.SOUTH_EAST,
         "sw": Gdk.WindowEdge.SOUTH_WEST}
FRAMELESS = os.environ.get("SCARLET_FRAME") != "1"


def build_webview():
    context = WebKit2.WebContext.get_default()
    # DOCUMENT_VIEWER keeps WebKit's memory use low for a page that is not browsed deep.
    context.set_cache_model(WebKit2.CacheModel.DOCUMENT_VIEWER)
    webview = WebKit2.WebView.new_with_context(context)
    if os.environ.get("SCARLET_DEVTOOLS") == "1":
        webview.get_settings().set_enable_developer_extras(True)
    # composited on the GPU always: the page's blur and animations stutter when WebKit decides per page
    webview.get_settings().set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ALWAYS)
    background = Gdk.RGBA()
    background.parse("#050505")
    webview.set_background_color(background)  # no white flash before the page paints
    settings = webview.get_settings()
    settings.set_user_agent((settings.get_user_agent() or "") + " ScarletDesktop/1.0")
    # WebKit draws pages at about 60 frames a second by default, whatever the monitor does: on a 260 Hz screen every
    # animation and scroll looked choppy next to other apps. Off, it follows the display's refresh rate.
    features = WebKit2.Settings.get_all_features()
    for i in range(features.get_length()):
        feature = features.get(i)
        if feature.get_identifier() == "PreferPageRenderingUpdatesNear60FPS":
            settings.set_feature_enabled(feature, False)
    return webview


class ScarletApp(Gtk.Application):

    def __init__(self, smoke=False):
        super().__init__(application_id="dev.scarlet.Agent")
        self.smoke = smoke
        self.window = None
        self.webview = None
        self.zoom = 1.0
        self.failed = False         # the last real load failed (the server is not up yet)
        self.alt_pending = False    # the "starting" placeholder is loading: its events are not the page's
        self.retry_id = None
        self.smoke_ok = False

    def do_startup(self):
        Gtk.Application.do_startup(self)
        for name in ("reload", "quit", "fullscreen", "zoom-in", "zoom-out", "zoom-reset"):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", getattr(self, "_action_" + name.replace("-", "_")))
            self.add_action(action)
        self.set_accels_for_action("app.reload", ["<Primary>r"])
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        self.set_accels_for_action("app.fullscreen", ["F11"])
        self.set_accels_for_action("app.zoom-in", ["<Primary>plus", "<Primary>equal"])
        self.set_accels_for_action("app.zoom-out", ["<Primary>minus"])
        self.set_accels_for_action("app.zoom-reset", ["<Primary>0"])

    def do_activate(self):
        # A second launch lands here too: present the existing window instead of opening another.
        if self.window is not None:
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
        manager.register_script_message_handler("scarlet")
        manager.connect("script-message-received::scarlet", self._on_page_message)
        self.webview.load_uri(URL)
        if self.smoke:
            self.hold()  # a windowless app would otherwise exit right after activate
            GLib.timeout_add_seconds(15, self._smoke_timeout)
            return
        self.window = Gtk.ApplicationWindow(application=self)
        self.window.set_title("Scarlet")
        self.window.set_icon_name("scarlet")
        self.window.set_default_size(int(state.get("width", 1280)), int(state.get("height", 860)))
        if FRAMELESS:
            # the page draws the title bar. An empty titlebar widget (not set_decorated(False)) keeps GTK's own client
            # side frame: KWin then adds no title bar of its own, and GTK still gives the shadow and resize edges
            bar = Gtk.Box()
            bar.set_size_request(-1, 0)
            self.window.set_titlebar(bar)
        self.window.add(self.webview)
        self.window.connect("delete-event", self._on_delete)
        self.window.connect("window-state-event", self._on_window_state)
        if state.get("maximized"):
            self.window.maximize()
        self.window.show_all()

    def _on_delete(self, window, event):
        width, height = window.get_size()
        save_state(width, height, window.is_maximized(), self.zoom)
        return False  # let the window destroy; the app quits with its last window

    def _on_page_message(self, manager, result):
        """The page's title bar: {"do": "move"|"resize"|"minimize"|"maximize"|"close"|"state", "edge": ...}."""
        try:
            value = result.get_js_value() if hasattr(result, "get_js_value") else result
            message = json.loads(value.to_string())
        except (ValueError, AttributeError, GLib.Error):
            return
        window, do = self.window, message.get("do")
        if window is None:
            return
        # a move or resize must start while the button is still held: GDK takes the press from the pointer's last
        # grab (the click the page just got), so there is no event to pass here
        _, x, y = self._pointer()
        if do == "move":
            window.begin_move_drag(1, x, y, Gtk.get_current_event_time())
        elif do == "resize" and message.get("edge") in EDGES and not window.is_maximized():
            window.begin_resize_drag(EDGES[message["edge"]], 1, x, y, Gtk.get_current_event_time())
        elif do == "minimize":
            window.iconify()
        elif do == "maximize":
            window.unmaximize() if window.is_maximized() else window.maximize()
        elif do == "close":
            window.close()
        elif do == "state":
            self._tell_state()
        elif do == "fps":   # the page's own frame measurement at start, for the log (lag on fast monitors)
            print(f"frames: {message.get('fps')} fps, worst {message.get('worst')} ms, monitor {self._refresh()} Hz, "
                  f"render {os.environ.get('SCARLET_RENDER', 'gpu')}", flush=True)

    def _refresh(self):
        try:
            gdk = self.window.get_window()
            monitor = Gdk.Display.get_default().get_monitor_at_window(gdk)
            return round(monitor.get_refresh_rate() / 1000)
        except (AttributeError, TypeError):
            return 0

    def _pointer(self):
        seat = Gdk.Display.get_default().get_default_seat()
        _, x, y = seat.get_pointer().get_position()
        return seat, x, y

    def _on_window_state(self, window, event):
        if event.changed_mask & (Gdk.WindowState.MAXIMIZED | Gdk.WindowState.FULLSCREEN | Gdk.WindowState.TILED):
            self._tell_state()
        return False

    def _tell_state(self):
        if self.window is None or self.webview is None:
            return
        state = self.window.get_window().get_state() if self.window.get_window() else 0
        full = bool(state & (Gdk.WindowState.MAXIMIZED | Gdk.WindowState.FULLSCREEN | Gdk.WindowState.TILED))
        script = "window.scarletWindow && window.scarletWindow(%s)" % json.dumps({"maximized": full, "frameless": FRAMELESS})
        self.webview.evaluate_javascript(script, -1, None, None, None, None, None)

    def _on_load_changed(self, webview, event):
        if event == WebKit2.LoadEvent.STARTED and not self.alt_pending:
            self.failed = False
        if event != WebKit2.LoadEvent.FINISHED:
            return
        if self.alt_pending:
            # The placeholder (or the failed load before it) finished: not the page; the retry timer keeps running.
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

    def _on_load_failed(self, webview, event):
        self.failed = True
        self.alt_pending = True
        webview.load_alternate_html(ALTERNATE_HTML, URL)
        if self.retry_id is None:
            self.retry_id = GLib.timeout_add_seconds(2, self._retry)

    def _retry(self):
        self.webview.load_uri(URL)
        return True  # keep retrying every 2 s; FINISHED removes this source

    def _smoke_timeout(self):
        print("failed", flush=True)
        self.quit()
        return GLib.SOURCE_REMOVE

    def _on_decide_policy(self, webview, decision, decision_type):
        if decision_type == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri() or ""
            if uri and not uri.startswith(BASE):
                launch_browser(uri)
                decision.ignore()  # the system browser takes it, the view stays put
                return True
        return False

    def _on_permission_request(self, webview, request):
        if isinstance(request, WebKit2.NotificationPermissionRequest):
            request.allow()
        else:
            request.deny()
        return True

    def _on_create(self, webview, navigation_action):
        request = navigation_action.get_request() if navigation_action is not None else None
        uri = request.get_uri() if request is not None else None
        if uri:
            launch_browser(uri)
        return None

    def _zoom(self, delta):
        self.zoom = round(min(ZOOM_MAX, max(ZOOM_MIN, self.zoom + delta)), 2)
        if self.webview:
            self.webview.set_zoom_level(self.zoom)

    def _action_reload(self, action, parameter):
        if self.webview:
            self.webview.reload()

    def _action_quit(self, action, parameter):
        self.quit()

    def _action_fullscreen(self, action, parameter):
        if self.window is None:
            return
        if self.window.is_fullscreen():
            self.window.unfullscreen()
        else:
            self.window.fullscreen()

    def _action_zoom_in(self, action, parameter):
        self._zoom(ZOOM_STEP)

    def _action_zoom_out(self, action, parameter):
        self._zoom(-ZOOM_STEP)

    def _action_zoom_reset(self, action, parameter):
        self.zoom = 1.0
        if self.webview:
            self.webview.set_zoom_level(1.0)


def main():
    GLib.set_prgname("scarlet")
    GLib.set_application_name("Scarlet")
    app = ScarletApp(smoke="--smoke" in sys.argv)
    app.run([])
    if app.smoke:
        sys.exit(0 if app.smoke_ok else 1)


if __name__ == "__main__":
    main()
