#!/usr/bin/env python3
"""事务#3653：消息时间戳 + compact 按 ts+part 精简任意内容 + 精简提醒（一次性）

需求：
1. 为每个 history 迭代的 user 添加时间戳；compact 提供以时间戳和部位精简替换指定内容：
   不加 force 只针对 N 个迭代以内，加 force 无限制
2. 上下文达 llm.compact_threshold 的 compact_hint_high_ratio（默认 80%）时提醒**一次**大模型可用 compact force 精简历史
   （提醒文案标记"【上下文精简提醒】"，事务#3727 改名自"【上下文80%提醒】"，历史检测兼容旧标记）
3. 事故修正（#3657/#3659）：assistant 消息**不带**任何可见时间戳/标记——模型会模仿自身
   轮次上的时间戳头部（回显、幻觉时间戳、残缺 "[2026-12-2"），进而陷入
   "I am repeating myself; let me stop thinking and give a direct answer now." 复读循环。
   assistant 的输出/思考改用"锚点 ts"寻址：该轮之后最近一条带时间戳消息（工具结果/user）的
   ts + part=thinking/output。入历史前剥离模型回显的头部链，恢复历史时清洗旧版本头部。

覆盖：
- add_user 时间戳（合并/多模态/恢复）；add_assistant 与 add_thinking 不含任何可见头部
- 回显头部剥离；旧持久化上下文恢复清洗（content/reasoning 头部全剥）
- get_compact_window 按"迭代批次"计数（并行工具调用一批多条 tool 消息仍算一个迭代）
- compact_by_ts：user/tool 按可见 ts，thinking/output 按锚点 ts；窗口/force；替换语义
- CompactTool：id 与 ts 二选一路由；check_progress_and_compact 精简提醒（一次性）
- 事务#3679（风主#17302）：提醒要求 ①checklist 详细记录重要决策依据与结论 ②compact(clear_thinking=true)
  清空全部历史思考（reasoning_content 置空串）；提醒后 compact_hint_nag_iterations 轮未调用 → 循环催促
  直到调用为止；带 clear_thinking 的 compact 执行后精简上下文估算低于 low 比例 → 清除"已提醒"标记
  （替换原"按上下文比例回落清除"的逻辑）；provider 不回传思考 → 提醒注明可跳过且不催促
- 事务#3729（风主#17345/#17348/#17349）：force 精简窗口外旧内容此前从未执行——提醒附引擎生成的窗口外候选表
  （_compact_force_candidates，与 compact_by_id 的 id 解析/窗口语义一致）、独立待办按 nag 轮催促、
  force 精简成功（"已精简："）后结束待办并附状态；强制顺序①checklist→②force→③clear_thinking
  （②未完成时引擎拒绝执行③）；compact 底层工具描述不改动
"""

import asyncio
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.llm.tool_engine import MessageHistory, ToolExecutionEngine  # noqa: E402
from peng.tools.compact import CompactTool  # noqa: E402

_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\](?: |$)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
D = "2026-12-22"


def _tc(call_id: str, name: str = "read") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _pin_window(monkeypatch, n: int):
    """钉死 compact 迭代窗口=N 且关闭事务#4368的"早期不限制远迭代"放宽

    窗口拒绝类用例构造的历史只有几轮迭代，总迭代数 < compact_free_window_iterations
    （默认16）时引擎本就不限制远迭代（无需 force），无法复现"窗口拦截"。本辅助把
    _compact_window_unlimited 钉为 False，等价于"总迭代数已达阈值的成熟历史"。
    """
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: n)
    monkeypatch.setattr(MessageHistory, "_compact_window_unlimited", lambda self: False)


def _tcj(call_id: str, name: str, args_json: str) -> dict:
    """带指定 arguments JSON 的 tool_call"""
    tc = _tc(call_id, name)
    tc["function"]["arguments"] = args_json
    return tc


# ==================== 时间戳（仅 user/tool）与 assistant 无可见头部 ====================


def test_add_user_timestamp_merge_and_restore():
    """add_user 新消息前置 "[ts] "；同迭代合并部分不另加戳；多模态写首个 text part；恢复不加戳"""
    h = MessageHistory()
    h.add_user("任务A")
    m = _TS_RE.match(h._messages[0]["content"])
    assert m and h._messages[0]["content"] == f"[{m.group(1)}] 任务A"
    h.add_user("补充B")  # 同迭代合并：整条以首段时间戳为寻址单位
    assert h._messages[0]["content"] == f"[{m.group(1)}] 任务A\n补充B"
    h.mark_iteration_start()
    h.add_user("")  # 空内容不加戳
    assert h._messages[1] == {"role": "user", "content": ""}
    parts = [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
    ]
    h.add_user(parts)  # 多模态列表：不合并、独立成消息
    assert re.match(_TS_RE, parts[0]["text"]) and parts[0]["text"].endswith("看图")
    parts_no_text = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,BB"}}]
    h.add_user(parts_no_text)
    assert re.match(
        r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]$", h._messages[-1]["content"][0]["text"]
    )
    # 恢复（from_api_format → add_user(add_timestamp=False)）：不二次加戳
    restored = MessageHistory()
    restored.from_api_format(h.to_api_format(vision=True))
    assert restored._messages[0]["content"] == h._messages[0]["content"]
    assert restored._messages[-2]["content"][0]["text"] == parts[0]["text"]
    assert restored._messages[0]["content"].count("[20") == 1


def test_assistant_has_no_visible_timestamp_or_marker():
    """assistant 消息（content 与 reasoning_content）不带任何可见时间戳/标记（#3657/#3659）"""
    h = MessageHistory()
    h.add_assistant("正式回答", _reasoning="思考过程")
    assert h._messages[0]["content"] == "正式回答"
    assert h._messages[0]["reasoning_content"] == "思考过程"
    h.add_assistant("", tool_calls=[_tc("c1", "bash")])
    assert h._messages[1]["content"] == "" and "reasoning_content" not in h._messages[1]
    h.add_assistant("", tool_calls=[_tc("c2")], _reasoning="合并思考")
    assert h._messages[2]["reasoning_content"] == "合并思考"
    h.add_thinking("独立思考")
    assert h._messages[3]["reasoning_content"] == "独立思考"
    assert h._messages[3][MessageHistory._THINKING_ONLY] is True
    # 非 DeepSeek 截断：截断提示在最前
    h.add_thinking("\n".join(f"line{i}" for i in range(400)))
    assert h._messages[4]["reasoning_content"].startswith("[已截断前")


def test_echoed_headers_stripped_on_input():
    """模型回显的头部（含嵌套链/残缺/幻觉时间戳）：入历史前剥离（#3657/#3659）"""
    h = MessageHistory()
    h.add_thinking(
        f"[{D} 05:04:27] thinking: [{D} 05:04:26] thinking: [{D} 05:04:25] thinking: Confirmed:\n- item",
        is_deepseek=True,
    )
    assert h._messages[0]["reasoning_content"] == "Confirmed:\n- item"
    h.add_assistant(
        f"[{D} 05:04:28] output: [{D} 05:04:27] output: 回答",
        _reasoning=f"[{D} 05:04:28] thinking: 思考",
    )
    assert h._messages[1]["content"] == "回答"  # 无头部、无回显
    assert h._messages[1]["reasoning_content"] == "思考"
    # 残缺回显（流式截断的 "[2026-12-2"）：不属于完整头部，不动内容
    h.add_thinking("[2026-12-2")
    assert h._messages[2]["reasoning_content"] == "[2026-12-2"
    # 正常内容不受影响
    h.add_assistant("[系统提示] 普通回答")
    assert h._messages[3]["content"] == "[系统提示] 普通回答"
    # 回显剥离先于截断
    h.add_thinking(f"[{D} 05:04:30] thinking: " + "\n".join(f"l{i}" for i in range(400)))
    t = h._messages[4]["reasoning_content"]
    assert t.startswith("[已截断前") and "thinking:" not in t.split("\n")[1]


def test_restore_cleans_old_headers():
    """恢复事故期间持久化的上下文：content/reasoning 头部链（含嵌套）全部清洗为纯文本"""
    polluted = [
        {"role": "user", "content": f"[{D} 05:03:00] 任务"},
        {
            "role": "assistant",
            "content": f"[{D} 05:04:24] output: [{D} 05:04:23] output: 回答",
            "reasoning_content": (
                f"[{D} 05:04:24] thinking: [{D} 05:04:27] thinking: [{D} 05:04:26] thinking: Confirmed: x"
            ),
        },
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": f"[{D} 05:04:25] thinking: [{D} 05:04:24] thinking: ",
            "tool_calls": [_tc("c9")],
        },
    ]
    h = MessageHistory()
    h.from_api_format(polluted)
    # 无 tool_calls 的 reasoning+content 恢复时拆分为两条（thinking-only + assistant）
    assert h._messages[1]["reasoning_content"] == "Confirmed: x"
    assert h._messages[2]["content"] == "回答"
    assert h._messages[3].get("reasoning_content", "") == ""  # 纯回显剥空
    assert h._messages[3]["content"] == ""
    # 再序列化/恢复稳定（不叠加）
    h2 = MessageHistory()
    h2.from_api_format(h.to_api_format(thinking_type="thinking"))
    assert h2._messages[2]["content"] == h._messages[2]["content"]


def test_roundtrip_keeps_clean_format():
    """to_context → from_str 往返：user 时间戳保留不叠加；assistant 无头部"""
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考")
    ctx = h.to_context(thinking_type="thinking")
    h2 = MessageHistory()
    assert h2.from_str(__import__("json").dumps(ctx, ensure_ascii=False))
    assert h2.to_api_format(thinking_type="thinking") == h.to_api_format(thinking_type="thinking")
    restored_asst = [m for m in h2._messages if m.get("role") == "assistant"]
    assert all(m.get("content", "") in ("", "回答") for m in restored_asst)
    assert sum(bool(m.get("reasoning_content")) for m in restored_asst) == 1
    assert h2._messages[0]["content"] == h._messages[0]["content"]


