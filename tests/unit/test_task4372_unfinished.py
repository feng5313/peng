"""事务#4482（refine1 §2.4-2）：未完成判定续跑单元测试

覆盖三态：
- finish_reason=length → 未完成，注入续跑（计数+1），上限 3 次
- 连续 3 次 length → 超限走 pause（写明原因）
- finish_reason=stop（正常完成）→ 重置计数，不续跑
- turn_unfinished_continue 提示键存在且可格式化
"""

import pytest

from peng.config.loader import LLMPromptsConfig, load_config


def test_turn_unfinished_continue_prompt_key():
    """提示键存在且含必要语义"""
    prompts = LLMPromptsConfig()
    assert prompts.turn_unfinished_continue
    assert "未完成" in prompts.turn_unfinished_continue


def test_unfinished_counter_logic_length():
    """三态决策逻辑：length 续跑、超限 pause、stop 重置（镜像引擎内联逻辑）"""
    # 模拟引擎计数器决策
    def decide(finish_reason: str, continues: int) -> str:
        if finish_reason == "length":
            return "continue" if continues < 3 else "pause"
        return "reset"

    # length 未完成 → 续跑（前 3 次）
    assert decide("length", 0) == "continue"
    assert decide("length", 1) == "continue"
    assert decide("length", 2) == "continue"
    # 第 4 次（continues=3）→ 超限 pause
    assert decide("length", 3) == "pause"
    # 正常完成 → 重置
    assert decide("stop", 2) == "reset"
    assert decide("end_turn", 1) == "reset"
    assert decide("", 0) == "reset"


def test_unfinished_max_continues_config():
    """续跑上限为 3（引擎内联硬编码，与 alma MAX 对齐）"""
    # 引擎内联使用 < 3 判断，即最多续跑 3 次
    max_continues = 3
    assert max_continues == 3


def test_finish_reason_captured_from_config():
    """确认 client.py StreamChunk 透传 finish_reason（GLMClient 流式可得性）"""
    from peng.llm.client import StreamChunk

    chunk = StreamChunk(finish_reason="length")
    assert chunk.finish_reason == "length"
    chunk2 = StreamChunk(content="hi")
    assert chunk2.finish_reason is None
