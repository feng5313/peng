#!/usr/bin/env python3
"""事务#4389：task tree/trees 费用前 provider 图标的单元测试

覆盖：
1. _fast_context_meta：返回 cost_breakdown（缺失/None/非法 JSON 的回退）
2. _get_cost_provider_icon：
   - breakdown 多 provider 时取费用最高者
   - 无 breakdown 时回退 task.provider
   - provider 未配置图标 → 🤖
   - provider 不存在 / 无 provider / load_config 异常 → 🤖 或空串
3. build_tree_text_from_batch / _build_tree_text：费用前缀图标渲染
"""

import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.task.database import (
    _fast_context_meta,
    _get_cost_provider_icon,
)

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _ctx(cost: float = 1.5, breakdown: dict | None = None, **extra) -> str:
    d = {"_total_cost": cost, "_prompt_tokens": 5000}
    if breakdown is not None:
        d["_cost_breakdown"] = breakdown
    d.update(extra)
    return json.dumps(d)


# ==================== 1. _fast_context_meta ====================


class TestFastContextMeta:
    def test_breakdown_returned(self):
        bd = {"a": {"cost": 1.0}}
        assert _fast_context_meta(_ctx(breakdown=bd))["cost_breakdown"] == bd

    def test_breakdown_missing_defaults_empty(self):
        assert _fast_context_meta(_ctx())["cost_breakdown"] == {}

    def test_breakdown_none_defaults_empty(self):
        assert _fast_context_meta(_ctx(breakdown=None))["cost_breakdown"] == {}

    def test_invalid_json_returns_empty(self):
        assert _fast_context_meta("not json") == {}

    def test_empty_returns_empty(self):
        assert _fast_context_meta("") == {}
        assert _fast_context_meta(None) == {}

    def test_existing_fields_preserved(self):
        m = _fast_context_meta(
            _ctx(cost=2.0, _total_tokens_consumed=100, _total_output_tokens=20)
        )
        assert m["total_cost"] == 2.0
        assert m["prompt_tokens"] == 5000
        assert m["total_tokens_consumed"] == 100
        assert m["total_output"] == 20


# ==================== 2. _get_cost_provider_icon ====================


class _FakeLLM:
    def __init__(self, icons: dict[str, str]):
        self.icons = icons

    def get_icon(self, provider: str):
        return self.icons.get(provider)


class _FakeConfig:
    def __init__(self, icons: dict[str, str]):
        self.llm = _FakeLLM(icons)


def _patched(icons: dict[str, str]):
    return patch(
        "peng.config.loader.load_config", return_value=_FakeConfig(icons)
    )


class TestCostProviderIcon:
    def test_highest_cost_provider_wins(self):
        meta = _fast_context_meta(
            _ctx(
                breakdown={
                    "deepseek": {"cost": 0.5},
                    "gemini": {"cost": 3.0},
                    "kimi": {"cost": 1.0},
                }
            )
        )
        with _patched({"gemini": "🍀", "deepseek": "🐳", "kimi": "🐰"}) as _:
            assert _get_cost_provider_icon({}, meta) == "🍀"

    def test_fallback_to_task_provider(self):
        meta = _fast_context_meta(_ctx())
        with _patched({"deepseek": "🐳"}) as _:
            assert _get_cost_provider_icon({"provider": "deepseek"}, meta) == "🐳"

    def test_provider_without_icon_gets_robot(self):
        meta = _fast_context_meta(_ctx(breakdown={"x": {"cost": 1.0}}))
        with _patched({}) as _:  # provider 存在但 icon 为 None/空
            assert _get_cost_provider_icon({}, meta) == "🤖"

    def test_unknown_provider_gets_robot(self):
        meta = _fast_context_meta(_ctx(breakdown={"ghost": {"cost": 1.0}}))
        with _patched({"deepseek": "🐳"}) as _:
            assert _get_cost_provider_icon({}, meta) == "🤖"

    def test_no_provider_no_breakdown_returns_empty(self):
        # 无任何 provider 信息 → 不显示图标（空串），而非伪造 🤖
        meta = _fast_context_meta(_ctx())
        with _patched({"deepseek": "🐳"}) as _:
            assert _get_cost_provider_icon({}, meta) == ""

    def test_config_error_returns_robot(self):
        meta = _fast_context_meta(_ctx(breakdown={"deepseek": {"cost": 1.0}}))
        with patch(
            "peng.config.loader.load_config", side_effect=RuntimeError("boom")
        ) as _:
            assert _get_cost_provider_icon({}, meta) == "🤖"

    def test_malformed_breakdown_cost_falls_back(self):
        # breakdown 值不是 dict（脏数据），max 应抛错后回退 task.provider
        meta = {"cost_breakdown": {"bad": "oops"}}
        with _patched({"deepseek": "🐳"}) as _:
            assert (
                _get_cost_provider_icon({"provider": "deepseek"}, meta) == "🐳"
            )


# ==================== 3. 树文本渲染 ====================


class _FakeDB:
    """最小桩：只提供 _build_tree_text_from_map 所需的 self（无状态方法）"""

    _build_tree_text_from_map = None  # 由测试绑定

    def __init__(self):
        from peng.task.database import TaskDatabase

        self._impl = TaskDatabase.__new__(TaskDatabase)

    def render(self, nodes, highlight=True):
        from peng.common.colors import ANSI_COLORS

        task_map = {n["id"]: n for n in nodes}
        children_map: dict[int, list] = {}
        for n in nodes:
            p = n.get("parent_task_id")
            if p:
                children_map.setdefault(p, []).append(n)
        lines: list[str] = []
        self._impl._build_tree_text_from_map(
            nodes[0]["id"], 0, True, 80, lines, ANSI_COLORS if highlight else {}, task_map, children_map
        )
        return "\n".join(lines)


class TestTreeTextIcon:
    def test_icon_rendered_before_cost(self):
        db = _FakeDB()
        nodes = [
            {
                "id": 1,
                "parent_task_id": None,
                "message_id": 10,
                "status": "completed",
                "content": "root",
                "provider": "deepseek",
                "context": _ctx(cost=1.23, breakdown={"deepseek": {"cost": 1.23}}),
            },
            {
                "id": 2,
                "parent_task_id": 1,
                "status": "completed",
                "content": "child",
                "provider": "gemini",
                "context": _ctx(cost=0.5, breakdown={"gemini": {"cost": 0.5}}),
            },
        ]
        with _patched({"deepseek": "🐳", "gemini": "🍀"}) as _:
            text = _ANSI.sub("", db.render(nodes, highlight=False))
        assert "[🐳费用1.23元]" in text
        assert "[🍀费用0.50元]" in text
        assert text.index("子事务#2") > text.index("根事务#1")

    def test_no_cost_no_icon(self):
        db = _FakeDB()
        nodes = [
            {
                "id": 1,
                "parent_task_id": None,
                "message_id": 10,
                "status": "pending",
                "content": "root",
                "provider": "deepseek",
                "context": _ctx(cost=0.0),
            }
        ]
        with _patched({"deepseek": "🐳"}) as _:
            text = _ANSI.sub("", db.render(nodes, highlight=False))
        assert "费用" not in text
        assert "🐳" not in text
