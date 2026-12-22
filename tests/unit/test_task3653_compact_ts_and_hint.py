#!/usr/bin/env python3
"""事务#3653：消息时间戳 + compact 按 ts+part 精简任意内容 + 80% 一次性提醒

需求：
1. 为每个 history 迭代的 user 添加时间戳；compact 提供以时间戳和部位精简替换指定内容：
   不加 force 只针对 N 个迭代以内，加 force 无限制
2. 上下文达 llm.compact_threshold 的 80% 时提醒**一次**大模型可用 compact force 精简历史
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
- CompactTool：id 与 ts 二选一路由；check_progress_and_compact 80% 一次性提醒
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 2)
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 3)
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _make_ts_history(with_current_user=True)
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "x")
    assert ok is False and "不在最近1次迭代精简窗口内" in msg and "偏移0次迭代" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "注入已精简", force=True)
    assert ok is True and h._messages[7]["content"] == f"[{D} 10:00:21] 注入已精简"
    assert "force强制精简" in msg


def test_compact_by_ts_errors_and_multimodal(monkeypatch):
    """格式错误/部位非法/未找到报错；空 replace 回退占位；多模态 user 替换为纯文本（附件清除）"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 3)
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


def test_force_on_restored_history_without_window():
    """恢复的历史（无迭代边界/窗口为空）：非 force 报无窗口并提示 force；force 可精简；
    id 模式下当前迭代（mark 之后）的结果 force 仍不可精简"""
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
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    tool = CompactTool()
    props = tool.parameters["properties"]
    assert props["part"]["enum"] == ["user", "thinking", "output", "tool"]
    assert props["force"]["type"] == "boolean"
    assert tool.parameters["required"] == ["replace"]
    assert "ts=" in tool.description and "加force无限制" in tool.description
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


# ==================== 上下文达 80% 一次性提醒 ====================


def _make_check_engine(monkeypatch, threshold=320000):
    fake_om = types.SimpleNamespace(write_output=lambda **kw: None)
    monkeypatch.setattr("peng.llm.tool_engine.get_output_manager", lambda: fake_om)
    eng = object.__new__(ToolExecutionEngine)
    eng.llm = SimpleNamespace(thinking_type=None, provider_config=None)
    eng.task_manager = types.SimpleNamespace(get_task=lambda tid: {"content": "", "progress": 50})
    eng._task_id = 3653
    eng._iteration = 0
    eng._last_context_tight_iter = -1_000_000
    eng._compact_force_hint_shown = False
    return eng


def _hints(h) -> list[str]:
    out = []
    for m in h._messages:
        if m.get("role") == "user":
            plain = _ANSI_RE.sub("", MessageHistory._content_text(m.get("content")))
            if ToolExecutionEngine._COMPACT_FORCE_HINT_MARK in plain:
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


def test_hint_skipped_when_history_already_has_marker(monkeypatch):
    """恢复的历史已含提醒标记（resume/新进程）：run_stream 据此播种标记 → 不重复注入"""
    h = MessageHistory()
    h.add_user(f"[{D} 10:00:00] 恢复的任务", merge=False)
    h._messages[0]["content"] += "\n⚠️  【上下文80%提醒】事务#3653上下文紧张：..."
    h._prompt_tokens = 300000
    eng = _make_check_engine(monkeypatch)
    # run_stream 启动时的播种行为（风主#17298）
    eng._compact_force_hint_shown = eng._history_has_compact_force_hint(h)
    assert eng._compact_force_hint_shown is True
    eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1


def test_hint_rearmed_after_below_60_percent(monkeypatch):
    """风主#17298：精简后上下文回落到阈值60%以下 → 清除已提醒标记，再次到80%可再次提醒"""
    MARK = ToolExecutionEngine._COMPACT_FORCE_HINT_MARK

    def count() -> int:  # 同迭代 add_user 会合并，按标记出现次数计数
        return sum(x.count(MARK) for x in _hints(h))

    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 260000  # 81%
    eng = _make_check_engine(monkeypatch)
    eng.check_progress_and_compact(320000, h)
    assert count() == 1 and eng._compact_force_hint_shown is True
    # 仍在 60%~80% 之间（63%）：不重复提醒也不清除
    h._prompt_tokens = 200000
    eng.check_progress_and_compact(320000, h)
    assert count() == 1 and eng._compact_force_hint_shown is True
    # 回落到 60% 以下（56%）：清除已提醒标记
    h._prompt_tokens = 180000
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_force_hint_shown is False and count() == 1
    # 再次升到 80% 以上：可再次提醒（即使历史中旧提醒消息仍在）
    h._prompt_tokens = 265000
    eng.check_progress_and_compact(320000, h)
    assert count() == 2 and eng._compact_force_hint_shown is True
    # 未再回落 → 不再重复
    eng.check_progress_and_compact(320000, h)
    assert count() == 2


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
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(0.7, 0.4))
    assert eng._compact_hint_ratios() == (0.7, 0.4)
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(2, 0.9))
    assert eng._compact_hint_ratios() == (0.8, 0.6)  # high非法回退0.8 → low 0.9>=0.8 → 钳制0.6
    # 自定义 0.7/0.4：70% 触发，40% 以下清除
    monkeypatch.setattr("peng.llm.tool_engine.load_config", lambda: _cfg(0.7, 0.4))
    assert eng._compact_hint_ratios() == (0.7, 0.4)
    h = MessageHistory()
    h.add_user("任务", merge=False)
    h._prompt_tokens = 230000  # 72% ≥ 70%
    eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1
    h._prompt_tokens = 130000  # 41%（未低于40%）：不清除
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_force_hint_shown is True
    h._prompt_tokens = 120000  # 37.5% < 40%：清除
    eng.check_progress_and_compact(320000, h)
    assert eng._compact_force_hint_shown is False


def test_hint_with_over_threshold_both_once(monkeypatch):
    """超阈值时：80% 提醒仍只一次，restart 型提醒按每3轮节流照常"""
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
