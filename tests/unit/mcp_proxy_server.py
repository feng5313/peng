"""测试用最小 HTTP 转发代理（线程 http.server）

httpx 的 proxy=http://host:port 会把请求行写成绝对 URL（GET http://target/path HTTP/1.1）。
本代理解析目标后用 http.client 转发，并在转发请求头中加入 X-Test-Proxy-Mark，
以便目标服务（mcp_http_server 的 /_stats）证明流量确实经过了代理。
GET /_stats 返回本代理统计（proxied_requests）。
"""

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

STATS = {"proxied_requests": 0, "targets": []}


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _read(self):
        n = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        if self.path.startswith("/_stats"):
            body = json.dumps(STATS).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._forward()

    def do_POST(self):
        self._forward()

    def do_DELETE(self):
        self._forward()

    def _forward(self):
        u = urlparse(self.path)
        if not u.hostname:
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        STATS["proxied_requests"] += 1
        STATS["targets"].append(f"{u.hostname}:{u.port}")
        body = self._read()
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=10)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection")}
        headers["Host"] = f"{u.hostname}:{u.port or 80}"
        headers["Content-Length"] = str(len(body))
        headers["X-Test-Proxy-Mark"] = "1"
        conn.request(self.command, u.path + (f"?{u.query}" if u.query else ""), body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()


def serve(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), ProxyHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv
