#!/usr/bin/env python3
"""事务#3653：消息时间戳/标记 + compact 按 ts+part 精简任意内容 + 80% 一次性提醒

需求：
1. tool_engine.py 为每个 history 迭代的 user、assistant 添加时间戳，thinking 和正式输出
   添加 "thinking:" / "output:" 标记
2. compact 工具提供以时间戳和标记精简替换指定内容：不加 force 只针对 N 个迭代以内，
   加 force 无限制（force 本身在 test_task2114_compact.py 按 id 寻址测试）
3. 上下文达 llm.compact_threshold 的 80% 时提醒**一次**大模型可用 compact force 精简历史

覆盖：
- add_user / add_thinking / add_assistant 的时间戳与标记格式；合并不加戳；多模态写首个 text part；
  from_api_format 恢复不二次加戳
- get_compact_window 按"迭代批次"计数（并行工具调用一批多条 tool 消息仍算一个迭代）
- compact_by_ts：user/thinking/output/tool 寻址、分钟精度、多命中取最后一条、窗口/force、
  替换保留时间戳与标记、多模态 user 替换为纯文本、格式错误/未找到报错
- CompactTool：id 与 ts 二选一路由、part 枚举、缺参报错
- check_progress_and_compact：80% 触发一次、不重复、历史含标记不注入、<80% 不触发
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


def _tc(call_id: str, name: str = "read") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


# ==================== 时间戳 / thinking·output 标记 ====================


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
    assert re.match(_TS_RE, h._messages[-1]["content"][0]["text"])
    assert h._messages[-1]["content"][1] == parts_no_text[0]
    # 恢复（from_api_format → add_user(add_timestamp=False)）：不二次加戳
    restored = MessageHistory()
    restored.from_api_format(h.to_api_format(vision=True))
    assert restored._messages[0]["content"] == h._messages[0]["content"]
    assert restored._messages[-2]["content"][0]["text"] == parts[0]["text"]
    # 合并语义在恢复后保持（同迭代合并的整条消息原样）
    assert restored._messages[0]["content"].count("[20") == 1


_TS_ONLY_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]")


def test_add_assistant_and_thinking_marks():
    """add_assistant 正文 "[ts] output: "；_reasoning 纯文本（不带头部，事务#3657）；
    纯 tool_calls 轮仅有 "[ts] output:" 头部；空响应保持空content；add_thinking 纯文本"""
    h = MessageHistory()
    h.add_assistant("正式回答", _reasoning="思考过程")
    c = h._messages[0]["content"]
    assert re.fullmatch(r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] output: 正式回答", c)
    assert h._messages[0]["reasoning_content"] == "思考过程"
    h.add_assistant("", tool_calls=[_tc("c1", "bash")])
    assert re.fullmatch(
        r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] output:", h._messages[1]["content"]
    )
    assert "reasoning_content" not in h._messages[1]
    h.add_assistant("", tool_calls=[_tc("c2")], _reasoning="合并思考")
    assert h._messages[2]["reasoning_content"] == "合并思考"
    assert _TS_ONLY_RE.match(h._messages[2]["content"])
    h.add_assistant("")  # 空响应（无tool_calls）保持空content，不写头部
    assert h._messages[3]["content"] == ""
    h.add_thinking("独立思考")
    assert h._messages[4]["reasoning_content"] == "独立思考"
    assert h._messages[4][MessageHistory._THINKING_ONLY] is True
    # 非 DeepSeek 截断：截断提示在最前（无时间戳/标记头部）
    h.add_thinking("\n".join(f"line{i}" for i in range(400)))
    assert h._messages[5]["reasoning_content"].startswith("[已截断前")


def test_echoed_headers_stripped_on_input():
    """模型回显历史头部（含嵌套链、幻觉时间戳）：入历史前剥离，防止逐轮嵌套（事务#3657）"""
    h = MessageHistory()
    echoed = f"[{D} 05:04:27] thinking: [{D} 05:04:26] thinking: [{D} 05:04:25] thinking: Confirmed:\n- item"
    h.add_thinking(echoed, is_deepseek=True)
    assert h._messages[0]["reasoning_content"] == "Confirmed:\n- item"
    h.add_assistant(
        f"[{D} 05:04:28] output: [{D} 05:04:27] output: 回答",
        _reasoning=f"[{D} 05:04:28] thinking: 思考",
    )
    assert re.fullmatch(
        r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] output: 回答", h._messages[1]["content"]
    )
    assert h._messages[1]["reasoning_content"] == "思考"
    # 非回显的正常内容不受影响
    h.add_assistant("[系统提示] 普通回答")
    assert h._messages[2]["content"].endswith("output: [系统提示] 普通回答")
    # 回显剥离先于截断（否则截断提示占据开头导致漏剥）
    h.add_thinking(f"[{D} 05:04:30] thinking: " + "\n".join(f"l{i}" for i in range(400)))
    t = h._messages[3]["reasoning_content"]
    assert t.startswith("[已截断前") and "thinking:" not in t.split("\n")[1]