# ==================== 窗口按迭代批次计数（修复并行工具调用窗口压缩） ====================


def test_compact_window_counts_iterations_not_tool_messages(monkeypatch):
    """N=2：两批各3条并行tool结果，窗口应覆盖两个迭代，而非仅最后2条tool消息所在迭代"""
    _pin_window(monkeypatch, 2)
    h = MessageHistory()
    h.add_user("任务")
    for batch in ("a", "b"):
        h.mark_iteration_start()
        h.add_assistant("", tool_calls=[_tc(f"{batch}{i}") for i in range(3)])
        for i in range(3):
            h.add_tool_result(f"{batch}{i}", "read", f"r-{batch}{i}", add_timestamp=False)
    h.mark_iteration_start()  # 当前迭代
    h.add_assistant("", tool_calls=[_tc("c9", "compact")])
    start, end = h.get_compact_window()
    assert start == 1 and h._messages[start].get("tool_calls")
    first_tool_idx = next(i for i, m in enumerate(h._messages) if m.get("role") == "tool")
    assert start <= first_tool_idx < end
    assert h.get_compact_window(1)[0] == h._iteration_marks[1]


# ==================== compact_by_ts：user/tool 按可见 ts，assistant 按锚点 ts ====================


def _make_ts_history(with_current_user: bool = False) -> MessageHistory:
    """三轮迭代（固定时间戳；user/tool 带 [ts]，assistant 不带）：
    迭代1: user 10:00:00 / assistant（思考+正文+tool_calls c1）/ tool 10:00:02
    迭代2: assistant（正文+tool_calls c2）/ tool 10:00:11 / user 10:00:12
    迭代3（当前）: assistant(compact tool_calls) [7: 当前迭代注入 user 10:00:21]
    """
    h = MessageHistory()
    h._messages = [
        {"role": "user", "content": f"[{D} 10:00:00] 任务描述（很长）"},
        {
            "role": "assistant",
            "content": "正式输出（很长）",
            "reasoning_content": "思考（很长）",
            "tool_calls": [_tc("c1", "bash")],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "bash",
            "content": f"[{D} 10:00:02] 大量输出\n 请用compact工具清理或精简，id 1234，尽量节省上下文空间！",
        },
        {"role": "assistant", "content": "第二轮输出", "tool_calls": [_tc("c2", "read")]},
        {
            "role": "tool",
            "tool_call_id": "c2",
            "name": "read",
            "content": f"[{D} 10:00:11] 文件内容",
        },
        {"role": "user", "content": f"[{D} 10:00:12] 系统提醒"},
        {"role": "assistant", "content": "", "tool_calls": [_tc("c3", "compact")]},
    ]
    h._iteration_marks = [0, 3, 6]
    if with_current_user:
        h._messages.append({"role": "user", "content": f"[{D} 10:00:21] 当前迭代注入"})
    return h


def test_compact_by_ts_user_and_tool(monkeypatch):
    """N=1（窗口=迭代2）：user/tool 按可见 ts 精简，替换保留原时间戳"""
    _pin_window(monkeypatch, 1)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"[{D} 10:00:11]", "tool", "内容已精简")  # 带方括号也可
    assert ok is True and h._messages[4]["content"] == f"[{D} 10:00:11] 内容已精简"
    assert msg.startswith(f"已精简：[{D} 10:00:11] tool消息（消息#4），从")
    ok, msg = h.compact_by_ts(f"{D} 10:00:12", "user", "提醒已精简")
    assert ok is True and h._messages[5]["content"] == f"[{D} 10:00:12] 提醒已精简"
    assert msg.startswith(f"已精简：[{D} 10:00:12] user消息（消息#5），从")
    # part 缺省：匹配 user/tool 正文
    ok, msg = h.compact_by_ts(f"{D} 10:00:11", None, "缺省部位")
    assert ok is True and h._messages[4]["content"] == f"[{D} 10:00:11] 缺省部位"
    assert "正文消息" in msg


def test_compact_by_ts_assistant_via_anchor(monkeypatch):
    """assistant 无可见时间戳：part=thinking/output 用该轮之后最近带时间戳消息的 ts（锚点）定位"""
    _pin_window(monkeypatch, 1)
    h = _make_ts_history()
    # 迭代2：锚点=其工具结果 10:00:11（user 10:00:12 也可锚定同一轮）
    ok, msg = h.compact_by_ts(f"{D} 10:00:11", "output", "第二轮已精简")
    assert ok is True and h._messages[3]["content"] == "第二轮已精简"
    assert msg.startswith(f"已精简：[{D} 10:00:11] output消息（消息#3），从5字符精简到6字符")
    ok, _ = h.compact_by_ts(f"{D} 10:00:12", "output", "经user锚点")
    assert ok is True and h._messages[3]["content"] == "经user锚点"
    # 迭代1（窗口外）：非 force 拒绝并提示 force；force 可精简 thinking
    ok, msg = h.compact_by_ts(f"{D} 10:00:02", "thinking", "思考已精简")
    assert ok is False
    assert "不在最近1次迭代精简窗口内" in msg and "force=true" in msg and "偏移2次迭代" in msg
    assert h._messages[1]["reasoning_content"] == "思考（很长）"
    ok, msg = h.compact_by_ts(f"{D} 10:00:02", "thinking", "思考已精简", force=True)
    assert ok is True and "force强制精简" in msg and "偏移2次迭代" in msg
    assert h._messages[1]["reasoning_content"] == "思考已精简"  # 纯文本
    assert h._messages[1]["content"] == "正式输出（很长）"  # 同消息 output 互不影响
    ok, _ = h.compact_by_ts(f"{D} 10:00:02", "output", "输出已精简", force=True)
    assert ok is True and h._messages[1]["content"] == "输出已精简"


def test_compact_by_ts_separate_thinking_and_no_thinking(monkeypatch):
    """分离存储的 thinking-only（紧邻 assistant 之前）经锚点 ts 定位；无思考轮 → 未找到"""
    _pin_window(monkeypatch, 1)
    h = MessageHistory()
    h._messages = [
        {"role": "assistant", "reasoning_content": "独立思考", MessageHistory._THINKING_ONLY: True},
        {"role": "assistant", "content": "第二轮输出", "tool_calls": [_tc("c2")]},
        {"role": "tool", "tool_call_id": "c2", "name": "read", "content": f"[{D} 10:00:11] 内容"},
        {"role": "assistant", "content": "无思考输出", "tool_calls": [_tc("c3")]},
        {"role": "tool", "tool_call_id": "c3", "name": "read", "content": f"[{D} 10:00:14] 内容"},
        {"role": "assistant", "content": "", "tool_calls": [_tc("c9", "compact")]},
    ]
    h._iteration_marks = [0, 5]
    ok, msg = h.compact_by_ts(f"{D} 10:00:11", "thinking", "思考已精简")
    assert ok is True, msg
    assert msg.startswith(f"已精简：[{D} 10:00:11] thinking消息（消息#0），从4字符精简到5字符")
    assert h._messages[0]["reasoning_content"] == "思考已精简"
    ok, msg = h.compact_by_ts(f"{D} 10:00:14", "thinking", "x")
    assert ok is False and "未找到" in msg and "不带时间戳" in msg
    # 多模态/长 user 也可按 ts 精简
    ok, _ = h.compact_by_ts(f"{D} 10:00:14", "output", "无思考轮输出已精简")
    assert ok is True and h._messages[3]["content"] == "无思考轮输出已精简"


def test_compact_by_ts_minute_precision_multiple_matches(monkeypatch):
    """分钟级 ts：匹配该分钟内任意秒，多个候选取最后一条并说明"""
    _pin_window(monkeypatch, 3)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"{D} 10:00:0", None, "x")  # 非法：秒须两位或缺省
    assert ok is False and "ts 格式" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00", "user", "用户消息已精简")
    assert ok is True, msg
    assert h._messages[5]["content"] == f"[{D} 10:00:12] 用户消息已精简"
    assert h._messages[0]["content"].endswith("任务描述（很长）")
    assert "同时间戳命中2条" in msg


def test_compact_by_ts_force_current_iteration_user(monkeypatch):
    """当前迭代注入的 user 消息（最后一次 mark 之后）：非 force 拒绝，force 可精简"""
    _pin_window(monkeypatch, 1)
    h = _make_ts_history(with_current_user=True)
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "x")
    assert ok is False and "不在最近1次迭代精简窗口内" in msg and "偏移0次迭代" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "注入已精简", force=True)
    assert ok is True and h._messages[7]["content"] == f"[{D} 10:00:21] 注入已精简"
    assert "force强制精简" in msg


def test_compact_by_ts_errors_and_multimodal(monkeypatch):
    """格式错误/部位非法/未找到报错；空 replace 回退占位；多模态 user 替换为纯文本（附件清除）"""
    _pin_window(monkeypatch, 3)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"{D}", "user", "x")
    assert ok is False and "ts 格式" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:01", "brain", "x")
    assert ok is False and "part 只能" in msg
    ok, msg = h.compact_by_ts(f"{D} 11:00:00", "user", "x")
    assert ok is False and "未找到" in msg and "id 寻址" in msg
    ok, msg = h.compact_by_ts(f"{D} 11:00:00", "output", "x")
    assert ok is False and "未找到" in msg and "不带时间戳" in msg
    ok, _ = h.compact_by_ts(f"{D} 10:00:12", "user", "   ")
    assert ok is True
    assert h._messages[5]["content"] == f"[{D} 10:00:12] {MessageHistory._COMPACTED_PLACEHOLDER}"
    h._messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"[{D} 10:00:30] 看图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
            ],
        }
    )
    ok, msg = h.compact_by_ts(f"{D} 10:00:30", "user", "图片已精简", force=True)
    assert ok is True and h._messages[7]["content"] == f"[{D} 10:00:30] 图片已精简"


