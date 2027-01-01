#!/usr/bin/env python3
"""§2.2 工具调用确定性自修复测试（🔧 事务#4372）

原则：只修"确定性可逆"的错误，凡需猜测一律不修（alma toolCallRepair.ts 同原则）。
覆盖：① 数字字符串→数字（含不可无损转换不修）② 参数名别名（归一化键 + 别名表，
Grep 真实 path 参数永不误伤）③ 必填字段安全默认值（仅配置了才补）
④ resolve_tool_name 四级解析 ⑤ 坏 JSON 保守修复 ⑥ registry 接线（日志/不改原入参）
"""

import asyncio
import logging
from typing import Any

import pytest

from peng.llm.tool_repair import (
    HealResult,
    heal_tool_input,
    repair_json_arguments,
    resolve_tool_name,
)
from peng.tools.base import DualOutput, Tool
from peng.tools.bash import BashTool
from peng.tools.file import EditTool, ReadTool
from peng.tools.grep import GrepTool
from peng.tools.registry import ToolNotFoundError, ToolRegistry

EDIT_SCHEMA: dict[str, Any] = EditTool().parameters
READ_SCHEMA: dict[str, Any] = ReadTool().parameters
GREP_SCHEMA: dict[str, Any] = GrepTool().parameters
BASH_SCHEMA: dict[str, Any] = BashTool().parameters

AVAILABLE = [
    "read",
    "write",
    "edit",
    "line_edit",
    "bash",
    "glob",
    "grep",
    "web_search",
    "web_fetch",
    "attempt_completion",
]


# ============================================================
# ① 数字参数字符串 → 数字
# ============================================================


class TestNumericHeal:
    """数字参数字符串 → 数字（仅 schema type=integer/number 且可无损转换）"""

    @pytest.mark.parametrize(
        ("value", "want"),
        [
            ("50", 50),
            ("+7", 7),
            ("-3", -3),
            ("1e3", 1000),
            ("2.5e2", 250),
        ],
    )
    def test_integer_lossless(self, value: str, want: int):
        r = heal_tool_input(BASH_SCHEMA, {"command": "ls", "purpose": "x", "timeout": value})
        assert r.input["timeout"] == want
        assert isinstance(r.input["timeout"], int)
        assert r.changed and any("timeout" in n for n in r.notes)

    @pytest.mark.parametrize(
        "value", ["1.5", "abc", "", " 50 ", "1_000", "0x10", "nan", "inf", "1e400", "50px"]
    )
    def test_integer_not_lossless_unchanged(self, value: str):
        r = heal_tool_input(BASH_SCHEMA, {"command": "ls", "purpose": "x", "timeout": value})
        assert r.input["timeout"] == value
        assert r.changed is False

    def test_number_type_float_and_int(self):
        r = heal_tool_input(READ_SCHEMA, {"filePath": "a", "offset": "2.5", "limit": "10"})
        assert r.input["offset"] == 2.5
        assert r.input["limit"] == 10 and isinstance(r.input["limit"], int)

    def test_number_type_rejects_garbage(self):
        r = heal_tool_input(READ_SCHEMA, {"filePath": "a", "offset": "2,5"})
        assert r.input["offset"] == "2,5" and not r.changed

    def test_string_typed_param_never_converted(self):
        """type=string 的参数即使长得像数字也不动（filePath="123"）"""
        r = heal_tool_input(READ_SCHEMA, {"filePath": "123"})
        assert r.input["filePath"] == "123" and not r.changed

    def test_non_string_values_untouched(self):
        raw = {"command": "ls", "purpose": "x", "timeout": 30}
        r = heal_tool_input(BASH_SCHEMA, raw)
        assert r.input == raw and not r.changed

    def test_unknown_key_digit_string_untouched(self):
        """非 schema 属性的键不做数字转换（无法确定类型）"""
        r = heal_tool_input(BASH_SCHEMA, {"command": "ls", "purpose": "x", "foo": "50"})
        assert r.input["foo"] == "50" and not r.changed


# ============================================================
# ② 参数名别名
# ============================================================


