#!/usr/bin/env python3
"""事务#3328：llm.system_prompt_as_user 系统提示词转用户提示词

需求：
- config/peng.json llm 添加 system_prompt_as_user 选项，把系统提示词
  （history.add_system 注入的 _system_message）在发送 LLM 请求时转为
  上下文用户提示词第一项。
- 可选值：off/false/no=不改；on/true/yes=系统提示词改为用户提示词第一项
  （不发送 system role）；copy/duplicate=系统提示词复制一份为用户提示词
  第一项（system role 保留 + 第一条 user 消息为副本）。
- 默认值 true。

实现（事务#3328）：
- 转换在 MessageHistory.to_api_format 输出层应用（apply_system_prompt_as_user
  参数默认 True），发送与持久化（to_context）同样应用：上下文第一条就是
  转换后形态（task.context 中 user 第一项即系统提示词）。
- 恢复（from_api_format）：copy 模式持久化的 user 副本（首条与 _system_message
  全等）跳过去重，再序列化重新复制不重复；on 模式首条 user（系统提示词）独立
  成消息并把 _user_merge_floor 提升到1，禁止后续 user 消息合并进来。
- get_system() 兜底：on 模式恢复后 _system_message 为空，从首条 user 读取
  系统提示词（provider 路由/预热依赖）。
- client.get_system_prompt 兼容转换后的第一条 user 消息
  （fetch_providers 路由 @provider 标记匹配依赖系统提示词内容）。
- tool_engine history diff 增量检测 _fmt_key 纳入模式，防热改配置误报。

覆盖：
- 配置层：LLMConfig 默认值 + get_system_prompt_as_user_mode 归一化（含布尔兼容）
- 序列化层：to_api_format 三模式转换 + 无系统消息时不受影响
- 持久化层：to_context 规范格式；copy/on 模式持久化→恢复→再序列化不重复
- client 层：get_system_prompt 三场景兼容
- 真实配置：config/peng.json 显式 system_prompt_as_user: true
"""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import peng.llm.client as client_mod
import peng.llm.tool_engine as tool_engine
from peng.llm.client import GLMClient  # noqa: E402
from peng.llm.tool_engine import MessageHistory  # noqa: E402
from peng.config.loader import LLMConfig  # noqa: E402

# ==================== 配置层 ====================


def test_default_value():
    """默认 "true"（on 模式）"""
    cfg = LLMConfig()
    assert cfg.system_prompt_as_user == "true"
    assert cfg.get_system_prompt_as_user_mode() == "on"


def test_mode_normalization():
    """可选值归一化：off/false/no→off；on/true/yes→on；copy/duplicate→copy；未知→on"""
    cases = {
        "off": "off",
        "false": "off",
        "no": "off",
        "OFF": "off",
        "Off": "off",
        False: "off",
        "on": "on",
        "true": "on",
        "yes": "on",
        "YES": "on",
        "True": "on",
        True: "on",
        "": "on",  # 空/未知值按默认 true 处理
        "xxx": "on",
        " copy ": "copy",
        "duplicate": "copy",
        "Duplicate": "copy",
    }
    for raw, expected in cases.items():
        actual = LLMConfig(system_prompt_as_user=raw).get_system_prompt_as_user_mode()
        assert actual == expected, f"system_prompt_as_user={raw!r} → {actual} != {expected}"


# ==================== to_api_format 三模式 ====================

# 事务#3653：user/assistant 正文前置 "[时间戳] "（assistant 另带 output: 标记），比较前剥离
_TS_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] (?:thinking: |output: )?")


def _no_ts(msg: dict) -> dict:
    out = dict(msg)
    if isinstance(out.get("content"), str):
        out["content"] = _TS_RE.sub("", out["content"])
    return out


def _make_history() -> MessageHistory:
    h = MessageHistory()
    h.add_system("SYSTEM_PROMPT")
    h.add_user("USER_INPUT")
    h.add_assistant("ASSISTANT_REPLY")
    return h


def _patch_engine_mode(monkeypatch, mode: str) -> None:
    fake = SimpleNamespace(llm=SimpleNamespace(get_system_prompt_as_user_mode=lambda: mode))
    monkeypatch.setattr(tool_engine, "load_config", lambda: fake)