def test_force_on_restored_history_without_window(monkeypatch):
    """恢复的历史（无迭代边界/窗口为空）：非 force 报无窗口并提示 force；force 可精简；
    id 模式下当前迭代（mark 之后）的结果 force 仍不可精简
    🔧 事务#4368：钉为成熟历史（关闭早期放宽）——否则总迭代数<16时不限制远迭代，无窗口拒绝"""
    monkeypatch.setattr(MessageHistory, "_compact_window_unlimited", lambda self: False)
    h = _make_ts_history()
    h._iteration_marks = []  # 恢复的历史尚无 mark
    ok, msg = h.compact_by_ts(f"{D} 10:00:12", "user", "x")
    assert ok is False and "不存在可精简" in msg and "force=true" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:12", "user", "恢复后精简", force=True)
    assert ok is True and "force强制精简" in msg
    assert h._messages[5]["content"] == f"[{D} 10:00:12] 恢复后精简"
    # id 模式：仅当前迭代有 mark（tool 消息全在首个 mark 之前）→ 窗口 None
    h2 = _make_ts_history()
    h2._iteration_marks = [6]
    ok, msg = h2.compact_by_id("1234", "x")
    assert ok is False and "不存在可精简" in msg and "force=true" in msg
    ok, msg = h2.compact_by_id("1234", "恢复后精简", force=True)
    assert ok is True and h2._messages[2]["content"] == "恢复后精简"
    # 当前迭代（mark 之后）的工具结果：模型尚未见过，force 也不放开且不给 force 提示
    h2._messages.append(
        {
            "role": "tool",
            "tool_call_id": "c9",
            "name": "bash",
            "content": f"[{D} 10:00:22] 输出 请用compact工具清理或精简，id 1300，尽量节省上下文空间！",
        }
    )
    ok, msg = h2.compact_by_id("1300", "x", force=True)
    assert ok is False and "force=true" not in msg
    assert "id 1300，" in h2._messages[7]["content"]


# ==================== CompactTool：id 与 ts 二选一路由 ====================


def test_compact_tool_ts_routing(monkeypatch):
    _pin_window(monkeypatch, 1)
    tool = CompactTool()
    props = tool.parameters["properties"]
    assert props["part"]["enum"] == ["user", "thinking", "output", "tool"]
    assert props["force"]["type"] == "boolean"
    assert props["clear_thinking"]["type"] == "boolean"
    # replace 仅在按 id/ts 寻址时必填，clear_thinking 模式不需要（事务#3679）
    assert tool.parameters["required"] == []
    assert "ts=" in tool.description and "加force无限制" in tool.description
    assert "clear_thinking=true" in tool.description and "checklist" in tool.description
    h = _make_ts_history()
    tool.set_context(history=h, task_id=3653)
    r = asyncio.run(tool.execute(ts=f"{D} 10:00:11", part="tool", replace="已精简"))
    assert r.startswith(f"已精简：[{D} 10:00:11] tool消息")
    r2 = asyncio.run(tool.execute(replace="x"))
    assert r2.startswith("错误：需要 id")
    # ts 优先于 id；锚点 ts（10:00:12 user 消息）→ 迭代2 assistant 的思考被精简
    r3 = asyncio.run(
        tool.execute(id="1234", ts=f"{D} 10:00:12", part="output", replace="y", force="true")
    )
    assert r3.startswith("已精简") and h._messages[3]["content"] == "y"
    # 无 ts 时按 id 走原路径
    r4 = asyncio.run(tool.execute(id="1234", replace="z", force=True))
    assert r4.startswith("已精简：id 1234 ")


# ==================== 事务#3679：clear_thinking 清空全部历史思考 ====================


def test_clear_all_thinking():
    """clear_all_thinking 清空全部历史思考（reasoning_content 置空串，不删键/消息/工具调用）"""
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("任务", merge=False)
    h.add_thinking("思考A" * 100)  # thinking-only 消息
    h.add_assistant("回答A", tool_calls=[_tc("c1", "read")], _reasoning="思考B" * 100)
    h.add_tool_result("c1", "read", "结果")
    h.add_assistant("回答B")  # 无思考的 assistant
    before = h.estimate_tokens(thinking_type="thinking")
    ok, msg = h.clear_all_thinking()
    assert ok is True
    assert h._last_clear_thinking_est == {
        "before": before,
        "after": h.estimate_tokens(thinking_type="thinking"),
    }
    assert msg == (
        "已清空全部历史思考内容：2 条 assistant 消息的 reasoning_content，"
        f"从{len('思考A' * 100) + len('思考B' * 100)}字符清空到0字符。"
    )
    asst = [m for m in h._messages if m.get("role") == "assistant"]
    assert len(asst) == 3 and all(m.get("reasoning_content") in ("", None) for m in asst)
    # thinking-only 消息保留且 reasoning_content 键保留（置空串）
    assert asst[0].get(h._THINKING_ONLY) is True and asst[0]["reasoning_content"] == ""
    assert (
        asst[1]["content"] == "回答A"
        and asst[1]["reasoning_content"] == ""
        and asst[1]["tool_calls"][0]["id"] == "c1"
    )
    assert asst[2]["content"] == "回答B" and "reasoning_content" not in asst[2]
    # 估算 token 下降；thinking 风格序列化后每条 assistant 仍携带 reasoning_content 键（空串，缺失会 400）
    after = h.estimate_tokens(thinking_type="thinking")
    assert after < before - 100
    api = h.to_api_format(thinking_type="thinking")
    assert api and all("reasoning_content" in m for m in api if m.get("role") == "assistant")
    # 持久化往返：空思考保留（无非空 reasoning_content），序列化结果稳定
    ctx = h.to_context(thinking_type="thinking", preserve_thinking=True)
    h2 = MessageHistory()
    assert h2.from_str(__import__("json").dumps(ctx, ensure_ascii=False))
    assert not any(m.get("reasoning_content") for m in h2._messages)
    assert h2.to_api_format(thinking_type="thinking") == api
    # 再次清空：无需清空（统计置 None，引擎不会用过期统计折算）
    assert h.clear_all_thinking() == (
        False,
        "历史中无需清空的思考内容（assistant 消息均无 reasoning_content 或已清空）。",
    )
    assert h._last_clear_thinking_est is None


def test_clear_all_thinking_keep_recent():
    """事务#3938（风主#17490/#17558）：keep_recent=N 保留最近 N 条带思考的 assistant（含 thinking-only）

    Qwen 在工具循环中是否思考由历史最近若干条 assistant 是否带思考决定；全部清空后模型
    延续"从不思考"模式永不恢复（#3936/#3995/#3996）。更早的照常清空，死循环干预 keep_recent=0。
    """
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("任务", merge=False)
    for i in range(4):
        h.add_assistant(f"回答{i}", tool_calls=[_tc(f"c{i}", "read")], _reasoning=f"思考{i}" * 50)
        h.add_tool_result(f"c{i}", "read", "结果")
    h.add_thinking("思考T" * 50)  # thinking-only（最近第 1 条带思考）
    h.add_assistant("回答末")  # 无思考
    before = h.estimate_tokens(thinking_type="thinking")
    ok, msg = h.clear_all_thinking(keep_recent=2)
    assert ok is True
    asst = [m for m in h._messages if m.get("role") == "assistant"]
    # 早先 3 条清空；最近 2 条（thinking-only + 回答3）保留
    assert [m["reasoning_content"] for m in asst[:3]] == ["", "", ""]
    assert asst[3]["reasoning_content"] == "思考3" * 50
    assert asst[4]["reasoning_content"] == "思考T" * 50
    assert "reasoning_content" not in asst[5]
    saved = len("思考0" * 50) * 3
    kept_chars = len("思考3" * 50) + len("思考T" * 50)
    # 🔧 事务#4025：文案契约"从N字符清空到M字符"，M=保留的锚点思考字符数（无锚点时 0）
    assert msg == (
        f"已清空全部历史思考内容：3 条 assistant 消息的 reasoning_content，从{saved}字符清空到{kept_chars}字符"
        f"（保留最近 2 条/{kept_chars}字符作为思考模式锚点）。"
    )
    assert h._last_clear_thinking_est["before"] == before
    # keep_recent 大于带思考条数：全部受保护 → 无需清空
    h2 = MessageHistory()
    h2.add_thinking("x" * 10)
    assert h2.clear_all_thinking(keep_recent=5)[0] is False
    # 负数/非法值按 0 处理（全部清空）
    h3 = MessageHistory()
    h3.add_thinking("y" * 10)
    ok3, msg3 = h3.clear_all_thinking(keep_recent=-3)
    assert ok3 is True and "锚点" not in msg3
    # 保留模式下序列化：锚点思考正常回传，清空的按无思考轮（qwen 剥离空串键）
    api = h.to_api_format(thinking_type="chat_template_kwargs", preserve_thinking=True)
    rc = [m.get("reasoning_content") for m in api if m.get("role") == "assistant"]
    assert all(v != "" for v in rc) and sum(1 for v in rc if v) == 2


def test_compact_tool_clear_thinking_reads_keep_recent(monkeypatch):
    """事务#3938：compact(clear_thinking=true) 读取 llm.compact_clear_thinking_keep_recent 传给 clear_all_thinking"""
    from peng.config.loader import LLMConfig
    from peng.tools.compact import COMPACT_TOOL

    h = MessageHistory()
    h.add_user("任务", merge=False)
    for i in range(6):
        h.add_assistant(f"a{i}", _reasoning=f"r{i}" * 20)
    captured = {}
    orig = MessageHistory.clear_all_thinking

    def spy(self, keep_recent=0):
        captured["keep_recent"] = keep_recent
        return orig(self, keep_recent=keep_recent)

    monkeypatch.setattr(MessageHistory, "clear_all_thinking", spy)
    monkeypatch.setattr(
        "peng.tools.compact.load_config",
        lambda: type("C", (), {"llm": LLMConfig(compact_clear_thinking_keep_recent=4)})(),
    )
    COMPACT_TOOL.set_context(history=h)
    r = asyncio.run(COMPACT_TOOL.execute(clear_thinking="true"))
    assert captured["keep_recent"] == 4 and r.startswith("已清空全部历史思考内容：2 条")
    assert [m.get("reasoning_content") for m in h._messages if m.get("role") == "assistant"] == [
        "",
        "",
        "r2" * 20,
        "r3" * 20,
        "r4" * 20,
        "r5" * 20,
    ]
    # 配置缺失/非法 → 回退 5
    monkeypatch.setattr(
        "peng.tools.compact.load_config",
        lambda: type("C", (), {"llm": LLMConfig(compact_clear_thinking_keep_recent=0)})(),
    )
    h2 = MessageHistory()
    h2.add_user("任务", merge=False)
    for i in range(8):
        h2.add_assistant(f"a{i}", _reasoning=f"r{i}" * 20)
    COMPACT_TOOL.set_context(history=h2)
    asyncio.run(COMPACT_TOOL.execute(clear_thinking=True))
    assert captured["keep_recent"] == 0  # 0=用户显式要求全部清空（不回退）
    # 非法字符串 → 异常回退 5
    monkeypatch.setattr(
        "peng.tools.compact.load_config",
        lambda: type("C", (), {"llm": LLMConfig(compact_clear_thinking_keep_recent="abc")})(),
    )
    h3 = MessageHistory()
    h3.add_user("任务", merge=False)
    for i in range(8):
        h3.add_assistant(f"a{i}", _reasoning=f"r{i}" * 20)
    COMPACT_TOOL.set_context(history=h3)
    asyncio.run(COMPACT_TOOL.execute(clear_thinking=True))
    assert captured["keep_recent"] == 5


def test_compact_tool_clear_thinking_routing(monkeypatch):
    """CompactTool：clear_thinking=true 清空全部历史思考（忽略 id/ts/replace/force）；id/ts 寻址缺 replace 报错"""
    from peng.config.loader import LLMConfig

    # 本用例验证 routing：显式 keep_recent=0（默认 5 会保护唯一一条思考，见 keep_recent 用例）
    monkeypatch.setattr(
        "peng.tools.compact.load_config",
        lambda: type("C", (), {"llm": LLMConfig(compact_clear_thinking_keep_recent=0)})(),
    )
    tool = CompactTool()
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", tool_calls=[_tc("c1", "read")], _reasoning="思考中" * 50)
    h.add_tool_result("c1", "read", "结果")
    tool.set_context(history=h, task_id=3679)
    # 字符串 "true" 亦视为 true；id/replace/force 被忽略
    r = asyncio.run(tool.execute(clear_thinking="true", id="1234", replace="ignored", force=True))
    assert r.startswith("已清空全部历史思考内容：1 条") and "从150字符清空到0字符" in r and "锚点" not in r
    assert h._messages[1]["reasoning_content"] == "" and h._messages[1]["content"] == "回答"
    # 再次清空：无需清空
    assert asyncio.run(tool.execute(clear_thinking=True)).startswith("历史中无需清空的思考内容")
    # clear_thinking 缺省/false → 走原 id/ts 路径；缺 replace 报错
    assert asyncio.run(tool.execute(clear_thinking=False, replace="x")).startswith("错误：需要 id")
    assert "需要 replace" in asyncio.run(tool.execute(id="1234"))
    assert "需要 replace" in asyncio.run(tool.execute(ts=f"{D} 10:00:00", part="tool"))
    # 原 ts 路径不受影响（user 消息的真实时间戳；首轮迭代内容需 force）
    ts = re.match(_TS_RE, MessageHistory._content_text(h._messages[0]["content"])).group(1)
    r_ts = asyncio.run(tool.execute(ts=ts, part="user", replace="y", force=True))
    assert r_ts.startswith(f"已精简：[{ts}] user消息") and h._messages[0]["content"] == f"[{ts}] y"


def test_compact_calls_after_last_hint_and_seed_state():
    """恢复历史扫描与提醒状态播种（事务#3679/#3695/#3729）：
    - _compact_calls_after_last_hint：最后一条提醒之后是否已调用 compact（kind=any/clear_thinking/force，
      force 须结果成功"已精简："开头）
    - _seed_compact_hint_state：已精简过 → 清除"已提醒"标记（再次达 high 可再次提醒，#3695）；
      仍视为已提醒且未调用 clear_thinking → 自恢复起再给 nag 轮催促；③（force 精简）待办独立播种"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    eng = object.__new__(ToolExecutionEngine)
    eng.llm = SimpleNamespace(thinking_type="thinking", provider_config=None)
    eng._iteration = 0
    h = MessageHistory()
    h.add_user("无提醒的任务", merge=False)
    assert eng._compact_calls_after_last_hint(h) is False
    assert eng._seed_compact_hint_state(h) == (False, None, None)
    h.add_user(f"提醒 {MARK}", merge=False)
    assert eng._compact_calls_after_last_hint(h) is False
    assert eng._compact_calls_after_last_hint(h, kind="clear_thinking") is False
    # 提醒后仅调用普通 compact（id 精简）→ 已精简过（标记清除），但未调用 clear_thinking / 未 force 精简
    h.add_assistant("", tool_calls=[_tcj("c1", "compact", '{"id": "1234", "replace": "x"}')])
    assert eng._compact_calls_after_last_hint(h) is True
    assert eng._compact_calls_after_last_hint(h, kind="clear_thinking") is False
    assert eng._seed_compact_hint_state(h) == (False, None, None)
    # 调用 clear_thinking（字符串 "true"）→ any 与 clear_thinking 均为 True
    h.add_assistant("", tool_calls=[_tcj("c2", "compact", '{"clear_thinking": "true"}')])
    assert eng._compact_calls_after_last_hint(h) is True
    assert eng._compact_calls_after_last_hint(h, kind="clear_thinking") is True
    # 之后又出现新的提醒 → 以最后一条提醒为准 → 未精简过 → 仍视为已提醒 + ②③催促待办
    # （事务#4025：③待办还要求历史中有思考内容——加一条带思考的 assistant 消息）
    h.add_assistant("回答", _reasoning="思考" * 20)
    h.add_user(f"再次提醒 {MARK}", merge=False)
    assert eng._compact_calls_after_last_hint(h) is False
    assert eng._seed_compact_hint_state(h) == (True, 0, 0)
    # 事务#3729：提醒后 force 精简（任意 compact 调用）→ 标记清除、②③待办均不播种
    # （再次达 high 比例会重新完整提醒并重新设待办；③是否完成在运行期由结果"已精简："前缀判定）
    h.add_assistant("", tool_calls=[_tcj("c3", "compact", '{"id": "1234", "force": true, "replace": "x"}')])
    h.add_tool_result("c3", "compact", "已精简：id 1234 对应的工具返回结果，从9000字符精简到10字符。")
    assert eng._compact_calls_after_last_hint(h) is True
    assert eng._seed_compact_hint_state(h) == (False, None, None)
    # 再来一条提醒且无任何精简；provider 不回传思考 → ②不催促、③照常
    h.add_user(f"第三次提醒 {MARK}", merge=False)
    assert eng._seed_compact_hint_state(h) == (True, 0, 0)
    eng.llm.thinking_type = None
    assert eng._seed_compact_hint_state(h) == (True, None, 0)
    # 事务#4025（风主#17621）：provider 回传思考但历史中无思考内容（如刚 clear_thinking 过）→ ③为空操作，不播种
    eng.llm.thinking_type = "thinking"
    h._messages = [m for m in h._messages if not m.get("reasoning_content")]
    assert ToolExecutionEngine._history_has_thinking(h) is False
    assert eng._seed_compact_hint_state(h) == (True, None, 0)
    h.add_assistant("回答", _reasoning="新思考")
    assert ToolExecutionEngine._history_has_thinking(h) is True
    assert eng._seed_compact_hint_state(h) == (True, 0, 0)


# ==================== 上下文紧张精简提醒（一次性） ====================


def _make_check_engine(monkeypatch, threshold=320000):
    fake_om = types.SimpleNamespace(write_output=lambda **kw: None)
    monkeypatch.setattr("peng.llm.tool_engine.get_output_manager", lambda: fake_om)
    # 🔧 事务#4368：提醒②候选表按"成熟历史"语义（关闭早期不限制远迭代的放宽）——
    # 用例构造的历史只有几轮迭代，放宽后无"窗口外"候选，无法复现候选表/催促逻辑
    monkeypatch.setattr(MessageHistory, "_compact_window_unlimited", lambda self: False)
    eng = object.__new__(ToolExecutionEngine)
    eng.llm = SimpleNamespace(thinking_type=None, provider_config=None)
    eng.task_manager = types.SimpleNamespace(get_task=lambda tid: {"content": "", "progress": 50})
    eng._task_id = 3653
    eng._iteration = 0
    eng._last_context_tight_iter = -1_000_000
    eng._compact_force_hint_shown = False
    # 提醒比例固定为默认 0.8/0.6：用例按 81% 触发，不随 peng.json 的 compact_hint_high_ratio 调整而漂移
    # （可配置性由 test_hint_ratios_configurable 单独覆盖）
    eng._compact_hint_ratios = lambda: (0.8, 0.6)
    return eng


def _hints(h) -> list[str]:
    out = []
    for m in h._messages:
        if m.get("role") == "user":
            plain = _ANSI_RE.sub("", MessageHistory._content_text(m.get("content")))
            if any(mk in plain for mk in ToolExecutionEngine._COMPACT_FORCE_HINT_MARKS):
                out.append(plain)
    return out


def test_hint_at_80_percent_once(monkeypatch):
    """达 80% 注入一次（含 ts/force 用法提示），后续迭代不重复"""
    from peng.config.loader import LLMConfig

    assert "{percent}" in LLMConfig().prompts.compact_force_hint
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 260000  # 81%
    eng = _make_check_engine(monkeypatch)
    eng.check_progress_and_compact(320000, h)
    hints = _hints(h)
    assert len(hints) == 1, hints
    assert (
        "81%" in hints[0]
        and "253K" in hints[0]
        and "force=true" in hints[0]
        and "ts+part" in hints[0]
    )
    assert "上下文紧张" in hints[0]
    # 事务#3679：①先 checklist 记录重要决策依据与结论 ②再 compact force 精简 ③clear_thinking 清空历史思考
    assert "checklist" in hints[0]
    assert hints[0].index("checklist") < hints[0].index("force=true")
    assert "8 轮" in hints[0] and "再次提醒" in hints[0]
    # 事务#3679：测试引擎 provider 不回传思考（thinking_type=None 且无 preserve_thinking）→ 追加可跳过说明、不催促
    assert "已剥离历史思考内容" in hints[0] and eng._compact_hint_pending_iter is None
    # 事务#4025（风主#17621）：③段按需拼接——provider 不回传/历史无思考时不出现③段，结尾只催促②
    assert "③ ②完成后再调用 compact(clear_thinking=true)" not in hints[0] and "②未完成都会再次提醒" in hints[0]
    for it in range(1, 5):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1
    assert all(
        "task restart" not in _ANSI_RE.sub("", MessageHistory._content_text(m.get("content")))
        for m in h._messages
        if m.get("role") == "user"
    )


def test_hint_not_below_80_percent(monkeypatch):
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 250000  # 78%
    eng = _make_check_engine(monkeypatch)
    eng.check_progress_and_compact(320000, h)
    assert _hints(h) == []


@pytest.mark.parametrize(
    "mark",
    [
        ToolExecutionEngine._COMPACT_FORCE_HINT_MARK,
        "【上下文80%提醒】",  # 🔧 事务#3727：改名前注入到持久化历史中的旧标记，resume 时仍须被识别
    ],
    ids=["current", "legacy"],
)
def test_hint_skipped_when_history_already_has_marker(monkeypatch, mark):
    """恢复的历史已含提醒标记（resume/新进程，含改名前的旧标记）：run_stream 据此播种标记 → 不重复注入"""
    h = MessageHistory()
    h.add_user(f"[{D} 10:00:00] 恢复的任务", merge=False)
    h._messages[0]["content"] += f"\n⚠️  {mark}事务#3653上下文紧张：..."
    h._prompt_tokens = 300000
    eng = _make_check_engine(monkeypatch)
    assert eng._history_has_compact_force_hint(h) is True
    # run_stream 启动时的播种行为（风主#17298/#3695；该引擎 provider 不回传思考 → 不催促）
    eng._compact_force_hint_shown, eng._compact_hint_pending_iter, eng._compact_force_pending_iter = (
        eng._seed_compact_hint_state(h)
    )
    assert eng._compact_force_hint_shown is True and eng._compact_hint_pending_iter is None
    assert eng._compact_force_pending_iter == 0  # 事务#3729：提醒后无成功的 force 精简 → ③待办播种
    eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1


def _thinking_engine(monkeypatch):
    """provider 回传思考内容（thinking_type="thinking"）的引擎：提醒后进入催促待办"""
    eng = _make_check_engine(monkeypatch)
    eng.llm.thinking_type = "thinking"
    return eng


def _clear_thinking(eng, h, after_tokens: int, monkeypatch) -> str:
    """模拟模型调用 compact(clear_thinking=true) 后的引擎处理；精简后上下文估算固定为 after_tokens"""
    monkeypatch.setattr(MessageHistory, "estimate_tokens", lambda self, **kw: after_tokens)
    eng._get_effective_compact_threshold = lambda: 320000
    eng._history = h
    return eng._after_compact_clear_thinking(
        {"clear_thinking": True},
        "已清空全部历史思考内容：2 条 assistant 消息的 reasoning_content，从600字符清空到0字符。",
    )


def test_hint_rearmed_after_resume_with_compaction(monkeypatch):
    """事务#3695：提醒后大幅精简（clear_thinking）、服务重启恢复——历史含提醒标记但模型已精简过，
    播种时清除"已提醒"标记；上下文再次达 high 比例 → 再次提醒（此前因历史标记而不再提醒）"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user(f"[{D} 10:00:00] 任务\n⚠️  {MARK}事务#3653上下文紧张：...", merge=False)
    h.add_assistant("", tool_calls=[_tcj("c1", "compact", '{"clear_thinking": true}')])
    h.add_tool_result(
        "c1", "compact", "已清空全部历史思考内容：78 条 assistant 消息的 reasoning_content，从415835字符清空到0字符。"
    )
    h._prompt_tokens = 258000  # 80.6%（重启恢复后的真实值）
    eng = _thinking_engine(monkeypatch)
    eng._compact_force_hint_shown, eng._compact_hint_pending_iter, eng._compact_force_pending_iter = (
        eng._seed_compact_hint_state(h)
    )
    assert eng._compact_force_hint_shown is False and eng._compact_hint_pending_iter is None
    assert eng._compact_force_pending_iter is None  # 已精简过 → 标记清除、不播种待办（再次紧张完整提醒）
    eng.check_progress_and_compact(320000, h)
    assert sum(x.count(MARK) for x in _hints(h)) == 2  # 原提醒 + 新提醒


def test_hint_flag_cleared_by_ratio_drop_and_by_clear_thinking(monkeypatch):
    """事务#3679/#3695："已提醒"标记的两条清除路径——①上下文回落到 low 比例以下（无论何种精简，
    #3695：大幅精简后再次紧张可再次提醒）②带 clear_thinking 的 compact 执行后精简后上下文低于 low 比例"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK

    def count() -> int:  # 同迭代 add_user 会合并，按标记出现次数计数
        return sum(x.count(MARK) for x in _hints(h))

    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考" * 20)  # 事务#4025：历史含思考 → ③待办成立
    h._prompt_tokens = 260000  # 81%
    eng = _thinking_engine(monkeypatch)
    eng._compact_force_candidates = lambda _h: ("（当前无窗口外超长工具结果候选）", False)  # 专测③标记清除
    eng.check_progress_and_compact(320000, h)
    assert count() == 1 and eng._compact_force_hint_shown is True
    assert eng._compact_hint_pending_iter == 0  # 提醒后进入催促待办
    # 回落到 60% 以下（56%）：清除标记与催促待办
    h._prompt_tokens = 180000
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_force_hint_shown is False and eng._compact_hint_pending_iter is None and count() == 1
    # 再次升到 80% 以上：再次提醒
    h._prompt_tokens = 265000
    eng.check_progress_and_compact(320000, h)
    assert count() == 2 and eng._compact_force_hint_shown is True
    # 带 clear_thinking 的 compact：精简后 150K（46% < 60%）→ 清除标记、结束催促待办，结果附说明
    r = _clear_thinking(eng, h, 150000, monkeypatch)
    assert eng._compact_force_hint_shown is False and eng._compact_hint_pending_iter is None
    assert r.startswith("已清空全部历史思考内容") and "提醒标记已清除" in r and "146K" in r
    # 再次达 80% → 可再次提醒
    h._prompt_tokens = 265000
    eng.check_progress_and_compact(320000, h)
    assert count() == 3 and eng._compact_force_hint_shown is True
    # 带 clear_thinking 的 compact 但精简后仍 70%（未低于 60%）→ 标记保留、催促待办结束
    r2 = _clear_thinking(eng, h, 224000, monkeypatch)
    assert eng._compact_force_hint_shown is True and eng._compact_hint_pending_iter is None
    assert "提醒标记保留" in r2 and "70%" in r2
    # 不带 clear_thinking 的 compact（仅 id 精简）：不触碰标记
    r3 = eng._after_compact_clear_thinking({"id": "1234", "replace": "x"}, "已精简：id 1234 x")
    assert r3 == "已精简：id 1234 x" and eng._compact_force_hint_shown is True


def test_hint_nags_until_clear_thinking(monkeypatch):
    """事务#3679：提醒后 8 轮迭代内未调用 clear_thinking 的 compact → 循环催促直到调用为止"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考" * 20)  # 事务#4025：历史含思考 → ③待办成立
    h._prompt_tokens = 260000
    eng = _thinking_engine(monkeypatch)
    # 本用例专测③催促：思考消息在无迭代边界时属窗口外②目标，屏蔽候选表以免②待办干扰
    eng._compact_force_candidates = lambda _h: ("（当前无窗口外超长工具结果候选）", False)
    eng.check_progress_and_compact(320000, h)

    def count() -> int:  # 单测未调用 mark_iteration_start，add_user 会合并 → 按标记出现次数计数
        return sum(x.count(MARK) for x in _hints(h))

    assert count() == 1 and "再次催促" not in _hints(h)[0]
    # 第 1~7 轮：不催促
    for it in range(1, 8):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert count() == 1
    # 第 8 轮：催促（含去重标记、clear_thinking=true、checklist、当前占比）
    eng._iteration = 8
    eng.check_progress_and_compact(320000, h)
    assert count() == 2 and eng._compact_hint_pending_iter == 8
    nag = _ANSI_RE.sub("", MessageHistory._content_text(h._messages[-1]["content"]))
    assert (
        "再次催促" in nag and "clear_thinking=true" in nag and "checklist" in nag and "81%" in nag
    )
    # 之后每 8 轮再催促：第 15 轮不催，第 16 轮催
    for it in range(9, 16):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert count() == 2
    eng._iteration = 16
    eng.check_progress_and_compact(320000, h)
    assert count() == 3
    # 模型调用 clear_thinking（精简后仍 70%）：结束催促待办，之后不再催促也不再重复提醒
    _clear_thinking(eng, h, 224000, monkeypatch)
    assert eng._compact_hint_pending_iter is None
    for it in range(17, 45):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert count() == 3


