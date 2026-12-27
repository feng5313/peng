"""测试用最小 MCP stdio 服务（JSON-RPC 2.0，换行分隔）

实现 initialize / notifications/initialized / tools/list / tools/call，
提供三个工具：echo（回显）、add（数值相加）、image（返回 1x1 PNG base64）。
用法：python mcp_stdio_server.py（由 MCPClient 通过 stdin/stdout 驱动）
"""


import json
import sys

# 1x1 红色 PNG
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)

TOOLS = [
    {
        "name": "echo",
        "description": "回显输入文本",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "add",
        "description": "两数相加",
        "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}}, "required": ["a", "b"]},
    },
    {
        "name": "image",
        "description": "返回一张图片",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fail",
        "description": "总是返回 isError",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(req):
    method = req.get("method")
    req.get("id")  # noqa: B018 — 仅为可读性：显式表明 notification 无 id
    if method == "initialize":
        return {
            "protocolVersion": req["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "test-stdio", "version": "0.1"},
            "instructions": "test server",
        }
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = req["params"]["name"]
        args = req["params"].get("arguments", {})
        if name == "echo":
            return {"content": [{"type": "text", "text": f"echo: {args.get('text', '')}"}], "isError": False}
        if name == "add":
            return {"content": [{"type": "text", "text": str(args.get("a", 0) + args.get("b", 0))}], "isError": False}
        if name == "image":
            return {"content": [{"type": "image", "data": PNG_B64, "mimeType": "image/png"},
                                {"type": "text", "text": "a png"}], "isError": False}
        if name == "fail":
            return {"content": [{"type": "text", "text": "boom"}], "isError": True}
        raise ValueError(f"unknown tool {name}")
    if method and method.startswith("notifications/"):
        return None
    raise LookupError(method)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        try:
            result = handle(req)
        except LookupError:
            if req.get("id") is not None:
                send({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32601, "message": "Method not found"}})
            continue
        except Exception as e:  # noqa: BLE001
            if req.get("id") is not None:
                send({"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32602, "message": str(e)}})
            continue
        if req.get("id") is not None and result is not None:
            send({"jsonrpc": "2.0", "id": req["id"], "result": result})


if __name__ == "__main__":
    main()
