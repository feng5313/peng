#!/usr/bin/env python3
"""事务#4368（风主#17805）：history 总迭代次数 < 阈值时 compact 不限制远迭代的 id

需求原文：修改 compact 工具——如果 history 总迭代次数小于 16（config/peng.json 可配），
compact 工具调用不限制远迭代的 id。

实现要点：
- 配置：LLMConfig.compact_free_window_iterations（默认16，peng.json llm 段可配；非法回退16；<0钳制0）
- 计数：MessageHistory._total_iterations（mark_iteration_start 每轮+1，不截断；随 to_context/
  from_str 持久化，resume 后不丢；reset_messages_keep_stats/Agent.reset 清零；clear 不清零
  ——from_api_format 恢复路径先 clear 再重建）
- 判定：_compact_window_unlimited()=总迭代数 < 阈值；为真时 get_compact_window(unlimited=True)
  起点钳制到0（覆盖全部历史迭代），终点（当前迭代）边界不变
- 应用点：compact_by_id / compact_by_ts / _compact_force_candidates（候选表"窗口外"同步放宽）

覆盖：
- 配置读取：默认16 / peng.json 透传 / 非法回退 / <0 钳制
- 计数：mark 累加、不截断、持久化往返、重启清零、clear 不清零
- by_id：早期远迭代无需 force 可精简；达阈值后仍拦截；当前迭代终点不变；
  提示文案（拦截时不误导 force）
- by_ts：同 by_id
- 候选表：早期无"窗口外"候选（不误导 force）
- CompactTool 端到端：早期远迭代 id 经工具成功精简
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.config.loader import LLMConfig  # noqa: E402
from peng.llm.tool_engine import MessageHistory, ToolExecutionEngine  # noqa: E402
from peng.tools.compact import CompactTool  # noqa: E402

THRESHOLD = 16


def _cfg(monkeypatch, value):
    """钉配置 llm.compact_free_window_iterations=value（支持 SimpleNamespace 简化配置）"""
    monkeypatch.setattr(
        "peng.llm.tool_engine.load_config",
        lambda: SimpleNamespace(llm=SimpleNamespace(compact_free_window_iterations=value)),
    )


def _batch(h: MessageHistory, call_id: str, compact_id: str) -> None:
    """追加一个完整工具迭代批次：mark + assistant(tool_call) + tool结果(带id提示)"""
    h.mark_iteration_start()
    h.add_assistant(
        "",
        tool_calls=[
            {"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}}
        ],
    )
    h.add_tool_result(
        call_id,
        "read",
        f"大量输出{compact_id}\n 请用compact工具清理或精简，id {compact_id}，尽量节省上下文空间！",
        add_timestamp=False,
    )


def _history_with_n_batches(n: int) -> MessageHistory:
    """构造 n 批工具迭代 + 当前迭代（模型发起 compact），共 n+1 次 mark"""
    h = MessageHistory()
    h.add_user("任务")
    for i in range(n):
        _batch(h, f"b{i}", f"{1000 + i}")
    h.mark_iteration_start()  # 当前迭代
    h.add_assistant(
        "",
        tool_calls=[
            {"id": "c9", "type": "function", "function": {"name": "compact", "arguments": "{}"}}
        ],
    )
    return h


# ==================== 配置层 ====================


def test_config_default_and_peng_json():
    """LLMConfig 默认16；peng.json llm 段显式配置透传"""
    assert LLMConfig().compact_free_window_iterations == 16
    cfg = LLMConfig(**{"compact_free_window_iterations": 12})
    assert cfg.compact_free_window_iterations == 12


def test_free_window_iterations_config_read(monkeypatch):
    """_compact_free_window_iterations：peng.json透传/默认16；非法回退16；<0钳制0"""
    _cfg(monkeypatch, 5)
    assert MessageHistory()._compact_free_window_iterations() == 5
    _cfg(monkeypatch, "abc")
    assert MessageHistory()._compact_free_window_iterations() == 16
    _cfg(monkeypatch, -3)
    assert MessageHistory()._compact_free_window_iterations() == 0
    _cfg(monkeypatch, None)
    assert MessageHistory()._compact_free_window_iterations() == 16


def test_unlimited_judgement(monkeypatch):
    """_compact_window_unlimited：总迭代数 < 阈值为真，≥ 阈值为假；阈值0=关闭"""
    _cfg(monkeypatch, 16)
    h = MessageHistory()
    assert h._total_iterations == 0
    assert h._compact_window_unlimited() is True  # 0 < 16
    for _ in range(15):
        h.mark_iteration_start()
    assert h._total_iterations == 15
    assert h._compact_window_unlimited() is True  # 15 < 16
    h.mark_iteration_start()
    assert h._total_iterations == 16
    assert h._compact_window_unlimited() is False  # 16 >= 16 → 窗口限制生效
    _cfg(monkeypatch, 0)
    assert MessageHistory()._compact_window_unlimited() is False  # 阈值0=等价关闭


# ==================== 计数与持久化 ====================


def test_total_iterations_count_not_truncated():
    """_total_iterations 不随 _iteration_marks 截断（marks只留8条，计数持续累加）"""
    h = MessageHistory()
    for _ in range(20):
        h.mark_iteration_start()
    assert len(h._iteration_marks) == 8
    assert h._total_iterations == 20


def test_total_iterations_persist_roundtrip(monkeypatch):
    """to_context/from_str 往返保留累计迭代数（resume 后判定不丢）"""
    _cfg(monkeypatch, 16)
    h = _history_with_n_batches(3)
    assert h._total_iterations == 4
    ctx = h.to_context()
    assert ctx["_total_iterations"] == 4
    h2 = MessageHistory()
    assert h2.from_str(__import__("json").dumps(ctx, ensure_ascii=False))
    assert h2._total_iterations == 4
    assert h2._compact_window_unlimited() is True


def test_total_iterations_restore_legacy_context(monkeypatch):
    """旧 context（无 _total_iterations 字段）→ 0，不限制远迭代（与原"恢复历史窗口起点钳制"语义一致）"""
    h = MessageHistory()
    assert h.from_str(__import__("json").dumps({"messages": []}))
    assert h._total_iterations == 0


def test_total_iterations_reset_on_restart_keep_stats():
    """reset_messages_keep_stats（keep_context=False 重启）清零；clear 不清零（恢复路径依赖）"""
    h = _history_with_n_batches(2)
    assert h._total_iterations == 3
    h.clear()
    assert h._total_iterations == 3  # from_api_format 恢复路径先 clear，不可清零
    ctx = h.reset_messages_keep_stats()
    assert h._total_iterations == 0
    assert ctx["_total_iterations"] == 0


def test_agent_reset_clears_total_iterations(monkeypatch):
    """Agent.reset（全新开始）归零累计迭代数"""
    from peng.llm.agent import PengAgent

    agent = PengAgent.__new__(PengAgent)
    agent.history = _history_with_n_batches(2)
    agent._state = None
    agent.reset()
    assert agent.history._total_iterations == 0


# ==================== get_compact_window(unlimited=True) ====================


def test_get_compact_window_unlimited(monkeypatch):
    """unlimited=True：起点钳制到0覆盖全部历史，终点（当前迭代）不变；无工具结果仍 None"""
    h = _history_with_n_batches(3)
    normal = h.get_compact_window(1)
    assert normal is not None and normal[0] > 0  # N=1 仅最近一批
    unlim = h.get_compact_window(1, unlimited=True)
    assert unlim == (0, normal[1])  # 起点放开到历史开头，终点一致（当前迭代排除）
    # 终点之后（当前迭代）的消息不在窗口内
    assert h._iteration_marks[-1] == unlim[1]
    # 无工具结果 → None
    h2 = MessageHistory()
    h2.add_user("任务")
    h2.mark_iteration_start()
    assert h2.get_compact_window(unlimited=True) is None


# ==================== compact_by_id：早期不限制远迭代 ====================


def test_by_id_early_far_iteration_allowed_without_force(monkeypatch):
    """总迭代数 < 16：N=1 窗口下隔多批的远迭代 id 无需 force 即可精简"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _history_with_n_batches(4)  # 5 次 mark < 16
    ok, msg = h.compact_by_id("1000", "摘要")  # 第1批，N=1 时远在窗口外
    assert ok is True, msg
    assert msg.startswith("已精简：id 1000 对应的工具返回结果，从")
    assert "force" not in msg  # 非 force 路径，成功消息不带 force 说明
    assert h._messages[2]["content"] == "摘要"


