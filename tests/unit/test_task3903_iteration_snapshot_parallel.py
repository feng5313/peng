"""事务#3903：迭代快照后台化（与 LLM 生成并行）+ 统一 join 点语义测试

覆盖：
1. _create_iteration_backup 启动后台快照后立即返回（不等 create_iteration_snapshot）
2. _join_iteration_backup 等待完成 → 指纹更新 + 回滚链接写入
3. join 超预算 → cancel 后台 task + 指数退避 + 黄字提示
4. 下一轮 _create_iteration_backup 自动 join 上一轮遗留快照
5. 快照失败（meta=None）→ 指纹不更新 + 退避；成功后清零
6. 快照抛异常 → 不更新指纹（下一轮重试）
7. join 本身不传播后台异常，CancelledError 原样传播（外层取消语义）
"""
import asyncio
import threading
import time
import types

import pytest

from peng.llm import tool_engine as te
from peng.service.tool_backup import ToolBackupManager


class _Out:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def write_output(self, task_id, content, source="system", **_):
        self.lines.append((source, content))


def _engine(monkeypatch, *, budget=30.0, workdir="/tmp/wd"):
    eng = te.ToolExecutionEngine.__new__(te.ToolExecutionEngine)
    eng._iteration = 0
    eng._task = {"id": 7, "nest": "local", "workdir": workdir}
    eng._last_backup_fingerprint = None
    eng._iter_snap_task = None
    eng._iter_snap_started = 0.0
    eng._iter_snap_budget = 0.0
    eng._iter_snap_fail_count = 0
    eng._iter_snap_skip_until = 0.0
    eng.llm = types.SimpleNamespace(thinking_type="normal")
    eng._provider_preserve_thinking = lambda: False
    eng.task_manager = types.SimpleNamespace(
        db=types.SimpleNamespace(get_task=lambda tid: {"checklist": "cl"})
    )
    out = _Out()
    monkeypatch.setattr(te, "get_output_manager", lambda: out)
    monkeypatch.setattr("peng.config.loader.get_snapshot_budget_seconds", lambda: budget)
    eng._out = out
    return eng


def _history(msg="m1"):
    return types.SimpleNamespace(to_context=lambda **_: {"messages": [{"role": "user", "content": msg}]})


def _display(meta):
    return f"↩️ 回滚 iter#{meta['iteration']}"


@pytest.fixture(autouse=True)
def _display_patch(monkeypatch):
    monkeypatch.setattr(ToolBackupManager, "generate_iteration_backup_display", staticmethod(_display))


@pytest.mark.asyncio
async def test_snapshot_runs_in_background_and_join_writes_link(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow_snapshot(**kw):
        started.set()
        release.wait(5)
        return {"iteration": kw["iteration"]}

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(slow_snapshot))
    eng = _engine(monkeypatch)

    t0 = time.perf_counter()
    await eng._create_iteration_backup(7, _history())
    launch_ms = (time.perf_counter() - t0) * 1000
    # 1. 立即返回：快照线程阻塞中，主流程未被卡住
    assert launch_ms < 200, f"启动快照应非阻塞，实际 {launch_ms:.0f}ms"
    assert await asyncio.to_thread(started.wait, 2), "后台线程应已启动"
    assert eng._iter_snap_task is not None and not eng._iter_snap_task.done()
    assert eng._last_backup_fingerprint is None, "未 join 前指纹不应更新"
    assert eng._out.lines == [], "未 join 前不应写回滚链接"

    # 2. join 等待完成 → 指纹 + 链接
    release.set()
    await eng._join_iteration_backup(7)
    assert eng._iter_snap_task is None
    assert eng._last_backup_fingerprint is not None
    assert len(eng._out.lines) == 1 and "iter#1" in eng._out.lines[0][1]
    assert eng._iter_snap_fail_count == 0 and eng._iter_snap_skip_until == 0.0

    # 再次 join 无副作用
    await eng._join_iteration_backup(7)
    assert len(eng._out.lines) == 1


