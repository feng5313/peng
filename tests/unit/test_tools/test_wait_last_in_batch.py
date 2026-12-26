"""wait 工具在同批工具调用中最后执行（事务#3944）

_execute_tools_parallel 对同批 tool_calls：非 wait 工具 gather 并发，wait 工具
延后到其他工具全部完成后按原顺序串行执行；返回结果仍与 tool_calls 下标对齐。
"""

import asyncio
import json

from peng.common.types import ToolCall
from peng.llm.tool_engine import MessageHistory, ToolExecutionEngine
from peng.tools.bash import BashTool
from peng.tools.task import WaitTool


def _run(coro):
    return asyncio.run(coro)


class _TimedRegistry:
    """记录每个工具的开始/结束顺序，execute 可挂起以模拟耗时。"""

    def __init__(self, tools, delays=None):
        self._tools = tools
        self._delays = delays or {}
        self.events: list[tuple[str, str]] = []  # (name, "start"/"end")

    def get(self, name):
        return self._tools.get(name)

    async def execute(self, name, arguments):
        self.events.append((name, "start"))
        if name in self._delays:
            await asyncio.sleep(self._delays[name])
        self.events.append((name, "end"))
        return f"{name}-done"


def _engine(registry, history):
    engine = object.__new__(ToolExecutionEngine)
    engine.tools = registry
    engine._history = history
    engine._save_history = lambda h: True
    return engine


def _history_with(*calls):
    history = MessageHistory()
    history.add_assistant("", list(calls))
    return history


def _call(cid, name, **arguments):
    return ToolCall(id=cid, name=name, arguments=arguments)


def test_wait_runs_after_parallel_siblings():
    """wait 与耗时工具同批：兄弟工具先完成，wait 最后开始。"""
    calls = [
        _call("c1", "wait", seconds=1, reason="等待编译完成"),
        _call("c2", "bash", command="make", purpose="编译项目"),
        _call("c3", "read", filePath="/tmp/x"),
    ]
    registry = _TimedRegistry(
        {"wait": WaitTool(), "bash": BashTool(), "read": BashTool()},
        delays={"bash": 0.05, "read": 0.02},
    )
    results = _run(_engine(registry, _history_with(*calls))._execute_tools_parallel(calls))
    assert results == ["wait-done", "bash-done", "read-done"]  # 与 tool_calls 下标对齐
    order = [name for name, ev in registry.events if ev == "start"]
    assert order.index("wait") > order.index("bash")
    assert order.index("wait") > order.index("read")
    # wait 开始前所有兄弟工具已结束
    wait_start = registry.events.index(("wait", "start"))
    assert ("bash", "end") in registry.events[:wait_start]
    assert ("read", "end") in registry.events[:wait_start]


def test_multiple_waits_run_serially_in_original_order():
    """多个 wait 同批：其他工具完成后，wait 按原顺序依次串行执行。"""
    calls = [
        _call("c1", "bash", command="ls", purpose="列出文件"),
        _call("c2", "wait", seconds=1, reason="等待服务就绪"),
        _call("c3", "wait", seconds=1, reason="等待端口开放"),
    ]
    registry = _TimedRegistry({"bash": BashTool(), "wait": WaitTool()}, delays={"bash": 0.02})
    results = _run(_engine(registry, _history_with(*calls))._execute_tools_parallel(calls))
    assert results == ["bash-done", "wait-done", "wait-done"]
    wait_events = [(n, ev) for n, ev in registry.events if n == "wait"]
    assert wait_events == [("wait", "start"), ("wait", "end"), ("wait", "start"), ("wait", "end")]


def test_only_wait_batch_and_no_wait_batch_unchanged():
    """仅 wait 一批 / 无 wait 一批：行为与改前一致。"""
    wait_call = _call("c1", "wait", seconds=1, reason="等待daemon结束")
    registry = _TimedRegistry({"wait": WaitTool()})
    results = _run(_engine(registry, _history_with(wait_call))._execute_tools_parallel([wait_call]))
    assert results == ["wait-done"]

    calls = [_call("c1", "bash", command="ls", purpose="列出文件"), _call("c2", "read", filePath="/tmp/x")]
    registry = _TimedRegistry({"bash": BashTool(), "read": BashTool()})
    results = _run(_engine(registry, _history_with(*calls))._execute_tools_parallel(calls))
    assert results == ["bash-done", "read-done"]


def test_wait_deferred_with_dict_format_tool_calls():
    """dict 格式 tool_calls（API 原始格式）同样识别 wait 并延后。"""
    calls = [
        {"id": "c1", "type": "function", "function": {"name": "wait", "arguments": json.dumps({"seconds": 1, "reason": "等待远端服务"})}},
        {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": "ls", "purpose": "列出文件"})}},
    ]
    registry = _TimedRegistry({"wait": WaitTool(), "bash": BashTool()}, delays={"bash": 0.02})
    results = _run(_engine(registry, _history_with())._execute_tools_parallel(calls))
    assert results == ["wait-done", "bash-done"]
    order = [name for name, ev in registry.events if ev == "start"]
    assert order == ["bash", "wait"]


def test_wait_failure_does_not_block_sibling_results():
    """wait 执行异常不影响兄弟工具结果，错误结果按下标回填。"""
    calls = [
        _call("c1", "wait", seconds=1, reason="等待外部进度"),
        _call("c2", "bash", command="ls", purpose="列出文件"),
    ]

    class _FailWaitRegistry(_TimedRegistry):
        async def execute(self, name, arguments):
            if name == "wait":
                self.events.append((name, "start"))
                raise RuntimeError("boom")
            return await super().execute(name, arguments)

    registry = _FailWaitRegistry({"wait": WaitTool(), "bash": BashTool()})
    results = _run(_engine(registry, _history_with(*calls))._execute_tools_parallel(calls))
    assert results[1] == "bash-done"
    assert "boom" in results[0]
