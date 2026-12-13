"""事务#3398单元测试：nest 连接健康检测与"未连接"快速失败

根因回顾（epyc nest 经常卡死无反应）：
1. hub 禁用 ws ping/pong（ping_interval=None）且无应用层心跳 → 对端主机离线
   （Windows 睡眠/网卡节能/网络黑洞）后连接假死残留数小时（实测 25753s）
2. /api/nest/list 硬编码 connected=True → API 永远报在线，掩盖假死
3. "nest 'x' 未连接"命中无限重试（600s/20次）→ 事务"卡死无反应"整整10分钟
4. get_default_connection 优先 has_desktop → 未指定 nest 的请求可能误路由远程

修复：启用 ping/pong 健康检测 + is_alive 真实在线判定 + 默认连接优先本机 +
error_code=nest_not_connected 短重试上限（5次/90s）快速失败。
"""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
import websockets as ws_mod

from peng.nest.bridge import (
    NEST_PING_INTERVAL,
    NEST_PING_TIMEOUT,
    NestBridgeManager,
    NestConnection,
)
from peng.nest.client import (
    _NEST_OFFLINE_ERROR_CODE,
    _NEST_OFFLINE_MAX_ATTEMPTS,
    _NEST_OFFLINE_MAX_TOTAL_SECONDS,
    _forward_with_retry,
)
from peng.nest.protocol import NestError, NestRequest


# ==================== 测试辅助 ====================


def _fake_ws(state_name="OPEN", open_attr=True):
    """构造带 state 属性的假 WebSocket（websockets 16 asyncio 协议形态）"""
    if state_name is None:
        # 模拟无 state 属性的替身（退化为 open 属性判断）
        return SimpleNamespace(open=open_attr)
    return SimpleNamespace(state=SimpleNamespace(name=state_name))


def _make_conn(conn_id, name, hostname, platform="Linux", state_name="OPEN", closing=False):
    ws = _fake_ws(state_name)
    conn = NestConnection(
        conn_id, name, ws,
        {"platform": platform, "hostname": hostname, "name": name},
        name,
    )
    conn._closing = closing
    return conn


# ==================== 1. serve 启用 ping/pong 健康检测 ====================


