"""
工具参数长度限制测试（事务#3613）

1. bash/daemon 的 command 最长 4096 字节（UTF-8），超长拒绝执行并返回报错给大模型；
2. 任意工具的 purpose 超过 200 字符同样拒绝执行；
3. 被拒绝执行的工具调用，历史中的参数替换为"参数超长被拒绝"/"目的超长被拒绝"；
4. 任何返回错误的工具调用，历史中的参数总量不超过 2048 字节，超长截断为"超长已截断..."。
"""

import asyncio
import json
import sys

import pytest

from peng.common.types import ToolCall
from peng.llm.tool_engine import MessageHistory, ToolExecutionEngine
from peng.tools.base import (
    ARGS_TOO_LONG_PLACEHOLDER,
    ARGS_TRUNCATED_MARK,
    COMMAND_MAX_BYTES,
    ERROR_ARGS_MAX_BYTES,
    PURPOSE_TOO_LONG_PLACEHOLDER,
    DualOutput,
    ToolError,
    args_bytes,
    check_args_too_long,
    is_error_result,
    shrink_args_to_budget,
    validate_command_length,
    validate_purpose,
)
from peng.tools.bash import BashTool, DaemonTool
from peng.tools.file import WriteTool

PURPOSE_OK = "测试参数长度限制"  # 合法 purpose


def _run(coro):
    return asyncio.run(coro)


def _history_args(history: MessageHistory, call_id: str) -> dict:
    """取出历史 assistant 消息中指定 tool_call 的参数（多条同名时取最后一条，与替换目标一致）"""
    for msg in reversed(history._messages):
        for tc in msg.get("tool_calls") or []:
            if tc.get("id") == call_id:
                return json.loads(tc["function"]["arguments"])
    raise AssertionError(f"tool_call {call_id} 不在历史中")


def test_validate_command_length_ascii_boundary():
    validate_command_length("a" * COMMAND_MAX_BYTES)
    with pytest.raises(ToolError, match="bash 拒绝执行.*4097 字节超过上限 4096 字节"):
        validate_command_length("a" * (COMMAND_MAX_BYTES + 1))


class _FakeRegistry:
    """注册表替身：get() 返回预置工具；execute() 记录调用并返回预置结果"""

    def __init__(self, tools: dict, result=None):
        self._tools = tools
        self._result = result
        self.executed: list[tuple[str, dict]] = []

    def get(self, name: str):
        return self._tools.get(name)

    async def execute(self, name: str, arguments: dict):
        self.executed.append((name, arguments))
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _NoLookupRegistry(_FakeRegistry):
    """不支持 get() 的注册表（兜底路径：仅校验 purpose）"""

    get = None  # type: ignore[assignment]


def _engine(registry, history) -> ToolExecutionEngine:
    engine = object.__new__(ToolExecutionEngine)
    engine.tools = registry
    engine._history = history
    engine._save_history = lambda history_: True  # type: ignore[method-assign]  持久化依赖 DB，单测中打桩
    return engine


def _history_with(call) -> MessageHistory:
    history = MessageHistory()
    history.add_assistant("", [call])
    return history


def test_validate_command_length_multibyte_and_tool_name():
    validate_command_length("中" * 1365)  # 4095 字节
    with pytest.raises(ToolError, match="4098 字节") as exc_info:
        validate_command_length("中" * 1366)  # 4098 字节
    assert "bash 拒绝执行" in str(exc_info.value)
    with pytest.raises(ToolError, match="daemon 拒绝执行"):
        validate_command_length("a" * 5000, "daemon")


@pytest.mark.parametrize("bad", [None, "", "   ", "abc", "x" * 201])
def test_validate_purpose_rejects_invalid(bad):
    with pytest.raises(ToolError, match="purpose"):
        validate_purpose(bad, "命令", "运行该命令", "查看文件列表")


def test_validate_purpose_strips_valid():
    assert validate_purpose("  查看文件列表  ", "命令", "运行该命令", "x") == "查看文件列表"


