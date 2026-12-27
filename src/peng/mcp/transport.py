"""
MCP 传输层

🔧 事务#4035：实现 MCP 的两种传输：

1. StdioTransport：通过子进程 stdin/stdout 交换换行分隔的 JSON-RPC 消息
   - 写：message 序列化为单行 JSON（协议要求消息内不得含换行）+ "\\n" 写入 stdin
   - 读：逐行读取 stdout，每行一个 JSON-RPC 消息；stderr 转发到 logger
   - 关闭：关闭 stdin，等待子进程退出，超时则 terminate/kill

2. StreamableHTTPTransport：MCP 规范 2025-06-18 的 Streamable HTTP
   - 每个 JSON-RPC 消息一个 POST，Accept 同时带 application/json 与 text/event-stream
   - 服务器对 request 的响应可能是 application/json（单个 JSON-RPC 响应）或
     text/event-stream（SSE 流，携带一个或多个消息，以匹配 id 的 response 为准）
   - 对 notification / response 的 POST 返回 202 Accepted（无 body）
   - initialize 响应可带 Mcp-Session-Id，后续所有请求必须携带；会话失效（404）
     由上层重新 initialize
   - 后续请求携带 MCP-Protocol-Version 头
   - close() 发送 DELETE 结束会话（服务器不支持时返回 405，忽略）
   - 支持命名代理（llm.proxies）/直接 URL（由上层解析为 proxy URL 传入）

统一接口（Transport）：
    await start()
    await send(message: dict)        # 发送一条 JSON-RPC 消息
    msg = await receive() -> dict    # 接收一条消息（传输关闭返回 None）
    await close()

说明：本客户端不打开 GET SSE 长连接（规范允许服务器不提供；服务器在 POST 的 SSE
流中即可返回 response 以及服务器发起的 request/notification，足够 client 侧使用）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SESSION_ID_HEADER = "Mcp-Session-Id"
PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"


class MCPTransportError(Exception):
    """传输层错误（连接失败、读写失败、协议帧错误）"""


class MCPTransportClosed(MCPTransportError):
    """传输已关闭"""


class Transport(ABC):
    """MCP 传输抽象基类"""

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def send(self, message: dict[str, Any]) -> None: ...

    @abstractmethod
    async def receive(self) -> dict[str, Any] | None: ...

    @abstractmethod
    async def close(self) -> None: ...


def _dumps_line(message: dict[str, Any]) -> str:
    """把 JSON-RPC 消息序列化为单行（协议要求消息内不得含换行）"""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# stdio
# ---------------------------------------------------------------------------


class StdioTransport(Transport):
    """stdio 传输：子进程 stdin/stdout 交换换行分隔 JSON-RPC"""

    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        *,
        startup_timeout: float = 30.0,
    ) -> None:
        self.command = command
        self.args = list(args or [])
        self.env = env
        self.cwd = cwd or None
        self.startup_timeout = startup_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._closed = False
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        # 子进程退出异常时的诊断信息（stderr 尾部），供上层报错
        self.last_stderr_tail: str = ""

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> None:
        import os

        try:
            self._proc = await asyncio.create_subprocess_exec(
                self.command,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=({**os.environ, **self.env} if self.env else None),
                limit=64 * 1024 * 1024,  # 工具结果可能很大（base64 图片等）
            )
        except (FileNotFoundError, PermissionError, OSError) as e:
            raise MCPTransportError(f"启动 MCP 服务进程失败: {self.command} {e}") from e
        self._stdout_queue = asyncio.Queue()
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())
        logger.info(
            f"[MCPstdio] 已启动子进程 pid={self._proc.pid}: {self.command} {' '.join(self.args)}"
        )

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        assert self._stdout_queue is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break  # EOF：子进程退出
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    logger.warning(f"[MCPstdio] 收到非 JSON 行，已忽略: {text[:200]}")
                    continue
                if isinstance(msg, (dict, list)):
                    # 批量消息（规范允许 JSON-RPC 批量，逐条入队）
                    for item in msg if isinstance(msg, list) else [msg]:
                        if isinstance(item, dict):
                            await self._stdout_queue.put(item)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[MCPstdio] stdout 读取结束: {e}")
        finally:
            await self._stdout_queue.put(None)  # 通知关闭

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        tail: list[str] = []
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail.append(text)
                    if len(tail) > 20:
                        tail.pop(0)
                    logger.info(f"[MCPstdio] stderr: {text[:500]}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[MCPstdio] stderr 读取结束: {e}")
        finally:
            self.last_stderr_tail = "\n".join(tail)

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise MCPTransportClosed("stdio 传输已关闭")
        data = (_dumps_line(message) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            rc = self._proc.returncode
            detail = f"（子进程已退出，returncode={rc}）" if rc is not None else ""
            raise MCPTransportClosed(f"写入 MCP 子进程 stdin 失败{detail}: {e}") from e

    async def receive(self) -> dict[str, Any] | None:
        if self._stdout_queue is None:
            raise MCPTransportError("stdio 传输尚未 start()")
        return await self._stdout_queue.get()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        # 规范：关闭 stdin，等待子进程退出
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            logger.info(f"[MCPstdio] 子进程 pid={proc.pid} 5s 内未退出，发送 terminate")
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        for t in (self._reader_task, self._stderr_task):
            if t is not None and not t.done():
                t.cancel()
        logger.info(f"[MCPstdio] 子进程 pid={proc.pid} 已关闭 (returncode={proc.returncode})")


# ---------------------------------------------------------------------------
# Streamable HTTP
# ---------------------------------------------------------------------------

_SSE_DONE = object()  # SSE 解析内部哨兵：流结束


class StreamableHTTPTransport(Transport):
    """Streamable HTTP 传输（MCP 规范 2025-06-18）"""

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        proxy: str = "",
        timeout: float = 300.0,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self.proxy = proxy or None
        self.timeout = timeout
        self.protocol_version = protocol_version
        self.session_id: str | None = None
        self._client: Any = None  # httpx.AsyncClient
        self._closed = False
        self._inbox: asyncio.Queue[dict[str, Any] | None] | None = None
        self._sender_lock = asyncio.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    def _request_headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        h.update(self.headers)
        if self.session_id:
            h[SESSION_ID_HEADER] = self.session_id
        # 协议版本头：initialize 本身不带（会话尚未建立），其余请求携带
        h[PROTOCOL_VERSION_HEADER] = self.protocol_version
        return h

    async def start(self) -> None:
        self._inbox = asyncio.Queue()
        self._client = httpx.AsyncClient(
            proxy=self.proxy,
            timeout=httpx.Timeout(self.timeout, connect=min(30.0, self.timeout)),
            follow_redirects=True,
        )
        logger.info(
            f"[MCPhttp] 客户端就绪: {self.url}"
            + (f"（经代理 {self.proxy}）" if self.proxy else "")
        )

    async def send(self, message: dict[str, Any]) -> None:
        if self._closed or self._client is None:
            raise MCPTransportClosed("HTTP 传输已关闭")
        is_request = message.get("id") is not None
        async with self._sender_lock:
            try:
                resp = await self._client.post(
                    self.url,
                    content=_dumps_line(message),
                    headers=self._request_headers(),
                )
            except httpx.HTTPError as e:
                raise MCPTransportError(f"MCP HTTP 请求失败: {self.url}: {e}") from e

            sid = resp.headers.get(SESSION_ID_HEADER)
            if sid:
                self.session_id = sid

            if resp.status_code == 202:
                # notification / response 已受理，无 body
                return
            if resp.status_code == 404 and self.session_id:
                raise MCPTransportError("MCP 会话已失效（404），需要重新 initialize")
            if resp.status_code >= 400:
                raise MCPTransportError(
                    f"MCP HTTP 错误 {resp.status_code}: {resp.text[:500]}"
                )
            if not is_request:
                # 服务器对 notification 返回了非 202 响应：忽略 body
                return

            ctype = resp.headers.get("content-type", "").lower()
            if "text/event-stream" in ctype:
                await self._consume_sse(resp)
            else:
                # 单个 JSON（或 JSON-RPC 批量）
                try:
                    body = resp.json()
                except ValueError as e:
                    raise MCPTransportError(
                        f"MCP HTTP 响应非 JSON（content-type={ctype}）: {resp.text[:200]}"
                    ) from e
                items = body if isinstance(body, list) else [body]
                for item in items:
                    if isinstance(item, dict):
                        await self._inbox.put(item)

    async def _consume_sse(self, resp: Any) -> None:
        """消费 SSE 流直到流结束（服务器在返回 response 后会关闭流）"""
        event = "message"
        data_lines: list[str] = []
        found_response = False
        try:
            async for raw in resp.aiter_lines():
                if raw == "":
                    # 空行：事件结束
                    if data_lines:
                        data = "\n".join(data_lines)
                        data_lines = []
                        msg = self._parse_sse_data(event, data)
                        if msg is not None:
                            await self._inbox.put(msg)
                            if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                                found_response = True
                    event = "message"
                    continue
                if raw.startswith(":"):
                    continue  # 注释/心跳
                if raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    data_lines.append(raw[5:].lstrip())
            # 流结束前未以空行结尾的残余数据
            if data_lines:
                msg = self._parse_sse_data(event, "\n".join(data_lines))
                if msg is not None:
                    await self._inbox.put(msg)
        except Exception as e:  # noqa: BLE001
            if not found_response:
                raise MCPTransportError(f"MCP SSE 流读取失败: {e}") from e

    @staticmethod
    def _parse_sse_data(event: str, data: str) -> dict[str, Any] | None:
        try:
            msg = json.loads(data)
        except ValueError:
            logger.warning(f"[MCPhttp] SSE data 非 JSON，已忽略: {data[:200]}")
            return None
        if isinstance(msg, dict):
            return msg
        if isinstance(msg, list):
            # 批量：取第一个 dict（极少见）
            for item in msg:
                if isinstance(item, dict):
                    return item
        return None

    async def receive(self) -> dict[str, Any] | None:
        if self._inbox is None:
            raise MCPTransportError("HTTP 传输尚未 start()")
        return await self._inbox.get()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._client is None:
            return
        if self.session_id:
            # 规范：DELETE 结束会话；服务器不支持（405）则忽略
            try:
                await self._client.delete(self.url, headers={SESSION_ID_HEADER: self.session_id})
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[MCPhttp] DELETE 会话失败（忽略）: {e}")
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001
            pass
        await self._inbox.put(None)
        logger.info("[MCPhttp] 客户端已关闭")
