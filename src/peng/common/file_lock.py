"""同文件 read-modify-write 串行化锁（🔧 事务#4372，refine1 §4.1）

背景（alma fileLock.ts 解决的同类问题）：模型 routinely 在一个并行批次里对同一
文件发多个 Edit/Write，每个工具 execute 都是"读文件 → 内存修改 → 写回全文"，
全程无锁时多个协程交错执行——后写者覆盖前写者，**静默丢弃其他编辑而所有调用
都报成功**。

语义与 alma ``withFileLock(resolvedPath, fn)`` 一致：
- 键为 ``os.path.realpath`` 归一化后的绝对路径（同一文件的不同写法共用一把锁）；
- 同文件串行（前一个 fn 完成后才放行下一个，成败都放行）、跨文件并行；
- 锁在 fn 完成（正常返回或抛异常）后立即释放；
- 锁对象用 ``WeakValueDictionary`` 持有：没有任何协程持有时字典条目自动回收，
  长会话中不会随编辑过的文件数无限增长。

纯 asyncio 实现、零 I/O 依赖（锁本身不触碰文件系统，除 realpath 归一化）。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from weakref import WeakValueDictionary

# 按归一化路径持有的锁表；WeakValueDictionary 保证无持有者时自动清理
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def lock_key(resolved_path: str) -> str:
    """把路径归一化为锁表键（realpath，不存在于磁盘的文件原样绝对化）。

    ``os.path.realpath`` 对不存在的路径也能解析（只做符号链接与 ``..`` 展开），
    因此新建文件（Write 首次写入）同样能按路径串行化。
    """
    return os.path.realpath(os.path.abspath(os.path.expanduser(resolved_path)))


def get_lock(resolved_path: str) -> asyncio.Lock:
    """取（或创建）指定路径对应的 asyncio.Lock。

    同一时刻只要有一个协程持有该锁对象，WeakValueDictionary 就会保留该条目，
    后来的调用者拿到的是同一把锁；全部释放后条目被回收，下次再按需新建。
    """
    key = lock_key(resolved_path)
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


async def with_file_lock[T](resolved_path: str, fn: Callable[[], Awaitable[T]]) -> T:
    """在文件级串行化锁保护下执行异步 fn，返回 fn 的结果。

    用法（Edit/Write/LineEdit 的"读 → 改 → 写回"整体包入）::

        return await with_file_lock(
            str(path), lambda: self._write_edit(path, old, new, replace_all)
        )

    - 同一文件（realpath 相同）的多个 with_file_lock 调用严格按到达顺序执行，
      前一个 fn 无论成功还是抛异常，后一个都会继续（不会因异常卡死队列）；
    - 不同文件的调用互不阻塞（各自独立的锁对象）；
    - fn 抛出的异常原样向调用方传播，锁在传播前已释放。
    """
    lock = get_lock(resolved_path)
    async with lock:
        # async with 在 fn 抛异常时同样会释放锁（等价于 finally: lock.release()）
        return await fn()


def clear_locks() -> None:
    """清空锁表（仅供测试隔离使用；运行期不应调用）"""
    _locks.clear()


__all__ = ["clear_locks", "get_lock", "lock_key", "with_file_lock"]
