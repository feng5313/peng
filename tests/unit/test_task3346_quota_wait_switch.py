"""额度耗尽等待及时切换探测回归测试（事务#3346，消息#16269）

需求：事务 provider 额度耗尽等待时，如果激活了有额度的 provider，要及时切换。

根因：所有provider硬阻塞时 tool_engine 进入额度等待循环（每段最长
QUOTA_WAIT_CHUNK_SECONDS=1小时），旧实现只检测控制信号/紧急info/心跳，不复查
"是否已有可用provider"——用户经WebUI激活有额度provider后，等待事务要等到chunk
截止才重选，不能及时切换。

修复：LLMConfig.has_usable_provider 轻量探测（判据与 AllProvidersBlockedError
触发条件一致）；等待循环每2秒探测，命中即跳出死等重选。

覆盖：
- has_usable_provider：全阻塞False/有可用True/新激活True/forbidden排除/禁用不计/
  vision-only不计/恢复时刻到达翻转True
- 与 AllProvidersBlockedError 触发判据的一致性（探测False ⟺ get_provider必抛异常）
"""

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from peng.config.loader import (  # noqa: E402
    AllProvidersBlockedError,
    LLMConfig,
    ProviderConfig,
)


def _make_cfg() -> LLMConfig:
    """三个启用provider（模拟风主现场：z系额度类 + 兜底provider）"""
    cfg = LLMConfig()
    cfg.providers = {
        "z-glm5.3": ProviderConfig(
            api_key="k", base_url="http://a", model="glm", icon="🦊", enable=True, priority=96
        ),
        "z-glm5.3-flash": ProviderConfig(
            api_key="k", base_url="http://a", model="flash", icon="🐹", enable=True, priority=95
        ),
        "swift-qwen3.8": ProviderConfig(
            api_key="k", base_url="http://b", model="qwen", icon="🐱", enable=True, priority=90
        ),
    }
    cfg._failed_providers_path = None  # 单测默认不落盘
    return cfg


def _block_all(cfg: LLMConfig, seconds: float = 600) -> None:
    for p in cfg.providers:
        cfg.mark_provider_blocked(p, time.time() + seconds, "额度耗尽(429)")


class TestHasUsableProvider:
    """has_usable_provider 探测语义（与 AllProvidersBlockedError 触发条件一致）"""

    def test_all_blocked_returns_false(self):
        cfg = _make_cfg()
        _block_all(cfg)
        assert cfg.has_usable_provider() is False

    def test_probe_false_iff_get_provider_raises(self):
        """探测False ⟺ get_provider 必抛 AllProvidersBlockedError（判据一致性）"""
        cfg = _make_cfg()
        _block_all(cfg)
        assert cfg.has_usable_provider() is False
        with pytest.raises(AllProvidersBlockedError):
            cfg.get_provider(current="z-glm5.3", failed=True)

    def test_some_usable_returns_true(self):
        cfg = _make_cfg()
        cfg.mark_provider_blocked("z-glm5.3", time.time() + 600, "额度耗尽(429)")
        assert cfg.has_usable_provider() is True

    def test_no_blocked_returns_true(self):
        cfg = _make_cfg()
        assert cfg.has_usable_provider() is True

    def test_newly_activated_provider_flips_to_true(self):
        """核心场景：全阻塞→激活一个有额度provider→探测翻转为True（等待方及时切换）"""
        cfg = _make_cfg()
        _block_all(cfg)
        assert cfg.has_usable_provider() is False
        # 用户激活一个新provider（有额度、未阻塞）
        cfg.providers["new-provider"] = ProviderConfig(
            api_key="k", base_url="http://c", model="new", icon="🆕", enable=True, priority=50
        )
        assert cfg.has_usable_provider() is True

    def test_forbidden_excludes_only_usable(self):
        """可用者恰被事务禁止：探测False，避免误判跳出后被get_provider驳回空转"""
        cfg = _make_cfg()
        cfg.mark_provider_blocked("z-glm5.3", time.time() + 600, "额度耗尽(429)")
        # z-glm5.3-flash 与 swift-qwen3.8 可用；全部禁止则False
        assert cfg.has_usable_provider(forbidden=["z-glm5.3-flash", "swift-qwen3.8"]) is False
        # 仅禁止其一仍True
        assert cfg.has_usable_provider(forbidden=["z-glm5.3-flash"]) is True

    def test_disabled_provider_not_counted(self):
        """未启用的provider不计为可用（激活但enable=False仍等待）"""
        cfg = _make_cfg()
        _block_all(cfg)
        cfg.providers["new-provider"] = ProviderConfig(
            api_key="k", base_url="http://c", model="new", icon="🆕", enable=False, priority=50
        )
        assert cfg.has_usable_provider() is False

    def test_vision_only_not_counted(self):
        """vision-only provider 不参与普通任务选择，探测同样不计"""
        cfg = _make_cfg()
        _block_all(cfg)
        cfg.providers["vision-only"] = ProviderConfig(
            api_key="k", base_url="http://c", model="v", icon="👁", enable=True, priority=50,
            vision="only",
        )
        assert cfg.has_usable_provider() is False

    def test_block_expiry_flips_to_true(self):
        """额度恢复时刻到达 → 探测翻转为True（无需用户激活，跨进程状态刷新）"""
        cfg = _make_cfg()
        _block_all(cfg, seconds=0.05)
        assert cfg.has_usable_provider() is False
        time.sleep(0.06)
        assert cfg.has_usable_provider() is True

    def test_probe_is_lightweight_no_side_effect(self):
        """探测轻量：不改变current_provider、不发起请求、可高频调用"""
        cfg = _make_cfg()
        cfg.mark_provider_blocked("z-glm5.3", time.time() + 600, "额度耗尽(429)")
        before_current = cfg.current_provider
        t0 = time.monotonic()
        for _ in range(50):
            assert cfg.has_usable_provider() is True
        assert time.monotonic() - t0 < 1.0, "探测不应耗时"
        assert cfg.current_provider == before_current, "探测不得改变current_provider"