@pytest.mark.asyncio
async def test_join_over_budget_cancels_and_backs_off(monkeypatch):
    def never_snapshot(**kw):
        time.sleep(3)
        return {"iteration": kw["iteration"]}

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(never_snapshot))
    eng = _engine(monkeypatch, budget=0.3)
    await eng._create_iteration_backup(7, _history())

    t0 = time.perf_counter()
    await eng._join_iteration_backup(7)
    waited = time.perf_counter() - t0
    assert 0.2 <= waited < 1.5, f"join 应在剩余预算附近超时，实际 {waited:.2f}s"
    assert eng._iter_snap_task is None
    assert eng._iter_snap_fail_count == 1
    assert eng._iter_snap_skip_until > time.monotonic() + 50, "应指数退避 60s 起"
    assert eng._last_backup_fingerprint is None, "超时快照不得更新指纹"
    assert len(eng._out.lines) == 1 and "预算已跳过" in eng._out.lines[0][1]
    # 后台 task 已被取消（线程仍在 sleep，结果丢弃）
    await asyncio.sleep(0)
    # 退避期内下一轮直接跳过
    await eng._create_iteration_backup(7, _history("m2"))
    assert eng._iter_snap_task is None and len(eng._out.lines) == 1


@pytest.mark.asyncio
async def test_next_iteration_joins_previous_task(monkeypatch):
    calls = []

    def snapshot(**kw):
        calls.append(kw["iteration"])
        time.sleep(0.05)
        return {"iteration": kw["iteration"]}

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(snapshot))
    eng = _engine(monkeypatch)
    await eng._create_iteration_backup(7, _history("a"))
    assert eng._iter_snap_task is not None
    eng._iteration = 1  # 模拟上一轮工具执行后迭代号自增
    # 第二轮未经 _join_iteration_backup 直接进入准备阶段 → 自动收口上一轮
    await eng._create_iteration_backup(7, _history("b"))
    await asyncio.sleep(0.15)  # 让出控制权，第二轮后台线程启动
    assert calls == [1, 2], "上一轮应先 join 再启动新一轮"
    await eng._join_iteration_backup(7)
    assert [l for l in eng._out.lines if "iter#2" in l[1]]


@pytest.mark.asyncio
async def test_snapshot_none_backs_off_then_success_clears(monkeypatch):
    results = iter([None, None, {"iteration": 3}])
    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(lambda **kw: next(results)))
    eng = _engine(monkeypatch)
    for i in range(3):
        eng._iter_snap_skip_until = 0.0  # 测试中跳过退避窗口，直接验证计数/清零
        await eng._create_iteration_backup(7, _history(f"m{i}"))
        await eng._join_iteration_backup(7)
    assert eng._iter_snap_fail_count == 0 and eng._iter_snap_skip_until == 0.0, "成功后退避清零"
    assert eng._last_backup_fingerprint is not None
    assert len(eng._out.lines) == 1 and "iter#3" in eng._out.lines[0][1]


@pytest.mark.asyncio
async def test_snapshot_exception_keeps_fingerprint(monkeypatch):
    def boom(**kw):
        raise RuntimeError("git 爆了")

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(boom))
    eng = _engine(monkeypatch)
    eng._last_backup_fingerprint = "prev"
    await eng._create_iteration_backup(7, _history("x"))
    await eng._join_iteration_backup(7)
    assert eng._last_backup_fingerprint == "prev", "异常不得更新指纹"
    assert eng._out.lines == []


@pytest.mark.asyncio
async def test_join_propagates_outer_cancel(monkeypatch):
    """外层取消主流程时 join 原样传播 CancelledError（后台 task 由 loop 收尾）"""
    started = threading.Event()
    release = threading.Event()

    def slow(**kw):
        started.set()
        release.wait(5)
        return {"iteration": 1}

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(slow))
    eng = _engine(monkeypatch, budget=0)  # 不限时
    await eng._create_iteration_backup(7, _history())
    assert await asyncio.to_thread(started.wait, 2)
    joiner = asyncio.ensure_future(eng._join_iteration_backup(7))
    await asyncio.sleep(0.05)
    joiner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await joiner
    release.set()


@pytest.mark.asyncio
async def test_fingerprint_dedup_skips_launch(monkeypatch):
    """指纹相同（history/checklist 无变化）不启动后台快照"""
    n = []

    def snapshot(**kw):
        n.append(1)
        return {"iteration": 1}

    monkeypatch.setattr(ToolBackupManager, "create_iteration_snapshot", staticmethod(snapshot))
    eng = _engine(monkeypatch)
    await eng._create_iteration_backup(7, _history("same"))
    await eng._join_iteration_backup(7)
    await eng._create_iteration_backup(7, _history("same"))
    assert eng._iter_snap_task is None and n == [1]