def test_restore_cleans_nested_headers():
    """恢复事故期间持久化的上下文：reasoning 头部链全剥；content 保留首个 output 头部、剥离其后链"""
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
    assert h._messages[2]["content"] == f"[{D} 05:04:24] output: 回答"
    assert h._messages[3].get("reasoning_content", "") == ""  # 纯回显剥空
    assert h._messages[3]["content"] == ""
    # 再序列化/恢复稳定（不叠加）
    h2 = MessageHistory()
    h2.from_api_format(h.to_api_format(thinking_type="thinking"))
    assert h2._messages[2]["content"] == h._messages[2]["content"]


def test_roundtrip_keeps_marks_single_copy():
    """to_context → from_str 往返：时间戳/标记原样保留且不叠加；thinking 不带头部"""
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("任务", merge=False)
    h.add_assistant("回答", _reasoning="思考")
    ctx = h.to_context(thinking_type="thinking")
    h2 = MessageHistory()
    assert h2.from_str(__import__("json").dumps(ctx, ensure_ascii=False))
    assert h2.to_api_format(thinking_type="thinking") == h.to_api_format(thinking_type="thinking")
    # 恢复时"thinking+content无tool_calls"拆分为两条消息，时间戳/标记原样且不叠加
    restored_asst = [m for m in h2._messages if m.get("role") == "assistant"]
    assert sum(m.get("content", "").count("output: ") for m in restored_asst) == 1
    assert sum(bool(m.get("reasoning_content")) for m in restored_asst) == 1
    assert all("thinking: " not in m.get("reasoning_content", "") for m in restored_asst)
    assert h2._messages[0]["content"] == h._messages[0]["content"]  # user 恢复不二次加戳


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
    assert start == 1, "窗口起点应为迭代1的起始边界（覆盖两个工具迭代）"
    assert h._messages[start].get("tool_calls")
    first_tool_idx = next(i for i, m in enumerate(h._messages) if m.get("role") == "tool")
    assert start <= first_tool_idx < end
    # N=1 仅最近一批（迭代2）
    s1, _ = h.get_compact_window(1)
    assert s1 == h._iteration_marks[1]


# ==================== compact_by_ts：按时间戳+部位精简任意消息 ====================

D = "2026-12-22"


def _make_ts_history(with_current_user: bool = False) -> MessageHistory:
    """三轮迭代（固定时间戳）：
    迭代1: user 10:00:00 / assistant 10:00:01（thinking+output+tool_calls）/ tool 10:00:02
    迭代2: assistant 10:00:10（output+tool_calls）/ tool 10:00:11 / user 10:00:12
    迭代3（当前）: assistant(compact tool_calls) [+ 当前迭代注入 user 10:00:21]
    """
    h = MessageHistory()
    h._messages = [
        {"role": "user", "content": f"[{D} 10:00:00] 任务描述（很长）"},
        {
            "role": "assistant",
            "content": f"[{D} 10:00:01] output: 正式输出（很长）",
            "reasoning_content": f"[{D} 10:00:01] thinking: 思考（很长）",
            "tool_calls": [_tc("c1", "bash")],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "bash",
            "content": f"[{D} 10:00:02] 大量输出\n 请用compact工具清理或精简，id 1234，尽量节省上下文空间！",
        },
        {
            "role": "assistant",
            "content": f"[{D} 10:00:10] output: 第二轮输出",
            "tool_calls": [_tc("c2", "read")],
        },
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


def test_compact_by_ts_parts_replace_keeps_marks(monkeypatch):
    """N=1（窗口=迭代2）：output/tool/user 可按 ts+part 精简，替换保留原时间戳与标记"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _make_ts_history()
    orig_len = len(h._messages[3]["content"])
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", "output", "已精简：第二轮输出")
    assert ok is True, msg
    assert h._messages[3]["content"] == f"[{D} 10:00:10] output: 已精简：第二轮输出"
    assert msg.startswith(f"已精简：[{D} 10:00:10] output消息（消息#3），从{orig_len}字符精简到")
    assert "force" not in msg
    # tool_calls 与 tool 结果不受影响
    assert h._messages[3]["tool_calls"][0]["id"] == "c2"

    ok, msg = h.compact_by_ts(f"[{D} 10:00:11]", "tool", "内容已精简")  # 带方括号也可
    assert ok is True and h._messages[4]["content"] == f"[{D} 10:00:11] 内容已精简"

    ok, msg = h.compact_by_ts(f"{D} 10:00:12", "user", "提醒已精简")
    assert ok is True and h._messages[5]["content"] == f"[{D} 10:00:12] 提醒已精简"
    assert msg.startswith(f"已精简：[{D} 10:00:12] user消息（消息#5），从")


def test_compact_by_ts_part_default_matches_body_not_thinking(monkeypatch):
    """part 缺省：匹配任意正文（user/assistant output/tool），不含 thinking"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", None, "缺省部位")
    assert ok is True and h._messages[3]["content"] == f"[{D} 10:00:10] output: 缺省部位"
    assert "正文消息" in msg
    # 该 assistant 无 reasoning_content：part=thinking → 未找到
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", "thinking", "x")
    assert ok is False and "未找到" in msg


