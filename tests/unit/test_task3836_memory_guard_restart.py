"""事务#3836（风主#17417）：MemoryGuard RSS 持续超阈值自行重启

覆盖：
- should_restart_for_rss 纯判定（低于阈值清零 / 首次超阈值开始计时 / 持续达标触发）
- 监控循环：持续超阈值 → trim 复测仍超 → 触发重启（写历史 + 请求重启）
- trim 后回落 → 不重启
- 熔断：30 分钟内已有 3 次内存重启 → 只告警不重启，窗口滑出后恢复
- 非_SYSTEMD 托管：先派生后继进程再写停止信号文件；_request_restart 失败回退 SIGTERM
"""

from __future__ import annotations

import os
import time

import pytest

from peng.ui import memory_guard as mg


@pytest.fixture
def guard(tmp_path, monkeypatch):
    """隔离的 MemoryGuard：历史文件落 tmp_path，监控周期极短，不启动热点线程"""
    monkeypatch.setattr(mg, "_RESTART_HISTORY_PATH", tmp_path / "memory_restarts.json")
    monkeypatch.setattr(mg, "_RSS_MONITOR_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(mg, "_RSS_RESTART_MB", 4096)
    monkeypatch.setattr(mg, "_RSS_RESTART_SUSTAIN_SEC", 0)
    monkeypatch.setattr(mg, "_TRIM_INTERVAL_SEC", 10**6)
    monkeypatch.setattr(mg, "_STATUS_INTERVAL_SEC", 10**6)
    monkeypatch.setattr(mg, "malloc_trim", lambda: 0)
    g = mg.MemoryGuard()
    # 不启动 tracemalloc 热点线程
    monkeypatch.setattr(mg.MemoryGuard, "_hotspot_watch", lambda self: None)
    return g


def _wait_for(pred, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ---------------------------------------------------------------- 纯判定
class TestShouldRestartForRss:
    def test_below_threshold_resets_timer(self):
        assert mg.should_restart_for_rss(100, 1000, 123.0, 200.0, 60) == (False, None)

    def test_first_exceed_starts_timer(self):
        assert mg.should_restart_for_rss(2000, 1000, None, 100.0, 60) == (False, 100.0)

    def test_sustained_exceed_fires(self):
        assert mg.should_restart_for_rss(2000, 1000, 100.0, 159.9, 60) == (False, 100.0)
        assert mg.should_restart_for_rss(2000, 1000, 100.0, 160.0, 60) == (True, 100.0)


# ---------------------------------------------------------------- 监控循环
class TestLoop:
    def test_sustained_over_threshold_triggers_restart(self, guard, monkeypatch):
        mb = 1024 * 1024
        monkeypatch.setattr(mg, "read_rss_bytes", lambda: 5000 * mb)
        requested: list[str] = []
        monkeypatch.setattr(
            mg.MemoryGuard, "_request_restart", lambda self: requested.append("restart")
        )
        guard.start()
        try:
            assert _wait_for(lambda: requested == ["restart"]), "持续超阈值应触发重启"
        finally:
            guard.stop()
        recent = guard._load_recent_restarts(time.time())
        assert len(recent) == 1, "重启历史应落盘 1 条"
        assert guard._restarting is True

    def test_trim_fallback_does_not_restart(self, guard, monkeypatch):
        """首次采样超阈值，trim 复测回落 → 不重启，计时清零"""
        mb = 1024 * 1024
        readings = iter([5000 * mb, 5000 * mb, 100 * mb, 100 * mb])
        monkeypatch.setattr(mg, "read_rss_bytes", lambda: next(readings, 100 * mb))
        requested: list[str] = []
        monkeypatch.setattr(
            mg.MemoryGuard, "_request_restart", lambda self: requested.append("restart")
        )
        guard.start()
        try:
            time.sleep(0.5)
        finally:
            guard.stop()
        assert requested == []
        assert guard._load_recent_restarts(time.time()) == []

    def test_transient_spike_below_sustain_does_not_restart(self, guard, monkeypatch):
        """瞬时尖峰（未达持续时长）不重启"""
        monkeypatch.setattr(mg, "_RSS_RESTART_SUSTAIN_SEC", 3600)
        mb = 1024 * 1024
        monkeypatch.setattr(mg, "read_rss_bytes", lambda: 9000 * mb)
        requested: list[str] = []
        monkeypatch.setattr(
            mg.MemoryGuard, "_request_restart", lambda self: requested.append("restart")
        )
        guard.start()
        try:
            time.sleep(0.3)
        finally:
            guard.stop()
        assert requested == []
        assert 0 <= guard._exceed_sec < 3600, "尖峰期间仅计时，不应触发重启"


# ---------------------------------------------------------------- 熔断
class TestCircuitBreaker:
    def test_three_restarts_in_window_suspends(self, guard):
        now = time.time()
        guard._save_restarts([now - 600, now - 300, now - 10])
        assert guard._trigger_restart(rss=5 * 1024**3, threshold=4 * 1024**3) is False
        assert guard._restart_suspended is True
        assert guard._restarting is False

    def test_window_slide_out_resumes(self, guard):
        now = time.time()
        guard._save_restarts([now - 2000, now - 300, now - 10])  # 1 条已滑出 30min 窗口
        assert guard._trigger_restart(rss=5 * 1024**3, threshold=4 * 1024**3) is True
        assert guard._restart_suspended is False
        assert len(guard._load_recent_restarts(now)) == 3

    def test_corrupt_history_treated_as_empty(self, guard):
        mg._RESTART_HISTORY_PATH.write_text("not json", encoding="utf-8")
        assert guard._load_recent_restarts(time.time()) == []


# ---------------------------------------------------------------- 重启请求
class TestRequestRestart:
    def test_systemd_managed_touches_stop_signal_only(self, guard, tmp_path, monkeypatch):
        monkeypatch.setenv("INVOCATION_ID", "abc")
        stop_file = tmp_path / "stop_signal"
        spawned: list[int] = []
        monkeypatch.setattr(mg, "_stop_signal_file", lambda: stop_file)
        monkeypatch.setattr(mg, "_spawn_successor", lambda: spawned.append(1) or True)
        guard._request_restart()
        assert stop_file.exists()
        assert spawned == [], "systemd 托管时不应派生后继进程"

    def test_manual_mode_spawns_successor_then_stop_signal(self, guard, tmp_path, monkeypatch):
        for k in ("INVOCATION_ID",):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(mg, "_managed_by_systemd", lambda: False)
        stop_file = tmp_path / "stop_signal"
        spawned: list[int] = []
        monkeypatch.setattr(mg, "_stop_signal_file", lambda: stop_file)
        monkeypatch.setattr(mg, "_spawn_successor", lambda: spawned.append(1) or True)
        guard._request_restart()
        assert spawned == [1]
        assert stop_file.exists()

    def test_failure_falls_back_to_sigterm(self, guard, monkeypatch):
        def boom():
            raise RuntimeError("no signal file")

        monkeypatch.setattr(mg, "_stop_signal_file", boom)
        sent: list[int] = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(sig))
        guard._request_restart()
        assert sent == [mg.signal.SIGTERM]

    @pytest.mark.skipif(os.name != "posix", reason="POSIX only")
    def test_managed_by_systemd_detection(self, monkeypatch):
        monkeypatch.setenv("INVOCATION_ID", "x")
        assert mg._managed_by_systemd() is True
        monkeypatch.delenv("INVOCATION_ID")
        monkeypatch.setattr(mg, "_cgroup_has_service", lambda: False)
        assert mg._managed_by_systemd() is False


# ---------------------------------------------------------------- 状态快照
class TestStatus:
    def test_status_contains_restart_fields(self, guard, monkeypatch):
        monkeypatch.setattr(mg, "read_rss_bytes", lambda: 2 * 1024**3)
        st = guard.status()
        assert st["rss_mb"] == 2048.0
        assert st["restart_threshold_mb"] == 4096
        assert st["restart_sustain_sec"] == 0
        assert st["over_threshold_sec"] == 0
        assert st["memory_restarts_30m"] == 0
        assert st["auto_restart_suspended"] is False
        assert st["restarting"] is False
        assert "managed_by_systemd" in st


def test_env_int_parsing(monkeypatch):
    monkeypatch.setenv("X_A", "123")
    monkeypatch.setenv("X_B", "abc")
    monkeypatch.setenv("X_C", "10")
    assert mg._env_int("X_A", 7) == 123
    assert mg._env_int("X_B", 7) == 7
    assert mg._env_int("X_C", 7, minimum=64) == 7, "低于下限应回退默认值"
    assert mg._env_int("X_MISSING", 7) == 7
