"""事务#4481 §2.3：小模型调用思考档位解析单测。"""

from __future__ import annotations

from peng.config.loader import LLMConfig
from peng.llm.client import resolve_small_model_thinking


def _cfg(val: str = "auto") -> LLMConfig:
    return LLMConfig(small_model_thinking=val)


def test_no_task_returns_none() -> None:
    assert resolve_small_model_thinking(None, _cfg()) is None
    assert resolve_small_model_thinking({}, _cfg()) is None


def test_no_prompt_template_returns_none() -> None:
    assert resolve_small_model_thinking({"prompt": ""}, _cfg()) is None


def test_auto_uses_template_thinking_field() -> None:
    """auto：assistant_prompt/task_manager_prompt 模板已配 thinking=disabled。"""
    for name in ("assistant_prompt", "task_manager_prompt"):
        assert resolve_small_model_thinking({"prompt": name}, _cfg("auto")) == "disabled"


def test_explicit_config_overrides_template() -> None:
    assert resolve_small_model_thinking({"prompt": "assistant_prompt"}, _cfg("enabled")) == "enabled"
    assert resolve_small_model_thinking({"prompt": "assistant_prompt"}, _cfg("low")) == "low"


def test_invalid_config_value_returns_none() -> None:
    assert resolve_small_model_thinking({"prompt": "assistant_prompt"}, _cfg("bogus")) is None


def test_template_without_thinking_field_returns_none() -> None:
    """task_prompt 模板无 thinking 字段 → None（默认不改）。"""
    assert resolve_small_model_thinking({"prompt": "task_prompt"}, _cfg("auto")) is None


def test_unknown_template_returns_none() -> None:
    assert resolve_small_model_thinking({"prompt": "no_such_template"}, _cfg("auto")) is None
