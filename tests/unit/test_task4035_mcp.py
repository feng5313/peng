"""事务#4035：MCP 服务支持单元测试

覆盖：
1. 配置模型：MCPServerConfig 校验（transport 推断、stdio 禁 proxy、url 合法性）、
   MCPConfig 默认空、PengConfig.resolve_mcp_proxy（命名/直接URL/禁用/未定义）、
   resolve_mcp_servers（@mcp= 解析、未定义/禁用跳过）、load_config 端到端（含 data 覆盖层）
2. parse_mcp_refs：多个/去重/非法字符
3. make_tool_name：安全化与长度上限
4. MCP 客户端 stdio：握手、tools/list、tools/call（text/image/isError）、MCPRemoteError、
   进程退出后 TransportClosed、initialize 失败（不存在的命令）
5. MCP 客户端 Streamable HTTP：JSON 模式、SSE 模式、会话头/协议头、notification 202、
   DELETE 结束会话、经代理访问（代理统计 + 目标见到代理标记头）
6. MCPManager：attach 到 ToolRegistry（工具名/定义/执行）、默认不启用、未定义名字摘要、
   连接失败不注册、close 注销工具并关闭会话
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from peng.config.loader import (  # noqa: E402
    LLMConfig,
    MCPConfig,
    MCPServerConfig,
    PengConfig,
    ProxyConfig,
    parse_mcp_refs,
)
from peng.mcp.client import MCPClient, MCPRemoteError  # noqa: E402
from peng.mcp.manager import MCPManager, make_tool_name, render_tool_result  # noqa: E402
from peng.mcp.transport import (  # noqa: E402
    MCPTransportClosed,
    MCPTransportError,
    StdioTransport,
    StreamableHTTPTransport,
)
from peng.tools.base import DualOutput, ToolError  # noqa: E402
from peng.tools.registry import ToolRegistry  # noqa: E402

import mcp_http_server  # noqa: E402
import mcp_proxy_server  # noqa: E402

STDIO_SERVER = str(Path(__file__).resolve().parent / "mcp_stdio_server.py")
PY = sys.executable


def _stdio_srv(**kw) -> MCPServerConfig:
    base = {"description": "测试 stdio 服务", "command": PY, "args": [STDIO_SERVER], "timeout": 20.0}
    base.update(kw)
    return MCPServerConfig(**base)


def _new_registry() -> ToolRegistry:
    """绕过 MetaSingleton 构造独立注册表（测试隔离）"""
    reg = ToolRegistry.__new__(ToolRegistry)
    reg.__init__()
    return reg


# ==================== 配置模型 ====================


class TestMCPServerConfig:
    def test_transport_inferred_from_command(self):
        srv = MCPServerConfig(description="测试", command="npx", args=["-y", "x"])
        assert srv.transport == "stdio"
        assert srv.enable is True
        assert srv.timeout == 60.0 and srv.tool_timeout == 300.0

    def test_transport_inferred_from_url(self):
        srv = MCPServerConfig(description="测试", url="https://e.com/mcp?x=1")
        assert srv.transport == "http"
        assert srv.display == "http:https://e.com/mcp"  # 隐藏查询参数

    def test_explicit_transport_requires_field(self):
        with pytest.raises(ValueError, match="stdio 必须配置 command"):
            MCPServerConfig(description="测试", transport="stdio")
        with pytest.raises(ValueError, match="http 必须配置 url"):
            MCPServerConfig(description="测试", transport="http")

    def test_empty_rejected(self):
        with pytest.raises(ValueError, match="必须配置 command"):
            MCPServerConfig()

    def test_invalid_transport(self):
        with pytest.raises(ValueError, match="transport 不支持"):
            MCPServerConfig(description="测试", transport="grpc", url="http://x")

    def test_invalid_url_scheme(self):
        with pytest.raises(ValueError, match="必须以 http://"):
            MCPServerConfig(description="测试", url="ftp://x/mcp")

    def test_stdio_rejects_proxy(self):
        with pytest.raises(ValueError, match="stdio 不支持 proxy"):
            MCPServerConfig(description="测试", command="x", proxy="v2ray")

    def test_description_required(self):
        """简介必填（大模型通过 mcp 工具浏览简介挑选服务）"""
        with pytest.raises(ValueError, match="必须配置 description"):
            MCPServerConfig(command="x", description="")
        with pytest.raises(ValueError, match="必须配置 description"):
            MCPServerConfig(url="http://x", description="   ")

    def test_invalid_timeout(self):
        with pytest.raises(ValueError, match="timeout/tool_timeout"):
            MCPServerConfig(description="测试", command="x", timeout=0)
        with pytest.raises(ValueError, match="timeout/tool_timeout"):
            MCPServerConfig(description="测试", url="http://x", tool_timeout=-1)


class TestParseMcpRefs:
    def test_multiple_dedup_order(self):
        assert parse_mcp_refs("a @mcp=b @mcp=c @mcp=b") == ["b", "c"]

    def test_name_charset(self):
        assert parse_mcp_refs("@mcp=my.svc-1_x") == ["my.svc-1_x"]

    def test_no_match(self):
        assert parse_mcp_refs("no tags here") == []
        assert parse_mcp_refs(None) == []
        assert parse_mcp_refs("") == []

    def test_comma_not_supported(self):
        # 逗号不属于服务名字符集：只匹配到逗号前的名字
        assert parse_mcp_refs("@mcp=a,b") == ["a"]


class TestMCPConfigResolve:
    def test_default_empty(self):
        cfg = PengConfig()
        assert cfg.mcp.servers == {}
        assert cfg.resolve_mcp_servers("@mcp=x") == ([], ["x"])
        assert cfg.resolve_mcp_servers("no refs") == ([], [])

    def test_resolve_proxy_named(self):
        cfg = PengConfig(mcp=MCPConfig(servers={"r": {"description": "测试", "url": "http://x", "proxy": "v2ray"}}))
        assert cfg.resolve_mcp_proxy(cfg.mcp.servers["r"]) == ("socks5://localhost:10808", "v2ray")

    def test_resolve_proxy_direct_url(self):
        cfg = PengConfig(mcp=MCPConfig(servers={"r": {"description": "测试", "url": "http://x", "proxy": "127.0.0.1:7890"}}))
        assert cfg.resolve_mcp_proxy(cfg.mcp.servers["r"]) == ("http://127.0.0.1:7890", "127.0.0.1:7890")

    def test_resolve_proxy_disabled_and_undefined(self):
        cfg = PengConfig(
            mcp=MCPConfig(servers={"a": {"description": "测试", "url": "http://x", "proxy": "v2ray"}, "b": {"description": "测试", "url": "http://x", "proxy": "nope"}}),
            llm=LLMConfig(proxies={"v2ray": ProxyConfig(url="socks5://localhost:10808", enable=False)}),
        )
        assert cfg.resolve_mcp_proxy(cfg.mcp.servers["a"]) == ("", "v2ray")
        assert cfg.resolve_mcp_proxy(cfg.mcp.servers["b"]) == ("", "nope")

    def test_resolve_servers_enable_flags(self):
        cfg = PengConfig(
            mcp=MCPConfig(servers={"on": {"description": "测试", "command": "x"}, "off": {"description": "测试", "command": "x", "enable": False}})
        )
        enabled, missing = cfg.resolve_mcp_servers("@mcp=off @mcp=on @mcp=ghost")
        assert [n for n, _ in enabled] == ["on"]
        assert missing == ["ghost"]


class TestLoadConfigEndToEnd:
    def test_overlay_merge_and_from_dict(self, tmp_path):
        """config/peng.json 基础 + data/peng.json 覆盖层 deep merge → PengConfig.mcp（load_config 同路径）"""
        from peng.config.loader import _load_config_with_overlay

        cfg_dir = tmp_path / "config"
        data_dir = tmp_path / "data"
        cfg_dir.mkdir()
        data_dir.mkdir()
        (cfg_dir / "peng.json").write_text(
            json.dumps({"mcp": {"servers": {"fs": {"description": "测试", "command": "npx", "args": ["fs"]}, "old": {"description": "测试", "url": "http://o"}}}}),
            encoding="utf-8",
        )
        (data_dir / "peng.json").write_text(
            json.dumps({"mcp": {"servers": {"remote": {"description": "测试", "url": "https://r/mcp", "proxy": "v2ray"}}}}),
            encoding="utf-8",
        )
        merged = _load_config_with_overlay(cfg_dir / "peng.json", data_dir / "peng.json")
        cfg = PengConfig.from_dict(merged)
        names = set(cfg.mcp.servers.keys())
        assert {"fs", "old", "remote"} <= names  # deep merge：config 基础 + data 覆盖新增
        assert cfg.mcp.servers["remote"].transport == "http"
        assert cfg.mcp.servers["fs"].transport == "stdio"
        # 未配置 mcp 段 → 默认空表
        assert PengConfig.from_dict({}).mcp.servers == {}
        # 配置非法（stdio 带 proxy）→ fail-fast
        with pytest.raises(Exception, match="stdio 不支持 proxy"):
            PengConfig.from_dict({"mcp": {"servers": {"bad": {"description": "测试", "command": "x", "proxy": "p"}}}})


class TestProviderTagExclusion:
    """@mcp=xxx 等 key=value 功能标签不得被 fetch_providers 当作 @<provider> 引用"""

    def _cfg(self):
        return LLMConfig(
            providers={
                "mcp": {"api_key": "k", "base_url": "http://x", "model": "m"},
                "glm5": {"api_key": "k", "base_url": "http://x", "model": "m"},
            }
        )

    def test_mcp_tag_not_provider(self):
        cfg = self._cfg()
        assert cfg.match_provider("mcp") == "mcp"  # 名字本身确实能匹配（证明风险真实存在）
        assert cfg.fetch_providers("做事 @mcp=fs @mcp=glm5") is None
        assert cfg.fetch_providers("做事 @mcp=fs @glm5") == (["glm5"], False, [])

    def test_other_kv_tags_excluded(self):
        cfg = self._cfg()
        assert cfg.fetch_providers("@timer=300 @nest=wsl @workdir=/tmp @think=low @max=128K") is None
        # 禁止语法同样排除 key=value 形式
        assert cfg.fetch_providers("@mcp=fs") is None
        # 真正的禁止语法仍有效
        assert cfg.fetch_providers("@glm5X") == ([], False, ["glm5"])
        # 锁定语法仍有效
        assert cfg.fetch_providers("@glm5!") == (["glm5"], True, [])


# ==================== 阶段二：`mcp` 管理工具（大模型自主挑选/调用） ====================


def _mcp_tool_ctx(mgr: MCPManager):
    from peng.tools.mcp import MCPManageTool

    t = MCPManageTool()
    t.set_context(mcp_manager=mgr)
    return t


class TestMCPManageTool:
    def _cfg(self, **extra):
        servers = {"fs": _stdio_srv().model_dump(), "off": _stdio_srv(enable=False).model_dump(), "ghost": {"description": "坏服务", "command": "/nonexistent/bin", "timeout": 3}}
        servers.update(extra)
        return PengConfig(mcp=MCPConfig(servers=servers))

    async def test_list_without_connect(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        mgr.config = self._cfg()
        tool = _mcp_tool_ctx(mgr)
        out = await tool.execute(action="list")
        assert "3 个 MCP 服务" in out
        assert "fs：测试 stdio 服务（stdio, 未连接）" in out
        assert "off：" in out and "已禁用" in out
        assert mgr.active is False  # list 不建立任何连接
        await mgr.close()

    async def test_list_empty_config(self):
        mgr = MCPManager(_new_registry())
        mgr.config = PengConfig()
        out = await _mcp_tool_ctx(mgr).execute(action="list")
        assert "没有 MCP 服务" in out

    async def test_list_loads_config_when_absent(self):
        """事务无 @mcp= 且 manager.config 为空时，工具自行加载配置"""
        reg = _new_registry()
        mgr = MCPManager(reg)
        assert mgr.config is None
        tool = _mcp_tool_ctx(mgr)
        out = await tool.execute(action="list")
        assert mgr.config is not None and mgr.config.mcp is not None
        assert isinstance(out, str)

    async def test_connect_registers_tools_idempotent(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        mgr.config = self._cfg()
        tool = _mcp_tool_ctx(mgr)
        out = await tool.execute(action="connect", server="fs")
        assert "可用" in out and "mcp_fs_echo" in out and "已注册工具" in out
        assert reg.get("mcp_fs_echo") is not None
        # 幂等：再次 connect 直接返回工具列表，不重复注册
        out2 = await tool.execute(action="connect", server="fs")
        assert "已连接" in out2 and "mcp_fs_echo" in out2
        assert mgr.registered_tools.count("mcp_fs_echo") == 1
        # 注册后 LLM 可直接调用
        assert await reg.execute("mcp_fs_echo", {"text": "direct"}) == "echo: direct"
        await mgr.close()

    async def test_connect_errors(self):
        mgr = MCPManager(_new_registry())
        mgr.config = self._cfg()
        tool = _mcp_tool_ctx(mgr)
        assert "需要 server" in await tool.execute(action="connect")
        assert "未定义" in await tool.execute(action="connect", server="nope")
        assert "已禁用" in await tool.execute(action="connect", server="off")
        out = await tool.execute(action="connect", server="ghost")
        assert "连接失败" in out and mgr.active is False

    async def test_call_one_step(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        mgr.config = self._cfg()
        tool = _mcp_tool_ctx(mgr)
        # 未连接 → 自动连接 → 直调
        assert await tool.execute(action="call", server="fs", tool="echo", arguments={"text": "one"}) == "echo: one"
        assert "fs" in mgr.clients
        # arguments 为 JSON 字符串也接受
        assert await tool.execute(action="call", server="fs", tool="add", arguments='{"a": 2, "b": 3}') == "5"
        # 参数校验
        assert "需要 tool" in await tool.execute(action="call", server="fs")
        assert "不是合法 JSON" in await tool.execute(action="call", server="fs", tool="echo", arguments="{bad")
        assert "必须是 JSON 对象" in await tool.execute(action="call", server="fs", tool="echo", arguments=[1])
        # 远端错误 → ❌ 文本
        r = await tool.execute(action="call", server="fs", tool="fail")
        assert r.startswith("❌") and "boom" in r
        # 连接失败的服务：返回失败摘要
        assert "连接失败" in await tool.execute(action="call", server="ghost", tool="x")
        await mgr.close()

    async def test_call_image_keeps_attachments(self):
        mgr = MCPManager(_new_registry())
        mgr.config = self._cfg()
        r = await _mcp_tool_ctx(mgr).execute(action="call", server="fs", tool="image")
        assert isinstance(r, DualOutput) and r.attachments
        await mgr.close()

    async def test_disconnect(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        mgr.config = self._cfg()
        tool = _mcp_tool_ctx(mgr)
        await tool.execute(action="connect", server="fs")
        out = await tool.execute(action="disconnect", server="fs")
        assert "已断开" in out
        assert "fs" not in mgr.clients and reg.get("mcp_fs_echo") is None
        assert "未连接" in await tool.execute(action="disconnect", server="fs")
        assert "需要 server" in await tool.execute(action="disconnect")

    async def test_unknown_action(self):
        mgr = MCPManager(_new_registry())
        mgr.config = self._cfg()
        assert "未知 action" in await _mcp_tool_ctx(mgr).execute(action="bogus")

    async def test_registered_in_builtin_tools(self):
        """mcp 工具已进入内置工具表（LLM 可见）"""
        reg = ToolRegistry.__new__(ToolRegistry)
        reg.__init__()
        reg._tools.clear()
        reg.load_builtin_tools()
        assert reg.get("mcp") is not None
        assert any(d["function"]["name"] == "mcp" for d in reg.get_definitions())
        assert reg.get("mcp").parameters["required"] == ["action"]

    async def test_no_context_raises(self):
        from peng.tools.mcp import MCPManageTool

        with pytest.raises(RuntimeError, match="mcp_manager"):
            MCPManageTool()._manager()


class TestEngineToolRefresh:
    """引擎每轮迭代按名称集合差异刷新工具定义快照（运行期注册的 MCP 工具进入下一轮）"""

    def _engine(self, reg):
        from peng.llm.tool_engine import ToolExecutionEngine

        e = ToolExecutionEngine.__new__(ToolExecutionEngine)
        e.tools = reg
        return e

    def test_unchanged_returns_same_object(self):
        reg = _new_registry()
        e = self._engine(reg)
        snap = reg.get_definitions()
        assert e._refresh_tools_if_changed(snap) is snap

    def test_new_tool_refreshes(self):
        reg = _new_registry()
        e = self._engine(reg)
        snap = reg.get_definitions()
        from peng.tools.mcp import MCPManageTool

        reg.register(MCPManageTool())
        new = e._refresh_tools_if_changed(snap)
        assert new is not snap
        assert {d["function"]["name"] for d in new} - {d["function"]["name"] for d in snap} == {"mcp"}

    def test_none_snapshot(self):
        reg = _new_registry()
        e = self._engine(reg)
        assert e._refresh_tools_if_changed(None) == reg.get_definitions()


# ==================== 工具名与结果渲染 ====================


class TestToolNameAndRender:
    def test_make_tool_name(self):
        assert make_tool_name("svc", "echo") == "mcp_svc_echo"
        assert make_tool_name("my.svc", "a/b c") == "mcp_my_svc_a_b_c"

    def test_make_tool_name_length(self):
        n = make_tool_name("s" * 40, "t" * 60)
        assert len(n) <= 64 and n.startswith("mcp_")

    def test_render_text(self):
        assert render_tool_result({"content": [{"type": "text", "text": "hi"}]}) == "hi"

    def test_render_image_attachment(self):
        r = render_tool_result({"content": [{"type": "image", "data": "AAA", "mimeType": "image/png"}, {"type": "text", "text": "pic"}]})
        assert isinstance(r, DualOutput)
        assert r.attachments[0]["url"] == "data:image/png;base64,AAA"
        assert "1 张图片" in r.summary and "pic" in r.summary

    def test_render_is_error(self):
        r = render_tool_result({"content": [{"type": "text", "text": "boom"}], "isError": True})
        assert isinstance(r, str) and r.startswith("❌") and "boom" in r

    def test_render_structured_only(self):
        r = render_tool_result({"content": [], "structuredContent": {"ok": 1}})
        assert '"ok"' in r

    def test_render_empty(self):
        assert render_tool_result({"content": []}) == "（MCP 工具无返回内容）"


# ==================== stdio 客户端 ====================


class TestStdioClient:
    async def test_handshake_list_call(self):
        client = MCPClient("t", StdioTransport(PY, [STDIO_SERVER]), timeout=20)
        try:
            info = await client.initialize()
            assert info["serverInfo"]["name"] == "test-stdio"
            assert client.supports_tools() is True
            assert client.protocol_version == "2025-06-18"
            tools = await client.list_tools()
            assert [t["name"] for t in tools] == ["echo", "add", "image", "fail"]
            r = await client.call_tool("echo", {"text": "你好"})
            assert r["content"][0]["text"] == "echo: 你好"
            r = await client.call_tool("add", {"a": 2, "b": 3})
            assert r["content"][0]["text"] == "5"
        finally:
            await client.close()
        assert client.closed

    async def test_remote_error(self):
        client = MCPClient("t", StdioTransport(PY, [STDIO_SERVER]), timeout=20)
        try:
            await client.initialize()
            with pytest.raises(MCPRemoteError) as ei:
                await client.request("tools/call", {"name": "nope"})
            assert ei.value.code == -32602
            with pytest.raises(MCPRemoteError) as ei2:
                await client.request("nonexistent/method")
            assert ei2.value.code == -32601
        finally:
            await client.close()

    async def test_closed_raises(self):
        client = MCPClient("t", StdioTransport(PY, [STDIO_SERVER]), timeout=20)
        await client.initialize()
        await client.close()
        with pytest.raises(MCPTransportClosed):
            await client.request("tools/list")
        await client.close()  # 幂等

    async def test_server_exit_closes_pending(self):
        """服务器进程退出 → 挂起请求收到 TransportClosed"""
        client = MCPClient("t", StdioTransport(PY, ["-c", "import sys; sys.exit(3)"]), timeout=20)
        with pytest.raises((MCPTransportClosed, MCPTransportError)):
            await asyncio.wait_for(client.initialize(), timeout=15)

    async def test_command_not_found(self):
        client = MCPClient("t", StdioTransport("/nonexistent/binary-xyz", []), timeout=5)
        with pytest.raises(MCPTransportError, match="启动 MCP 服务进程失败"):
            await client.initialize()

    async def test_request_timeout(self):
        """服务器不应答 → 请求超时"""
        slow = "import sys,time\nfor l in sys.stdin:\n time.sleep(30)\n"
        client = MCPClient("t", StdioTransport(PY, ["-c", slow]), timeout=1)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await client.initialize()
        finally:
            await client.close()


# ==================== Streamable HTTP 客户端 ====================


def _http_srv(mode="json"):
    srv = mcp_http_server.serve()
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}/mcp?mode={mode}", f"http://127.0.0.1:{port}"


def _get(url):
    import httpx

    with httpx.Client(timeout=5) as c:
        return c.get(url).json()


class TestHTTPClient:
    async def test_json_mode(self):
        srv, url, base = _http_srv("json")
        try:
            t = StreamableHTTPTransport(url, timeout=10)
            client = MCPClient("h", t, timeout=10)
            await client.initialize()
            assert t.session_id == mcp_http_server.SESSION
            tools = await client.list_tools()
            assert len(tools) == 4
            r = await client.call_tool("echo", {"text": "x"})
            assert r["content"][0]["text"] == "echo: x"
            await client.notify("notifications/initialized")
            await client.close()
            st = _get(base + "/_stats")
            assert st["session_seen"] >= 2  # tools/list + tools/call 带 session 头
            assert st["protocol_seen"] >= 3  # 所有请求带协议版本头
            assert st["notifications"] == 2  # initialize() 内的 notifications/initialized + 本测试显式 notify
            assert st["deletes"] == 1  # close 发 DELETE
            acc = {h["accept"] for h in st["headers"]}
            assert all("application/json" in a and "text/event-stream" in a for a in acc)
        finally:
            srv.shutdown()

    async def test_sse_mode(self):
        srv, url, _ = _http_srv("sse")
        try:
            client = MCPClient("h", StreamableHTTPTransport(url, timeout=10), timeout=10)
            await client.initialize()
            tools = await client.list_tools()
            assert [t["name"] for t in tools][0] == "echo"
            r = await client.call_tool("add", {"a": 1, "b": 2})
            assert r["content"][0]["text"] == "3"
            await client.close()
        finally:
            srv.shutdown()

    async def test_remote_error_and_bad_url(self):
        srv, url, _ = _http_srv("json")
        try:
            client = MCPClient("h", StreamableHTTPTransport(url, timeout=10), timeout=10)
            await client.initialize()
            with pytest.raises(MCPRemoteError):
                await client.request("bogus")
            await client.close()
        finally:
            srv.shutdown()
        client = MCPClient("h", StreamableHTTPTransport("http://127.0.0.1:1/mcp", timeout=2), timeout=2)
        with pytest.raises(MCPTransportError, match="请求失败"):
            await client.initialize()

    async def test_custom_headers(self):
        srv, url, base = _http_srv("json")
        try:
            t = StreamableHTTPTransport(url, headers={"Authorization": "Bearer tok"}, timeout=10)
            client = MCPClient("h", t, timeout=10)
            await client.initialize()
            await client.close()
            # 自定义头（如鉴权）确实到达了服务器
            st = _get(base + "/_stats")
            assert any(h.get("authorization") == "Bearer tok" for h in st["headers"])
        finally:
            srv.shutdown()

    async def test_via_proxy(self):
        srv, url, base = _http_srv("json")
        proxy = mcp_proxy_server.serve()
        proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
        try:
            t = StreamableHTTPTransport(url, proxy=proxy_url, timeout=10)
            client = MCPClient("h", t, timeout=10)
            await client.initialize()
            tools = await client.list_tools()
            assert len(tools) == 4
            await client.close()
            ps = _get(proxy_url + "/_stats")
            assert ps["proxied_requests"] >= 3  # initialize + initialized(202) + tools/list + DELETE
            assert all(t == "127.0.0.1:{}".format(srv.server_address[1]) for t in ps["targets"])
            st = _get(base + "/_stats")
            # 目标服务见到了代理注入的标记头：流量确实经过代理
            assert any("x-test-proxy-mark" in {k.lower() for k in h} for h in st["headers"])
        finally:
            srv.shutdown()
            proxy.shutdown()


# ==================== MCPManager 接入注册表 ====================


class TestMCPManager:
    async def test_no_refs_no_connection(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        cfg = PengConfig(mcp=MCPConfig(servers={"fs": {"description": "测试", "command": PY, "args": [STDIO_SERVER]}}))
        assert await mgr.attach(cfg, "nothing here") == ""
        assert mgr.active is False and mgr.registered_tools == []
        await mgr.close()

    async def test_attach_stdio_registers_tools(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        cfg = PengConfig(mcp=MCPConfig(servers={"fs": _stdio_srv().model_dump()}))
        summary = await mgr.attach(cfg, "do @mcp=fs")
        try:
            assert "可用" in summary
            names = mgr.registered_tools
            assert names == ["mcp_fs_echo", "mcp_fs_add", "mcp_fs_image", "mcp_fs_fail"]
            tool = reg.get("mcp_fs_echo")
            assert tool is not None and tool.description.startswith("[MCP:fs]")
            defs = {d["function"]["name"]: d["function"] for d in reg.get_definitions()}
            assert defs["mcp_fs_add"]["parameters"]["required"] == ["a", "b"]
            assert set(defs) >= {"mcp_fs_echo", "mcp_fs_add"}
            r = await reg.execute("mcp_fs_echo", {"text": "hi"})
            assert r == "echo: hi"
            r = await reg.execute("mcp_fs_add", {"a": 1, "b": 2})
            assert r == "3"
            r = await reg.execute("mcp_fs_image", {})
            assert isinstance(r, DualOutput) and r.attachments
            r = await reg.execute("mcp_fs_fail", {})
            assert isinstance(r, str) and r.startswith("❌") and "boom" in r
            # 未知远端工具：MCPRemoteError → ❌ 文本
            mgr.clients["fs"].call_tool = lambda *a, **k: asyncio.sleep(0, result={"content": []})
            r = await reg.execute("mcp_fs_echo", {})
            assert r == "（MCP 工具无返回内容）"
        finally:
            await mgr.close()
        assert mgr.active is False
        assert reg.get("mcp_fs_echo") is None  # 已注销
        assert mgr.clients == {}

    async def test_attach_multiple_and_missing(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        cfg = PengConfig(
            mcp=MCPConfig(
                servers={
                    "a": _stdio_srv().model_dump(),
                    "b": _stdio_srv().model_dump(),
                    "off": {"description": "测试", "command": PY, "args": [STDIO_SERVER], "enable": False},
                }
            )
        )
        summary = await mgr.attach(cfg, "@mcp=a @mcp=ghost @mcp=b @mcp=off")
        try:
            assert set(mgr.clients) == {"a", "b"}
            assert "mcp_a_echo" in mgr.registered_tools and "mcp_b_echo" in mgr.registered_tools
            assert "ghost" in summary and "未定义" in summary
            # enable=false 的服务不连接、不出现独立条目（仅在"已定义"名单中可见，日志提示）
            assert "- mcp 'off'" not in summary
            assert "off" not in mgr.clients
        finally:
            await mgr.close()

    async def test_attach_failure_not_registered(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        cfg = PengConfig(mcp=MCPConfig(servers={"bad": {"description": "测试", "command": "/nonexistent/bin", "timeout": 3}}))
        summary = await mgr.attach(cfg, "@mcp=bad")
        assert "连接失败" in summary
        assert mgr.active is False and mgr.registered_tools == []
        await mgr.close()

    async def test_attach_http_via_proxy(self):
        srv, url, base = _http_srv("json")
        proxy = mcp_proxy_server.serve()
        proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
        try:
            reg = _new_registry()
            mgr = MCPManager(reg)
            cfg = PengConfig(
                mcp=MCPConfig(servers={"r": {"description": "测试 http 服务（经代理）", "url": url, "proxy": "testp"}}),
                llm=LLMConfig(proxies={"testp": ProxyConfig(url=proxy_url)}),
            )
            summary = await mgr.attach(cfg, "@mcp=r")
            assert "可用" in summary and "代理 testp" in summary
            r = await reg.execute("mcp_r_echo", {"text": "p"})
            assert r == "echo: p"
            await mgr.close()
            assert _get(proxy_url + "/_stats")["proxied_requests"] >= 3
        finally:
            srv.shutdown()
            proxy.shutdown()

    async def test_tool_after_close_reports_error(self):
        reg = _new_registry()
        mgr = MCPManager(reg)
        cfg = PengConfig(mcp=MCPConfig(servers={"fs": _stdio_srv().model_dump()}))
        await mgr.attach(cfg, "@mcp=fs")
        tool = reg.get("mcp_fs_echo")
        await mgr.close()
        # 保留的旧工具对象直接调用：client 已关闭 → ToolError（工具层标准错误信号）
        with pytest.raises(ToolError, match="已断开"):
            await tool.execute(text="x")
        # 经注册表调用（若被重新注册到其他 registry）：ToolError → "工具执行失败" 错误文本
        reg2 = _new_registry()
        reg2.register(tool)
        r = await reg2.execute("mcp_fs_echo", {"text": "x"})
        assert isinstance(r, str) and "工具执行失败" in r and "已断开" in r


class TestAgentIntegration:
    async def test_agent_summary_injection_and_cleanup(self):
        """PengAgent.run_stream 包装层：@mcp= 摘要注入系统提示词，结束后工具注销"""
        from peng.llm import agent as agent_mod

        class _FakeEngine:
            def __init__(self, log):
                self.log = log

            async def run_stream(self, **kwargs):
                self.log.append(("tools", sorted(d["function"]["name"] for d in kwargs["tools"] if d["function"]["name"].startswith("mcp_"))))
                yield agent_mod.CompleteEvent(content="done", iterations=1)

        ag = agent_mod.PengAgent.__new__(agent_mod.PengAgent)
        ag.config = PengConfig(mcp=MCPConfig(servers={"fs": _stdio_srv().model_dump()}))
        ag.history = agent_mod.MessageHistory()
        # 给一条非空 history 并持久化为 task.context → 走"恢复"路径（跳过 _prepare_prompt）
        ag.history.add_system("sys")
        ag.history.add_user("u")
        ag._task_skills_overlay = {"_": None}  # 非空：跳过技能 overlay 构建（与本测试无关）
        ag.tools = _new_registry()
        from peng.mcp.manager import MCPManager as M

        ag._mcp_manager = M(ag.tools)
        log: list = []
        ag._engine = _FakeEngine(log)
        ag._state = agent_mod.AgentState.IDLE
        ag._hook_manager = None
        task_ctx = json.dumps({"messages": ag.history.to_api_format()}, ensure_ascii=False)
        ag.task_manager = type("TM", (), {"get_task": staticmethod(lambda _id: {"content": "x @mcp=fs", "context": task_ctx})})()

        chunks = [c async for c in agent_mod.PengAgent.run_stream(ag, task_id=1)]
        assert chunks == []  # CompleteEvent 不产生 chunk（内容由 ContentEvent 产生）
        assert log[0][1] == ["mcp_fs_add", "mcp_fs_echo", "mcp_fs_fail", "mcp_fs_image"]
        assert "[MCP 服务已启用]" in ag.history.get_system()
        assert "mcp_fs_echo" in ag.history.get_system()
        assert ag._mcp_manager.active is False  # finally 已关闭
        assert ag.tools.get("mcp_fs_echo") is None

    async def test_agent_no_refs_skips_mcp(self):
        from peng.llm import agent as agent_mod

        class _FakeEngine:
            async def run_stream(self, **kwargs):
                yield agent_mod.CompleteEvent(content="ok", iterations=1)

        ag = agent_mod.PengAgent.__new__(agent_mod.PengAgent)
        ag.config = PengConfig(mcp=MCPConfig(servers={"fs": _stdio_srv().model_dump()}))
        ag.history = agent_mod.MessageHistory()
        ag.history.add_system("sys")
        ag.history.add_user("u")
        ag._task_skills_overlay = {"_": None}
        ag.tools = _new_registry()
        from peng.mcp.manager import MCPManager as M

        ag._mcp_manager = M(ag.tools)
        ag._engine = _FakeEngine()
        ag._state = agent_mod.AgentState.IDLE
        ag._hook_manager = None
        task_ctx = json.dumps({"messages": ag.history.to_api_format()}, ensure_ascii=False)
        ag.task_manager = type("TM", (), {"get_task": staticmethod(lambda _id: {"content": "plain task", "context": task_ctx})})()
        _ = [c async for c in agent_mod.PengAgent.run_stream(ag, task_id=1)]
        assert ag._mcp_manager.active is False
        assert "[MCP 服务已启用]" not in ag.history.get_system()
