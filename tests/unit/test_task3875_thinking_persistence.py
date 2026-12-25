"""事务#3875：thinking_persistence=false 的 "thinking" 类型 provider（GLM-5.x）不再回传历史思考

根因（#3874 实测）：z-glm5.4 响应带 reasoning_content 字段被配为 thinking_type="thinking"，
to_api_format 据此 keep_reasoning=True，把退化思考逐轮原样回传——72 字符
"I'm repeating myself. Let me stop thinking and give a direct answer now." 字节级相同回传 144 轮，
模型被自身复读模式 priming，tool 结果再长也不读，22 次死循环提示全部无效。
修复：
  1. to_api_format/estimate_tokens 新增 thinking_persistence 参数（默认 True，DeepSeek 行为不变）
  2. ToolEngine._provider_thinking_persistence() 读 provider_config；_keeps_reasoning_in_context 同口径
  3. _break_reasoning_priming()：跨轮死循环检测触发时清空回传 reasoning，删除 prompt 里的 priming 样本
"""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from peng.llm import tool_engine  # noqa: E402
from peng.llm.tool_engine import MessageHistory, ToolExecutionEngine  # noqa: E402

_BODY_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] (?:thinking: |output: )?")
DEGENERATE = "I'm repeating myself. Let me stop thinking and give a direct answer now."


def _body(text) -> str:
    return _BODY_RE.sub("", str(text or ""))


def _loop_history(rounds: int = 3) -> MessageHistory:
    """复现 #3874：每轮 reasoning 字节级相同的退化思考 + 变化的 read 参数 + 冗长 tool 结果"""
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("根治 mpool 崩溃", merge=False)
    for i in range(rounds):
        cid = f"c{i}"
        h.add_assistant(
            "",
            tool_calls=[
                {
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": json.dumps({"filePath": "/x/mpool.cpp", "offset": 2470 + 80 * i}),
                    },
                }
            ],
            _reasoning=DEGENERATE,
        )
        h.add_tool_result(cid, "read", f"📄 第{i}段代码" + "x" * 2800, add_timestamp=False)
    # thinking-only + 普通 assistant 分离存储路径
    h.add_thinking(DEGENERATE)
    h.add_assistant("最终回答")
    return h


def _assistant_msgs(out: list[dict]) -> list[dict]:
    return [m for m in out if m.get("role") == "assistant"]


def _make_engine(provider_config: dict, thinking_type: str | None) -> ToolExecutionEngine:
    te = ToolExecutionEngine.__new__(ToolExecutionEngine)  # 跳过 __init__
    te.llm = SimpleNamespace(provider_config=provider_config, thinking_type=thinking_type)
    return te


# ==================== 1. to_api_format：GLM（thinking_persistence=False）不回传 ====================


def test_glm_strips_degenerate_reasoning_like_thinking_type_none():
    h = _loop_history()
    glm = h.to_api_format(thinking_type="thinking", thinking_persistence=False, apply_system_prompt_as_user=False)
    none = h.to_api_format(thinking_type=None, apply_system_prompt_as_user=False)
    # 与已验证的 thinking_type=None 路径完全一致：不含任何 reasoning_content（含空串）
    assert "reasoning_content" not in json.dumps(glm, ensure_ascii=False)
    assert DEGENERATE not in json.dumps(glm, ensure_ascii=False)
    assert glm == none
    # 结构完整：tool_calls 与 tool 结果保留、无 thinking-only 消息、无孤立 tool 消息
    # （system 提示词形态由 llm.system_prompt_as_user_mode 决定，environment-dependent，不断言其 role）
    roles = [m["role"] for m in glm]
    assert roles[-7:] == ["assistant", "tool"] * 3 + ["assistant"]
    assert set(roles[:-7]) <= {"system", "user"}
    assert all(m.get("tool_calls") for m in _assistant_msgs(glm)[:-1])
    assert _body(_assistant_msgs(glm)[-1]["content"]) == "最终回答"


def test_glm_param_default_true_keeps_deepseek_behavior():
    """默认 thinking_persistence=True：DeepSeek 风格保持原样（回传 + 补空串）"""
    h = _loop_history(rounds=1)
    h.add_assistant("无思考的普通回复")  # 触发事务#1997 补空串
    out = h.to_api_format(thinking_type="thinking")
    a = _assistant_msgs(out)
    assert a[0]["reasoning_content"] == DEGENERATE
    assert a[-1]["reasoning_content"] == ""  # DeepSeek 要求键存在
    assert _body(a[1]["content"]) == "最终回答" and a[1]["reasoning_content"] == DEGENERATE


def test_glm_no_empty_string_backfill():
    """thinking_persistence=False 时不补 reasoning_content=""（与 GLM-5.2 已验证路径一致）"""
    h = MessageHistory()
    h.add_system("sys")
    h.add_user("q", merge=False)
    h.add_assistant("无思考的普通回复")
    out = h.to_api_format(thinking_type="thinking", thinking_persistence=False)
    assert all("reasoning_content" not in m for m in out)


