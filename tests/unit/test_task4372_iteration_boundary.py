"""事务#4482（refine1 §2.5-2）：迭代边界粒度细化单元测试

覆盖：
- 每个工具完成后调用一次 _has_pending_interrupts（工具执行间隙生效）
- 节流不被破坏：0.5s 窗口内重复调用复用缓存，不增加 DB 查询频率
- wait 工具完成后也调用检查
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from peng.llm import tool_engine as te
from peng.llm.tool_engine import ToolExecutionEngine


def _make_engine():
    engine = ToolExecutionEngine.__new__(ToolExecutionEngine)
    engine._save_history = MagicMock()
    engine._history = None
    engine._tool_args_shrunk = False
    engine._task_id = 1
    # 节流状态初始化（_has_pending_interrupts 需要）
    engine._last_pending_check_ts = 0.0
    engine._last_pending_interrupt_result = False
    return engine


def _tc(name: str, **kwargs):
    return SimpleNamespace(name=name, arguments=kwargs)


def test_interrupt_check_called_per_tool():
    """每个工具完成后调用一次 _has_pending_interrupts"""
    engine = _make_engine()
    check_calls = []

    async def _fake_execute(tc):
        name, args = ToolExecutionEngine._get_tool_call_name_and_args(tc)
        return f"result:{name}"

    engine._execute_tool = _fake_execute
    # 用 MagicMock 包装 _has_pending_interrupts 以计数
    def _fake_check():
        check_calls.append(time.monotonic())
        return False

    engine._has_pending_interrupts = _fake_check

    tc_a = _tc("read", filePath="/x.py")
    tc_b = _tc("read", filePath="/y.py")
    asyncio.run(engine._execute_tools_parallel([tc_a, tc_b]))
    # 两个工具各调用一次检查
    assert len(check_calls) == 2


def test_throttle_not_broken():
    """节流不被破坏：0.5s 窗口内重复调用复用缓存（DB 查询不超节流频率）"""
    engine = _make_engine()
    db_query_count = []

    # 模拟 task_manager.db.get_unprocessed_task_controls 计数
    fake_db = MagicMock()

    def _counting_query():
        db_query_count.append(1)
        return []

    fake_db.get_unprocessed_task_controls = _counting_query
    engine.task_manager = MagicMock()
    engine.task_manager.db = fake_db

    # 连续调用 5 次（模拟 5 个工具快速完成），节流应限制 DB 查询次数
    for _ in range(5):
        engine._has_pending_interrupts()

    # 0.5s 节流窗口内，5 次调用最多 1 次 DB 查询（首次）
    assert len(db_query_count) <= 2  # 允许边界抖动


def test_wait_tool_also_checked():
    """wait 工具完成后也调用中断检查"""
    engine = _make_engine()
    check_calls = []

    async def _fake_execute(tc):
        return "waited"

    engine._execute_tool = _fake_execute

    def _fake_check():
        check_calls.append(1)
        return False

    engine._has_pending_interrupts = _fake_check

    tc_w = _tc("wait", seconds=1, reason="test")
    asyncio.run(engine._execute_tools_parallel([tc_w]))
    # wait 工具完成后调用一次检查
    assert len(check_calls) >= 1