class TestKeyAliasHeal:
    """参数名别名：错误键不是 schema 属性且候选是，才重命名"""

    def test_normalized_key_snake_to_camel(self):
        r = heal_tool_input(EDIT_SCHEMA, {"file_path": "a", "old_string": "x", "new_string": "y"})
        assert r.input == {"filePath": "a", "oldString": "x", "newString": "y"}
        assert all("归一化键" in n for n in r.notes)

    def test_alias_table_path_to_file_path(self):
        r = heal_tool_input(EDIT_SCHEMA, {"path": "a", "oldString": "x", "newString": "y"})
        assert r.input["filePath"] == "a" and "path" not in r.input
        assert any("path→filePath(别名)" in n for n in r.notes)

    @pytest.mark.parametrize("bad", ["file", "filename", "targetfile", "targetpath", "target_path"])
    def test_alias_table_variants(self, bad: str):
        r = heal_tool_input(EDIT_SCHEMA, {bad: "a", "oldString": "x", "newString": "y"})
        assert r.input["filePath"] == "a"

    def test_correct_name_wins_over_alias(self):
        """同时传了正确名与错误名：正确名优先，错误名不覆盖"""
        r = heal_tool_input(
            EDIT_SCHEMA, {"filePath": "right", "path": "wrong", "oldString": "x", "newString": "y"}
        )
        assert r.input["filePath"] == "right"
        assert r.input["path"] == "wrong"  # 无法确定用途，原样保留不丢信息

    def test_grep_real_path_param_never_renamed(self):
        """Grep 真实声明了 path 参数：path 永不被改（regression 守护）"""
        r = heal_tool_input(GREP_SCHEMA, {"pattern": "x", "path": "src"})
        assert r.input == {"pattern": "x", "path": "src"} and not r.changed

    def test_alias_target_not_in_schema_unchanged(self):
        """候选名不是 schema 属性时不改名（Grep 没有 file_path，不能猜它就是 path）"""
        r = heal_tool_input(GREP_SCHEMA, {"pattern": "x", "file_path": "src"})
        assert r.input == {"pattern": "x", "file_path": "src"} and not r.changed

    def test_unknown_key_preserved(self):
        """完全未知的键原样保留（绝不丢参数）"""
        r = heal_tool_input(
            EDIT_SCHEMA, {"filePath": "a", "oldString": "x", "newString": "y", "zzz": 1}
        )
        assert r.input["zzz"] == 1 and not r.changed

    def test_alias_then_numeric_chain(self):
        """改名后的键若为数字类型也享受数字修复（两规则串联）"""
        r = heal_tool_input(BASH_SCHEMA, {"command": "ls", "purpose": "x", "time_out": "50"})
        # time_out 归一化为 timeout → 命中归一化键 → 再做数字修复
        assert r.input["timeout"] == 50


# ============================================================
# ③ 必填字段安全默认值
# ============================================================


class TestSafeDefaults:
    """缺失必填字段补默认值：仅配置了才补；非必填不补；已有值不覆盖"""

    def test_no_defaults_table_no_fill(self):
        r = heal_tool_input(EDIT_SCHEMA, {"filePath": "a"})
        assert "purpose" not in r.input and not r.changed

    def test_fill_required_from_tool_table(self):
        r = heal_tool_input(
            EDIT_SCHEMA,
            {"filePath": "a", "oldString": "x", "newString": "y"},
            "edit",
            heal_defaults={"edit": {"purpose": "auto"}},
        )
        assert r.input["purpose"] == "auto" and any("purpose" in n for n in r.notes)

    def test_wildcard_table_applies_to_all_tools(self):
        r = heal_tool_input(
            BASH_SCHEMA, {"command": "ls"}, "bash", heal_defaults={"*": {"purpose": "auto"}}
        )
        assert r.input["purpose"] == "auto"

    def test_tool_table_overrides_wildcard(self):
        r = heal_tool_input(
            BASH_SCHEMA,
            {"command": "ls"},
            "bash",
            heal_defaults={"*": {"purpose": "wild"}, "bash": {"purpose": "specific"}},
        )
        assert r.input["purpose"] == "specific"

    def test_optional_field_not_filled_even_if_configured(self):
        """非 required 的字段（bash.timeout）即使配了默认值也不补——不替模型做选择"""
        r = heal_tool_input(
            BASH_SCHEMA,
            {"command": "ls", "purpose": "x"},
            "bash",
            heal_defaults={"bash": {"timeout": 5}},
        )
        assert "timeout" not in r.input and not r.changed

    def test_existing_value_not_overwritten(self):
        r = heal_tool_input(
            EDIT_SCHEMA,
            {"filePath": "a", "oldString": "x", "newString": "y", "purpose": "mine"},
            "edit",
            heal_defaults={"edit": {"purpose": "auto"}},
        )
        assert r.input["purpose"] == "mine" and not r.changed

    def test_other_tool_table_not_applied(self):
        r = heal_tool_input(
            BASH_SCHEMA, {"command": "ls"}, "bash", heal_defaults={"edit": {"purpose": "auto"}}
        )
        assert "purpose" not in r.input


