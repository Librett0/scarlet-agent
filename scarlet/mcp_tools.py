"""mcp_tools.py - "qwen-tools": the harness's tools (tools.py) for the local Codex agent, over MCP stdio.

web_search (SearXNG on demand), read_page (trafilatura, Lightpanda), memory_save / memory_search /
memory_forget (the same memory the phone chat uses), chat_search. Registered in ~/.codex-local/config.toml.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcp_base  # noqa: E402
import tools  # noqa: E402

TOOLS = [{"name": s["function"]["name"], "description": s["function"]["description"], "inputSchema": s["function"]["parameters"]}
         for s in tools.SCHEMAS]


def call(name, arguments):
    text = tools.run(name, arguments)
    return text, text.startswith("error:")


if __name__ == "__main__":
    mcp_base.serve("qwen-tools", "1.0", TOOLS, call,
                   instructions="Cheap web search and page reading on this PC, and the user's long-term memory "
                                "(shared with their phone chat). Prefer these over a browser for reading the web.")
