"""
MCP 管理工具（事务#4035 阶段二：大模型自主挑选并调用 MCP 服务）

用法（工具名 `mcp`，action 参数）：
- action=list：列举 config/peng.json mcp.servers 中配置的全部服务（名称/简介/传输/连接状态/工具），
  不建立任何连接。大模型根据简介挑选合适的服务。
- action=connect（server）：连接指定服务并把它提供的工具注册为 mcp_<server>_<tool>，
  之后大模型可直接调用这些工具（支持并行/上下文复用）。幂等：已连接直接返回工具列表。
- action=call（server, tool, arguments）：一步直调远端工具（未连接自动先连接），
  适合只需调用一次、不想多一轮 connect 的场景。
- action=disconnect（server）：断开指定服务并注销其工具。

与 @mcp=<name> 的关系：@mcp= 是事务启动时的预启用；本工具让任何事务都能在运行期按需启用。
"默认不启用"的语义是"不自动连接"，而不是"禁止使用"。
"""

from __future__ import annotations

import json
from typing import Any

from peng.mcp.manager import MCPManager
from peng.tools.base import Tool


class MCPManageTool(Tool):
    """MCP 服务管理工具：列举/连接/调用/断开配置中的 MCP 服务"""

    ALIASES: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return "mcp"

    @property
    def description(self) -> str:
        return (
            "MCP（Model Context Protocol）服务管理工具。config/peng.json 的 mcp.servers 中定义了可用的命名服务，"
            "每个服务带一句简介。action=list 列举全部服务（名称/简介/连接状态/工具），不建立连接；"
            "根据简介挑选合适的服务后：action=connect 连接并把其工具注册为 mcp_<server>_<tool> 供直接调用"
            "（需多次调用时优先）；或 action=call 一步直调（server+tool+arguments，未连接自动连接）；"
            "action=disconnect 断开并注销工具。事务描述中 @mcp=<name> 可预启用服务。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "connect", "call", "disconnect"],
                    "description": "list=列举服务；connect=连接服务并注册其工具；call=一步直调；disconnect=断开",
                },
                "server": {"type": "string", "description": "服务名称（connect/call/disconnect 必填）"},
                "tool": {"type": "string", "description": "远端工具名（call 必填，见 list/connect 返回的工具列表）"},
                "arguments": {"type": "object", "description": "工具参数对象（call 可选），按工具 inputSchema 传递"},
            },
            "required": ["action"],
        }

    def _manager(self) -> MCPManager:
        mgr = self.get_context("mcp_manager")
        if mgr is None:
            raise RuntimeError("MCP 管理器不可用（agent 未注入 mcp_manager 上下文）")
        return mgr

    def _fmt_list(self, mgr: MCPManager) -> str:
        servers = mgr.list_servers()
        if not servers:
            return "当前配置中没有 MCP 服务（config/peng.json mcp.servers 为空）。"
        lines = [f"已配置 {len(servers)} 个 MCP 服务（默认不自动连接，按需 connect/call）："]
        for s in servers:
            state = "已连接" if s["connected"] else ("已禁用" if not s["enable"] else "未连接")
            lines.append(f"- {s['name']}：{s['description']}（{s['transport']}, {state}）")
            if s["tools"]:
                lines.append(f"  工具: {', '.join(s['tools'])}")
            elif s["status"]:
                lines.append(f"  上次状态: {s['status']}")
        return "\n".join(lines)

    async def execute(self, **kwargs: Any) -> Any:
        action = str(kwargs.get("action") or "list").strip().lower()
        server = str(kwargs.get("server") or "").strip()
        mgr = self._manager()
        if mgr.config is None:
            # 事务无 @mcp= 时 attach 未执行：在此补齐 config，使 list/connect 仍可用
            from peng.config.loader import load_config

            mgr.config = load_config()

        if action == "list":
            return self._fmt_list(mgr)

        if action in ("connect", "call", "disconnect") and not server:
            return f"❌ mcp: action={action} 需要 server 参数（服务名称，见 action=list）。"

        if action == "connect":
            srv = mgr.config.mcp.get_server(server)
            if srv is None:
                return f"❌ mcp: 服务 '{server}' 未定义（已定义: {', '.join(mgr.config.mcp.servers) or '无'}）。"
            if not srv.enable:
                return f"❌ mcp: 服务 '{server}' 已禁用（enable=false）。"
            line = await mgr.connect_server(server, srv)
            ok = server in mgr.clients
            tail = "" if ok else f"\n（未连接成功：{line}）"
            tools = mgr.server_tools.get(server) or []
            return line + tail if not ok else (
                f"{line}\n已注册工具（可直接调用）：" + (", ".join(tools) if tools else "无")
            )

        if action == "call":
            tool = str(kwargs.get("tool") or "").strip()
            if not tool:
                return "❌ mcp: action=call 需要 tool 参数（远端工具名）。"
            args = kwargs.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except ValueError as e:
                    return f"❌ mcp: arguments 不是合法 JSON 对象：{e}"
            if args is not None and not isinstance(args, dict):
                return "❌ mcp: arguments 必须是 JSON 对象。"
            return await mgr.call_remote(server, tool, args or {})

        if action == "disconnect":
            return await mgr.disconnect_server(server)

        return f"❌ mcp: 未知 action '{action}'（可选: list/connect/call/disconnect）。"


MCP_MANAGE_TOOL = MCPManageTool()
