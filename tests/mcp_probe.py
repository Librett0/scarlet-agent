"""python3 tests/mcp_probe.py SERVER.py TOOL JSON_ARGS  - initialize, list the tools, call one, print the result"""
import json, subprocess, sys, time
p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def rpc(n, method, params=None):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n"); p.stdin.flush()
    return json.loads(p.stdout.readline())
print("server:", rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1"}})["result"]["serverInfo"])
p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"); p.stdin.flush()
print("tools:", [t["name"] for t in rpc(2, "tools/list")["result"]["tools"]])
t = time.time(); r = rpc(3, "tools/call", {"name": sys.argv[2], "arguments": json.loads(sys.argv[3])})["result"]
print(f"{sys.argv[2]} ({time.time() - t:.1f} s, error={r['isError']}):", r["content"][0]["text"][:600])
p.stdin.close(); p.wait(5)