def _add_result(h: MessageHistory, cid: str, name: str, size: int, compact_id: str) -> None:
    """追加一条带 compact id 提示的工具结果（size 为正文字符数；提示格式与 llm.prompts.compact_hint 一致）"""
    h.add_assistant("", tool_calls=[_tc(cid)])
    h.add_tool_result(
        cid,
        name,
        "x" * size + f"\n 返回结果较长（{size}字符），如果无用或可以用总结大幅精简，id {compact_id}，尽量节省上下文空间！",
    )


def test_hint_candidates_table_matches_compact_by_id_window(monkeypatch):
    """事务#3729：提醒附引擎生成的窗口外候选表——只列窗口外、仍不低于 compact_hint_threshold、带 id 的
    工具结果，按字符数降序；窗口内/当前迭代/已精简/过短的结果不列；与 compact_by_id 的 force 判定一致"""
    eng = _thinking_engine(monkeypatch)
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.mark_iteration_start()  # 第1轮（窗口外）
    h.add_assistant("", tool_calls=[_tc("a1"), _tc("a2"), _tc("a3")])
    h.add_tool_result("a1", "read", "x" * 3000 + "\n 返回结果较长（3000字符），…id 1001，尽量节省上下文空间！")
    h.add_tool_result("a2", "grep", "y" * 5000 + "\n 返回结果较长（5000字符），…id 1002，尽量节省上下文空间！")
    h.add_tool_result("a3", "read", "内容已由compact工具精简。 id 1003")  # 已精简：不列
    h.mark_iteration_start()  # 第2轮（窗口外）：正文 500 字符（含时间戳/提示行仍低于默认阈值 1024 字节）→ 不列
    _add_result(h, "b1", "read", 500, "1004")
    for i in range(3):  # 第3~5轮：窗口内（N=3）→ 不列
        h.mark_iteration_start()
        _add_result(h, f"c{i}", "read", 4000, "1005")
    h.mark_iteration_start()  # 第6轮：当前迭代（mark 之后）→ 不列
    _add_result(h, "d1", "read", 4000, "1006")
    h._prompt_tokens = 260000
    eng.check_progress_and_compact(320000, h)
    hint = _hints(h)[0]
    size_a1 = len(MessageHistory._content_text(h._messages[2]["content"]))  # a1 结果（含时间戳头与 id 提示行）
    size_a2 = len(MessageHistory._content_text(h._messages[3]["content"]))
    assert "以下是引擎列出的窗口外候选（按字符数降序，可直接挑选）" in hint
    assert f"共 2 条，合计约 {size_a1 + size_a2} 字符" in hint
    assert f"id 1002 | grep | {size_a2}字符 | 偏移5轮迭代 | yyyyy" in hint
    assert f"id 1001 | read | {size_a1}字符 | 偏移5轮迭代 | xxxxx" in hint
    assert hint.index("id 1002") < hint.index("id 1001")  # 按字符数降序
    for absent in ("1003", "1004", "1005", "1006"):
        assert f"id {absent}" not in hint, absent
    # 事务#4025：该用例历史无思考内容 → ③待办不设（候选表/②待办行为不受影响）
    assert eng._compact_hint_pending_iter is None and eng._compact_force_pending_iter == 0
    # 候选表与 compact_by_id 的窗口语义一致：候选 force 可精简、不加 force 报错
    ok, msg = h.compact_by_id("1002", "摘要", force=False)
    assert ok is False and "不在最近3次迭代精简窗口内" in msg
    ok, msg = h.compact_by_id("1002", "摘要", force=True)
    assert ok is True and msg.startswith("已精简：id 1002") and "force强制精简" in msg


def test_hint_no_outside_targets_no_force_pending(monkeypatch):
    """事务#3729：窗口外无任何可精简目标（仅窗口内有超长结果、无旧 assistant 输出）→ 提醒注明无候选、不设③待办"""
    eng = _thinking_engine(monkeypatch)
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.mark_iteration_start()
    _add_result(h, "a1", "read", 4000, "1001")
    h._prompt_tokens = 260000
    eng.check_progress_and_compact(320000, h)
    hint = _hints(h)[0]
    assert "（当前无窗口外超长工具结果候选）" in hint and "id 1001" not in hint
    # 事务#4025：历史无思考内容 → ③待办不设（原为 == 0）
    assert eng._compact_hint_pending_iter is None and eng._compact_force_pending_iter is None
    # 窗口外有带正文/思考的 assistant 输出也算目标（可按 ts+part=output 精简）→ 设②待办；历史含思考 → ③待办
    eng2 = _thinking_engine(monkeypatch)
    h2 = MessageHistory()
    h2.add_user("任务", merge=False)
    h2.add_assistant("旧输出" * 10, _reasoning="旧思考" * 10)
    h2.mark_iteration_start()
    _add_result(h2, "a1", "read", 4000, "1001")
    h2._prompt_tokens = 260000
    eng2.check_progress_and_compact(320000, h2)
    hint2 = _hints(h2)[0]
    assert "另有 1 条窗口外 assistant 输出可按 ts+part=output 精简" in hint2
    assert eng2._compact_force_pending_iter == 0 and eng2._compact_hint_pending_iter == 0