def test_api_format_off(monkeypatch):
    """off：原行为，系统提示词保持 system role"""
    _patch_engine_mode(monkeypatch, "off")
    msgs = _make_history().to_api_format()
    assert msgs[0]["role"] == "system"
    assert msgs[0]["content"] == "SYSTEM_PROMPT"
    assert _no_ts(msgs[1]) == {"role": "user", "content": "USER_INPUT"}
    assert _no_ts(msgs[2]) == {"role": "assistant", "content": "ASSISTANT_REPLY"}


def test_api_format_on(monkeypatch):
    """on：系统提示词改为上下文用户提示词第一项（不发送 system role）"""
    _patch_engine_mode(monkeypatch, "on")
    msgs = _make_history().to_api_format()
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "SYSTEM_PROMPT"
    assert _no_ts(msgs[1]) == {"role": "user", "content": "USER_INPUT"}
    assert _no_ts(msgs[2]) == {"role": "assistant", "content": "ASSISTANT_REPLY"}
    assert not any(m["role"] == "system" for m in msgs)


def test_api_format_copy(monkeypatch):
    """copy：system role 保留 + 复制一份为第一条 user 消息"""
    _patch_engine_mode(monkeypatch, "copy")
    msgs = _make_history().to_api_format()
    assert msgs[0] == {"role": "system", "content": "SYSTEM_PROMPT"}
    assert msgs[1] == {"role": "user", "content": "SYSTEM_PROMPT"}
    assert _no_ts(msgs[2]) == {"role": "user", "content": "USER_INPUT"}
    assert _no_ts(msgs[3]) == {"role": "assistant", "content": "ASSISTANT_REPLY"}


def test_no_system_message_untouched(monkeypatch):
    """无系统提示词时三模式均不添加额外消息"""
    for mode in ("off", "on", "copy"):
        _patch_engine_mode(monkeypatch, mode)
        h = MessageHistory()
        h.add_user("ONLY_USER")
        msgs = h.to_api_format()
        assert len(msgs) == 1 and _no_ts(msgs[0]) == {"role": "user", "content": "ONLY_USER"}, mode


# ==================== 事务#3328修复：任务上下文注入判断（_restored_from_context） ====================


def test_restored_flag_fresh_start():
    """fresh start：新history标志False → engine注入任务上下文/消息链"""
    h = MessageHistory()
    assert h._restored_from_context is False


def test_on_mode_fresh_start_messages_nonempty_but_not_restored(monkeypatch):
    """核心bug修复验证：on模式_prepare_prompt注入系统提示词后_messages非空，
    但_restored_from_context仍False → engine判断注入任务上下文（原len==0判断失效）"""
    _patch_engine_mode(monkeypatch, "on")
    h = MessageHistory()
    h.add_system("系统提示词")  # _prepare_prompt注入
    assert len(h._messages) == 1  # messages非空（原判断会误判为resume）
    assert h._restored_from_context is False  # 但标志仍False → engine注入任务上下文


def test_restored_flag_resume_true():
    """resume：from_str成功标志True → engine不重复注入任务上下文"""
    h = MessageHistory()
    ctx = json.dumps(
        {"messages": [{"role": "user", "content": "系统提示词"}, {"role": "user", "content": "任务上下文"}]},
        ensure_ascii=False,
    )
    assert h.from_str(ctx) is True
    assert h._restored_from_context is True


def test_restart_empty_messages_flag_false():
    """restart场景（消息#16691）：context={"messages":[],统计}（非空dict但消息空），
    from_str成功但_messages空 → 标志False → engine注入任务上下文。
    修复：原from_str无条件置True导致restart后engine不注入，task content/消息链丢失"""
    h = MessageHistory()
    ctx = json.dumps(
        {"messages": [], "_prompt_tokens": 5000, "_total_cost": 1.5}, ensure_ascii=False
    )
    assert h.from_str(ctx) is True
    assert len(h._messages) == 0
    assert h._restored_from_context is False  # 关键：消息空不置标志→engine注入


def test_restored_flag_clear_reset():
    """clear后标志重置False（fresh start语义）"""
    h = MessageHistory()
    ctx = json.dumps({"messages": [{"role": "user", "content": "x"}]}, ensure_ascii=False)
    h.from_str(ctx)
    assert h._restored_from_context is True
    h.clear()
    assert h._restored_from_context is False


def test_restored_flag_from_str_failure_stays_false():
    """from_str失败标志保持False → engine注入任务上下文（agent走_prepare_prompt重建）"""
    h = MessageHistory()
    assert h.from_str("{invalid json") is False
    assert h._restored_from_context is False


