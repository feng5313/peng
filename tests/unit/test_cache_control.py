"""事务#4481 §5.8-1：显式缓存标记 apply_cache_control/strip_cache_control 单测。"""

from __future__ import annotations

import json

from peng.llm.client import apply_cache_control, strip_cache_control

_CFG = {"enabled": True, "providers": ["anthropic_like", "bedrock", "openai_compatible"], "marker": {"type": "ephemeral"}}


def _msgs():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]


def test_disabled_returns_same_object() -> None:
    msgs = _msgs()
    assert apply_cache_control(msgs, "anthropic_like", None) is msgs
    assert apply_cache_control(msgs, "anthropic_like", {}) is msgs
    assert apply_cache_control(msgs, "anthropic_like", {"enabled": False}) is msgs
    # 逐字节相同（零影响）
    assert json.dumps(apply_cache_control(msgs, "anthropic_like", {"enabled": False})) == json.dumps(msgs)


def test_provider_not_in_list_returns_same_object() -> None:
    msgs = _msgs()
    cfg = {"enabled": True, "providers": ["bedrock"], "marker": {"type": "ephemeral"}}
    assert apply_cache_control(msgs, "anthropic_like", cfg) is msgs


def test_anthropic_like_marks_system_and_last_two() -> None:
    msgs = _msgs()
    out = apply_cache_control(msgs, "anthropic_like", _CFG)
    # system(0) + 最后2条(3,4) 被标记
    assert out[0].get("cache_control") == {"type": "ephemeral"}
    assert out[3].get("cache_control") == {"type": "ephemeral"}
    assert out[4].get("cache_control") == {"type": "ephemeral"}
    # 未标记的消息无字段
    assert "cache_control" not in out[1]
    assert "cache_control" not in out[2]
    # 原消息未被改动
    assert "cache_control" not in msgs[0]
    assert "cache_control" not in msgs[4]


def test_system_prompt_as_user_marks_first_user() -> None:
    msgs = [
        {"role": "user", "content": "sys-as-user"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    out = apply_cache_control(msgs, "anthropic_like", _CFG, system_prompt_as_user=True)
    assert out[0].get("cache_control") == {"type": "ephemeral"}
    assert out[2].get("cache_control") == {"type": "ephemeral"}


def test_bedrock_uses_cache_point() -> None:
    msgs = _msgs()
    out = apply_cache_control(msgs, "bedrock", _CFG)
    assert out[0].get("cachePoint") == {"type": "ephemeral"}
    assert "cache_control" not in out[0]


def test_openai_compatible_content_level() -> None:
    msgs = _msgs()
    out = apply_cache_control(msgs, "openai_compatible", _CFG)
    # 字符串 content 转 parts 列表并挂标记
    assert out[0]["content"] == [
        {"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}
    ]
    # 消息级无字段
    assert "cache_control" not in out[0]


def test_strip_cache_control_removes_markers() -> None:
    msgs = _msgs()
    out = apply_cache_control(msgs, "anthropic_like", _CFG)
    stripped = strip_cache_control(out, "anthropic_like")
    assert stripped == msgs
    # openai_compatible content 级也能去除（parts 结构保留，标记字段移除）
    out2 = apply_cache_control(msgs, "openai_compatible", _CFG)
    stripped2 = strip_cache_control(out2, "openai_compatible")
    for m in stripped2:
        assert "cache_control" not in m
        if isinstance(m.get("content"), list):
            for part in m["content"]:
                assert "cache_control" not in part