def test_compact_by_ts_minute_precision_multiple_matches(monkeypatch):
    """分钟级 ts：匹配该分钟内任意秒，多个命中取最后一条并在结果中说明"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 3)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"{D} 10:00:0", None, "x")  # 非法：秒须两位或缺省
    assert ok is False and "ts 格式" in msg
    # 分钟级 10:00 → 正文候选（user0/assistant1/tool2/assistant3/tool4/user5），取最后一条 user5
    ok, msg = h.compact_by_ts(f"{D} 10:00", "user", "用户消息已精简")
    assert ok is True, msg
    assert h._messages[5]["content"] == f"[{D} 10:00:12] 用户消息已精简"
    assert h._messages[0]["content"].endswith("任务描述（很长）")
    assert "同时间戳命中2条" in msg


def test_compact_by_ts_window_and_force_unlimited(monkeypatch):
    """非 force：窗口外拒绝并提示 force；force 无限制（含当前迭代注入的 user 消息）"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = _make_ts_history(with_current_user=True)
    # 迭代1（窗口外）的 thinking
    ok, msg = h.compact_by_ts(f"{D} 10:00:01", "thinking", "思考已精简")
    assert ok is False
    assert "不在最近1次迭代精简窗口内" in msg and "force=true" in msg and "偏移2次迭代" in msg
    assert h._messages[1]["reasoning_content"].endswith("思考（很长）")
    # thinking 以同一轮 output 头部的 ts 寻址；替换为纯文本（不带头部）
    ok, msg = h.compact_by_ts(f"{D} 10:00:01", "thinking", "思考已精简", force=True)
    assert ok is True and "force强制精简" in msg and "偏移2次迭代" in msg
    assert msg.startswith(f"已精简：[{D} 10:00:01] thinking消息（消息#1），从")
    assert h._messages[1]["reasoning_content"] == "思考已精简"
    # 同一 assistant 的 output 单独精简（部位互不影响）
    ok, _ = h.compact_by_ts(f"{D} 10:00:01", "output", "输出已精简", force=True)
    assert ok is True and h._messages[1]["content"] == f"[{D} 10:00:01] output: 输出已精简"
    assert h._messages[1]["reasoning_content"] == "思考已精简"
    # 迭代1 的任务 user 消息（窗口外）：force 可精简
    ok, _ = h.compact_by_ts(f"{D} 10:00:00", "user", "任务已精简", force=True)
    assert ok is True and h._messages[0]["content"] == f"[{D} 10:00:00] 任务已精简"
    # 当前迭代注入的 user 消息（最后一次 mark 之后）：非 force 拒绝，force 可精简
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "x")
    assert ok is False and "不在最近1次迭代精简窗口内" in msg and "偏移0次迭代" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:21", "user", "注入已精简", force=True)
    assert ok is True and h._messages[7]["content"] == f"[{D} 10:00:21] 注入已精简"
    assert "force强制精简" in msg


