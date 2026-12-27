"""
MCP（Model Context Protocol）客户端

🔧 事务#4035：实现 MCP 服务支持——在 config/peng.json 的 mcp.servers 中定义命名
MCP 服务，事务描述中用 @mcp=<name> 启用（可多个），启用的服务的工具以
mcp_<server>_<tool> 名称注册到工具注册表供大模型调用。

协议实现依据 MCP 规范 2025-06-18（JSON-RPC 2.0）：
- stdio 传输：子进程 stdin/stdout 按换行分隔的 JSON-RPC 消息，stderr 为日志
- Streamable HTTP 传输：单一 endpoint，POST 带 Accept: application/json, text/event-stream，
  响应可能是 SSE 流或单个 JSON；notification 返回 202；initialize 响应可带
  Mcp-Session-Id，后续请求必须携带；后续请求带 MCP-Protocol-Version 头；DELETE 结束会话
- 生命周期：initialize → notifications/initialized → tools/list / tools/call

设计为自研轻量客户端（不引入 mcp SDK，避免其庞大依赖链），只实现 client 侧所需。
"""

from peng.mcp.client import MCPClient, MCPError, MCPRemoteError
from peng.mcp.transport import (
    MCPTransportClosed,
    MCPTransportError,
    StdioTransport,
    StreamableHTTPTransport,
    Transport,
)

__all__ = [
    "MCPClient",
    "MCPError",
    "MCPRemoteError",
    "MCPTransportClosed",
    "MCPTransportError",
    "StdioTransport",
    "StreamableHTTPTransport",
    "Transport",
]