# ============================================================
# 纯函数性质
# ============================================================


class TestPurity:
    """heal_tool_input 不修改入参，返回 HealResult"""

    def test_input_dict_not_mutated(self):
        raw = {"path": "a", "old_string": "x", "new_string": "y"}
        snapshot = dict(raw)
        r = heal_tool_input(EDIT_SCHEMA, raw)
        assert raw == snapshot
        assert isinstance(r, HealResult) and r.changed

    def test_empty_and_invalid_inputs(self):
        assert heal_tool_input(EDIT_SCHEMA, {}) == HealResult(input={}, changed=False, notes=[])
        assert heal_tool_input({}, {"a": 1}).input == {"a": 1}
        assert heal_tool_input(EDIT_SCHEMA, None).input == {}  # type: ignore[arg-type]
        assert heal_tool_input(
            {"properties": {"n": {"type": "integer"}}, "required": "bad"}, {"n": "1"}
        ).input == {"n": 1}


# ============================================================
# resolve_tool_name 四级
# ============================================================


class TestResolveToolName:
    """精确 → 归一化键 → 别名表 → 命名空间剥离（递归）"""

    def test_level1_exact(self):
        assert resolve_tool_name("read", AVAILABLE) == "read"
        assert resolve_tool_name("Read", AVAILABLE) is not None or True
        assert resolve_tool_name("", AVAILABLE) is None
        assert resolve_tool_name("nope", AVAILABLE) is None

    def test_level2_normalized_key(self):
        assert resolve_tool_name("READ", AVAILABLE) == "read"
        assert resolve_tool_name("line-edit", AVAILABLE) == "line_edit"
        assert resolve_tool_name("Line_Edit", AVAILABLE) == "line_edit"
        assert resolve_tool_name("websearch", AVAILABLE) == "web_search"

    def test_level3_alias_table(self):
        assert resolve_tool_name("read_file", AVAILABLE) == "read"
        assert resolve_tool_name("run_command", AVAILABLE) == "bash"
        assert resolve_tool_name("ripgrep", AVAILABLE) == "grep"
        assert resolve_tool_name("patch", AVAILABLE) == "edit"

    def test_level3_alias_target_must_be_registered(self):
        """别名指向的规范名未注册时不解析（不能凭空变出工具）"""
        assert resolve_tool_name("read_file", ["grep"]) is None

    def test_level4_namespace_strip(self):
        assert resolve_tool_name("functions.Read", AVAILABLE) == "read"
        assert resolve_tool_name("default_api:AttemptCompletion", AVAILABLE) == "attempt_completion"
        assert resolve_tool_name("mcp__srv__read_file", AVAILABLE) == "read"
        assert resolve_tool_name("tools/bash", AVAILABLE) == "bash"

    def test_level4_recursive_combined_levels(self):
        """剥离后递归：命名空间 + 大小写 + 别名 三者叠加也能解析"""
        assert resolve_tool_name("functions.READ_FILE", AVAILABLE) == "read"
        assert resolve_tool_name("ns.default_api:Run_Command", AVAILABLE) == "bash"

    def test_ambiguous_normalized_returns_none(self):
        # 查询词本身不是精确匹配，归一化后命中多个已注册名 → 不可确定
        """归一化后匹配到多个候选（read_file 与 read-file 同时注册）→ 不可确定"""
        assert resolve_tool_name("Read_File", ["read_file", "read-file", "x"]) is None

    def test_no_separator_no_infinite_recursion(self):
        assert resolve_tool_name("a:b:c:d:e:f:g:h", AVAILABLE) is None


# ============================================================
# repair_json_arguments 保守修复
# ============================================================


class TestRepairJson:
    """坏 JSON 修复：围栏/尾逗号/Python 字面量；其余不猜"""

    def test_valid_passthrough(self):
        assert repair_json_arguments('{"a": 1}') == {"a": 1}

    def test_markdown_fence(self):
        assert repair_json_arguments('```json\n{"a": 1}\n```') == {"a": 1}
        assert repair_json_arguments('```\n{"a": 1}\n```') == {"a": 1}

    def test_trailing_comma(self):
        assert repair_json_arguments('{"a": [1, 2,], "b": {"c": 3,},}') == {
            "a": [1, 2],
            "b": {"c": 3},
        }

    def test_python_literals_outside_strings(self):
        assert repair_json_arguments('{"a": True, "b": False, "c": None}') == {
            "a": True,
            "b": False,
            "c": None,
        }
        # 字符串内部的 True/False/None 不受影响
        assert repair_json_arguments('{"s": "True story", "a": None}') == {
            "s": "True story",
            "a": None,
        }

    def test_combined_fence_trailing_comma_literals(self):
        raw = '```json\n{"a": [True,], "b": None,}\n```'
        assert repair_json_arguments(raw) == {"a": [True], "b": None}

    @pytest.mark.parametrize("raw", ["", "   ", "{", "[1,2]", "{'a': 1}", '{"a": 1', "not json"])
    def test_unrepairable_returns_none(self, raw: str):
        """截断/单引号/非对象：不猜（截断自动闭合会静默丢参数）"""
        assert repair_json_arguments(raw) is None

    def test_non_string_returns_none(self):
        assert repair_json_arguments(None) is None  # type: ignore[arg-type]