def test_check_args_too_long_normal_pass():
    assert check_args_too_long(BashTool(), {"command": "ls", "purpose": PURPOSE_OK}) is None
    assert check_args_too_long(None, {"command": "ls"}) is None
    # write 的 content 不受字节上限约束
    big = {"filePath": "/tmp/a", "content": "c" * 100000, "purpose": PURPOSE_OK}
    assert check_args_too_long(WriteTool(), big) is None


def test_check_args_too_long_bash_command():
    args = {"command": "a" * 5000, "purpose": PURPOSE_OK, "timeout": 1000}
    error, shrunk = check_args_too_long(BashTool(), args)
    assert shrunk == {"command": ARGS_TOO_LONG_PLACEHOLDER, "purpose": PURPOSE_OK, "timeout": 1000}
    assert "bash 拒绝执行" in error and "5000 字节" in error and "4096 字节" in error


def test_check_args_too_long_purpose_and_unknown_tool():
    error, shrunk = check_args_too_long(BashTool(), {"command": "ls", "purpose": "x" * 201})
    assert shrunk == {"command": "ls", "purpose": PURPOSE_TOO_LONG_PLACEHOLDER}
    assert "purpose 长度 201 字符" in error and "200 字符" in error
    # 工具未知时仍校验 purpose
    error, shrunk = check_args_too_long(None, {"purpose": "x" * 201})
    assert shrunk == {"purpose": PURPOSE_TOO_LONG_PLACEHOLDER}
    assert "工具 拒绝执行" in error


def test_check_args_too_long_daemon_both():
    error, shrunk = check_args_too_long(DaemonTool(), {"command": "中" * 2000, "purpose": "x" * 300})
    assert shrunk == {"command": ARGS_TOO_LONG_PLACEHOLDER, "purpose": PURPOSE_TOO_LONG_PLACEHOLDER}
    assert "6000 字节" in error and "300 字符" in error
    assert BashTool.ARG_BYTE_LIMITS == DaemonTool.ARG_BYTE_LIMITS == {"command": COMMAND_MAX_BYTES}
    assert WriteTool.ARG_BYTE_LIMITS == {}


@pytest.mark.parametrize("tool_cls", [BashTool, DaemonTool])
def test_bash_daemon_tools_reject_long_command(tool_cls):
    tool = tool_cls()
    with pytest.raises(ToolError, match=f"{tool.name} 拒绝执行") as exc_info:
        _run(tool.execute(command="echo " + "a" * 5000, purpose=PURPOSE_OK))
    assert "4096 字节" in str(exc_info.value)
    with pytest.raises(ToolError, match="命令被拒绝"):
        _run(tool.execute(command="echo hi", purpose="x" * 201))


def test_shrink_under_and_exact_budget():
    args = {"command": "ls -la", "purpose": PURPOSE_OK}
    assert shrink_args_to_budget(args) is None
    fill = "a" * (ERROR_ARGS_MAX_BYTES - args_bytes({"cmd": ""}))
    exact = {"cmd": fill}
    assert args_bytes(exact) == ERROR_ARGS_MAX_BYTES
    assert shrink_args_to_budget(exact) is None
    over = shrink_args_to_budget({"cmd": fill + "a"})
    assert over is not None and args_bytes(over) <= ERROR_ARGS_MAX_BYTES


def test_shrink_truncates_longest_keeps_rest_and_original():
    args = {"command": "a" * 5000, "timeout": 120000, "purpose": PURPOSE_OK}
    result = shrink_args_to_budget(args)
    assert result is not None and args_bytes(result) <= ERROR_ARGS_MAX_BYTES
    assert result["command"].endswith(ARGS_TRUNCATED_MARK) and result["command"].startswith("a" * 1000)
    assert result["timeout"] == 120000 and result["purpose"] == PURPOSE_OK
    assert args["command"] == "a" * 5000  # 原参数不被修改
    # 已保留最长前缀：再多 1 个字符即超预算（其余字段保持不变）
    prefix = result["command"][: -len(ARGS_TRUNCATED_MARK)]
    assert args_bytes(result) == ERROR_ARGS_MAX_BYTES
    assert args_bytes({**result, "command": prefix + "a" + ARGS_TRUNCATED_MARK}) > ERROR_ARGS_MAX_BYTES


