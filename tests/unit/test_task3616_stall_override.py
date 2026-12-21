"""事务#3616：SSE流停滞处置修复回归测试

现场事故（#3613）：z-glm5.4生成长tool_call参数期间SSE静默>30s→同请求原样重试63次
零进展→事务级熔断禁掉唯一启用provider→get_provider sys.exit(1)杀进程→heartbeat重启
→禁止列表清空→再停滞；期间跨进程冷却60s拖累其他事务，提示文案一律误称"额度"。
"""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import peng.llm.tool_engine as te  # noqa: E402
from peng.config.loader import (  # noqa: E402
    AllProvidersForbiddenError,
    LLMConfig,
    ProviderConfig,
)
from peng.llm.client import resolve_stall_timeout  # noqa: E402
from peng.llm.tool_engine import ToolExecutionEngine  # noqa: E402


def _make_cfg(single: bool = False) -> LLMConfig:
    cfg = LLMConfig()
    cfg.providers = {
        "z-glm5.4": ProviderConfig(
            api_key="k", base_url="http://a", model="glm", icon="🦊", enable=True, priority=96
        )
    }
    if not single:
        cfg.providers["swift-qwen"] = ProviderConfig(
            api_key="k", base_url="http://b", model="qwen", icon="🐱", enable=True, priority=90
        )
    cfg._failed_providers_path = None  # 单测不落盘
    return cfg


class TestForbiddenInsteadOfExit:
    """禁止列表排除全部可用provider：抛可恢复异常，绝不sys.exit杀进程"""

    def test_single_provider_forbidden_raises_recoverable(self):
        cfg = _make_cfg(single=True)
        with pytest.raises(AllProvidersForbiddenError) as ei:
            cfg.get_provider(current="z-glm5.4", failed=True, forbidden=["z-glm5.4"])
        assert ei.value.forbidden == ["z-glm5.4"]

    def test_forbidden_with_alternative_switches(self):
        cfg = _make_cfg()
        data = cfg.get_provider(current="z-glm5.4", failed=True, forbidden=["z-glm5.4"])
        assert data["provider"] == "swift-qwen"

    def test_failure_reason_persisted_for_heuristic_cooldown(self):
        cfg = _make_cfg()
        cfg._record_failure("z-glm5.4", "SSE流停滞超过30秒 (provider=z-glm5.4)")
        assert cfg.cooldown_reason("z-glm5.4").startswith("SSE流停滞")
        assert cfg.provider_blocked("z-glm5.4") is None  # 仍是启发式冷却，非硬阻塞
        assert cfg._usable_remaining("z-glm5.4") > 0

class TestAnnounceWording:
    """冷却提示区分额度硬阻塞与启发式冷却，并显示真实原因（#3613被误报"额度"1小时）"""

    def _capture(self, monkeypatch):
        written: list[str] = []

        class _Fake:
            def write_output(self, task_id, content, source="system"):
                written.append(content)

        monkeypatch.setattr("peng.task.output_manager.get_output_manager", lambda: _Fake())
        return written

    def test_heuristic_cooldown_shows_reason_not_quota(self, monkeypatch):
        written = self._capture(monkeypatch)
        cfg = _make_cfg()
        cfg._record_failure("z-glm5.4", "SSE流停滞超过30秒 (provider=z-glm5.4)")
        monkeypatch.setattr(time, "sleep", lambda s: None)
        monkeypatch.setattr(cfg, "_wait_interrupted", lambda tid, p: True)
        cfg._wait_provider_usable("z-glm5.4", task_id=999)
        assert written, "冷却等待未写入事务输出"
        msg = written[0]
        assert "冷却中" in msg and "SSE流停滞" in msg
        assert "额度硬阻塞" not in msg and "额度等待" not in msg

    def test_hard_block_still_says_quota(self, monkeypatch):
        written = self._capture(monkeypatch)
        cfg = _make_cfg()
        cfg.mark_provider_blocked("z-glm5.4", time.time() + 600, "额度耗尽(429)")
        monkeypatch.setattr(time, "sleep", lambda s: None)
        monkeypatch.setattr(cfg, "_wait_interrupted", lambda tid, p: True)
        cfg._wait_provider_usable("z-glm5.4", task_id=999)
        assert written and "额度硬阻塞" in written[0] and "恢复时刻" in written[0]

class TestStallRetryPlan:
    """同请求停滞决策：第1次原样重试→第2次放宽容忍→放宽后仍停滞则事务级熔断"""

    def _engine(self) -> ToolExecutionEngine:
        eng = object.__new__(ToolExecutionEngine)
        eng._stall_banned_providers = set()
        eng._stall_timeout_override = None
        return eng

    def test_sequence_breaks_at_third_stall_without_global_cooldown(self):
        eng = self._engine()
        assert eng._plan_stall_retry(1, 30.0, "z-glm5.4", False) == (False, False, False)
        just_set, ban, brk = eng._plan_stall_retry(2, 30.0, "z-glm5.4", False)
        assert just_set and not ban and not brk
        assert eng._stall_timeout_override == 30.0 * te._STALL_RETRY_TIMEOUT_MULTIPLIER
        just_set, ban, brk = eng._plan_stall_retry(3, 180.0, "z-glm5.4", False)
        assert not just_set and ban and brk, "放宽后仍停滞必须立刻熔断，不再耗满5次"

    def test_window_switch_bans_task_locally(self):
        eng = self._engine()
        _s, ban, brk = eng._plan_stall_retry(1, 30.0, "z-glm5.4", True)
        assert ban and not brk

    def test_override_capped(self):
        eng = self._engine()
        eng._plan_stall_retry(2, 500.0, "z-glm5.4", False)
        assert eng._stall_timeout_override == te._STALL_RETRY_TIMEOUT_MAX


class TestResolveStallTimeout:
    """client按请求放宽：只放宽不收紧，非法值回落"""

    def test_only_widens(self):
        assert resolve_stall_timeout(30.0, None) == 30.0
        assert resolve_stall_timeout(30.0, 180.0) == 180.0
        assert resolve_stall_timeout(30.0, 10.0) == 30.0
        assert resolve_stall_timeout(30.0, "x") == 30.0



class TestDefaultStallTolerance180:
    """风主指示：默认停滞容忍180s；切换仍按"连续3次停滞"而非单次"""

    def test_provider_config_default_timeout_read_is_180(self):
        assert LLMConfig().timeout_read == 180.0

    def test_window_logic_scales_with_tolerance(self):
        eng = object.__new__(ToolExecutionEngine)
        events: list = []
        # 180s容忍：单次停滞不切换，累计3次才切换
        assert eng._register_stall_event(events, 180.0)[0] is False
        assert eng._register_stall_event(events, 180.0)[0] is False
        assert eng._register_stall_event(events, 180.0)[0] is True
        # 30s容忍：保持原设计（3次=90s切换）
        events = []
        assert eng._register_stall_event(events, 30.0)[0] is False
        assert eng._register_stall_event(events, 30.0)[0] is False
        assert eng._register_stall_event(events, 30.0)[0] is True

