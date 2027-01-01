"""事务#4481 §2.6：system_prompt 交互行为规范 golden 式快照测试。

锁定 prompts.jsonp system_prompt 渲染文本中的 6 条行为规范关键短语，
防止后续改动漂移（参照 alma turn-prompt golden 测试思路）。
"""

from __future__ import annotations

from pathlib import Path

from peng.common import jsonp as json

_PROMPTS_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "prompts.jsonp"
)


def _load_system_prompt() -> str:
    with open(_PROMPTS_PATH, encoding="utf-8") as f:
        prompts_config = json.load(f)
    prompts_dict = prompts_config.get("prompts", prompts_config)
    return prompts_dict["system_prompt"]["content"]


# 6 条行为规范的关键短语（golden 快照锚点）
_BEHAVIOR_PHRASES = (
    "先用一句话说明要做什么",
    "禁止纯文本承诺后停止",
    "主动简要汇报，不等用户追问",
    "验收按任务原文标准，不按自己的复述",
    "一有当前最佳答案就先写盘",
    "一种方法失败两次就换思路、换工具",
)


def test_system_prompt_contains_behavior_rules() -> None:
    content = _load_system_prompt()
    assert "## 交互行为规范" in content
    for phrase in _BEHAVIOR_PHRASES:
        assert phrase in content, f"system_prompt 缺少行为规范短语: {phrase}"


def test_system_prompt_keeps_legacy_rules() -> None:
    """旧准则未被删除（golden 防漂移）。"""
    content = _load_system_prompt()
    for phrase in (
        "严禁追求快速掩盖表面问题",
        "保持工作目录整洁",
        "禁止根据代码片段打狗屎补丁",
        "必须充分利用compact工具",
    ):
        assert phrase in content, f"system_prompt 旧准则丢失: {phrase}"


def test_system_prompt_urgent_interrupt_note() -> None:
    """§2.5：感叹号紧急打断约定已显性化。"""
    content = _load_system_prompt()
    assert "感叹号开头" in content
    assert "按其指示调整" in content
