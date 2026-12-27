"""测试用最小 MCP Streamable HTTP 服务（线程 http.server，无第三方依赖）

实现 MCP 规范 2025-06-18 Streamable HTTP：
- POST：JSON-RPC request → 按 QUERY 参数选择 application/json 或 text/event-stream 响应
- initialize 响应带 Mcp-Session-Id；后续请求校验该头与 MCP-Protocol-Version 头
- notification → 202 Accepted
- DELETE → 200 结束会话
- GET /_stats 返回统计（请求数、是否见到 session/protocol 头、DELETE 次数）
工具与 stdio 版一致（echo/add/image/fail）。
"""


import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)
TOOLS = [
    {"name": "echo", "description": "回显输入文本",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "add", "description": "两数相加",
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]}},
    {"name": "image", "description": "返回一张图片", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "fail", "description": "总是返回 isError", "inputSchema": {"type": "object", "properties": {}}},
]

STATS = {"requests": 0, "session_seen": 0, "protocol_seen": 0, "deletes": 0, "notifications": 0, "headers": []}
SESSION = "test-session-xyz"


def handle(req):
    method = req.get("method")
    if method == "initialize":
        return {"protocolVersion": req["params"].get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "test-http", "version": "0.1"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = req["params"]["name"]
        args = req["params"].get("arguments", {})
        if name == "echo":
            return {"content": [{"type": "text", "text": f"echo: {args.get('text', '')}"}]}
        if name == "add":
            return {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}
        if name == "image":
            return {"content": [{"type": "image", "data": PNG_B64, "mimeType": "image/png"}, {"type": "text", "text": "a png"}]}
        if name == "fail":
            return {"content": [{"type": "text", "text": "boom"}], "isError": True}
    raise LookupError(method)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 静默
        pass

    def _read(self):
        n = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(n) if n else b""

    def _send(self, status, body=b"", ctype="application/json", extra=None):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
        else:
            self.send_header("Content-Length", "0")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if urlparse(self.path).path == "/_stats":
            body = json.dumps(STATS).encode()
            return self._send(200, body)
        if urlparse(self.path).path == "/_reset":
            STATS.update({"requests": 0, "session_seen": 0, "protocol_seen": 0, "deletes": 0, "notifications": 0, "headers": []})
            return self._send(200, b"{}")
        # GET SSE 流：本测试服务器不支持（规范允许返回 405）
        self._send(405)

    def do_DELETE(self):
        STATS["deletes"] += 1
        self._send(200, b"{}")

    def do_POST(self):
        STATS["requests"] += 1
        STATS["headers"].append({k.lower(): v for k, v in self.headers.items() if k.lower() in ("mcp-session-id", "mcp-protocol-version", "accept", "content-type", "x-test-proxy-mark", "authorization")})
        if self.headers.get("Mcp-Session-Id"):
            STATS["session_seen"] += 1
        if self.headers.get("MCP-Protocol-Version"):
            STATS["protocol_seen"] += 1
        req = json.loads(self._read() or b"{}")
        if req.get("id") is None:
            STATS["notifications"] += 1
            return self._send(202)
        try:
            result = handle(req)
        except LookupError:
            body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32601, "message": "Method not found"}}).encode()
            return self._send(200, body)
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": result}
        extra = {"Mcp-Session-Id": SESSION} if req.get("method") == "initialize" else None
        q = parse_qs(urlparse(self.path).query)
        if q.get("mode", ["json"])[0] == "sse":
            body = f"event: message\ndata: {json.dumps(resp)}\n\n".encode()
            return self._send(200, body, "text/event-stream", extra)
        return self._send(200, json.dumps(resp).encode(), "application/json", extra)


def serve(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    s = serve(port)
    print(f"listening on {s.server_address[1]}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
