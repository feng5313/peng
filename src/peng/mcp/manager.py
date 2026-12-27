"""
MCP 服务管理器：把启用的 MCP 服务的工具接入工具注册表

🔧 事务#4035：实现 MCP 服务支持。

流程（由 PengAgent 在事务进程启动、拿到 task 后调用 attach）：
1. 解析事务描述 content 中的 @mcp=<name>（可多个）→ 配置中查命名服务
2. 为每个服务建立传输（stdio / Streamable HTTP，http 支持代理）并 initialize 握手
3. tools/list → 每个远端工具包装为 MCPTool（注册名 mcp_<server>_<tool>）注册到 ToolRegistry
4. 事务进程结束（或 agent 关闭）时 close()：注销工具、关闭会话（stdio 杀子进程 / HTTP DELETE）

默认不启用：content 无 @mcp= 时 attach 直接返回，不建立任何连接、不注册任何工具。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from peng.mcp.client import MCPClient, MCPRemoteError
from peng.mcp.transport import StdioTransport, StreamableHTTPTransport
from peng.tools.base import DualOutput, Tool, ToolError

logger = logging.getLogger(__name__)

# 工具名安全化：非法字符替换为 _（OpenAI function name 允许 [a-zA-Z0-9_-]）
_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_TOOL_NAME_MAX_LEN = 64  # OpenAI function name 上限


def make_tool_name(server: str, tool: str) -> str:
    """生成注册名 mcp_<server>_<tool>（各段安全化，整体不超过 64 字符）"""
    s = _UNSAFE_NAME_RE.sub("_", server)
    t = _UNSAFE_NAME_RE.sub("_", tool)
    name = f"mcp_{s}_{t}"
    if len(name) > _TOOL_NAME_MAX_LEN:
        # 超长：保留 mcp_ 前缀与工具名尾部（尾部更具区分度），中间用折叠标记
        keep = _TOOL_NAME_MAX_LEN - len("mcp_") - len("…") - len(t)
        keep = max(1, min(keep, len(s)))
        name = f"mcp_{s[:keep]}…{t}"
        name = name[:_TOOL_NAME_MAX_LEN]
    return name


def _content_to_text(part: dict[str, Any]) -> str | None:
    """把 MCP content part 转为纯文本（非 text/resource/image 的类型统一 JSON 展示）"""
    ptype = part.get("type")
    if ptype == "text":
        return str(part.get("text", ""))
    if ptype in ("resource",):
        res = part.get("resource") or {}
        text = res.get("text")
        if isinstance(text, str):
            uri = res.get("uri", "")
            return f"[resource {uri}]\n{text}" if uri else text
        return json.dumps(part, ensure_ascii=False)[:2000]
    if ptype == "image" or ptype == "audio":
        return None  # 二进制走附件
    return json.dumps(part, ensure_ascii=False)[:2000]


def _content_to_attachment(part: dict[str, Any]) -> dict[str, str] | None:
    """MCP image part → DualOutput 附件（data URL），供引擎按 vision 规则注入"""
    if part.get("type") != "image":
        return None
    data = part.get("data")
    mime = part.get("mimeType") or "image/png"
    if not isinstance(data, str) or not data:
        return None
    return {"type": "file", "mime": mime, "url": f"data:{mime};base64,{data}"}


def render_tool_result(result: dict[str, Any]) -> DualOutput | str:
    """把 CallToolResult 渲染为工具返回值（文本摘要 + 图片附件）"""
    content = result.get("content") or []
    texts: list[str] = []
    attachments: list[dict[str, str]] = []
    n_images = 0
    for part in content:
        if not isinstance(part, dict):
            texts.append(str(part))
            continue
        att = _content_to_attachment(part)
        if att is not None:
            attachments.append(att)
            n_images += 1
            continue
        t = _content_to_text(part)
        if t is not None:
            texts.append(t)
    summary = "\n".join(t for t in texts if t)
    structured = result.get("structuredContent")
    if structured is not None and not texts:
        summary = json.dumps(structured, ensure_ascii=False, indent=2)
    if n_images:
        summary = (summary + "\n" if summary else "") + f"[含 {n_images} 张图片，已作为附件提供]"
    if result.get("isError"):
        summary = f"❌ MCP 工具执行错误：\n{summary or json.dumps(result, ensure_ascii=False)[:1000]}"
    if not summary and not attachments:
        summary = "（MCP 工具无返回内容）"
    if attachments:
        return DualOutput(summary=summary, display=summary, attachments=attachments)
    return summary


class MCPTool(Tool):
    """远端 MCP 工具的本地包装（注册名 mcp_<server>_<tool>）"""

    ALIASES: tuple[str, ...] = ()

    def __init__(self, server: str, remote_name: str, client: MCPClient, definition: dict[str, Any], tool_timeout: float) -> None:
        super().__init__()
        self.server = server
        self.remote_name = remote_name
        self.client = client
        self.tool_timeout = tool_timeout
        self._definition = definition
        self.registered_name = make_tool_name(server, remote_name)
        remote_desc = str(definition.get("description") or definition.get("title") or "").strip()
        self._description = f"[MCP:{server}] {remote_desc}" if remote_desc else f"[MCP:{server}] 工具 {remote_name}"

    @property
    def name(self) -> str:
        return self.registered_name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        schema = self._definition.get("inputSchema")
        if isinstance(schema, dict) and schema:
            out = dict(schema)
            out.setdefault("type", "object")
            return out
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, **kwargs: Any) -> Any:
        if self.client.closed:
            raise ToolError(f"MCP 服务 '{self.server}' 已断开连接")
        try:
            result = await self.client.call_tool(self.remote_name, kwargs, timeout=self.tool_timeout)
        except MCPRemoteError as e:
            # 协议级错误（工具不存在、参数非法等）：以 ❌ 开头（is_error_result 识别为错误）
            return f"❌ MCP 服务 '{self.server}' 工具 '{self.remote_name}' 调用失败：{e}"
        except asyncio.TimeoutError:
            return f"❌ MCP 服务 '{self.server}' 工具 '{self.remote_name}' 调用超时（{self.tool_timeout:.0f}s）"
        except Exception as e:  # noqa: BLE001
            return f"❌ MCP 服务 '{self.server}' 工具 '{self.remote_name}' 通信失败：{e}"
        return render_tool_result(result)


class MCPManager:
    """按事务 content 的 @mcp= 引用建立 MCP 会话并注册工具；close() 清理"""

    def __init__(self, registry: Any) -> None:
        self.registry = registry
        self.config: Any = None  # attach 时保存，供 connect_server 运行期按名连接
        self.clients: dict[str, MCPClient] = {}
        self.registered_tools: list[str] = []  # 本 manager 注册的工具主名
        self.server_tools: dict[str, list[str]] = {}  # server → [注册名]
        self.summary: str = ""  # 面向大模型的 MCP 可用性摘要（注入 system 提示）
        self.server_status: dict[str, str] = {}  # server → 状态摘要（可用/失败原因），供 list 展示

    @property
    def active(self) -> bool:
        return bool(self.clients)

    async def attach(self, config: Any, content: str | None) -> str:
        """根据事务描述启用 MCP 服务并注册工具；返回给大模型看的状态摘要

        Args:
            config: PengConfig（使用 config.resolve_mcp_servers / resolve_mcp_proxy）
            content: 事务描述（含 @mcp=<name>）
        """
        self.config = config
        enabled, missing = config.resolve_mcp_servers(content)
        if not enabled and not missing:
            return ""
        lines: list[str] = []
        for name in missing:
            defined = sorted(config.mcp.servers.keys()) if config.mcp else []
            lines.append(f"- mcp '{name}'：未定义（已定义: {', '.join(defined) or '无'}）")
            logger.warning(f"[MCPManager] @mcp={name} 未在配置中定义")
        for name, srv in enabled:
            line = await self.connect_server(name, srv)
            lines.append(line)
        self.summary = "\n".join(lines)
        return self.summary

    def list_servers(self) -> list[dict[str, Any]]:
        """列出配置中的全部 MCP 服务（名称/简介/传输/连接状态/工具数），不建立连接

        Returns:
            [{name, description, transport, display, enable, connected, tools:[注册名], status}]
        """
        if self.config is None:
            return []
        out: list[dict[str, Any]] = []
        for name, srv in self.config.mcp.servers.items():
            client = self.clients.get(name)
            out.append(
                {
                    "name": name,
                    "description": srv.description,
                    "transport": srv.transport,
                    "display": srv.display,
                    "enable": srv.enable,
                    "connected": client is not None and not client.closed,
                    "tools": list(self.server_tools.get(name) or []),
                    "status": self.server_status.get(name, ""),
                }
            )
        return out

    async def connect_server(self, name: str, srv: Any | None = None) -> str:
        """连接单个已配置的 MCP 服务并注册其工具（幂等：已连接直接返回）

        供 @mcp= 预启用（attach）与 `mcp` 工具 action=connect/call（运行期按需）共用。

        Args:
            name: 服务名
            srv: 服务配置（None 时按 name 从 self.config 查找）

        Returns:
            面向大模型的一行状态摘要
        """
        if name in self.clients:
            tools = self.server_tools.get(name) or []
            return f"- mcp '{name}'：已连接，工具 {len(tools)} 个{': ' + ', '.join(tools) if tools else ''}"
        if srv is None:
            if self.config is None:
                return f"- mcp '{name}'：MCP 配置不可用"
            srv = self.config.mcp.get_server(name)
            if srv is None:
                return f"- mcp '{name}'：未定义"
        line = await self._connect_server(self.config, name, srv)
        self.server_status[name] = line
        return line

    async def _connect_server(self, config: Any, name: str, srv: Any) -> str:
        transport: Any = None
        try:
            if srv.transport == "stdio":
                transport = StdioTransport(srv.command, srv.args, srv.env, srv.cwd or None)
                via = ""
            else:
                proxy_url, proxy_name = config.resolve_mcp_proxy(srv)
                transport = StreamableHTTPTransport(srv.url, srv.headers, proxy=proxy_url, timeout=srv.timeout)
                via = f"（代理 {proxy_name}）" if proxy_url else ""
            client = MCPClient(name, transport, timeout=srv.timeout)
            await client.initialize()
        except asyncio.TimeoutError:
            logger.warning(f"[MCPManager] mcp '{name}' ({srv.display}) 握手超时（{srv.timeout:.0f}s）")
            return f"- mcp '{name}'：连接超时，不可用"
        except Exception as e:  # noqa: BLE001
            detail = str(e)
            if srv.transport == "stdio" and transport is not None:
                tail = getattr(transport, "last_stderr_tail", "")
                if tail:
                    detail += f"\nstderr: {tail[-800:]}"
            logger.warning(f"[MCPManager] mcp '{name}' ({srv.display}) 连接失败: {detail}")
            return f"- mcp '{name}'：连接失败（{detail[:300]}），不可用"
        self.clients[name] = client
        try:
            tools = await client.list_tools() if client.supports_tools() else []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[MCPManager] mcp '{name}' tools/list 失败: {e}")
            await client.close()
            del self.clients[name]
            return f"- mcp '{name}'：tools/list 失败（{e}），不可用"
        names: list[str] = []
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            tool = MCPTool(name, str(t["name"]), client, t, srv.tool_timeout)
            try:
                self.registry.register(tool)
            except ValueError as e:
                logger.warning(f"[MCPManager] 注册 MCP 工具 {tool.name} 冲突，跳过: {e}")
                continue
            self.registered_tools.append(tool.name)
            names.append(tool.name)
        self.server_tools[name] = names
        logger.info(f"[MCPManager] mcp '{name}' 已启用，注册 {len(names)} 个工具: {names}")
        sname = client.server_info.get("name", "?")
        return f"- mcp '{name}'（{sname}{via}）：可用，工具 {len(names)} 个{': ' + ', '.join(names) if names else ''}"

    async def call_remote(self, server: str, tool: str, arguments: dict[str, Any] | None) -> Any:
        """一步直调远端工具（未连接先连接）；返回 MCPTool 的原始结果（str 或带附件的 DualOutput）

        供 `mcp` 工具 action=call 使用：省去"connect → 再调 mcp_<server>_<tool>"一轮往返。
        连接失败时返回一行状态摘要文本。
        """
        if server not in self.clients:
            line = await self.connect_server(server)
            if server not in self.clients:
                return line  # 连接失败摘要
        client = self.clients[server]
        srv = self.config.mcp.get_server(server) if self.config else None
        remote_tool = MCPTool(server, tool, client, {}, float(getattr(srv, "tool_timeout", 300.0) or 300.0))
        return await remote_tool.execute(**(arguments or {}))

    async def disconnect_server(self, name: str) -> str:
        """关闭单个服务会话并注销其工具（幂等）"""
        client = self.clients.pop(name, None)
        for tname in self.server_tools.pop(name, []):
            if tname in self.registered_tools:
                self.registered_tools.remove(tname)
            try:
                self.registry.unregister(tname)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[MCPManager] 注销 {tname} 失败（忽略）: {e}")
        if client is None:
            return f"- mcp '{name}'：未连接"
        try:
            await client.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[MCPManager] 关闭 mcp '{name}' 失败: {e}")
        self.server_status.pop(name, None)
        return f"- mcp '{name}'：已断开，工具已注销"

    def tool_definitions(self) -> list[dict]:
        """已注册 MCP 工具的 OpenAI 格式定义（供 agent 合并进 tools）"""
        out: list[dict] = []
        for name in self.registered_tools:
            tool = self.registry.get(name)
            if tool is not None:
                out.append(tool.to_openai_format())
        return out

    async def close(self) -> None:
        """注销工具并关闭所有会话（幂等）"""
        for name in self.registered_tools:
            try:
                self.registry.unregister(name)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[MCPManager] 注销 {name} 失败（忽略）: {e}")
        self.registered_tools.clear()
        self.server_tools.clear()
        for name, client in list(self.clients.items()):
            try:
                await client.close()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[MCPManager] 关闭 mcp '{name}' 失败: {e}")
        self.clients.clear()
        self.server_status.clear()