# ==================== on模式 add_system 注入层（方案E核心语义） ====================


def test_add_system_on_empty_system_message(monkeypatch):
    """on模式：add_system后_system_message保持为空（系统提示词完全作为用户提示词）"""
    _patch_engine_mode(monkeypatch, "on")
    h = MessageHistory()
    h.add_system("SYS_PART1")
    assert h._system_message is None  # 系统提示词为空！
    assert h._messages[0] == {"role": "user", "content": "SYS_PART1"}


def test_add_system_on_accumulates_first_user(monkeypatch):
    """on模式：多次add_system累积到首条user消息（绕过merge机制独立维护）"""
    _patch_engine_mode(monkeypatch, "on")
    h = MessageHistory()
    h.add_system("PART1")
    h.add_system("PART2")
    h.add_system("PART3")
    assert h._system_message is None
    assert len(h._messages) == 1
    assert h._messages[0]["content"] == "PART1\nPART2\nPART3"


def test_add_system_on_floor_protects_first_user(monkeypatch):
    """on模式：首条user设floor=1，后续任务上下文/用户消息不得合并进系统提示词条目"""
    _patch_engine_mode(monkeypatch, "on")
    h = MessageHistory()
    h.add_system("SYSTEM_PROMPT")
    h.add_user("TASK_CONTEXT")  # _get_task_full_context注入（mark_iteration_start之前）
    assert len(h._messages) == 2  # 独立成条，未合并
    assert h._messages[0]["content"] == "SYSTEM_PROMPT"
    assert _no_ts(h._messages[1]) == {"role": "user", "content": "TASK_CONTEXT"}


def test_add_system_on_to_api_format_no_system(monkeypatch):
    """on模式：to_api_format输出无system消息，首条user即系统提示词"""
    _patch_engine_mode(monkeypatch, "on")
    h = MessageHistory()
    h.add_system("SYSTEM_PROMPT")
    h.add_user("USER_INPUT")
    msgs = h.to_api_format()
    assert msgs[0] == {"role": "user", "content": "SYSTEM_PROMPT"}
    assert _no_ts(msgs[1]) == {"role": "user", "content": "USER_INPUT"}
    assert not any(m["role"] == "system" for m in msgs)


def test_add_system_off_keeps_system_message(monkeypatch):
    """off模式：add_system保持原行为（_system_message累积）"""
    _patch_engine_mode(monkeypatch, "off")
    h = MessageHistory()
    h.add_system("PART1")
    h.add_system("PART2")
    assert h._system_message == {"role": "system", "content": "PART1\nPART2"}
    assert h._messages == []


def test_add_system_copy_keeps_system_message(monkeypatch):
    """copy模式：add_system累积_system_message（副本由to_api_format输出层生成）"""
    _patch_engine_mode(monkeypatch, "copy")
    h = MessageHistory()
    h.add_system("PART1")
    h.add_system("PART2")
    assert h._system_message == {"role": "system", "content": "PART1\nPART2"}
    assert h._messages == []


# ==================== 持久化/恢复循环 ====================


def test_to_context_applies_conversion(monkeypatch):
    """持久化上下文同样应用转换：on模式首条user即系统提示词（风主查看
    task.context时user第一项就是系统提示词）；copy模式system+副本"""
    # on：持久化首条是user（系统提示词）
    _patch_engine_mode(monkeypatch, "on")
    ctx = _make_history().to_context()
    msgs = ctx["messages"]
    assert msgs[0] == {"role": "user", "content": "SYSTEM_PROMPT"}
    assert not any(m["role"] == "system" for m in msgs)
    # copy：持久化system+副本
    _patch_engine_mode(monkeypatch, "copy")
    ctx2 = _make_history().to_context()
    msgs2 = ctx2["messages"]
    assert msgs2[0] == {"role": "system", "content": "SYSTEM_PROMPT"}
    assert msgs2[1] == {"role": "user", "content": "SYSTEM_PROMPT"}


def test_restore_copy_no_duplicate(monkeypatch):
    """copy 模式持久化→恢复→再序列化：副本只出现一次（不重复注入）"""
    _patch_engine_mode(monkeypatch, "copy")
    ctx_str = json.dumps(_make_history().to_context(), ensure_ascii=False)
    restored = MessageHistory()
    assert restored.from_str(ctx_str)
    _patch_engine_mode(monkeypatch, "copy")
    msgs = restored.to_api_format()
    sys_msgs = [m for m in msgs if m["role"] == "system"]
    user_copies = [
        m for m in msgs if m["role"] == "user" and m["content"] == "SYSTEM_PROMPT"
    ]
    assert len(sys_msgs) == 1
    assert len(user_copies) == 1


