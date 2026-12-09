"""mcp_browser.py - "scarlet-browser": the browser tools (browser.py) over MCP stdio, for a Codex home.

Add to a config.toml:  [mcp_servers.scarlet-browser]  command = "python3"  args = ["<repo>/scarlet/mcp_browser.py"]
The browser starts on the first call and stops after idle time. It needs a display (Wayland or X) to run in.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser  # noqa: E402
import mcp_base  # noqa: E402

TOOLS = [{"name": s["function"]["name"], "description": s["function"]["description"], "inputSchema": s["function"]["parameters"]}
         for s in browser.SCHEMAS]


def call(name, arguments):
    text = browser.run(name, arguments)
    return text, text.startswith("error:")


if __name__ == "__main__":
    try:
        mcp_base.serve("scarlet-browser", "1.0", TOOLS, call,
                       instructions="A real browser on this PC (WebKit, started on demand). Open a page, take a "
                                    "snapshot, act on the [ref=N] numbers, snapshot again.")
    finally:
        browser._default.stop()
