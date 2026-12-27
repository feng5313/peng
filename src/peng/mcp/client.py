"""
MCP 客户端

🔧 事务#4035：MCP 客户端会话层——在 Transport 之上实现 JSON-RPC 2.0 请求/响应关联
与 MCP 生命周期（initialize → notifications/initialized → tools/list / tools/call）。

用法：
    transport = StdioTransport("npx", ["-y", "@modelcontextprotocol/server-everything"])
    client = MCPClient("everything", transport)
    await client.initialize()
    tools = await client.list_tools()
    result = await client.call_tool("echo", {"text": "hi"})
    await client.close()

线程/协程模型：每个 client 绑定一个传输；request() 为并发安全（按 id 关联响应），
服务器主动发来的 request/notification 进入 notifications 队列（通过
drain_notifications 获取；服务器发起的 request 统一回 MethodNotFound）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from peng.mcp.transport import DEFAULT_PROTOCOL_VERSION, MCPTransportClosed, Transport


logger = logging.getLogger(__name__)

CLIENT_INFO = {"name": "peng", "version": "1.0"}
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class MCPError(Exception):
    """MCP 客户端错误（握手失败、远端返回错误等）"""


class MCPRemoteError(MCPError):
    """远端返回 JSON-RPC error 对象（含 code/message/data）"""

    def __init__(self, code: int, message: str, data: Any = None, method: str = "") -> None:
        self.code = code
        self.data = data
        self.method = method
        prefix = f"方法 {method} " if method else ""
        super().__init__(f"{prefix}返回错误 {code}: {message}" + (f"（{data}）" if data is not None else ""))


class MCPClient:
    """单个 MCP 服务的客户端会话"""

    def __init__(self, name: str, transport: Transport, *, timeout: float = 60.0) -> None:
        self.name = name
        self.transport = transport
        self.timeout = timeout  # 单个请求超时（秒）；tools/call 可单独覆盖
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str = DEFAULT_PROTOCOL_VERSION
        self.instructions: str = ""
        self.capabilities: dict[str, Any] = {}
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader_task: asyncio.Task | None = None
        self._closed = False
        self._initialize_lock = asyncio.Lock()
        self._initialized = False

    @property
    def initialized(self) -> bool:
        return self._initialized

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def initialize(self) -> dict[str, Any]:
        """执行 MCP initialize 握手；成功后发送 notifications/initialized"""
        async with self._initialize_lock:
            if self._initialized:
                return self.server_info
            await self.transport.start()
            self._reader_task = asyncio.create_task(self._reader_loop())
            try:
                result = await self.request(
                    "initialize",
                    {
                        "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": CLIENT_INFO,
                    },
                    timeout=self.timeout,
                )
            except Exception:
                await self._shutdown_transport()
                raise
            self.protocol_version = str(result.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            if self.protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
                await self._shutdown_transport()
                raise MCPError(
                    f"MCP 服务 '{self.name}' 协议版本 {self.protocol_version} 不受支持"
                    f"（支持: {', '.join(SUPPORTED_PROTOCOL_VERSIONS)}）"
                )
            self.capabilities = result.get("capabilities") or {}
            self.server_info = result.get("serverInfo") or {}
            self.instructions = str(result.get("instructions") or "")
            # 传输层按协商版本更新协议头
            pv = getattr(self.transport, "protocol_version", None)
            if pv is not None:
                self.transport.protocol_version = self.protocol_version  # type: ignore[attr-defined]
            await self.notify("notifications/initialized")
            self._initialized = True
            logger.info(
                f"[MCP] 服务 '{self.name}' 握手成功: "
                f"{self.server_info.get('name', '?')} {self.server_info.get('version', '?')} "
                f"protocol={self.protocol_version} capabilities={list(self.capabilities.keys())}"
            )
            return result

    async def close(self) -> None:
        """关闭会话（幂等）"""
        if self._closed:
            return
        self._closed = True
        await self._shutdown_transport()

    async def _shutdown_transport(self) -> None:
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[MCP] 读取循环退出异常（忽略）: {e}")
            self._reader_task = None
        # 唤醒所有等待中的请求
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(MCPTransportClosed(f"MCP 服务 '{self.name}' 已关闭"))
        self._pending.clear()
        try:
            await self.transport.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[MCP] 关闭传输失败（忽略）: {e}")

    # ------------------------------------------------------------------
    # 消息收发
    # ------------------------------------------------------------------

    def _allocate_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _reader_loop(self) -> None:
        """持续读取传输消息，按 id 分发到等待的 request 或放入 notifications 队列"""
        try:
            while not self._closed:
                msg = await self.transport.receive()
                if msg is None:
                    break  # 传输关闭
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                if msg_id is not None and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg_id, None) if isinstance(msg_id, int) else None
                    if fut is None:
                        logger.warning(f"[MCP] '{self.name}' 收到无匹配请求的响应 id={msg_id}，忽略")
                        continue
                    if not fut.done():
                        fut.set_result(msg)
                    continue
                # 服务器发起的 request（带 id 无 result）或 notification（无 id）
                if msg_id is not None and "method" in msg:
                    # 服务器→客户端 request：本客户端不提供 server 侧能力，统一回 MethodNotFound
                    try:
                        await self._respond_error(msg_id, -32601, "client does not support this method")
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"[MCP] 回复服务器 request 失败: {e}")
                    continue
                await self._notifications.put(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[MCP] '{self.name}' 读取循环异常退出: {e}")
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(MCPTransportClosed(f"MCP 服务 '{self.name}' 连接已断开"))
            self._pending.clear()

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        """发送 JSON-RPC request 并等待响应 result

        Raises:
            MCPRemoteError: 远端返回 error
            MCPTransportError/MCPTransportClosed: 传输层失败
            MCPError: 响应缺少 result/error
            asyncio.TimeoutError: 超时
        """
        if self._closed:
            raise MCPTransportClosed(f"MCP 服务 '{self.name}' 已关闭")
        req_id = self._allocate_id()
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self.transport.send(message)
            # 传输层可能已同步把响应放入收件箱（HTTP 单 JSON 响应），
            # 由 reader_loop 统一取出关联，这里只等待 future
            resp = await asyncio.wait_for(fut, timeout=timeout or self.timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            raise
        except Exception:
            self._pending.pop(req_id, None)
            raise
        if "error" in resp and resp["error"] is not None:
            err = resp["error"] or {}
            raise MCPRemoteError(int(err.get("code", 0)), str(err.get("message", "")), err.get("data"), method)
        if "result" not in resp:
            raise MCPError(f"MCP 服务 '{self.name}' 方法 {method} 的响应缺少 result: {json.dumps(resp)[:200]}")
        return resp["result"]

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """发送 JSON-RPC notification（无 id，不等待响应）"""
        if self._closed:
            raise MCPTransportClosed(f"MCP 服务 '{self.name}' 已关闭")
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self.transport.send(message)

    async def _respond_error(self, msg_id: Any, code: int, message: str) -> None:
        await self.transport.send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})

    async def drain_notifications(self) -> list[dict[str, Any]]:
        """取出当前排队的所有服务器 notification（如 tools/list_changed）"""
        out: list[dict[str, Any]] = []
        while not self._notifications.empty():
            out.append(self._notifications.get_nowait())
        return out

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    def supports_tools(self) -> bool:
        return "tools" in self.capabilities

    async def list_tools(self) -> list[dict[str, Any]]:
        """tools/list（处理分页 nextCursor），返回所有工具定义"""
        if not self.supports_tools():
            raise MCPError(f"MCP 服务 '{self.name}' 不支持 tools（capabilities 无 tools）")
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):  # 防御分页死循环
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = await self.request("tools/list", params)
            if not isinstance(result, dict):
                raise MCPError(f"MCP 服务 '{self.name}' tools/list 返回非对象: {type(result).__name__}")
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """tools/call，返回 CallToolResult（content/isError/structuredContent）

        Raises:
            MCPRemoteError: 协议级错误（工具不存在等）
            MCPError: result 结构非法
        """
        params = {"name": tool_name, "arguments": arguments or {}}
        result = await self.request("tools/call", params, timeout=timeout)
        if not isinstance(result, dict) or "content" not in result:
            raise MCPError(f"MCP 服务 '{self.name}' 工具 {tool_name} 返回非法 CallToolResult: {json.dumps(result)[:200]}")
        return result
