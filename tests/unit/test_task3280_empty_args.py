#!/usr/bin/env python3
"""事务#3280：空参数工具调用检测单元测试

#3279 死循环根因：window 工具 required=[]（query 可选，不传=列出全部窗口），
window{} 是**合法**调用，却被空参数检测一律驳回（pop 抹除 assistant + 与
schema 矛盾的泛泛提示"包含所有必填字段的有效值"）——模型无从自纠、按原
意图再调 window{}，且该重试路径在工具执行前 continue、完全绕过
_check_cross_iteration_loop → "参数为空重试"↔window{} 无限循环（R77~R95
连续19+轮，5~6秒/轮烧钱）。

本测试锁死修复后的判定语义：
1. _tool_required_fields：查工具 schema 的 required 字段清单
2. _empty_args_required_map：空参数合法性判定核心
   - 全部被调工具无必填参数 → 返回 {}（合法，放行执行，绝不再驳回）
   - 至少一个被调工具有必填参数 → 返回非空（无效响应，pop+hint 重试/熔断）
   - 对象式与 dict 式 tool_call 均正确解析
3. 熔断上限常量 _EMPTY_ARGS_RETRY_MAX=3
"""

import sys
from pathlib import Path

# 项目根目录加入 sys.path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.llm.tool_engine import (
    ToolExecutionEngine,
    _EMPTY_ARGS_RETRY_MAX,
)


# ==================== 测试脚手架 ====================


class _FakeTool:
    """最小工具桩：只提供 parameters schema（required 容忍 None/缺失）"""

    def __init__(self, required):
        req = required or []
        self.parameters = {
            "type": "object",
            "properties": {r: {"type": "string"} for r in req},
            "required": required,
        }


class _FakeRegistry:
    """最小注册表桩：get(name) 返回工具或 None"""

    def __init__(self, mapping: dict):
        self._mapping = mapping

    def get(self, name):
        return self._mapping.get(name)


class _FakeCall:
    """对象式 tool_call（有 name/arguments 属性，客户端解析产物）"""

    def __init__(self, name: str, arguments: dict | str):
        self.name = name
        self.arguments = arguments


def _make_engine(registry) -> ToolExecutionEngine:
    """绕过 __init__（避免重型依赖），仅注入 tools 注册表"""
    eng = ToolExecutionEngine.__new__(ToolExecutionEngine)
    eng.tools = registry
    return eng


# 模拟真实工具 schema：window required=[]（nest.py 实况），
# bash/report 有必填参数
_REGISTRY = _FakeRegistry(
    {
        "window": _FakeTool([]),
        "bash": _FakeTool(["command"]),
        "report": _FakeTool(["summary"]),
        "read": _FakeTool(["filePath"]),
        "grep": _FakeTool(["pattern"]),
    }
)


# ==================== _tool_required_fields ====================


def test_window_has_no_required():
    """#3279 核心：window 工具无必填参数（query 可选）"""
    eng = _make_engine(_REGISTRY)
    assert eng._tool_required_fields("window") == []
    print("✅ window 无必填参数（query 可选，空参数合法）")


def test_tools_with_required():
    """有必填参数的工具返回字段清单"""
    eng = _make_engine(_REGISTRY)
    assert eng._tool_required_fields("bash") == ["command"]
    assert eng._tool_required_fields("read") == ["filePath"]
    assert eng._tool_required_fields("report") == ["summary"]
    print("✅ 有必填参数的工具返回字段清单")


def test_unknown_or_broken_registry():
    """未知工具/无注册表/异常 schema 均返回 []（按无必填放行，由工具自身报错）"""
    eng = _make_engine(_REGISTRY)
    assert eng._tool_required_fields("nonexistent_tool") == []
    # 无注册表
    eng_none = _make_engine(None)
    assert eng_none._tool_required_fields("bash") == []
    # schema required 缺失/为 None/非列表
    eng2 = _make_engine(_FakeRegistry({"broken": _FakeTool(None)}))
    assert eng2._tool_required_fields("broken") == []
    print("✅ 未知/异常 schema 返回空表（放行由工具自身校验报错）")


# ==================== _empty_args_required_map ====================