def test_hint_nags_for_force_until_done(monkeypatch):
    """事务#3729（风主#17348 强制顺序①→②→③）：②（force 精简窗口外旧内容）独立待办且先于③ clear_thinking——
    ②待办未结束时 clear_thinking 被拒绝并返回候选表；②完成后放行③；force 失败/未加 force 不算完成②；
    ②③各自按 nag 轮催促（②在前），都完成后不再催促"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考" * 20)  # 事务#4025：历史含思考 → ③待办成立
    h.mark_iteration_start()  # 第1轮（窗口外）：id 1002 超长结果
    _add_result(h, "a1", "read", 5000, "1002")
    for i in range(3):  # 第2~4轮：窗口内（N=3）
        h.mark_iteration_start()
        _add_result(h, f"c{i}", "read", 4000, "1005")
    h.mark_iteration_start()  # 第5轮：当前迭代
    h._prompt_tokens = 260000
    eng = _thinking_engine(monkeypatch)
    eng._history = h
    eng._get_effective_compact_threshold = lambda: 320000
    eng.check_progress_and_compact(320000, h)

    def count() -> int:
        return sum(x.count(MARK) for x in _hints(h))

    def last() -> str:
        # 单测未调用 mark_iteration_start，同迭代 add_user 会合并到上一条 user 消息 → 取最后一个标记之后的部分
        plain = _ANSI_RE.sub("", MessageHistory._content_text(h._messages[-1]["content"]))
        return plain.rsplit(MARK, 1)[-1]

    hint = _hints(h)[0]
    assert count() == 1 and eng._compact_force_pending_iter == 0 and eng._compact_hint_pending_iter == 0
    # 提醒顺序：①checklist → ②force 精简（候选表）→ ③clear_thinking，并声明②未完成时③被拒绝
    assert hint.index("checklist") < hint.index("force=true") < hint.index("clear_thinking=true")
    assert "②未完成时③会被拒绝" in hint
    # 顺序门：②待办未结束 → clear_thinking 被拒绝（附候选表）
    blocked = eng._compact_clear_thinking_blocked()
    assert blocked.startswith("错误：请先完成②再执行③") and "id 1002 | read |" in blocked
    # force 失败 / 未加 force：不算完成②，顺序门仍关闭
    eng._after_compact_force({"id": "1002", "force": True, "replace": "x"}, "错误：未找到 id#1002")
    r2 = eng._after_compact_force({"id": "1002", "force": False, "replace": "x"}, "已精简：id 1002 x")
    assert r2 == "已精简：id 1002 x" and eng._compact_force_pending_iter == 0
    assert eng._compact_clear_thinking_blocked() is not None
    # 第 8 轮：②③都到期 → 同一条催促同时包含两项要求（②在前）与候选表
    eng._iteration = 8
    eng.check_progress_and_compact(320000, h)
    nag = last()
    assert count() == 2 and "② compact(force=true)" in nag and "③ compact(clear_thinking=true)" in nag
    assert nag.index("compact(force=true)") < nag.index("compact(clear_thinking=true)")
    assert "id 1002 | read |" in nag and "checklist" in nag
    assert eng._compact_hint_pending_iter == 8 and eng._compact_force_pending_iter == 8
    # force 精简成功 → ②待办结束、顺序门解除，结果提示③仍未完成
    r3 = eng._after_compact_force(
        {"id": "1002", "force": "true", "replace": "摘要"}, "已精简：id 1002 对应的工具返回结果，从5000字符精简到2字符。"
    )
    assert eng._compact_force_pending_iter is None and "③仍未完成" in r3
    assert eng._compact_clear_thinking_blocked() is None
    # 第 16 轮：只催促③ clear_thinking（不再含候选表与 force 要求）
    eng._iteration = 16
    eng.check_progress_and_compact(320000, h)
    nag = last()
    assert count() == 3 and "③ compact(clear_thinking=true)" in nag and "② compact(force=true)" not in nag
    assert "id 1002" not in nag and eng._compact_hint_pending_iter == 16
    # 完成③（精简后仍 70%）：③待办结束；之后不再催促
    r = _clear_thinking(eng, h, 224000, monkeypatch)
    assert eng._compact_hint_pending_iter is None and "②仍未完成" not in r
    for it in range(17, 50):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert count() == 3
    # 无②待办 → 顺序门放行；②待办存在但复核后窗口外已无目标 → 结束待办并放行
    eng5 = _thinking_engine(monkeypatch)
    eng5._history = MessageHistory()
    assert eng5._compact_clear_thinking_blocked() is None
    eng5._compact_force_pending_iter = 0
    assert eng5._compact_clear_thinking_blocked() is None and eng5._compact_force_pending_iter is None
    # 提醒周期之外的常规 force 精简：不附说明
    eng4 = _thinking_engine(monkeypatch)
    eng4._get_effective_compact_threshold = lambda: 320000
    assert eng4._after_compact_force({"id": "1", "force": True}, "已精简：id 1") == "已精简：id 1"


def test_hint_text_force_before_clear_thinking():
    """事务#3729（风主#17348/#17349）：强制顺序由引擎与提醒文案承载，compact 底层工具描述保持原样——
    提醒文案顺序为①checklist→②force（含候选表占位）→③clear_thinking，并声明②未完成时③被拒绝"""
    from peng.config.loader import LLMConfig

    tool = CompactTool()
    # 风主#17349：compact 是底层工具，描述不承载上层调用逻辑（不得改动）
    assert "仅当目标属于有混淆判断风险的垃圾上下文" in tool.description
    assert "单纯节省空间不要用" in tool.parameters["properties"]["force"]["description"]
    hint = LLMConfig().prompts.compact_force_hint
    assert "{candidates}" in hint and "{step_clear}" in hint and "{tail}" in hint
    # 事务#4025：③段与结尾催促句拆为独立片段，引擎按历史是否有思考内容拼接
    step_clear = LLMConfig().prompts.compact_hint_step_clear_thinking
    tail_both = LLMConfig().prompts.compact_hint_tail_both
    assert step_clear.startswith("③ ②完成后再调用 compact(clear_thinking=true)") and "②未完成时③会被拒绝" in step_clear
    assert "提醒后 {nag_iters} 轮迭代内②③任一未完成都会再次提醒" in tail_both
    assert "提醒后 {nag_iters} 轮迭代内②未完成都会再次提醒" in LLMConfig().prompts.compact_hint_tail_force_only
    assert "②③任一" not in LLMConfig().prompts.compact_hint_tail_force_only
    full = hint.replace("{step_clear}", step_clear).replace("{tail}", tail_both)
    assert full.index("checklist") < full.index("force=true") < full.index("clear_thinking=true")
    nag_force = LLMConfig().prompts.compact_hint_nag_demand_force
    nag_clear = LLMConfig().prompts.compact_hint_nag_demand_clear_thinking
    assert nag_force.startswith("② ") and "{candidates}" in nag_force
    assert nag_clear.startswith("① 用 checklist") and "③ ②完成后再提交 compact(clear_thinking=true)" in nag_clear
    assert "可跳过第③步" in LLMConfig().prompts.compact_hint_no_thinking_note


def test_hint_no_thinking_provider_no_nag(monkeypatch):
    """事务#3679：provider 不回传思考内容（thinking_type=None 且 preserve_thinking=false）→ 提醒注明可跳过
    clear_thinking（清空不减少请求 token），且不进入催促循环；preserve_thinking=true 则正常催促"""
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 260000
    eng = _make_check_engine(monkeypatch)  # thinking_type=None, provider_config=None
    eng.check_progress_and_compact(320000, h)
    hints = _hints(h)
    assert len(hints) == 1 and "已剥离历史思考内容" in hints[0]
    assert eng._compact_hint_pending_iter is None
    for it in range(1, 30):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1
    # preserve_thinking=true 同样视为回传思考 → 不加说明；历史中有思考内容才进入催促待办（事务#4025）
    eng2 = _make_check_engine(monkeypatch)
    eng2.llm.provider_config = {"preserve_thinking": True}
    h2 = MessageHistory()
    h2.add_user("任务", merge=False)
    h2._prompt_tokens = 260000
    eng2.check_progress_and_compact(320000, h2)
    hint2 = _hints(h2)[0]
    assert "已剥离历史思考内容" not in hint2 and "历史中当前没有思考内容" in hint2
    assert "③ ②完成后再调用 compact(clear_thinking=true)" not in hint2 and eng2._compact_hint_pending_iter is None
    h3 = MessageHistory()
    h3.add_user("任务", merge=False)
    h3.add_assistant("回答", _reasoning="思考" * 20)
    h3._prompt_tokens = 260000
    eng3 = _make_check_engine(monkeypatch)
    eng3.llm.provider_config = {"preserve_thinking": True}
    eng3.check_progress_and_compact(320000, h3)
    hint3 = _hints(h3)[0]
    assert "已剥离历史思考内容" not in hint3 and "历史中当前没有思考内容" not in hint3
    assert "clear_thinking=true" in hint3 and eng3._compact_hint_pending_iter == 0
    assert eng3._keeps_reasoning_in_context() is True and eng._keeps_reasoning_in_context() is False


def test_hint_no_history_thinking_skips_clear_thinking(monkeypatch):
    """事务#4025（风主#17621）：provider 回传思考但历史中没有思考内容（如刚 clear_thinking 过、上下文又因工具
    结果堆积而再次达 high 比例）→ 提醒不含③ clear_thinking（无"clear_thinking=true"）、结尾只催促②、
    追加"历史中当前没有思考内容"注释、不设③待办；②完成后不再催促任何项、尾注为"待办已全部完成"；
    恢复历史播种同样不设③待办"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user("任务", merge=False)
    _add_result(h, "a1", "read", 5000, "1001")  # 第1轮（窗口外）：②的 force 目标
    h.mark_iteration_start()  # 第2轮（当前迭代）
    h.add_assistant("回答", _reasoning="思考" * 20)
    h.add_assistant("", tool_calls=[_tcj("c1", "compact", '{"clear_thinking": true}')])
    h.add_tool_result(
        "c1",
        "compact",
        "已清空全部历史思考内容：1 条 assistant 消息的 reasoning_content，从40字符清空到0字符。",
    )
    h._messages = [m for m in h._messages if not m.get("reasoning_content")]  # 模拟 clear_all_thinking 置空
    eng = _thinking_engine(monkeypatch)
    assert eng._keeps_reasoning_in_context() is True and ToolExecutionEngine._history_has_thinking(h) is False
    eng._history = h
    eng._get_effective_compact_threshold = lambda: 320000
    eng._seed_compact_hint_state(h)  # 无提醒历史 → 无播种
    h._prompt_tokens = 260000
    eng.check_progress_and_compact(320000, h)
    hint = _hints(h)[0]
    # ③段不出现（注释里提及 compact(clear_thinking=true) 为空操作属预期）
    assert "③ ②完成后再调用 compact(clear_thinking=true)" not in hint and "②③任一未完成" not in hint
    assert "②未完成都会再次提醒" in hint and "历史中当前没有思考内容" in hint
    assert "已剥离历史思考内容" not in hint
    assert hint.index("checklist") < hint.index("force=true") < hint.index("id 1001")
    assert eng._compact_hint_pending_iter is None and eng._compact_force_pending_iter == 0
    # 8 轮后只催促②（不催促③）
    eng._iteration = 8
    eng.check_progress_and_compact(320000, h)
    nag = _hints(h)[-1]
    assert "再次催促" in nag and "force=true" in nag and "③ compact(clear_thinking=true)" not in nag
    assert eng._compact_hint_pending_iter is None
    # ②完成 → 无任何待办；尾注不说"②③均已完成"（③本就不需要）
    r = eng._after_compact_force({"force": True, "id": "1001"}, "已精简：id 1001 对应的工具返回结果，从5000字符精简到10字符。")
    assert "待办已全部完成" in r and "②③均已完成" not in r and "③仍未完成" not in r
    assert eng._compact_force_pending_iter is None and eng._compact_hint_pending_iter is None
    for it in range(9, 30):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert sum(x.count(MARK) for x in _hints(h)) == 2  # 首次提醒 + 一次②催促，之后无催促（同迭代 add_user 合并，按标记计数）
    # 对照：同一场景但历史中有思考 → 提醒含③并设③待办
    h4 = MessageHistory()
    h4.add_user("任务", merge=False)
    _add_result(h4, "a1", "read", 5000, "1001")
    h4.mark_iteration_start()
    h4.add_assistant("回答", _reasoning="思考" * 20)
    h4._prompt_tokens = 260000
    eng4 = _thinking_engine(monkeypatch)
    eng4.check_progress_and_compact(320000, h4)
    hint4 = _hints(h4)[0]
    assert "clear_thinking=true" in hint4 and "②③任一未完成" in hint4 and "历史中当前没有思考内容" not in hint4
    assert eng4._compact_hint_pending_iter == 0 and eng4._compact_force_pending_iter == 0


