"""事务#3183 回归测试：粘性路径负载再平衡（消息#16091，风主）

需求：负载均衡有严重问题。实测根因：粘性原则（"没有出错就不切换"）使历史原因
（流停滞冷却/上下文容量/旧负载分布）迁到某provider的任务永不回流——9个活跃事务
中6个挤本地provider qwen4-35b(max_concurrent=3)排队190s+，云端z-glm5.3-flash
(max_concurrent=8)近乎空闲，失衡单调恶化。

修复：get_provider粘性复用前，current活跃事务数超过其max_concurrent（过载，请求
必然排队等并发槽位）且存在有空余容量的可用provider时，切换到该provider
（LLMConfig._load_rebalance_target）。反抖动：切换后条件天然不对称，无振荡。

与事务#2307（新事务空闲轮换）的关系：#2307只管**新分配**，本修复管**存量粘性**
任务的再平衡——两者互补，共同保证"优先使用比较空闲的provider"（消息#10863）。
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from peng.config.loader import LLMConfig, ProviderConfig  # noqa: E402
from peng.llm import provider_balance as pb  # noqa: E402


def _cfg_two_tier() -> LLMConfig:
    """实测场景拓扑：本地provider并发3 + 云端provider并发8同tier(98)，低tier(90)备用"""
    cfg = LLMConfig()
    cfg.providers = {
        "p-local": ProviderConfig(
            api_key="k", base_url="http://l", model="m", priority=98, max_concurrent=3
        ),
        "p-cloud": ProviderConfig(
            api_key="k", base_url="http://c", model="m", priority=98, max_concurrent=8
        ),
        "p-backup": ProviderConfig(
            api_key="k", base_url="http://b", model="m", priority=90, max_concurrent=8
        ),
    }
    return cfg


@pytest.fixture
def balance(tmp_path, monkeypatch):
    """隔离账本实例：账本目录→tmp_path，不读写真实data/目录与真实DB"""
    monkeypatch.setattr(pb, "_get_data_dir", lambda: tmp_path)
    instance = pb.ProviderBalance()
    monkeypatch.setattr(instance, "active_counts", lambda use_cache=True: {})
    monkeypatch.setattr(pb, "get_provider_balance", lambda: instance)
    return instance


class TestStickyLoadRebalance:
    """粘性过载再平衡：current过载且存在有空余容量的provider时切换（事务#3183）"""

    def test_overloaded_sticky_switches_to_idle(self, balance):
        """实测场景复现：6任务挤并发3的本地provider，云端并发8仅1活跃 → 粘性切换"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6, "p-cloud": 1}
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2001)
        assert r["provider"] == "p-cloud", f"过载应切换到空闲provider，实际{r['provider']}"

    def test_at_capacity_sticky_kept(self, balance):
        """活跃数==并发上限（未超过）→ 保持粘性（不折腾， preserving 前缀缓存）"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 3, "p-cloud": 5}
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2002)
        assert r["provider"] == "p-local", "未过载（==上限）应保持粘性"

    def test_no_cap_never_rebalances(self, balance):
        """无provider级max_concurrent上限 → 仅受共享全局池约束，不按provider判过载"""
        cfg = _cfg_two_tier()
        cfg.providers["p-local"].max_concurrent = None
        balance.active_counts = lambda use_cache=True: {"p-local": 99}
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2003)
        assert r["provider"] == "p-local"

    def test_all_candidates_full_sticky_kept(self, balance):
        """全部候选满载（活跃数>=各自上限）→ 无处可切，保持粘性避免churn"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {
            "p-local": 6,
            "p-cloud": 8,
            "p-backup": 8,
        }
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2004)
        assert r["provider"] == "p-local"

    def test_rebalance_respects_context_capacity(self, balance):
        """候选上下文装不下当前请求（输入400K > 候选320K）→ 不可切，保持粘性
        （复现实测：414K上下文的#3158只能待468K容量的qwen4-35b）"""
        cfg = _cfg_two_tier()
        cfg.compact_threshold = 468_000  # p-local无provider级阈值→全局468K装得下400K
        cfg.providers["p-cloud"].compact_threshold = 320_000
        cfg.providers["p-backup"].compact_threshold = 320_000
        balance.active_counts = lambda use_cache=True: {"p-local": 6}
        r = cfg.get_provider(
            current="p-local",
            favorites=None,
            locked=False,
            task_id=2005,
            min_context_tokens=400_000,
        )
        assert r["provider"] == "p-local", "候选装不下400K上下文应保持粘性"

    def test_big_context_switches_to_capable_provider(self, balance):
        """过载且存在装得下的候选 → 切到该候选（而非守着过载provider排队）"""
        cfg = _cfg_two_tier()
        cfg.compact_threshold = 468_000  # p-local装得下400K（粘性检查通过）
        cfg.providers["p-cloud"].compact_threshold = 320_000  # 装不下被过滤
        balance.active_counts = lambda use_cache=True: {"p-local": 6}
        r = cfg.get_provider(
            current="p-local",
            favorites=None,
            locked=False,
            task_id=2006,
            min_context_tokens=400_000,
        )
        assert r["provider"] == "p-backup"

    def test_rebalance_skips_cooldown_candidate(self, balance):
        """唯一有空余容量的候选在冷却中 → 不可切，保持粘性"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6, "p-backup": 8}
        cfg._record_failure("p-cloud")  # p-cloud 进入冷却
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2007)
        assert r["provider"] == "p-local"

    def test_explicit_favorites_respected(self, balance):
        """用户显式@指定current（favorites匹配）→ 即使过载也尊重显式意图不再平衡"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6}
        r = cfg.get_provider(
            current="p-local", favorites=["p-local"], locked=False, task_id=2008
        )
        assert r["provider"] == "p-local"

    def test_explicit_other_favorites_switch_direct(self, balance):
        """显式@指定其他provider → 走既有显式切换路径（非再平衡，语义不变）"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6, "p-cloud": 1}
        r = cfg.get_provider(
            current="p-local", favorites=["p-cloud"], locked=False, task_id=2009
        )
        assert r["provider"] == "p-cloud"

    def test_rotation_disabled_keeps_sticky(self, balance):
        """provider_rotation开关关闭 → 旧行为（永不再平衡）"""
        cfg = _cfg_two_tier()
        cfg.provider_rotation = False
        balance.active_counts = lambda use_cache=True: {"p-local": 6}
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2010)
        assert r["provider"] == "p-local"

    def test_no_flap_after_switch(self, balance):
        """反抖动：本事务已切到云端（未过载）→ 保持粘性，不来回振荡"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 5, "p-cloud": 2}
        r = cfg.get_provider(current="p-cloud", favorites=None, locked=False, task_id=2011)
        assert r["provider"] == "p-cloud"

    def test_same_tier_spare_capacity_beats_lower_tier(self, balance):
        """同tier候选有空余容量优先于低tier空闲者（priority语义保持）"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6, "p-cloud": 7}
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2012)
        assert r["provider"] == "p-cloud", "p-cloud活跃7<上限8有空余，优先于低tier的p-backup"

    def test_lru_recorded_on_rebalance(self, balance):
        """再平衡=主动"新分配"，应推进LRU账本（与自动选择路径一致）"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6}
        cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2013)
        snap = balance.snapshot()
        assert "p-cloud" in snap, f"再平衡应登记LRU，实际snapshot={snap}"

    def test_failed_true_bypasses_rebalance(self, balance):
        """failed=True（真实报错切换）→ 走既有冷却+自动选择路径，语义不变"""
        cfg = _cfg_two_tier()
        balance.active_counts = lambda use_cache=True: {"p-local": 6, "p-cloud": 1}
        r = cfg.get_provider(
            current="p-local", favorites=None, locked=False, task_id=2014, failed=True
        )
        # failed=True时p-local被记录失败进冷却；自动选择rank按活跃数选p-cloud(1)
        assert r["provider"] == "p-cloud"

    def test_db_unavailable_sticky_kept(self, balance):
        """DB不可用（active_counts抛异常）→ 探测失败保持粘性，不影响正常服务"""
        cfg = _cfg_two_tier()

        def _boom(use_cache=True):
            raise RuntimeError("db down")

        balance.active_counts = _boom
        r = cfg.get_provider(current="p-local", favorites=None, locked=False, task_id=2015)
        assert r["provider"] == "p-local"