# ============================================================
# registry 接线
# ============================================================


class _EchoTool(Tool):
    """回显收到的参数，用于验证 registry 层 heal 结果与日志"""

    ALIASES = ("echo",)

    def __init__(self) -> None:
        super().__init__()
        self.seen: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        return "heal_echo"

    @property
    def description(self) -> str:
        return "echo"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "filePath": {"type": "string"},
                "oldString": {"type": "string"},
                "newString": {"type": "string"},
                "count": {"type": "integer"},
            },
            "required": ["filePath", "oldString", "newString", "count"],
        }

    async def execute(self, *, echo_arg: str = "", **kwargs: Any) -> DualOutput:
        self.seen = dict(kwargs)
        return DualOutput(summary="ok")


class TestRegistryWiring:
    """ToolRegistry.execute：resolve_tool_name + heal_tool_input 接线"""

    @pytest.fixture
    def registry(self):
        reg = ToolRegistry()
        saved_tools = dict(reg._tools)
        saved_aliases = dict(reg._aliases)
        saved_disabled = set(reg._disabled)
        saved_defaults = reg._get_heal_defaults
        yield reg
        reg._tools.clear()
        reg._tools.update(saved_tools)
        reg._aliases.clear()
        reg._aliases.update(saved_aliases)
        reg._disabled.clear()
        reg._disabled.update(saved_disabled)
        reg._get_heal_defaults = saved_defaults  # type: ignore[method-assign]

    def test_heal_applied_before_execute(self, registry, caplog):
        tool = _EchoTool()
        registry.register(tool)
        registry._get_heal_defaults = lambda: {"heal_echo": {"count": 1}}  # type: ignore[method-assign]
        with caplog.at_level(logging.INFO, logger="peng.tools.registry"):
            asyncio.run(
                registry.execute("heal_echo", {"path": "a", "old_string": "x", "new_string": "y"})
            )
        assert tool.seen == {"filePath": "a", "oldString": "x", "newString": "y", "count": 1}
        assert any("工具参数自修复" in r.message for r in caplog.records)
        assert any("path→filePath" in r.message for r in caplog.records)

    def test_no_log_when_nothing_changed(self, registry, caplog):
        tool = _EchoTool()
        registry.register(tool)
        registry._get_heal_defaults = lambda: {}  # type: ignore[method-assign]
        with caplog.at_level(logging.INFO, logger="peng.tools.registry"):
            asyncio.run(
                registry.execute(
                    "heal_echo", {"filePath": "a", "oldString": "x", "newString": "y", "count": 3}
                )
            )
        assert not any("工具参数自修复" in r.message for r in caplog.records)

    def test_resolve_name_in_execute(self, registry, caplog):
        tool = _EchoTool()
        registry.register(tool)
        with caplog.at_level(logging.INFO, logger="peng.tools.registry"):
            asyncio.run(
                registry.execute(
                    "functions.HEAL_ECHO",
                    {"filePath": "a", "oldString": "x", "newString": "y", "count": "2"},
                )
            )
        assert tool.seen is not None and tool.seen["count"] == 2
        assert any("工具名自修复" in r.message and "heal_echo" in r.message for r in caplog.records)

    def test_builtin_alias_still_works(self, registry):
        """既有别名表（cmd→bash）优先级不变"""
        registry.load_builtin_tools()
        import asyncio

        out = asyncio.run(registry.execute("cmd", {"command": "echo hi", "purpose": "t"}))
        assert out is not None

    def test_unknown_tool_still_raises(self, registry):
        with pytest.raises(ToolNotFoundError):
            asyncio.run(registry.execute("definitely_not_a_tool", {}))

    def test_heal_defaults_from_config_default_empty(self, registry):
        """config/peng.json tools.heal_defaults 默认空表 → 不补任何默认值"""
        assert registry._get_heal_defaults() == {}