def test_hint_nag_cancelled_when_context_drops(monkeypatch):
    """事务#3684/#3695：提醒后未调用 clear_thinking 但上下文已回落到 low 比例以下 → 结束催促待办、
    不再催促（催促文案不该在 42% 时出现），并清除"已提醒"标记；回升到 high 比例可再次提醒"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考" * 20)  # 事务#4025：历史含思考 → ③待办成立
    h._prompt_tokens = 260000
    eng = _thinking_engine(monkeypatch)
    eng._compact_force_candidates = lambda _h: ("（当前无窗口外超长工具结果候选）", False)  # 专测③催促取消
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_hint_pending_iter == 0 and sum(x.count(MARK) for x in _hints(h)) == 1
    h._prompt_tokens = 130000  # 41%（其他精简生效）
    for it in range(1, 40):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert sum(x.count(MARK) for x in _hints(h)) == 1 and eng._compact_hint_pending_iter is None
    assert eng._compact_force_hint_shown is False
    # 回升到 81%：标记已清除 → 再次提醒
    h._prompt_tokens = 260000
    eng.check_progress_and_compact(320000, h)
    assert sum(x.count(MARK) for x in _hints(h)) == 2


def test_clear_thinking_no_duplicate_hint_after_stale_api_tokens(monkeypatch):
    """事务#3684：clear_thinking 后 API _prompt_tokens 仍是含思考的过期值（259K/82%），若不校正，
    下一轮 check 的 max(过期值, 估算) ≥ 80% 会立刻再次触发完整提醒；应按比例折算精简后上下文并校正"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK
    h = MessageHistory()
    h.add_user("任务", merge=False)
    for i in range(20):  # 大量思考（与#3684量级一致：数十万字符）
        h.add_assistant(f"回答{i}", tool_calls=[_tc(f"c{i}", "read")], _reasoning="思考" * 2000)
        h.add_tool_result(f"c{i}", "read", "结果" * 200)
    h._prompt_tokens = 259000  # API 真实值（含思考）
    eng = _thinking_engine(monkeypatch)
    eng._history = h
    eng._get_effective_compact_threshold = lambda: 320000
    eng.check_progress_and_compact(320000, h)  # 首次提醒（81%）
    assert sum(x.count(MARK) for x in _hints(h)) == 1 and eng._compact_hint_pending_iter == 0
    est_before = h.estimate_tokens(thinking_type="thinking")
    assert est_before < 250000  # 估算明显低于真实值（中文偏低、不含 tools schema）
    # 模型按要求调用 clear_thinking → 折算 after = api × est_after/est_before，并校正过期的 API 值
    ok, msg = h.clear_all_thinking()
    assert ok
    r = eng._after_compact_clear_thinking({"clear_thinking": True}, msg)
    expected = int(259000 * h._last_clear_thinking_est["after"] / est_before)
    assert h.get_token_count(estimate=False) == expected
    assert "提醒标记已清除" in r and f"{expected // 1024}K" in r
    assert eng._compact_force_hint_shown is False and eng._compact_hint_pending_iter is None
    # 下一轮起：不再重复触发完整提醒，也不催促
    for it in range(1, 40):
        eng._iteration = it
        eng.check_progress_and_compact(320000, h)
    assert sum(x.count(MARK) for x in _hints(h)) == 1


def test_clear_thinking_no_keep_provider_keeps_api_tokens(monkeypatch):
    """事务#3684：provider 不回传思考时清空不改变请求体积 → 不按统计折算、不动 API 真实值"""
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考" * 1000)
    h._prompt_tokens = 260000
    ok, msg = h.clear_all_thinking()
    eng = _make_check_engine(monkeypatch)  # thinking_type=None, provider_config=None
    eng._compact_force_hint_shown = True
    eng._history = h
    eng._get_effective_compact_threshold = lambda: 320000
    r = eng._after_compact_clear_thinking({"clear_thinking": True}, msg)
    assert h.get_token_count(estimate=False) == 260000
    assert eng._compact_force_hint_shown is False and "提醒标记已清除" in r  # 估算本身极小


def test_hint_nag_iterations_config(monkeypatch):
    """事务#3679：催促间隔 llm.compact_hint_nag_iterations（默认 8，非法值回退 8）；文案占位符与去重标记"""
    from peng.config.loader import LLMConfig

    cfg = LLMConfig()
    assert cfg.compact_hint_nag_iterations == 8
    assert "{nag_iters}" in cfg.prompts.compact_hint_tail_both  # 事务#4025：结尾催促句拆为独立片段
    assert "{candidates}" in cfg.prompts.compact_force_hint  # 事务#3729：引擎生成的窗口外候选表
    assert "{nag_iters}" in cfg.prompts.compact_hint_nag
    assert ToolExecutionEngine._COMPACT_FORCE_HINT_MARK in cfg.prompts.compact_hint_nag
    assert "{missing}" in cfg.prompts.compact_hint_nag and "{demands}" in cfg.prompts.compact_hint_nag
    assert "{candidates}" in cfg.prompts.compact_hint_nag_demand_force
    eng = _make_check_engine(monkeypatch)

    def _cfg(n):
        return SimpleNamespace(
            llm=SimpleNamespace(compact_hint_nag_iterations=n, prompts=cfg.prompts)
        )

    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(8))
    assert eng._compact_hint_nag_iterations() == 8
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(3))
    assert eng._compact_hint_nag_iterations() == 3
    for bad in (0, -1, "abc", None):
        monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda bad=bad: _cfg(bad))
        assert eng._compact_hint_nag_iterations() == 8


def test_hint_ratios_configurable(monkeypatch):
    """风主#17298：80%/60% 比例可配（llm.compact_hint_high_ratio/low_ratio）"""
    from peng.config.loader import LLMConfig

    cfg = LLMConfig()
    assert cfg.compact_hint_high_ratio == 0.8
    assert cfg.compact_hint_low_ratio == 0.6

    def _cfg(high, low):
        return SimpleNamespace(
            llm=SimpleNamespace(
                compact_hint_high_ratio=high, compact_hint_low_ratio=low, prompts=cfg.prompts
            )
        )

    # 非法值回退默认；low >= high 时钳制
    eng = _make_check_engine(monkeypatch)
    del eng._compact_hint_ratios  # 撤销 _make_check_engine 固定的 0.8/0.6，改测真实配置读取
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(0.7, 0.4))
    assert eng._compact_hint_ratios() == (0.7, 0.4)
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(2, 0.9))
    assert eng._compact_hint_ratios() == (0.8, 0.6)  # high非法回退0.8 → low 0.9>=0.8 → 钳制0.6
    # 自定义 0.7/0.4：70% 触发；40% 作为 clear_thinking 后清除标记的低比例
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(0.7, 0.4))
    assert eng._compact_hint_ratios() == (0.7, 0.4)
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 230000  # 72% ≥ 70%
    eng.check_progress_and_compact(320000, h)
    # 同迭代 add_user 会合并到同一条消息 → 按标记出现次数计数
    assert sum(x.count(ToolExecutionEngine._COMPACT_FORCE_HINT_MARK) for x in _hints(h)) == 1
    # 🔧 事务#3695：回落到 low 比例（40%）以下 → 清除标记与催促待办
    h._prompt_tokens = 120000  # 37.5%
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_force_hint_shown is False and eng._compact_hint_pending_iter is None
    # 回升到 72% → 再次提醒
    h._prompt_tokens = 230000
    eng.check_progress_and_compact(320000, h)
    assert (
        sum(x.count(ToolExecutionEngine._COMPACT_FORCE_HINT_MARK) for x in _hints(h)) == 2
        and eng._compact_force_hint_shown is True
    )
    # clear_thinking 后按 low 比例（40%）判断是否清除标记
    eng._history = h
    eng._get_effective_compact_threshold = lambda: 320000
    monkeypatch.setattr(MessageHistory, "estimate_tokens", lambda self, **kw: 130000)
    eng._after_compact_clear_thinking({"clear_thinking": True}, "x")  # 40.6% ≥ 40%：不清除
    assert eng._compact_force_hint_shown is True
    monkeypatch.setattr(MessageHistory, "estimate_tokens", lambda self, **kw: 120000)
    eng._after_compact_clear_thinking({"clear_thinking": True}, "x")  # 37.5% < 40%：清除
    assert eng._compact_force_hint_shown is False


def test_hint_with_over_threshold_both_once(monkeypatch):
    """超阈值时：精简提醒仍只一次，restart 型提醒按每3轮节流照常"""
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 560000
    eng = _make_check_engine(monkeypatch)
    flags = []
    for rnd in range(1, 5):
        eng._iteration = rnd
        h._messages = [{"role": "user", "content": "任务"}]
        eng.check_progress_and_compact(320000, h)
        plain = _ANSI_RE.sub("", MessageHistory._content_text(h._messages[-1]["content"]))
        flags.append(
            ("hint" if ToolExecutionEngine._COMPACT_FORCE_HINT_MARK in plain else "")
            + ("+restart" if "task restart" in plain else "")
        )
    assert flags == ["hint+restart", "", "", "+restart"]
    # 🔧 事务#3679（风主#17304）：超阈值重启提醒要求先在 checklist 详细记录所有重要决策依据和结论，再 restart
    from peng.config.loader import LLMConfig

    restart_prompt = LLMConfig().prompts.context_too_large.format(
        timestamp="", task_id=3653, current_kb=1, threshold_kb=2, progress=50
    )
    assert "重要决策依据和结论" in restart_prompt and "详细记录到 checklist" in restart_prompt
    assert restart_prompt.index("checklist") < restart_prompt.index("task restart 3653")
    assert "--force" in restart_prompt


@pytest.mark.parametrize("bad", ["", None, "abc"])
def test_compact_tool_ts_invalid(bad):
    """ts 为空/None 视为未提供 ts；非法格式由 compact_by_ts 报错"""
    tool = CompactTool()
    h = _make_ts_history()
    tool.set_context(history=h)
    r = asyncio.run(tool.execute(ts=bad, replace="x"))
    if bad in ("", None):
        assert r.startswith("错误：需要 id")
    else:
        assert "ts 格式" in r