def test_all_optional_empty_args_is_legal():
    """#3279 死循环场景：window{} 空参数 → 合法（返回空 dict，放行执行）"""
    eng = _make_engine(_REGISTRY)
    calls = [_FakeCall("window", {})]
    assert eng._empty_args_required_map(calls) == {}
    # arguments 为空字符串（流截断常见形态）同样按空参数处理
    assert eng._empty_args_required_map([_FakeCall("window", "")]) == {}
    print("✅ window{} 空参数是合法调用（不再被驳回，#3279 根因修复）")


def test_required_tool_empty_args_is_invalid():
    """必填工具空参数 → 无效响应（返回必填字段映射，触发重试/熔断）"""
    eng = _make_engine(_REGISTRY)
    calls = [_FakeCall("bash", {})]
    assert eng._empty_args_required_map(calls) == {"bash": ["command"]}
    print("✅ bash 空参数判无效（缺必填 command）")


def test_mixed_calls_only_required_counted():
    """混合调用（无必填+有必填）空参数：只统计有必填的工具"""
    eng = _make_engine(_REGISTRY)
    calls = [
        _FakeCall("window", {}),
        _FakeCall("read", {}),
    ]
    assert eng._empty_args_required_map(calls) == {"read": ["filePath"]}
    print("✅ 混合调用只统计有必填参数的工具")


def test_dict_style_tool_call():
    """dict 式 tool_call（function.name/arguments）同样正确解析"""
    eng = _make_engine(_REGISTRY)
    calls = [
        {
            "function": {
                "name": "window",
                "arguments": "{}",
            }
        },
        {
            "function": {
                "name": "grep",
                "arguments": "{}",
            }
        },
    ]
    result = eng._empty_args_required_map(calls)
    assert result == {"grep": ["pattern"]}
    print("✅ dict 式 tool_call 正确解析")


def test_non_empty_args_not_relevant():
    """非空参数调用不进入本判定（本方法只对空参数调用有意义，验证幂等安全）"""
    eng = _make_engine(_REGISTRY)
    # 有必填工具但参数非空：方法本身不判定参数是否为空（由调用方先判定
    # _all_empty_args），此处验证方法对任意输入只做必填字段收集
    calls = [_FakeCall("bash", {"command": "ls"})]
    # 即使参数非空，必填字段收集仍返回该工具（调用方不会走到这个分支）
    assert eng._empty_args_required_map(calls) == {"bash": ["command"]}
    print("✅ 方法语义单一：只收集必填字段，参数空否由调用方前置判定")


# ==================== 熔断常量 ====================


def test_breaker_threshold():
    """熔断上限常量：连续 pop+hint 重试最多 3 轮，之后放行执行"""
    assert _EMPTY_ARGS_RETRY_MAX == 3
    print("✅ _EMPTY_ARGS_RETRY_MAX == 3")


def test_scenario_3279_no_retry_loop():
    """#3279 场景回归：连续 window{} 调用永不产生重试判定（放行执行）

    修复前：window{} → pop+hint 重试 → 模型再调 window{} → 无限循环
    修复后：window{} 判定为合法空参数调用 → _empty_args_required_map
    返回 {} → 放行正常执行（列出全部窗口），死循环不存在
    """
    eng = _make_engine(_REGISTRY)
    for _ in range(20):
        calls = [_FakeCall("window", {})]
        # 判定链：参数全空 → 收集必填工具 → 空 → 合法放行
        required_map = eng._empty_args_required_map(calls)
        assert required_map == {}  # 永远判合法，绝无"重试"分支
    print("✅ #3279 场景回归：连续20轮 window{} 全部判合法放行，死循环根除")


if __name__ == "__main__":
    test_window_has_no_required()
    test_tools_with_required()
    test_unknown_or_broken_registry()
    test_all_optional_empty_args_is_legal()
    test_required_tool_empty_args_is_invalid()
    test_mixed_calls_only_required_counted()
    test_dict_style_tool_call()
    test_non_empty_args_not_relevant()
    test_breaker_threshold()
    test_scenario_3279_no_retry_loop()
    print("\n🎉 全部测试通过：空参数检测合法性判定 + 熔断语义已锁死")
