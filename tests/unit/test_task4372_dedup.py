"""事务#4482（refine1 §3.2-3）：同批重复工具调用去重单元测试

覆盖：
- 重复调用只执行一次，其余下标回填同一结果并标注"[去重:与第 i 个调用相同]"
- 非重复调用不受影响（全部执行、无标注）
- wait 工具不参与去重（相同 wait 调用均执行）
- DualOutput 结果拷贝不共享可变状态（attachments 独立）
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from peng.llm import tool_engine as te
from peng.llm.tool_engine import ToolExecutionEngine
from peng.tools.base import DualOutput


def _make_engine(execute_side_effect=None):
    engine = ToolExecutionEngine.__new__(ToolExecutionEngine)
    engine._save_history = MagicMock()
    engine._history = None
    engine._tool_args_shrunk = False
    calls: list = []

    async def _fake_execute(tc):
        calls.append(tc)
        if execute_side_effect:
            return execute_side_effect(tc)
        name, args = ToolExecutionEngine._get_tool_call_name_and_args(tc)
        return f"result:{name}:{args.get('filePath', '')}"

    engine._execute_tool = _fake_execute
    return engine, calls


def _tc(name: str, **kwargs):
    return SimpleNamespace(name=name, arguments=kwargs)


def test_duplicate_calls_executed_once():
    """重复调用只执行一次，其余回填并标注"""
    engine, calls = _make_engine()
    tc_a = _tc("read", filePath="/x.py")
    tc_b = _tc("read", filePath="/x.py")  # 与 tc_a 完全相同
    results = asyncio.run(engine._execute_tools_parallel([tc_a, tc_b]))
    # 只执行一次
    assert len(calls) == 1
    # 两个下标都有结果
    assert len(results) == 2
    assert results[0] == "result:read:/x.py"
    # 第二个回填并标注
    assert "[去重:与第 1 个调用相同]" in results[1]
    assert results[1].startswith("result:read:/x.py")


def test_non_duplicate_calls_unaffected():
    """非重复调用全部执行、无标注"""
    engine, calls = _make_engine()
    tc_a = _tc("read", filePath="/x.py")
    tc_b = _tc("read", filePath="/y.py")  # 不同参数
    results = asyncio.run(engine._execute_tools_parallel([tc_a, tc_b]))
    assert len(calls) == 2
    assert len(results) == 2
    assert "[去重" not in results[0]
    assert "[去重" not in results[1]


def test_wait_not_deduped():
    """wait 工具不参与去重：相同 wait 调用均执行"""
    engine, calls = _make_engine()
    tc_w1 = _tc("wait", seconds=1, reason="test1")
    tc_w2 = _tc("wait", seconds=1, reason="test1")  # 完全相同
    results = asyncio.run(engine._execute_tools_parallel([tc_w1, tc_w2]))
    # 两个 wait 都执行（deferred 路径）
    assert len(calls) == 2
    assert len(results) == 2
    assert "[去重" not in str(results[0])
    assert "[去重" not in str(results[1])


def test_dualoutput_copied_not_shared():
    """DualOutput 结果拷贝不共享可变状态"""
    shared_attachments = [{"type": "file", "mime": "image/png", "url": "data:..."}]

    def _dual(tc):
        name, args = ToolExecutionEngine._get_tool_call_name_and_args(tc)
        return DualOutput(
            summary=f"dual:{name}",
            display="full display",
            attachments=list(shared_attachments),
        )

    engine, calls = _make_engine(execute_side_effect=_dual)
    tc_a = _tc("read", filePath="/img.png")
    tc_b = _tc("read", filePath="/img.png")
    results = asyncio.run(engine._execute_tools_parallel([tc_a, tc_b]))
    assert len(calls) == 1
    r0, r1 = results[0], results[1]
    assert isinstance(r0, DualOutput) and isinstance(r1, DualOutput)
    # 标注只加在回填的那个
    assert "[去重:与第 1 个调用相同]" not in r0.summary
    assert "[去重:与第 1 个调用相同]" in r1.summary
    # attachments 是独立拷贝（修改 r1 不影响 r0）
    assert r1.attachments is not r0.attachments
    r1.attachments.append({"type": "x"})
    assert len(r0.attachments) == 1


def test_triple_duplicate_one_execution():
    """三个相同调用只执行一次，两个回填"""
    engine, calls = _make_engine()
    tc = _tc("bash", command="ls")
    results = asyncio.run(engine._execute_tools_parallel([tc, tc, tc]))
    assert len(calls) == 1
    assert len(results) == 3
    assert "[去重:与第 1 个调用相同]" in results[1]
    assert "[去重:与第 1 个调用相同]" in results[2]