def _mature(h: MessageHistory) -> MessageHistory:
    """把历史标记为"成熟"（总迭代数达阈值），用于复现窗口拦截

    直接置 _total_iterations=阈值，而非追加空转 mark：空转 mark 会把含工具批次的
    mark 挤出 _iteration_marks（只留8条），触发既有"起点钳制到marks[0]"逻辑，
    得到"无可精简窗口"而非"窗口拦截"，偏离本用例意图。
    """
    h._total_iterations = THRESHOLD
    assert h._compact_window_unlimited() is False
    return h


def test_by_id_mature_history_still_blocked(monkeypatch):
    """总迭代数 ≥ 16：窗口限制照常生效，远迭代 id 被拦截并提示可用 force"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _mature(_history_with_n_batches(4))
    ok, msg = h.compact_by_id("1000", "摘要")
    assert ok is False
    assert "不在最近1次迭代精简窗口内" in msg
    assert "force=true" in msg
    assert h._messages[2]["content"] != "摘要"


def test_by_id_early_still_excludes_current_iteration(monkeypatch):
    """早期放宽不放开终点：当前迭代（mark之后）的工具结果模型尚未见过，仍不可精简"""
    _cfg(monkeypatch, 16)
    h = _history_with_n_batches(2)
    h.add_tool_result(
        "c-cur",
        "bash",
        "当前迭代输出\n 请用compact工具清理或精简，id 1500，尽量节省上下文空间！",
        add_timestamp=False,
    )
    ok, msg = h.compact_by_id("1500", "摘要")
    assert ok is False
    assert "不在最近" in msg and "精简窗口内" in msg
    assert "force=true" not in msg  # 当前迭代 force 也无能为力，不给误导提示


def test_by_id_early_hint_text_no_misleading_force(monkeypatch):
    """早期放宽后，"未找到"等错误消息不得误导模型对无需 force 的目标使用 force"""
    _cfg(monkeypatch, 16)
    h = _history_with_n_batches(2)
    ok, msg = h.compact_by_id("9999", "摘要")
    assert ok is False and "未找到" in msg


# ==================== compact_by_ts：早期不限制远迭代 ====================


def test_by_ts_early_far_iteration_allowed(monkeypatch):
    """总迭代数 < 16：按 ts 精简远迭代 user 消息无需 force"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = MessageHistory()
    h.add_user("远古用户消息")  # idx0，首mark之前（任何窗口之外）
    _batch(h, "b0", "1000")
    _batch(h, "b1", "1001")
    h.mark_iteration_start()
    ts = h._messages[0]["content"][1:20]  # "[YYYY-MM-DD HH:MM:SS]"
    ok, msg = h.compact_by_ts(ts, "user", "摘要")
    assert ok is True, msg
    assert "force" not in msg
    assert h._messages[0]["content"].endswith("摘要")


