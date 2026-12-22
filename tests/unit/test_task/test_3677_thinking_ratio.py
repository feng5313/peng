"""
测试事务#3677：webui 事务详情页"当前上下文"括号中的思考内容占比

测试覆盖 peng.cli._task_impl：
1. _est_text_tokens：中英文分权重（CJK 0.6 token/字，其余 1/3.5 token/字符）
2. _context_thinking_ratio：分子仅 reasoning_content；`_` 前缀内部字段不计入；
   多模态 content 的 text part 按字符、附件 part 按固定 token 计入分母；
   非字典消息容错；无内容返回 None；无思考内容返回 0
3. _provider_keeps_thinking：thinking_type="thinking" 或 preserve_thinking=True
   为真；其余/缺失/空名为假；配置读取异常为假
4. render_task_detail_html：保留思考模式的 provider 标题括号含"思考占比 N%"，
   非保留模式不含
"""
from __future__ import annotations

import json
import re
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

_mock_psycopg2 = MagicMock()
_mock_psycopg2.IntegrityError = type("IntegrityError", (Exception,), {})
sys.modules.setdefault("psycopg2", _mock_psycopg2)
sys.modules.setdefault("psycopg2.extras", MagicMock())
sys.modules.setdefault("psycopg2.pool", MagicMock())
sys.modules.setdefault("psycopg2.errors", MagicMock())
sys.modules.setdefault("asyncpg", MagicMock())

import pytest

import peng.cli._task_impl as cli
from peng.cli._task_impl import (
    _context_thinking_ratio,
    _est_text_tokens,
    _provider_keeps_thinking,
    render_task_detail_html,
)

_HEADER_RE = re.compile(r"📜 当前上下文</span> <span[^>]*>\((.*?)\)</span>")


class TestEstTextTokens:
    def test_cjk_weight(self):
        assert _est_text_tokens("中文思考，。") == 6 * 0.6

    def test_ascii_weight(self):
        assert abs(_est_text_tokens("abcd") - 4 / 3.5) < 1e-9

    def test_mixed_and_empty(self):
        assert _est_text_tokens("") == 0
        assert abs(_est_text_tokens("中ab") - (0.6 + 2 / 3.5)) < 1e-9


class TestContextThinkingRatio:
    def test_empty_or_no_content(self):
        assert _context_thinking_ratio([]) is None
        assert _context_thinking_ratio(["junk", 123, None]) is None

    def test_no_thinking_is_zero(self):
        msgs = [
            {"role": "system", "content": "系统提示"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好！"},
        ]
        assert _context_thinking_ratio(msgs) == 0

    def test_numerator_only_reasoning_content_and_skips_internal_fields(self):
        thinking = "思考" * 1000
        msgs = [
            {"role": "user", "content": "x" * 4000},
            {
                "role": "assistant",
                "reasoning_content": thinking,
                "content": "ok",
                "_thinking_only": "内部字段" * 500,  # 不计入分母
            },
        ]
        expected = round(_est_text_tokens(thinking) / (_est_text_tokens(thinking) + _est_text_tokens("x" * 4000) + _est_text_tokens("ok") + _est_text_tokens("user") + _est_text_tokens("assistant")) * 100)
        assert _context_thinking_ratio(msgs) == expected

    def test_multimodal_content_parts(self):
        msgs = [
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": [
                    {"type": "text", "text": "y" * 1000},
                    {"type": "image_url", "image_url": {"url": "data:..."}},
                ],
            },
            {"role": "assistant", "reasoning_content": "思考" * 1000, "content": ""},
        ]
        from peng.llm.tool_engine import MessageHistory

        total = (
            _est_text_tokens("tool")
            + _est_text_tokens("c1")
            + _est_text_tokens("y" * 1000)
            + MessageHistory._MULTIMODAL_PART_ESTIMATED_TOKENS
            + _est_text_tokens("assistant")
            + _est_text_tokens("思考" * 1000)
        )
        assert _context_thinking_ratio(msgs) == round(_est_text_tokens("思考" * 1000) / total * 100)

    def test_cjk_aware_ratio_higher_than_uniform_char_ratio(self):
        """中文思考 + 英文工具结果：统一按字符数会低估思考占比"""
        msgs = [
            {"role": "user", "content": "x" * 10000},
            {"role": "assistant", "reasoning_content": "思" * 2000, "content": ""},
        ]
        uniform = round(2000 / 12000 * 100)
        assert _context_thinking_ratio(msgs) > uniform


class TestProviderKeepsThinking:
    @pytest.fixture
    def patched_config(self, monkeypatch):
        providers = {
            "deepseek-flash": SimpleNamespace(thinking_type="thinking", preserve_thinking=False),
            "qwen": SimpleNamespace(thinking_type="chat_template_kwargs", preserve_thinking=True),
            "glm": SimpleNamespace(thinking_type=None, preserve_thinking=False),
        }
        cfg = MagicMock()
        cfg.llm.providers = providers
        import peng.config.loader as loader

        monkeypatch.setattr(loader, "load_config", lambda: cfg)
        return cfg

    def test_thinking_type_thinking(self, patched_config):
        assert _provider_keeps_thinking("deepseek-flash") is True

    def test_preserve_thinking(self, patched_config):
        assert _provider_keeps_thinking("qwen") is True

    def test_plain_provider(self, patched_config):
        assert _provider_keeps_thinking("glm") is False

    def test_missing_or_empty(self, patched_config):
        assert _provider_keeps_thinking("nonexistent") is False
        assert _provider_keeps_thinking("") is False
        assert _provider_keeps_thinking(None) is False

    def test_config_error_is_false(self, monkeypatch):
        import peng.config.loader as loader

        def _boom():
            raise RuntimeError("配置损坏")

        monkeypatch.setattr(loader, "load_config", _boom)
        assert _provider_keeps_thinking("deepseek-flash") is False


class TestRenderHeader:
    @pytest.fixture
    def render(self, monkeypatch):
        def _render(provider: str, keeps: bool) -> str:
            messages = [
                {"role": "system", "content": "系统提示" * 100},
                {"role": "user", "content": "hello " * 200},
                {"role": "assistant", "reasoning_content": "思考" * 500, "content": "done"},
            ]
            task = {
                "id": 3677,
                "status": "running",
                "content": "测试",
                "provider": provider,
                "context": json.dumps({"messages": messages, "_prompt_tokens": 5000}),
            }
            tm = MagicMock()
            tm.get_task.return_value = task
            tm.get_dependents.return_value = []
            monkeypatch.setattr(cli, "get_task_manager", lambda: tm)
            monkeypatch.setattr(cli, "_provider_keeps_thinking", lambda name: keeps)
            return render_task_detail_html(3677)

        return _render

    def test_header_shows_ratio_for_thinking_provider(self, render):
        m = _HEADER_RE.search(render("deepseek-flash", True))
        assert m, "未找到当前上下文标题行"
        header = m.group(1)
        assert header.startswith("5K tokens, 3 条消息, ")
        assert re.search(r"思考占比 \d+%</span>$", header)

    def test_header_without_ratio_for_plain_provider(self, render):
        m = _HEADER_RE.search(render("glm", False))
        assert m
        assert m.group(1) == "5K tokens, 3 条消息"
