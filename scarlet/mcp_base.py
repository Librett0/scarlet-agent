"""mcp_base.py - a minimal MCP server over stdio (newline-delimited JSON-RPC 2.0), standard library only.

serve(name, tools, call): tools is a list of MCP tool definitions ({name, description, inputSchema});
call(name, arguments) -> (text, is_error). Logs go to stderr; stdout carries only protocol messages.
"""
import json
import sys

PROTOCOL = "2025-06-18"
CLIENT = {}   # the clientInfo the connecting program sent (name, title, version): who is asking


def serve(name, version, tools, call, instructions=""):
    out = sys.stdout

    def send(message):
        out.write(json.dumps(message, ensure_ascii=False) + "\n")
        out.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        method, number = message.get("method"), message.get("id")
        if number is None:          # a notification (notifications/initialized, cancelled, ...)
            continue
        params = message.get("params") or {}
        if method == "initialize":
            CLIENT.update(params.get("clientInfo") or {})
            result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": name, "version": version}}
            if instructions:
                result["instructions"] = instructions
            send({"jsonrpc": "2.0", "id": number, "result": result})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": number, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": number, "result": {"tools": tools}})
        elif method == "tools/call":
            try:
                text, is_error = call(params.get("name"), params.get("arguments") or {})
            except Exception as error:   # a tool must never take the server down
                text, is_error = f"error: {type(error).__name__}: {error}", True
            send({"jsonrpc": "2.0", "id": number, "result": {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}})
        else:
            send({"jsonrpc": "2.0", "id": number, "error": {"code": -32601, "message": f"no method {method}"}})
