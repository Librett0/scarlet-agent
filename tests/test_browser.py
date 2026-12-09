"""Needs a display: dev/offscreen.sh python3 -m unittest tests.test_browser -v   (from the repository root)"""
import http.server
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
TMP = tempfile.mkdtemp(prefix="scarlet-browser-")
os.environ["SCARLET_CACHE"] = os.path.join(TMP, "cache")
sys.path.insert(0, HERE)
import importlib  # noqa: E402
import paths  # noqa: E402
importlib.reload(paths)
import browser  # noqa: E402

PAGES = {
    "/": "<html><head><title>Home</title></head><body><h1>Welcome</h1><p>This is the first page of the fixture site.</p>"
         "<a href='/second'>Go to second</a>"
         "<form action='/search' method='get'><label for=q>Query</label><input id=q name=q placeholder='search'>"
         "<button type=submit>Search</button></form></body></html>",
    "/second": "<html><head><title>Second</title></head><body><h1>Second page</h1>"
               "<p>Here lives the second page with enough text to be read as a paragraph.</p></body></html>",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        if parts.path == "/search":
            query = urllib.parse.parse_qs(parts.query).get("q", [""])[0]
            body = f"<html><head><title>Results</title></head><body><h1>Results for {query}</h1></body></html>"
        else:
            body = PAGES.get(parts.path, "<title>404</title>")
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def ref_of(text, label):
    for line in text.splitlines():
        if label in line and "[ref=" in line:
            return int(line.split("[ref=")[1].split("]")[0])
    raise AssertionError(f"no ref for {label} in:\n{text}")


class Driving(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.b = browser.Browser(idle=300, allow_local=True)

    @classmethod
    def tearDownClass(cls):
        cls.b.stop()
        cls.server.shutdown()

    def test_flow(self):
        b = self.b
        self.assertIn("Home", b.run("browser_open", {"url": self.base + "/"}))
        snap = b.run("browser_snapshot", {})
        self.assertIn("# Welcome", snap)
        self.assertIn("[ref=", snap)
        self.assertIn("Go to second", snap)
        q = ref_of(snap, "input")
        out = b.run("browser_type", {"ref": q, "text": "scarlet", "submit": True})
        self.assertIn("Results", out + b.run("browser_snapshot", {}))
        self.assertIn("q=scarlet", b.run("browser_snapshot", {}))
        self.assertIn("Results for scarlet", b.run("browser_read", {}))
        self.assertIn("new page", b.run("browser_back", {}))
        snap = b.run("browser_snapshot", {})
        out = b.run("browser_click", {"ref": ref_of(snap, "Go to second")})
        self.assertIn("new page", out)
        self.assertIn("Second page", b.run("browser_read", {}))
        self.assertIn("Same page", b.run("browser_scroll", {"direction": "down"}))
        shot = b.run("browser_screenshot", {})
        path = shot.split("Screenshot: ")[1].split(" (")[0]
        with open(path, "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        self.assertRegex(shot, r"\((1280x800|2560x1600) PNG")   # the virtual display may scale by 2
        self.assertTrue(b.run("browser_click", {"ref": 999}).startswith("error:"))

    def test_idle_shutdown(self):
        b = browser.Browser(idle=1, allow_local=True)
        try:
            b.open(self.base + "/")
            self.assertTrue(b.alive())
            time.sleep(3)
            self.assertFalse(b.alive())
            self.assertIn("Home", b.open(self.base + "/")["title"])   # and it comes back on demand
        finally:
            b.stop()


class Refusals(unittest.TestCase):
    def test_refused(self):
        b = browser.Browser()
        for url in ("file:///etc/passwd", "http://127.0.0.1:1/", "http://192.168.1.1/", "ftp://example.com/", "javascript:alert(1)"):
            self.assertTrue(b.run("browser_open", {"url": url}).startswith("error:"), url)
        self.assertFalse(b.alive())     # refusing must not even start the browser


if __name__ == "__main__":
    unittest.main()
