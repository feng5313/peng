#!/usr/bin/env python3
"""§4.1 同文件 read-modify-write 串行化锁测试（🔧 事务#4372）

背景：Edit/Write/LineEdit 的 execute 均为"读 → 内存改 → 写回"，无锁时同一
并行批次里多个 Edit 同一文件交错执行——每个协程基于自己读到的旧内容写回全文，
后写者覆盖前写者，**静默丢弃其他编辑而全部报成功**（alma fileLock.ts 解决的问题）。
"""

import asyncio
import os
from pathlib import Path

import pytest

from peng.common import file_lock
from peng.common.file_lock import get_lock, lock_key, with_file_lock
from peng.tools.file import EditTool, LineEditTool, WriteTool

# ============================================================
# with_file_lock 基础语义
# ============================================================


class TestWithFileLockBasics:
    """with_file_lock 的串行/释放/归一化语义"""

    async def test_returns_fn_result(self):
        """返回 fn 的结果"""
        result = await with_file_lock("/tmp/x", lambda: asyncio.sleep(0, result=42))
        assert result == 42

    async def test_same_file_serialized_in_arrival_order(self):
        """同文件按到达顺序串行：每个 fn 看到前一个的副作用"""
        log: list[str] = []

        async def make(tag: str, delay: float):
            async def fn():
                log.append(f"{tag}:start")
                await asyncio.sleep(delay)
                log.append(f"{tag}:end")
                return tag

            return fn

        path = "/tmp/same.txt"
        r = await asyncio.gather(
            with_file_lock(path, await make("a", 0.02)),
            with_file_lock(path, await make("b", 0.01)),
            with_file_lock(path, await make("c", 0.0)),
        )
        assert r == ["a", "b", "c"]
        # 严格串行：a 结束后 b 才开始，b 结束后 c 才开始
        assert log == [
            "a:start",
            "a:end",
            "b:start",
            "b:end",
            "c:start",
            "c:end",
        ]

    async def test_different_files_run_in_parallel(self):
        """不同文件并行：慢的 fn 不阻塞另一个文件的 fn"""
        log: list[str] = []

        async def slow():
            log.append("slow:start")
            await asyncio.sleep(0.05)
            log.append("slow:end")

        async def fast():
            log.append("fast")

        await asyncio.gather(
            with_file_lock("/tmp/f1.txt", slow),
            with_file_lock("/tmp/f2.txt", fast),
        )
        assert log == ["slow:start", "fast", "slow:end"]

    async def test_exception_releases_lock(self):
        """fn 抛异常：异常传播给调用方，且锁被释放——后续同文件调用不被卡死"""

        async def boom():
            raise RuntimeError("boom")

        async def ok():
            return "ok"

        with pytest.raises(RuntimeError, match="boom"):
            await with_file_lock("/tmp/err.txt", boom)
        # 若锁未释放，下面会永久等待导致测试超时
        assert await asyncio.wait_for(with_file_lock("/tmp/err.txt", ok), timeout=1) == "ok"

    async def test_exception_does_not_block_waiting_callers(self):
        """前一个 fn 失败后，排队中的同文件调用照常执行（alma: run = prev.then(fn, fn)）"""

        async def boom():
            raise ValueError("x")

        async def ok():
            return "recovered"

        results = await asyncio.gather(
            with_file_lock("/tmp/q.txt", boom),
            with_file_lock("/tmp/q.txt", ok),
            return_exceptions=True,
        )
        assert isinstance(results[0], ValueError)
        assert results[1] == "recovered"


class TestLockKey:
    """锁键按 realpath 归一化"""

    def test_realpath_normalization(self, tmp_path: Path):
        """/a/./b、/a/x/../b、相对路径解析后同键；符号链接同键"""
        (tmp_path / "a").mkdir()
        (tmp_path / "a" / "b").write_text("hi")
        os.symlink(tmp_path / "a" / "b", tmp_path / "link")
        abs_b = str(tmp_path / "a" / "b")
        assert lock_key(f"{tmp_path}/a/./b") == lock_key(abs_b)
        assert lock_key(f"{tmp_path}/a/x/../b") == lock_key(abs_b)
        assert lock_key(str(tmp_path / "link")) == lock_key(abs_b)
        cwd = os.getcwd()
        try:
            os.chdir(tmp_path / "a")
            assert lock_key("b") == lock_key(abs_b)
        finally:
            os.chdir(cwd)

    def test_nonexistent_path_still_normalized(self, tmp_path: Path):
        """不存在的路径（Write 新建文件）同样能生成稳定键"""
        p = tmp_path / "new" / "file.txt"
        assert lock_key(str(p)) == lock_key(f"{tmp_path}/new/./file.txt")
        assert os.path.isabs(lock_key(str(p)))

    def test_get_lock_same_object_for_same_file(self, tmp_path: Path):
        """同路径返回同一把锁，不同路径不同锁"""
        p1 = str(tmp_path / "1.txt")
        p2 = str(tmp_path / "2.txt")
        assert get_lock(p1) is get_lock(p1)
        assert get_lock(p1) is not get_lock(p2)

    def test_locks_are_garbage_collected_without_holders(self, tmp_path: Path):
        """无持有者时锁表条目自动回收（WeakValueDictionary），长会话不泄漏"""
        file_lock.clear_locks()
        p = str(tmp_path / "gc.txt")
        lock = get_lock(p)
        assert lock_key(p) in file_lock._locks
        del lock
        # 引用消失后条目应被回收（CPython 立即回收）
        assert lock_key(p) not in file_lock._locks


# ============================================================
# 工具层：Edit/Write/LineEdit 同文件并发
# ============================================================


@pytest.fixture
def tools():
    """本地 nest 环境下直接调用 _execute_local_* 路径（绕过 nest client）"""
    return EditTool(), LineEditTool(), WriteTool()


class TestEditConcurrency:
    """并发 Edit 同一文件：零丢失"""

    async def test_ten_concurrent_edits_same_file_all_applied(self, tmp_path: Path, tools):
        """10 个并发 Edit 同一文件（各自替换不同的锚点行）→ 10 处全部生效

        无锁时：每个协程读到同一份旧内容，各改一处后写回全文，最后只剩一个
        协程的修改（其余 9 处静默丢失），而所有调用都报"编辑应用成功"。
        """
        edit, _, _ = tools
        path = tmp_path / "concurrent.txt"
        lines = [f"anchor_{i} = 0" for i in range(10)]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        async def one(i: int):
            # 人为放大交错窗口：让所有协程都先完成"读"再进入"写"
            return await edit._execute_local_edit(
                str(path), f"anchor_{i} = 0", f"anchor_{i} = {i + 1}", False
            )

        results = await asyncio.gather(*(one(i) for i in range(10)))
        for r in results:
            assert "成功" in r.summary

        content = path.read_text(encoding="utf-8")
        for i in range(10):
            assert f"anchor_{i} = {i + 1}" in content, f"第 {i} 处编辑丢失"
        assert " = 0" not in content

    async def test_concurrent_edits_different_files_not_blocked(self, tmp_path: Path, tools):
        """不同文件并发 Edit 互不阻塞，结果各自正确"""
        edit, _, _ = tools
        files = [tmp_path / f"f{i}.txt" for i in range(5)]
        for i, f in enumerate(files):
            f.write_text(f"x = {i}\n", encoding="utf-8")

        async def one(f: Path, i: int):
            new_val = i * 10 + 100
            return await edit._execute_local_edit(str(f), f"x = {i}\n", f"x = {new_val}\n", False)

        results = await asyncio.gather(*(one(f, i) for i, f in enumerate(files)))
        for i, (f, r) in enumerate(zip(files, results, strict=True)):
            assert "成功" in r.summary
            assert f.read_text(encoding="utf-8") == f"x = {i * 10 + 100}\n"

    async def test_edit_exception_does_not_poison_lock(self, tmp_path: Path, tools):
        """Edit 内部异常（如 oldString 不存在）不会卡死后续同文件 Edit"""
        edit, _, _ = tools
        path = tmp_path / "poison.txt"
        path.write_text("keep\n", encoding="utf-8")

        r_bad = await edit._execute_local_edit(str(path), "nope", "x", False)
        assert "成功" not in r_bad.summary

        r_ok = await asyncio.wait_for(
            edit._execute_local_edit(str(path), "keep", "kept", False), timeout=1
        )
        assert "成功" in r_ok.summary
        assert path.read_text(encoding="utf-8") == "kept\n"


class TestCrossToolSerialization:
    """Edit / LineEdit / Write 在同一文件上混合并发也串行"""

    async def test_edit_and_line_edit_same_file_both_applied(self, tmp_path: Path, tools):
        """并发：Edit 改第 1 行 + LineEdit 在末尾插入新行 → 两者都生效"""
        edit, line_edit, _ = tools
        path = tmp_path / "mixed.txt"
        path.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

        r_edit, r_le = await asyncio.gather(
            edit._execute_local_edit(str(path), "a = 1", "a = 111", False),
            line_edit._execute_local(str(path), "insert", None, None, 3, "d = 4", "after"),
        )
        assert "成功" in r_edit.summary
        assert r_le.summary  # 行编辑成功有描述
        content = path.read_text(encoding="utf-8")
        assert "a = 111" in content
        assert "d = 4" in content
        assert "a = 1\n" not in content

    async def test_write_then_edit_concurrently_edit_wins_on_its_anchor(
        self, tmp_path: Path, tools
    ):
        """Write 全文覆盖与 Edit 并发：按到达顺序串行，Edit 的锚点若仍在则生效"""
        edit, _, write = tools
        path = tmp_path / "we.txt"
        path.write_text("old\n", encoding="utf-8")

        async def do_write():
            await asyncio.sleep(0)  # 让 Edit 先到达锁队列
            return await write._execute_local_write(str(path), "k = 1\nz = 0\n")

        r_edit, r_w = await asyncio.gather(
            edit._execute_local_edit(str(path), "old", "old2", False),
            do_write(),
        )
        assert "成功" in r_edit.summary
        assert "成功" in r_w.summary
        # Edit 先执行（old→old2），随后 Write 整体覆盖为 k/z
        assert path.read_text(encoding="utf-8") == "k = 1\nz = 0\n"

    async def test_concurrent_writes_same_file_last_wins_without_corruption(
        self, tmp_path: Path, tools
    ):
        """并发 Write 同一文件：串行执行，最终内容是某一个完整版本，而非交错碎片"""
        _, _, write = tools
        path = tmp_path / "w.txt"
        big = [f"line {i} " + "x" * 200 for i in range(200)]

        async def one(i: int):
            return await write._execute_local_write(str(path), "\n".join(big) + f"\nversion={i}\n")

        await asyncio.gather(*(one(i) for i in range(8)))
        final = path.read_text(encoding="utf-8")
        versions = [ln for ln in final.splitlines() if ln.startswith("version=")]
        assert len(versions) == 1  # 恰好一个完整版本，无交错
        assert len(final.splitlines()) == 201