def test_compact_by_ts_thinking_separate_and_header_only(monkeypatch):
    """thinking 经同一轮 output 头部 ts 寻址：分离存储的 thinking-only（紧邻其前）、纯 tool_calls
    轮（仅头部）均可；该轮无思考 → 未找到；仅头部的轮 part=output 可补写正文"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 1)
    h = MessageHistory()
    h._messages = [
        {
            "role": "assistant",
            "reasoning_content": "独立思考",
            MessageHistory._THINKING_ONLY: True,
        },  # 0
        {
            "role": "assistant",
            "content": f"[{D} 10:00:10] output: 第二轮输出",
            "tool_calls": [_tc("c2")],
        },  # 1
        {
            "role": "tool",
            "tool_call_id": "c2",
            "name": "read",
            "content": f"[{D} 10:00:11] 文件内容",
        },  # 2
        {
            "role": "assistant",
            "content": f"[{D} 10:00:12] output:",
            "tool_calls": [_tc("c3")],
            "reasoning_content": "头部轮思考",
        },  # 3（纯tool_calls轮：仅头部）
        {"role": "tool", "tool_call_id": "c3", "name": "read", "content": f"[{D} 10:00:13] 内容"},
        {
            "role": "assistant",
            "content": f"[{D} 10:00:14] output:",
            "tool_calls": [_tc("c4")],
        },  # 5 无思考
        {"role": "tool", "tool_call_id": "c4", "name": "read", "content": f"[{D} 10:00:15] 内容"},
        {"role": "assistant", "content": "", "tool_calls": [_tc("c9", "compact")]},  # 7 当前
    ]
    h._iteration_marks = [0, 7]
    # 分离存储的 thinking-only：用其后 assistant 的 output 头部 ts 寻址
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", "thinking", "思考已精简")
    assert ok is True, msg
    assert msg.startswith(f"已精简：[{D} 10:00:10] thinking消息（消息#0），从4字符精简到5字符")
    assert h._messages[0]["reasoning_content"] == "思考已精简"
    # 纯 tool_calls 轮（仅头部）的 reasoning：同消息
    ok, _ = h.compact_by_ts(f"{D} 10:00:12", "thinking", "x")
    assert ok is True and h._messages[3]["reasoning_content"] == "x"
    assert h._messages[3]["content"] == f"[{D} 10:00:12] output:"  # 头部不动
    # 仅头部的轮 part=output：补写正文（保留时间戳与标记）
    ok, _ = h.compact_by_ts(f"{D} 10:00:12", "output", "补充正文")
    assert ok is True and h._messages[3]["content"] == f"[{D} 10:00:12] output: 补充正文"
    # 该轮无思考（前一条不是 thinking-only）→ 未找到
    ok, msg = h.compact_by_ts(f"{D} 10:00:14", "thinking", "x")
    assert ok is False and "未找到" in msg
    # part 缺省：仅头部的 output 也算正文候选
    ok, _ = h.compact_by_ts(f"{D} 10:00:14", None, "缺省部位")
    assert ok is True and h._messages[5]["content"] == f"[{D} 10:00:14] output: 缺省部位"


def test_compact_by_ts_errors_and_multimodal(monkeypatch):
    """格式错误/部位非法/未找到报错；空 replace 回退占位；多模态 user 替换为纯文本（附件清除）"""
    monkeypatch.setattr(MessageHistory, "_compact_window_iterations", lambda self: 3)
    h = _make_ts_history()
    ok, msg = h.compact_by_ts(f"{D}", "output", "x")
    assert ok is False and "ts 格式" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:01", "brain", "x")
    assert ok is False and "part 只能" in msg
    ok, msg = h.compact_by_ts(f"{D} 11:00:00", "output", "x")
    assert ok is False and "未找到" in msg and "id 寻址" in msg
    ok, _ = h.compact_by_ts(f"{D} 10:00:10", "output", "   ")
    assert ok is True
    assert (
        h._messages[3]["content"]
        == f"[{D} 10:00:10] output: {MessageHistory._COMPACTED_PLACEHOLDER}"
    )
    # 多模态 user 消息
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
    # 既无 id 也无 ts
    r2 = asyncio.run(tool.execute(replace="x"))
    assert r2.startswith("错误：需要 id")
    # ts 优先于 id
    r3 = asyncio.run(
        tool.execute(id="1234", ts=f"{D} 10:00:01", part="thinking", replace="y", force="true")
    )
    assert r3.startswith("已精简") and h._messages[1]["reasoning_content"] == "y"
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
    # 81% 未超阈值：不触发 restart 型 context_too_large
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
    """恢复的历史已含提醒标记（resume/新进程）：不再重复注入"""
    h = MessageHistory()
    h.add_user(f"[{D} 10:00:00] 恢复的任务", merge=False)
    h._messages[0]["content"] += "\n⚠️  【上下文80%提醒】事务#3653上下文紧张：..."
    h._prompt_tokens = 300000
    eng = _make_check_engine(monkeypatch)
    eng.check_progress_and_compact(320000, h)
    assert len(_hints(h)) == 1
    assert eng._compact_force_hint_shown is True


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
    if bad in ("", None):
        r = asyncio.run(tool.execute(ts=bad, replace="x"))
        assert r.startswith("错误：需要 id")
    else:
        r = asyncio.run(tool.execute(ts=bad, replace="x"))
        assert "ts 格式" in r


def test_force_on_restored_history_without_window():
    """恢复的历史（无迭代边界 / 窗口为空）：非 force 报无窗口并提示 force；force 可精简；
    id 模式下当前迭代（mark 之后）的结果 force 仍不可精简"""
    h = _make_ts_history()
    h._iteration_marks = []  # 恢复的历史尚无 mark
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", "output", "x")
    assert ok is False and "不存在可精简" in msg and "force=true" in msg
    ok, msg = h.compact_by_ts(f"{D} 10:00:10", "output", "恢复后精简", force=True)
    assert ok is True and "force强制精简" in msg
    assert h._messages[3]["content"] == f"[{D} 10:00:10] output: 恢复后精简"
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