def test_preserve_thinking_still_wins_over_persistence_false():
    """preserve_thinking=True（qwen 模板）不受 thinking_persistence 影响"""
    h = _loop_history(rounds=1)
    out = h.to_api_format(thinking_type="chat_template_kwargs", thinking_persistence=False, preserve_thinking=True)
    assert _assistant_msgs(out)[0]["reasoning_content"] == DEGENERATE


# ==================== 2. estimate_tokens 同口径 ====================


def test_estimate_tokens_excludes_reasoning_for_glm():
    h = _loop_history()
    off = h.estimate_tokens(thinking_type="thinking", thinking_persistence=False)
    on = h.estimate_tokens(thinking_type="thinking", thinking_persistence=True)
    none = h.estimate_tokens(thinking_type=None)
    assert off == none
    assert on > off


# ==================== 3. ToolEngine helper / 中心谓词 ====================


@pytest.mark.parametrize(
    "cfg,thinking_type,expected",
    [
        ({"thinking_persistence": False}, "thinking", False),  # z-glm5.4
        ({}, "thinking", True),  # DeepSeek 默认
        ({"thinking_persistence": True}, "thinking", True),
        ({"thinking_persistence": False, "preserve_thinking": True}, "thinking", True),  # preserve 优先
        ({"thinking_persistence": True}, None, False),  # 非 thinking 类型本就不回传
        (None, "thinking", True),  # provider_config 缺失按默认
    ],
)
def test_provider_thinking_persistence_and_keeps_reasoning(cfg, thinking_type, expected):
    te = _make_engine(cfg, thinking_type)
    assert te._provider_thinking_persistence() is (cfg.get("thinking_persistence", True) if cfg else True)
    assert te._keeps_reasoning_in_context() is expected


def test_z_glm54_provider_config_disables_persistence():
    """真实配置：所有 glm 模型的 provider 必须 thinking_persistence=false"""
    cfg = json.loads((ROOT / "config" / "peng.json").read_text(encoding="utf-8"))
    found = []

    def walk(o):
        if isinstance(o, dict):
            model = str(o.get("model", ""))
            if "glm" in model.lower() and ("thinking_type" in o or "thinking_persistence" in o):
                found.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(cfg)
    assert found, "配置中未找到 glm provider"
    for p in found:
        assert p.get("thinking_persistence") is False, f"{p.get('model')} 必须显式 thinking_persistence=false"


# ==================== 4. _break_reasoning_priming：死循环干预 ====================


class _OutputStub:
    def __init__(self):
        self.lines = []

    def write_output(self, task_id, content, source="system"):
        self.lines.append((task_id, content, source))


def test_break_priming_clears_reasoning_when_fed_back(monkeypatch):
    stub = _OutputStub()
    monkeypatch.setattr(tool_engine, "get_output_manager", lambda: stub)
    te = _make_engine({"thinking_persistence": True}, "thinking")  # DeepSeek 风格：回传
    h = _loop_history(rounds=144)
    before = json.dumps(h.to_api_format(thinking_type="thinking"), ensure_ascii=False)
    assert before.count(DEGENERATE) == 145  # 144 轮 + 1 条 thinking-only
    assert te._break_reasoning_priming(3874, h, "测试触发") is True
    after = json.dumps(h.to_api_format(thinking_type="thinking"), ensure_ascii=False)
    assert DEGENERATE not in after
    # content/tool_calls 完整保留；DeepSeek 口径：键存在且为空串
    a = _assistant_msgs(h.to_api_format(thinking_type="thinking"))
    assert all(m["reasoning_content"] == "" for m in a)
    assert len(a) == 145 and all(m.get("tool_calls") for m in a[:-1])
    assert _body(a[-1]["content"]) == "最终回答"
    assert stub.lines and stub.lines[0][0] == 3874 and "死循环干预" in stub.lines[0][1]


def test_break_priming_noop_when_not_fed_back(monkeypatch):
    stub = _OutputStub()
    monkeypatch.setattr(tool_engine, "get_output_manager", lambda: stub)
    te = _make_engine({"thinking_persistence": False}, "thinking")  # GLM：本就不回传
    h = _loop_history(rounds=3)
    assert te._break_reasoning_priming(1, h, "测试") is False
    assert not stub.lines
    # 存储的历史（供输出文件/compact 寻址/审计）不动：3 轮 + 1 条 thinking-only 共 4 份退化思考仍在
    stored = [m for m in h._messages if m.get("role") == "assistant"]
    kept = [m["reasoning_content"] for m in stored if m.get("reasoning_content")]
    assert kept == [DEGENERATE] * 4


def test_break_priming_survives_exception():
    te = _make_engine({"thinking_persistence": True}, "thinking")
    assert te._break_reasoning_priming(1, object(), "坏history") is False
