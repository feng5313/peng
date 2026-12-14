"""事务#3436 回归测试：WebUI 创建消息必须透传前端显式传入的 workdir。

根因：POST /api/messages 与 /api/messages/{id}/reply 此前完全忽略
request.workdir（仅存入从未使用的 ui_kwargs 死代码），消息 workdir 只能靠
config.webui.workdir 兜底；事务#3420 起远程 nest 路径（如 epyc 的 D:/work/fcc）
被拒绝写入该兜底值，导致 nest=epyc 时新消息/事务的 workdir 永远回落本地默认值。

修复：路由层把 request.workdir 透传给 MessageManager.create_message。
本测试在路由层捕获 create_message 实参，验证透传行为（不依赖真实数据库）。
"""

from __future__ import annotations

import pytest

from peng.webui.routes import messages as messages_mod
from peng.webui.routes._common import CreateMessageRequest, ReplyMessageRequest


class _FakeMessageManager:
    """捕获 create_message 实参的假 MessageManager"""

    last_kwargs: dict = {}

    def __init__(self):
        pass

    def create_message(self, **kwargs):
        type(self).last_kwargs = kwargs
        return 999, {"id": 999, "is_duplicate": False}

    def get_message_tree(self, msg_id):
        return None

    def get_chain_head(self, msg_id):
        return {"id": msg_id}


@pytest.fixture(autouse=True)
def _patch_manager(monkeypatch):
    _FakeMessageManager.last_kwargs = {}
    monkeypatch.setattr(messages_mod, "MessageManager", _FakeMessageManager)


@pytest.mark.asyncio
async def test_create_message_passes_workdir_and_nest():
    """前端显式 workdir（远程 nest 路径）必须透传到 create_message"""
    req = CreateMessageRequest(
        content="测试任务",
        workdir="D:/work/fcc",
        nest="epyc",
    )
    result = await messages_mod.create_message(req)
    assert result["success"] is True
    kw = _FakeMessageManager.last_kwargs
    assert kw.get("workdir") == "D:/work/fcc"
    assert kw.get("nest") == "epyc"


@pytest.mark.asyncio
async def test_create_message_workdir_none_still_passes_none():
    """workdir 为空时透传 None，由 DB 层 config 兜底（原行为不变）"""
    req = CreateMessageRequest(content="测试", workdir=None, nest="local")
    await messages_mod.create_message(req)
    kw = _FakeMessageManager.last_kwargs
    assert kw.get("workdir") is None


@pytest.mark.asyncio
async def test_reply_message_passes_workdir():
    """回复端点同样透传 workdir（链首非空时 DB 层会按设计覆盖）"""
    req = ReplyMessageRequest(content="回复", workdir="/mnt/p/feng/work/peng", nest="local")
    result = await messages_mod.reply_message(123, req)
    assert result["success"] is True
    kw = _FakeMessageManager.last_kwargs
    assert kw.get("workdir") == "/mnt/p/feng/work/peng"
    assert kw.get("reply_to") == 123


def test_no_dead_ui_kwargs_left():
    """防御：ui_kwargs 死代码不得回潮（曾掩盖 workdir 未透传的事实）"""
    import inspect

    src = inspect.getsource(messages_mod.create_message)
    assert "ui_kwargs = {" not in src