@pytest.mark.asyncio
async def test_start_nest_server_enables_ping(monkeypatch):
    """hub 侧 serve 必须启用 ping_interval/ping_timeout（原先均为 None）"""
    import peng.nest.bridge as bridge_mod

    assert NEST_PING_INTERVAL > 0, "ping_interval 必须启用（None 会导致假死连接残留数小时）"
    assert NEST_PING_TIMEOUT > 0, "ping_timeout 必须启用"

    captured = {}

    class _FakeServe:
        def __init__(self, handler, host, port, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(bridge_mod.websockets, "serve", _FakeServe)
    task = asyncio.create_task(bridge_mod.start_nest_server("127.0.0.1", 18899))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert captured.get("ping_interval") == NEST_PING_INTERVAL
    assert captured.get("ping_timeout") == NEST_PING_TIMEOUT


# ==================== 2. NestConnection.is_alive 真实在线判定 ====================


def test_is_alive_open_connection():
    conn = _make_conn(1, "epyc", "EPYC", platform="Windows")
    assert conn.is_alive() is True


def test_is_alive_closing_connection():
    conn = _make_conn(1, "epyc", "EPYC", closing=True)
    assert conn.is_alive() is False


def test_is_alive_closed_state():
    conn = _make_conn(1, "epyc", "EPYC", state_name="CLOSED")
    assert conn.is_alive() is False


def test_is_alive_fallback_open_attr():
    """无 state 属性（测试替身等）退化为 open 属性判断"""
    conn = NestConnection(
        1, "x", _fake_ws(None, open_attr=True), {"hostname": "h"}, "x"
    )
    assert conn.is_alive() is True
    conn2 = NestConnection(
        2, "x", _fake_ws(None, open_attr=False), {"hostname": "h"}, "x"
    )
    assert conn2.is_alive() is False


# ==================== 3. get_default_connection 优先本机 ====================


def test_get_default_connection_prefers_local(monkeypatch):
    """未指定 nest 的请求应路由到本机连接，而非远程 has_desktop 连接"""
    monkeypatch.setattr("socket.gethostname", lambda: "vnas")
    manager = NestBridgeManager()
    # 远程桌面连接排最前（模拟旧行为误路由场景）
    manager._connections = [
        _make_conn(1, "epyc", "EPYC", platform="Windows"),
        _make_conn(2, "local", "vnas", platform="Linux"),
    ]
    conn = manager.get_default_connection()
    assert conn.name == "local", "本机连接必须优先，避免误路由到远程假死 nest"


def test_get_default_connection_falls_back_to_desktop(monkeypatch):
    """无本机连接时回退到 has_desktop 连接（保留原有语义）"""
    monkeypatch.setattr("socket.gethostname", lambda: "vnas")
    manager = NestBridgeManager()
    epyc = _make_conn(1, "epyc", "EPYC", platform="Windows")
    epyc.info["has_desktop"] = True
    manager._connections = [epyc]
    assert manager.get_default_connection() is epyc


# ==================== 4. list_connections 返回真实 connected ====================


def test_list_connections_reports_real_connected_state(monkeypatch):
    """connected 必须来自 is_alive（原硬编码 True），并附 last_activity 诊断信息"""
    monkeypatch.setattr("socket.gethostname", lambda: "vnas")
    manager = NestBridgeManager()
    alive = _make_conn(1, "epyc", "EPYC")
    dead = _make_conn(2, "xin", "Nut-Xin", state_name="CLOSED")
    manager._connections = [alive, dead]
    info = {c["name"]: c for c in manager.list_connections()}
    assert info["epyc"]["connected"] is True
    assert info["xin"]["connected"] is False, "假死/CLOSED 连接必须报离线"
    assert "last_activity" in info["epyc"]
    assert info["epyc"]["last_activity"] > 0


# ==================== 5. error_code 透传 ====================


@pytest.mark.asyncio
async def test_forward_via_server_propagates_error_code(monkeypatch):
    """hub 的结构化 error_code（nest_not_connected）必须透传到 NestError.code"""
    import peng.nest.client as client_mod

    class _FakeWS:
        async def send(self, data):
            pass

        async def recv(self):
            return json.dumps({
                "type": "error",
                "error_code": "nest_not_connected",
                "error": "nest 'epyc' 未连接（可用: local, xin）",
            }, ensure_ascii=True)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(ws_mod, "connect", lambda *a, **kw: _FakeWS())
    request = NestRequest(type="ping", params={})
    with pytest.raises(NestError) as exc_info:
        await client_mod._forward_via_server(request, timeout=2, nest_name="epyc")
    assert exc_info.value.code == "nest_not_connected"
    assert "未连接" in str(exc_info.value)


# ==================== 6. 短重试上限快速失败 ====================


@pytest.mark.asyncio
async def test_forward_retry_fast_fail_when_nest_offline(monkeypatch):
    """目标 nest 明确未连接（code=nest_not_connected）→ 短上限快速失败"""
    import peng.nest.client as client_mod

    assert _NEST_OFFLINE_MAX_ATTEMPTS < 20, "短上限必须显著低于长重试 20 次"
    assert _NEST_OFFLINE_MAX_TOTAL_SECONDS < 600

    calls = {"n": 0}

    async def _fake_forward(request, timeout, nest_name=None):
        calls["n"] += 1
        raise NestError(
            f"nest 'epyc' 未连接（可用: local, xin）",
            code=client_mod._NEST_OFFLINE_ERROR_CODE,
        )

    async def _fast_sleep(seconds):
        pass

    monkeypatch.setattr(client_mod, "_forward_via_server", _fake_forward)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    request = NestRequest(type="bash", params={"command": "echo hi"})
    with pytest.raises(NestError) as exc_info:
        await _forward_with_retry(request, timeout=5, nest_name="epyc")

    msg = str(exc_info.value)
    assert "nest 'epyc' 未连接" in msg
    assert f"上限 {_NEST_OFFLINE_MAX_ATTEMPTS} 次" in msg
    assert exc_info.value.code == _NEST_OFFLINE_ERROR_CODE
    assert calls["n"] <= _NEST_OFFLINE_MAX_ATTEMPTS, "调用次数不得超过短上限"


@pytest.mark.asyncio
async def test_forward_retry_long_limit_for_transient_errors(monkeypatch):
    """短暂断连（非明确未连接）仍保留长重试上限，保护不丢失重要信息"""
    import peng.nest.client as client_mod

    calls = {"n": 0}

    async def _fake_forward(request, timeout, nest_name=None):
        calls["n"] += 1
        # 短暂抖动：连接关闭类错误，无 offline code
        raise NestError("转发连接异常: ConnectionClosed", code="NEST_ERROR")

    async def _fast_sleep(seconds):
        pass

    monkeypatch.setattr(client_mod, "_forward_via_server", _fake_forward)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    request = NestRequest(type="write", params={"filePath": "/x"})
    with pytest.raises(NestError) as exc_info:
        await _forward_with_retry(request, timeout=5, nest_name="epyc")

    msg = str(exc_info.value)
    assert f"上限 {client_mod._RETRY_MAX_ATTEMPTS} 次" in msg
    assert calls["n"] == client_mod._RETRY_MAX_ATTEMPTS, "长重试语义保持不变"


@pytest.mark.asyncio
async def test_forward_retry_business_error_no_retry(monkeypatch):
    """业务错误（不匹配可重试模式）立即抛出不重试（既有语义回归）"""
    import peng.nest.client as client_mod

    calls = {"n": 0}

    async def _fake_forward(request, timeout, nest_name=None):
        calls["n"] += 1
        raise NestError("old_string 匹配失败: 未找到", code="NEST_ERROR")

    async def _fast_sleep(seconds):
        pass

    monkeypatch.setattr(client_mod, "_forward_via_server", _fake_forward)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    request = NestRequest(type="edit", params={})
    with pytest.raises(NestError) as exc_info:
        await _forward_with_retry(request, timeout=5, nest_name="epyc")
    assert "old_string" in str(exc_info.value)
    assert calls["n"] == 1, "业务错误不得重试"


# ==================== 7. last_activity 随对端数据刷新 ====================


def test_handle_response_refreshes_last_activity():
    """收到 nest 响应必须刷新 last_activity（健康诊断依据）"""
    conn = _make_conn(1, "epyc", "EPYC")
    conn.last_activity = time.time() - 3600
    conn.handle_response({
        "id": "fake-id-xxx",
        "type": "result",
        "data": None,
    })
    assert time.time() - conn.last_activity < 5, "handle_response 必须刷新 last_activity"