def test_restore_on_roundtrip(monkeypatch):
    """on 模式持久化→恢复→再序列化：系统提示词独立保持为首条user，
    用户输入独立成条（不被合并进系统提示词消息）"""
    _patch_engine_mode(monkeypatch, "on")
    ctx_str = json.dumps(_make_history().to_context(), ensure_ascii=False)
    restored = MessageHistory()
    assert restored.from_str(ctx_str)
    # 恢复后内部形态：首条user独立 + 用户输入独立
    assert restored._messages[0] == {"role": "user", "content": "SYSTEM_PROMPT"}
    assert _no_ts(restored._messages[1]) == {"role": "user", "content": "USER_INPUT"}
    # 恢复后运行期注入的user消息不得合并进系统提示词首条
    restored.add_user("NEW_INFO")
    assert _no_ts(restored._messages[-1]) == {"role": "user", "content": "NEW_INFO"}
    # 再序列化：形态稳定不变
    msgs = restored.to_api_format()
    assert msgs[0] == {"role": "user", "content": "SYSTEM_PROMPT"}
    assert _no_ts(msgs[1]) == {"role": "user", "content": "USER_INPUT"}
    assert not any(m["role"] == "system" for m in msgs)


def test_get_system_fallback_after_restore(monkeypatch):
    """on 模式恢复后 _system_message 为空，get_system 从首条user兜底
    读取系统提示词（provider路由/预热依赖）"""
    _patch_engine_mode(monkeypatch, "on")
    ctx_str = json.dumps(_make_history().to_context(), ensure_ascii=False)
    restored = MessageHistory()
    assert restored.from_str(ctx_str)
    assert restored.get_system() == "SYSTEM_PROMPT"


def test_get_system_off_no_fallback(monkeypatch):
    """off 模式恢复后（无系统消息形态）首条user不兜底为系统提示词"""
    _patch_engine_mode(monkeypatch, "off")
    h = MessageHistory()
    h.add_user("REAL_USER")
    assert h.get_system() == ""


def test_estimate_tokens_includes_system(monkeypatch):
    """token估算包含系统提示词内容（转换只是换role，内容都发送，估算不变）"""
    for mode in ("off", "on", "copy"):
        _patch_engine_mode(monkeypatch, mode)
        h = _make_history()
        est = h.estimate_tokens()
        assert est > 0


# ==================== client.get_system_prompt 兼容 ====================


def _patch_client_mode(monkeypatch, mode: str) -> None:
    fake = SimpleNamespace(llm=SimpleNamespace(get_system_prompt_as_user_mode=lambda: mode))
    monkeypatch.setattr(client_mod, "load_config", lambda: fake)


def test_get_system_prompt_off(monkeypatch):
    """off：第一条 user 是真实用户消息，不误判为系统提示词"""
    _patch_client_mode(monkeypatch, "off")
    messages = [{"role": "user", "content": "REAL_USER"}]
    assert GLMClient.get_system_prompt(None, messages) == ""


def test_get_system_prompt_on(monkeypatch):
    """on：第一条 user 是系统提示词，返回其内容（fetch_providers路由依赖）"""
    _patch_client_mode(monkeypatch, "on")
    messages = [
        {"role": "user", "content": "SYSTEM_PROMPT"},
        {"role": "user", "content": "REAL_USER"},
    ]
    assert GLMClient.get_system_prompt(None, messages) == "SYSTEM_PROMPT"


def test_get_system_prompt_system_first(monkeypatch):
    """system 在首位（copy模式/off持久化格式）原样返回"""
    _patch_client_mode(monkeypatch, "copy")
    messages = [{"role": "system", "content": "SYSTEM_PROMPT"}]
    assert GLMClient.get_system_prompt(None, messages) == "SYSTEM_PROMPT"


# ==================== 真实配置 ====================


def test_peng_json_has_option():
    """config/peng.json llm 显式添加 system_prompt_as_user: true（默认开启）"""
    cfg_path = ROOT / "config" / "peng.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["llm"]["system_prompt_as_user"] is True