def test_shrink_multibyte_and_nested_and_fallback():
    result = shrink_args_to_budget({"command": "中" * 3000})  # 9000 字节
    command = result["command"]
    assert args_bytes(result) <= ERROR_ARGS_MAX_BYTES and command.endswith(ARGS_TRUNCATED_MARK)
    assert set(command[: -len(ARGS_TRUNCATED_MARK)]) == {"中"}  # 未切断多字节字符
    result = shrink_args_to_budget({"actions": [{"type": "type_text", "text": "x" * 5000}], "window": "x"})
    assert result["actions"][0]["type"] == "type_text" and result["window"] == "x"
    assert result["actions"][0]["text"].endswith(ARGS_TRUNCATED_MARK)
    assert shrink_args_to_budget({"a": "x" * 100}, max_bytes=5) == {"参数": ARGS_TRUNCATED_MARK}


@pytest.mark.parametrize(
    "result",
    ['{"error": "boom"}', "❌ 文件不存在: /tmp/x", "工具执行失败: 命令被拒绝",
     DualOutput(summary="文件不存在", display="❌ 文件不存在: /tmp/x")],
)
def test_is_error_result_true(result):
    assert is_error_result(result) is True


@pytest.mark.parametrize(
    "result", ["正常输出", '{"result": "ok"}', DualOutput(summary="写入成功", display="写入成功"), "", None, 123]
)
def test_is_error_result_false(result):
    assert is_error_result(result) is False


def test_engine_rejects_tool_call_object_and_shrinks_history():
    args = {"command": "ls " + "a" * 5000, "purpose": PURPOSE_OK, "timeout": 5000}
    call = ToolCall(id="call_1", name="bash", arguments=args)
    history = _history_with(call)
    assert len(_history_args(history, "call_1")["command"]) == 5003  # 拒绝前历史里是超长参数
    registry = _FakeRegistry({"bash": BashTool()})
    result = _run(_engine(registry, history)._execute_tool(call))
    assert isinstance(result, DualOutput) and result.display == result.summary
    assert "拒绝执行" in result.summary and "4096 字节" in result.summary
    assert call.arguments == {"command": ARGS_TOO_LONG_PLACEHOLDER, "purpose": PURPOSE_OK, "timeout": 5000}
    assert _history_args(history, "call_1") == call.arguments
    assert registry.executed == []  # 未真正执行


def test_engine_rejects_purpose_too_long_without_lookup():
    call = ToolCall(id="call_2", name="bash", arguments={"command": "ls", "purpose": "x" * 201})
    history = _history_with(call)
    registry = _NoLookupRegistry({}, result="ok")
    result = _run(_engine(registry, history)._execute_tool(call))
    assert "purpose 长度 201 字符" in result.summary
    assert call.arguments == {"command": "ls", "purpose": PURPOSE_TOO_LONG_PLACEHOLDER}
    assert _history_args(history, "call_2") == call.arguments


def test_engine_rejects_api_dict_tool_call():
    args = {"command": "a" * 5000, "purpose": PURPOSE_OK}
    raw = {"id": "call_3", "type": "function",
           "function": {"name": "bash", "arguments": json.dumps(args, ensure_ascii=False)}}
    history = MessageHistory()
    history.add_assistant("", [raw])
    result = _run(_engine(_FakeRegistry({"bash": BashTool()}), history)._execute_tool(raw))
    assert "拒绝执行" in result.summary
    expected = {"command": ARGS_TOO_LONG_PLACEHOLDER, "purpose": PURPOSE_OK}
    assert json.loads(raw["function"]["arguments"]) == expected
    assert _history_args(history, "call_3") == expected


def test_engine_executes_normal_args_unchanged():
    args = {"command": "ls", "purpose": PURPOSE_OK}
    call = ToolCall(id="call_5", name="bash", arguments=args)
    history = _history_with(call)
    registry = _FakeRegistry({"bash": BashTool()}, result="file1\nfile2")
    result = _run(_engine(registry, history)._execute_tool(call))
    assert result == "file1\nfile2"
    assert registry.executed == [("bash", args)]
    assert call.arguments == args and _history_args(history, "call_5") == args


