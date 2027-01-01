"""🔧 事务#4372：tool_engine 引擎层工具名解析 + 参数确定性自修复接线测试。

覆盖 _repair_json_arguments_safe（畸形 JSON 确定性修复）与 _resolve_and_heal_tool_call
（工具名四级解析 + 参数 heal），以及 _get_tool_call_name_and_args 的 json 失败回退路径。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from peng.llm.tool_engine import (
    ToolExecutionEngine,
    _repair_json_arguments_safe,
    _resolve_and_heal_tool_call,
)

_get_tool_call_name_and_args = ToolExecutionEngine._get_tool_call_name_and_args


class _FakeTool:
    # check_args_too_long 会读取工具类的 ARG_BYTE_LIMITS（Tool 基类属性）
    ARG_BYTE_LIMITS: dict[str, int] = {}

    def __init__(self, name: str, parameters: dict[str, Any] | None = None) -> None:
        self.name = name
        self.parameters = parameters or {"type": "object", "properties": {}}


class _FakeRegistry:
    def __init__(
        self, tools: dict[str, _FakeTool], heal_defaults: dict[str, dict[str, Any]] | None = None
    ) -> None:
        self._tools = tools
        self._heal_defaults = heal_defaults or {}

    def get(self, name: str) -> _FakeTool | None:
        return self._tools.get(name)

    def _get_heal_defaults(self) -> dict[str, Any]:
        return self._heal_defaults

    # 引擎经 registry.execute(name, arguments) 执行工具；测试中替换为 fake
    execute: Any = None


# ---------------------------------------------------------------------------
# _repair_json_arguments_safe
# ---------------------------------------------------------------------------


class TestRepairJsonSafe:
    def test_fenced_json(self) -> None:
        assert _repair_json_arguments_safe('```json\n{"a": 1}\n```') == {"a": 1}

    def test_trailing_comma(self) -> None:
        assert _repair_json_arguments_safe('{"a": 1, "b": [1, 2,]}') == {"a": 1, "b": [1, 2]}

    def test_python_literals(self) -> None:
        assert _repair_json_arguments_safe('{"a": True, "b": None}') == {"a": True, "b": None}

    def test_truncated_returns_none(self) -> None:
        assert _repair_json_arguments_safe('{"a": [1, 2') is None

    def test_garbage_returns_none(self) -> None:
        assert _repair_json_arguments_safe("not json at all") is None

    def test_valid_json_passthrough(self) -> None:
        assert _repair_json_arguments_safe('{"x": "y"}') == {"x": "y"}


# ---------------------------------------------------------------------------
# _resolve_and_heal_tool_call
# ---------------------------------------------------------------------------


class TestResolveAndHeal:
    def _registry(self) -> _FakeRegistry:
        return _FakeRegistry(
            {
                "read": _FakeTool(
                    "read",
                    {
                        "type": "object",
                        "properties": {
                            "filePath": {"type": "string"},
                            "limit": {"type": "integer"},
                            "offset": {"type": "integer"},
                        },
                        "required": ["filePath"],
                    },
                ),
                "grep": _FakeTool(
                    "grep",
                    {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "path": {"type": "string"},
                        },
                        "required": ["pattern"],
                    },
                ),
            }
        )

    def test_namespace_stripped(self) -> None:
        name, _, notes = _resolve_and_heal_tool_call(
            self._registry(), "functions.read", {"filePath": "/x"}
        )
        assert name == "read"
        assert any("functions.read" in n for n in notes)

    def test_case_normalized(self) -> None:
        name, _, notes = _resolve_and_heal_tool_call(self._registry(), "Read", {"filePath": "/x"})
        assert name == "read"
        assert notes  # 记录了名字变化

    def test_numeric_string_healed(self) -> None:
        name, args, notes = _resolve_and_heal_tool_call(
            self._registry(), "read", {"filePath": "/x", "limit": "50", "offset": "10"}
        )
        assert name == "read"
        assert args["limit"] == 50 and args["offset"] == 10
        assert notes

    def test_param_alias_path_to_filepath(self) -> None:
        # read 没有 path 属性 → path 是错误键，别名表映射到 filePath
        name, args, notes = _resolve_and_heal_tool_call(self._registry(), "read", {"path": "/x"})
        assert name == "read"
        assert args.get("filePath") == "/x"
        assert notes

    def test_grep_real_path_never_touched(self) -> None:
        # grep 真实拥有 path 参数 → 绝不被改写
        name, args, notes = _resolve_and_heal_tool_call(
            self._registry(), "grep", {"pattern": "x", "path": "/dir"}
        )
        assert name == "grep"
        assert args["path"] == "/dir"
        assert not notes

    def test_unknown_tool_no_crash(self) -> None:
        name, args, notes = _resolve_and_heal_tool_call(self._registry(), "no_such_tool", {"a": 1})
        assert name == "no_such_tool"
        assert args == {"a": 1}
        assert not notes

    def test_registry_without_get_no_crash(self) -> None:
        class _Bare:
            _tools: dict[str, Any] = {}

        name, args, notes = _resolve_and_heal_tool_call(_Bare(), "read", {"a": 1})
        assert (name, args, notes) == ("read", {"a": 1}, [])

    def test_registry_exception_swallowed(self) -> None:
        class _Broken:
            _tools = {"read": 1}

            def get(self, name: str) -> Any:
                raise RuntimeError("boom")

        name, args, notes = _resolve_and_heal_tool_call(_Broken(), "read", {"a": 1})
        assert name == "read"
        assert args == {"a": 1}


# ---------------------------------------------------------------------------
# _get_tool_call_name_and_args 的 json 失败回退
# ---------------------------------------------------------------------------


class TestGetNameAndArgsFallback:
    def test_dict_call_with_trailing_comma_repaired(self) -> None:
        call = {"function": {"name": "read", "arguments": '{"filePath": "/x",}'}}
        name, args = _get_tool_call_name_and_args(call)
        assert name == "read"
        assert args == {"filePath": "/x"}

    def test_dict_call_with_truncated_json_falls_back_to_empty(self) -> None:
        call = {"function": {"name": "read", "arguments": '{"filePath": "/x'}}
        name, args = _get_tool_call_name_and_args(call)
        assert name == "read"
        assert args == {}

    def test_dict_call_non_string_arguments(self) -> None:
        call = {"function": {"name": "read", "arguments": {"filePath": "/x"}}}
        name, args = _get_tool_call_name_and_args(call)
        assert (name, args) == ("read", {"filePath": "/x"})

    def test_object_style_call(self) -> None:
        class _Call:
            name = "read"
            arguments = {"filePath": "/x"}

        name, args = _get_tool_call_name_and_args(_Call())
        assert (name, args) == ("read", {"filePath": "/x"})

    def test_valid_json_string(self) -> None:
        call = {"function": {"name": "read", "arguments": json.dumps({"filePath": "/x"})}}
        assert _get_tool_call_name_and_args(call) == ("read", {"filePath": "/x"})


# ---------------------------------------------------------------------------
# 引擎 _execute_tool 集成：heal 后参数回写历史
# ---------------------------------------------------------------------------


class TestExecuteToolWiring:
    @pytest.mark.asyncio
    async def test_healed_args_written_back_to_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = object.__new__(ToolExecutionEngine)
        captured: dict[str, Any] = {}

        async def _fake_execute(name: str, arguments: dict[str, Any]) -> str:
            captured["name"] = name
            captured["args"] = arguments
            return "ok"

        registry = _FakeRegistry(
            {
                "read": _FakeTool(
                    "read",
                    {
                        "type": "object",
                        "properties": {
                            "filePath": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["filePath"],
                    },
                )
            }
        )
        registry.execute = _fake_execute
        engine.tools = registry

        replaced: dict[str, Any] = {}

        def _fake_replace(tool_call: Any, new_args: dict[str, Any]) -> None:
            replaced["args"] = new_args

        monkeypatch.setattr(engine, "_replace_tool_call_args", _fake_replace)
        monkeypatch.setattr(engine, "_lookup_tool", lambda name: registry.get(name))
        monkeypatch.setattr(
            ToolExecutionEngine,
            "_execute_tool_after_compact",
            _noop_after_compact,
            raising=False,
        )

        call = {
            "function": {"name": "read", "arguments": json.dumps({"filePath": "/x", "limit": "7"})}
        }
        result = await ToolExecutionEngine._execute_tool(engine, call)
        assert result == "ok"
        assert captured["name"] == "read"
        assert captured["args"]["limit"] == 7
        assert replaced["args"]["limit"] == 7


async def _noop_after_compact(*_args: Any, **_kwargs: Any) -> None:
    return None


# ---------------------------------------------------------------------------
# 🔧 事务#4488 审查修正：@max=<number> 按事务覆盖最大迭代轮数
# ---------------------------------------------------------------------------


class TestMaxIterationsOverride:
    def test_parse_plain_number(self) -> None:
        assert ToolExecutionEngine._parse_max_iterations_override("做重构 @max=1000") == 1000

    def test_parse_last_match_wins(self) -> None:
        assert ToolExecutionEngine._parse_max_iterations_override("@max=100 @max=2000") == 2000

    def test_no_match_returns_none(self) -> None:
        assert (
            ToolExecutionEngine._parse_max_iterations_override("@compact=128K @think=low") is None
        )

    def test_zero_or_invalid_returns_none(self) -> None:
        assert ToolExecutionEngine._parse_max_iterations_override("@max=0") is None

    def test_spaces_around_equals(self) -> None:
        assert ToolExecutionEngine._parse_max_iterations_override("@max = 500") == 500

    def test_does_not_match_compact_like_suffix_as_value(self) -> None:
        # @max=1K 不是数字（正则只接受 \d+），不误解析为 1
        assert ToolExecutionEngine._parse_max_iterations_override("@max=1K") is None