def test_by_ts_mature_history_still_blocked(monkeypatch):
    """总迭代数 ≥ 16：按 ts 精简远迭代 user 消息仍被窗口拦截"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = MessageHistory()
    h.add_user("远古用户消息")
    _batch(h, "b0", "1000")
    _batch(h, "b1", "1001")
    h.mark_iteration_start()
    _mature(h)
    ts = h._messages[0]["content"][1:20]
    ok, msg = h.compact_by_ts(ts, "user", "摘要")
    assert ok is False
    assert "不在最近1次迭代精简窗口内" in msg


# ==================== 候选表：早期无"窗口外"候选 ====================


def _make_engine_for_candidates(monkeypatch, threshold: int = 1) -> ToolExecutionEngine:
    eng = object.__new__(ToolExecutionEngine)
    eng.llm = SimpleNamespace(
        provider="test",
        provider_config={"compact_hint_threshold": threshold},  # _batch 结果很短，阈值取1
        config=SimpleNamespace(compact_hint_threshold=threshold),
        thinking_type=None,
    )
    return eng


def test_force_candidates_empty_when_unlimited(monkeypatch):
    """早期（总迭代数<16）：无"窗口外"候选，不误导模型对无需 force 的结果使用 force"""
    _cfg(monkeypatch, 16)
    eng = _make_engine_for_candidates(monkeypatch)
    h = _history_with_n_batches(4)
    table, has_targets = eng._compact_force_candidates(h)
    assert has_targets is False
    assert "候选" in table


def test_force_candidates_present_when_mature(monkeypatch):
    """成熟历史（总迭代数≥16）：窗口外候选照常列出"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    eng = _make_engine_for_candidates(monkeypatch)
    h = _mature(_history_with_n_batches(4))
    table, has_targets = eng._compact_force_candidates(h)
    assert has_targets is True
    assert "id 1000" in table


# ==================== CompactTool 端到端 ====================


def test_compact_tool_early_far_id_success(monkeypatch):
    """CompactTool 端到端：早期远迭代 id 经工具直接成功精简，无需 force"""
    _cfg(monkeypatch, 16)
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    tool = CompactTool()
    h = _history_with_n_batches(4)
    tool.set_context(history=h, task_id=4368)
    r = asyncio.run(tool.execute(id="1000", replace="摘要"))
    assert r.startswith("已精简：id 1000"), r
    assert h._messages[2]["content"] == "摘要"


def test_compact_tool_description_mentions_4368():
    """工具描述（模型可见）说明早期不限制远迭代，避免模型误加 force"""
    tool = CompactTool()
    assert "16" in tool.description
    assert "不限制远迭代" in tool.description
    assert "无需force" in tool.parameters["properties"]["force"]["description"]