def _write_call(call_id: str = "call_w") -> ToolCall:
    return ToolCall(id=call_id, name="write",
                    arguments={"filePath": "/tmp/x.txt", "content": "c" * 5000, "purpose": PURPOSE_OK})


def test_engine_truncates_args_of_json_error_call():
    call = _write_call()
    history = _history_with(call)
    registry = _FakeRegistry({"write": WriteTool()}, result='{"error": "disk full"}')
    results = _run(_engine(registry, history)._execute_tools_parallel([call]))
    assert json.loads(results[0]) == {"error": "disk full"}
    assert len(registry.executed[0][1]["content"]) == 5000  # 执行时用的是完整参数
    assert args_bytes(call.arguments) <= ERROR_ARGS_MAX_BYTES
    assert call.arguments["content"].endswith(ARGS_TRUNCATED_MARK)
    assert call.arguments["filePath"] == "/tmp/x.txt" and call.arguments["purpose"] == PURPOSE_OK
    assert _history_args(history, "call_w") == call.arguments


def test_engine_truncates_args_of_dual_output_or_exception_error():
    call = _write_call()
    err = DualOutput(summary="磁盘已满", display="❌ 磁盘已满: /tmp/x.txt")
    history = _history_with(call)
    _run(_engine(_FakeRegistry({"write": WriteTool()}, result=err), history)._execute_tools_parallel([call]))
    assert call.arguments["content"].endswith(ARGS_TRUNCATED_MARK)
    assert _history_args(history, "call_w") == call.arguments
    call = _write_call()
    history = _history_with(call)
    registry = _FakeRegistry({"write": WriteTool()}, result=RuntimeError("boom"))
    results = _run(_engine(registry, history)._execute_tools_parallel([call]))
    assert "error" in json.loads(results[0]) and "boom" in results[0]
    assert call.arguments["content"].endswith(ARGS_TRUNCATED_MARK)


def test_engine_keeps_args_of_success_or_small_error_call():
    call = _write_call()
    history = _history_with(call)
    ok = _FakeRegistry({"write": WriteTool()}, result="✅ 写入成功")
    _run(_engine(ok, history)._execute_tools_parallel([call]))
    assert call.arguments["content"] == "c" * 5000
    assert _history_args(history, "call_w")["content"] == "c" * 5000
    small = {"filePath": "/tmp/x", "content": "short", "purpose": PURPOSE_OK}
    call = ToolCall(id="call_s", name="write", arguments=small)
    history = _history_with(call)
    bad = _FakeRegistry({"write": WriteTool()}, result='{"error": "x"}')
    _run(_engine(bad, history)._execute_tools_parallel([call]))
    assert call.arguments == small and _history_args(history, "call_s") == small


def test_engine_persists_history_once_after_shrinking():
    call = _write_call()
    history = _history_with(call)
    saved = []
    engine = _engine(_FakeRegistry({"write": WriteTool()}, result='{"error": "x"}'), history)
    engine._save_history = lambda h: saved.append(h)  # type: ignore[method-assign]
    _run(engine._execute_tools_parallel([call]))
    assert saved == [history]  # 截断后立即补存一次，且标记复位
    assert getattr(engine, "_tool_args_shrunk", False) is False
    _run(engine._execute_tools_parallel([call]))  # 参数已小，无需再截断也不再补存
    assert saved == [history]


def test_history_replace_tool_call_arguments_targets_latest():
    history = MessageHistory()
    history.add_assistant("", [ToolCall(id="dup", name="bash", arguments={"command": "ls"})])
    history.add_assistant("", [ToolCall(id="dup", name="bash", arguments={"command": "pwd"})])
    assert history.replace_tool_call_arguments("dup", {"command": "x"}) is True
    assert _history_args(history, "dup") == {"command": "x"}  # 最后一条 assistant 消息
    assert history.replace_tool_call_arguments("nope", {}) is False
    assert history.replace_tool_call_arguments("", {}) is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
