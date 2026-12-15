"""fly 主进程内存防护模块

🔧 事务#3420：fly 主进程（agent 服务，非大模型进程）实测内存行为：
- 多线程高频分配产生大量 glibc malloc arena（实测 387 个 64MB arena=24.5GB RSS），
  Python 侧活跃对象远小于此；arena 顶满后不归还 OS，长期运行最终触发系统级 OOM
  （内核 OOM killer 杀 fly 主进程 → systemd 连坐 SIGKILL nest/runner → 全部事务中断）。
- 根治手段（systemd_manager.py 已同步）：
  1. Environment=MALLOC_ARENA_MAX=2 —— 限制 arena 数量，碎片上限 ~128MB
  2. OOMPolicy=continue —— OOM 只杀超限进程，不连坐整个服务组
  3. 本模块：定期 malloc_trim 归还 + 内存水位监控 + tracemalloc 按需诊断

用法（service.py 启动时）：
    from peng.ui.memory_guard import memory_guard
    memory_guard.start()   # 幂等

诊断（fly 运行期）：
    GET  /api/debug/memory           -> RSS/arena/对象统计快照
    POST /api/debug/memory/tracemalloc?enable=1&top=20  -> 开启后返回 top 分配点
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

# RSS 水位（超过则 warning 日志，便于提前发现异常增长）
_RSS_WARN_BYTES = 8 * 1024 * 1024 * 1024  # 8GB
_TRIM_INTERVAL_SEC = 300  # malloc_trim 周期
_STATUS_INTERVAL_SEC = 600  # 状态日志周期


def _load_libc() -> ctypes.CDLL | None:
    """加载 libc（malloc_trim 需要）；Windows 平台返回 None"""
    if os.name != "posix":
        return None
    try:
        return ctypes.CDLL("libc.so.6")
    except OSError:
        try:
            return ctypes.CDLL(None)
        except OSError:
            return None


def malloc_trim() -> int:
    """调用 glibc malloc_trim(0) 归还空闲内存给 OS

    Returns:
        非 0 = 成功释放了内存（glibc 语义）；0 = 无可释放；-1 = 平台不支持
    """
    libc = _load_libc()
    if libc is None or not hasattr(libc, "malloc_trim"):
        return -1
    try:
        return int(libc.malloc_trim(0))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"malloc_trim 异常: {e}")
        return -1


def read_rss_bytes() -> int:
    """读取当前进程 RSS（字节）"""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except Exception:  # noqa: BLE001
        return 0


def count_malloc_arenas() -> int:
    """统计 glibc malloc arena 数量（64MB 对齐的 rw 匿名 VMA 数，POSIX only）

    返回 0 表示无法统计（非 POSIX）。用于量化碎片状况。
    """
    if os.name != "posix":
        return 0
    n = 0
    try:
        with open("/proc/self/smaps", encoding="ascii", errors="ignore") as f:
            for line in f:
                # rw-p VMA 头行：地址区间起始按 64MB 对齐且大小恰为 HEAP_MAX_SIZE
                if " rw-p " in line:
                    parts = line.split("-", 1)
                    start = int(parts[0], 16)
                    if start and start % (64 * 1024 * 1024) == 0:
                        n += 1
    except OSError:
        return 0
    return n


class MemoryGuard:
    """fly 主进程内存守护：定期 trim + 水位监控；tracemalloc 按需诊断"""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._hotspot_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tracemalloc_enabled = False
        self._last_status: dict = {}
        self._peak_rss = 0

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        """启动守护线程（幂等）"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="memory-guard", daemon=True
        )
        self._thread.start()
        self._hotspot_thread = threading.Thread(
            target=self._hotspot_watch, name="memory-hotspot-watch", daemon=True
        )
        self._hotspot_thread.start()
        logger.info("🛡️ MemoryGuard 已启动（trim/监控周期见常量）")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        last_status = 0.0
        while not self._stop.wait(_TRIM_INTERVAL_SEC):
            try:
                freed = malloc_trim()
                now = time.time()
                if now - last_status >= _STATUS_INTERVAL_SEC:
                    last_status = now
                    self._last_status = self.status()
                    rss = self._last_status["rss_mb"]
                    self._peak_rss = max(self._peak_rss, rss)
                    level = (
                        logging.WARNING
                        if rss * 1024 * 1024 > _RSS_WARN_BYTES
                        else logging.INFO
                    )
                    logger.log(
                        level,
                        f"🛡️ 内存状态: RSS={rss}MB peak={self._peak_rss}MB "
                        f"arenas={self._last_status['arenas']} "
                        f"threads={self._last_status['threads']} "
                        f"malloc_trim={freed}",
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"MemoryGuard 周期任务异常: {e}")

    # ------------------------------------------------------------------ 诊断
    def __auto_snapshot_hotspots(self, stats: list, rate_mb: float) -> None:
        """分配速率激增时自动打印热点到日志（定位临时对象狂潮）"""
        lines = [f"🚨 分配速率激增 {rate_mb:.0f}MB/s，top 分配点："]
        for s in stats[:15]:
            lines.append(
                f"  {s.size / 1048576:9.2f}MB x{s.count:<9d} {s.traceback.format()[-1].strip()[:100]}"
            )
        logger.warning("\n".join(lines))

    def _hotspot_watch(self) -> None:
        """tracemalloc 开启期间的热点自动抓拍线程"""
        import tracemalloc

        last_peak = 0
        while not self._stop.wait(5):
            if not tracemalloc.is_tracing():
                continue
            _, peak = tracemalloc.get_traced_memory()
            rate_mb = (peak - last_peak) / 5 / 1048576
            last_peak = peak
            # 🔧 事务#3420：>20MB/s 视为狂潮，立即抓拍当时存活分配热点。
            # 狂潮进行中的快照能看到"正在分配"的代码位置（事后快照只看存活）。
            if rate_mb > 20:
                try:
                    stats = tracemalloc.take_snapshot().statistics("lineno")[:15]
                    self._auto_snapshot_hotspots(stats, rate_mb)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"热点抓拍异常: {e}")

    def status(self) -> dict:
        """当前内存状态快照"""
        rss = read_rss_bytes()
        import sys

        st = {
            "rss_mb": round(rss / 1024 / 1024, 1),
            "peak_rss_mb": self._peak_rss,
            "arenas": count_malloc_arenas(),
            "threads": threading.active_count(),
            "malloc_arena_max_env": os.environ.get("MALLOC_ARENA_MAX"),
            "tracemalloc": self._tracemalloc_enabled,
        }
        try:
            import gc

            st["gc_counts"] = dict(zip(("gen0", "gen1", "gen2"), gc.get_count()))
        except Exception:  # noqa: BLE001
            pass
        return st

    def set_tracemalloc(self, enabled: bool, top: int = 20) -> dict:
        """按需开关 tracemalloc 并返回 top 分配统计（定位泄漏点）"""
        import tracemalloc

        if enabled:
            if not tracemalloc.is_tracing():
                tracemalloc.start()
            self._tracemalloc_enabled = True
        else:
            if tracemalloc.is_tracing():
                tracemalloc.stop()
            self._tracemalloc_enabled = False
            return {"enabled": False}
        snapshot = tracemalloc.take_snapshot()
        stats = snapshot.statistics("lineno")[:top]
        current, peak = tracemalloc.get_traced_memory()
        result = {
            "enabled": True,
            "traced_mb": round(current / 1048576, 1),
            # 🔧 事务#3420：历史分配峰值。若 peak >> traced（如 peak=GB级而
            # traced=MB级）即"临时对象狂潮"：海量小对象分配后立即释放，
            # glibc 将 free chunk 留在 arena 不归还 OS（RSS 高水位堆积）。
            "peak_mb": round(peak / 1048576, 1),
            "top": [
                {
                    "file": s.traceback.format()[-1].strip(),
                    "blocks": s.count,
                    "size_mb": round(s.size / 1048576, 2),
                }
                for s in stats
            ],
        }
        return result


# 模块级单例
memory_guard = MemoryGuard()
