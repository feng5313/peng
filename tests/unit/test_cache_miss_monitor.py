"""事务#4481 §5.8-2：缓存命中率可观测单测（extract_cached_tokens / check_cache_miss）。"""

from __future__ import annotations

import logging

import pytest

from peng.llm.client import check_cache_miss, extract_cached_tokens


def test_extract_deepseek_format() -> None:
    usage = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200}
    assert extract_cached_tokens(usage) == (1000, 800)


def test_extract_openai_format() -> None:
    usage = {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 600}}
    assert extract_cached_tokens(usage) == (1000, 600)


def test_extract_generic_format() -> None:
    assert extract_cached_tokens({"prompt_tokens": 100, "cached_tokens": 50}) == (100, 50)
    assert extract_cached_tokens({"prompt_tokens": 100, "cache_hit_tokens": 40}) == (100, 40)


def test_extract_none_or_empty() -> None:
    assert extract_cached_tokens(None) == (0, 0)
    assert extract_cached_tokens({}) == (0, 0)
    assert extract_cached_tokens({"prompt_tokens": 0}) == (0, 0)


def test_ratio_returned_each_round() -> None:
    state: dict = {}
    assert check_cache_miss(1, {"prompt_tokens": 1000, "cached_tokens": 900}, state=state) == 0.9
    assert check_cache_miss(1, {"prompt_tokens": 1000, "cached_tokens": 100}, state=state) == 0.1
    assert state[1] == (1000, 100)


def test_no_usage_returns_none() -> None:
    state: dict = {}
    assert check_cache_miss(1, None, state=state) is None
    assert check_cache_miss(1, {}, state=state) is None


def test_warning_on_two_consecutive_low_ratio(caplog: pytest.LogCaptureFixture) -> None:
    state: dict = {}
    with caplog.at_level(logging.WARNING, logger="peng.llm.client"):
        check_cache_miss(7, {"prompt_tokens": 1000, "cached_tokens": 100}, state=state)
        assert "[CacheMiss]" not in caplog.text  # 首轮无前值不告警
        check_cache_miss(7, {"prompt_tokens": 1100, "cached_tokens": 110}, state=state)
    assert "[CacheMiss]" in caplog.text
    assert "task#7" in caplog.text
    assert "ratio=0.10" in caplog.text


def test_no_warning_when_prompt_grew_30pct(caplog: pytest.LogCaptureFixture) -> None:
    """prompt_tokens 环比增长 30% 以上（上下文真实扩张）→ 不告警。"""
    state: dict = {}
    with caplog.at_level(logging.WARNING, logger="peng.llm.client"):
        check_cache_miss(7, {"prompt_tokens": 1000, "cached_tokens": 100}, state=state)
        check_cache_miss(7, {"prompt_tokens": 1400, "cached_tokens": 140}, state=state)
    assert "[CacheMiss]" not in caplog.text


def test_no_warning_when_first_round_was_high(caplog: pytest.LogCaptureFixture) -> None:
    """前一轮命中率高（仅本轮骤降）→ 不告警（需连续 2 轮低比率）。"""
    state: dict = {}
    with caplog.at_level(logging.WARNING, logger="peng.llm.client"):
        check_cache_miss(7, {"prompt_tokens": 1000, "cached_tokens": 900}, state=state)
        check_cache_miss(7, {"prompt_tokens": 1000, "cached_tokens": 100}, state=state)
    assert "[CacheMiss]" not in caplog.text


def test_separate_tasks_independent() -> None:
    state: dict = {}
    check_cache_miss(1, {"prompt_tokens": 1000, "cached_tokens": 100}, state=state)
    assert 2 not in state
    check_cache_miss(2, {"prompt_tokens": 2000, "cached_tokens": 1000}, state=state)
    assert state[1] == (1000, 100)
    assert state[2] == (2000, 1000)
