"""
事务#3558 回归测试：定时器重启根事务前清除 checklist/report 并删除其所有子事务

需求（风主原话）：
对于设置了定时器或有 @timer= 的根事务，timer 重启事务时，
应该先清除其 checklist 和 report，删除其所有子事务！

测试覆盖：
1. TaskDatabase.delete_descendants：只删后代（不含自身）、一条SQL、只广播一次、无后代直接返回
2. TaskManager.reset_task_for_timer_restart：
   - 非根事务不处理
   - 根事务：运行中的子事务先杀进程/清浏览器 → 删后代 → 清 checklist/report（顺序）
   - 无子事务的根事务仍清 checklist/report
3. TaskTimer._restart_task：重启前先调用周期清理（顺序：清理 → restart_task）
"""
from __future__ import annotations

# 在导入 peng 模块之前 mock psycopg2 及所有子模块，避免环境依赖
import sys
from unittest.mock import MagicMock

_mock_psycopg2 = MagicMock()
_mock_psycopg2.IntegrityError = type("IntegrityError", (Exception,), {})
_mock_psycopg2.errors = MagicMock()
sys.modules.setdefault("psycopg2", _mock_psycopg2)
sys.modules.setdefault("psycopg2.extras", MagicMock())
sys.modules.setdefault("psycopg2.pool", MagicMock())
sys.modules.setdefault("psycopg2.errors", MagicMock())
sys.modules.setdefault("asyncpg", MagicMock())

import pytest  # noqa: E402
from unittest.mock import patch  # noqa: E402

from peng.common.types import MetaSingleton  # noqa: E402
from peng.task.database import TaskDatabase  # noqa: E402
from peng.task.manager import TaskManager  # noqa: E402
from peng.task.timer import TaskTimer  # noqa: E402


# ==================== Fixtures ====================


@pytest.fixture(autouse=True)
def _clean_singletons():
    """每个测试前后清理 MetaSingleton 缓存，避免测试间状态污染"""
    saved = dict(MetaSingleton._instances)
    MetaSingleton._instances.clear()
    yield
    MetaSingleton._instances.clear()
    MetaSingleton._instances.update(saved)


def _task(tid, status="completed", parent=None, **extra):
    t = {"id": tid, "status": status, "parent_task_id": parent, "message_id": None}
    t.update(extra)
    return t


@pytest.fixture
def mock_db():
    """创建 mock 的 TaskDatabase 实例，绕过 PostgreSQL 连接"""
    with patch.object(TaskDatabase, "__init__", lambda self: None):
        db = TaskDatabase()
        db.update_task = MagicMock(return_value=True)
        db.get_descendants = MagicMock(return_value=[])
        db.delete_descendants = MagicMock(return_value=0)
        return db


@pytest.fixture
def tm(mock_db):
    """创建 mock 的 TaskManager 实例（绕过 __init__，手动注入 db）"""
    with patch.object(TaskManager, "__init__", lambda self: None):
        manager = TaskManager()
        manager.db = mock_db
        return manager


@pytest.fixture
def timer(tm):
    """创建 TaskTimer，注入 mock 的 TaskManager"""
    with patch.object(TaskTimer, "__init__", lambda self: None):
        t = TaskTimer()
        t.task_manager = tm
        return t


# ==================== TaskDatabase.delete_descendants ====================


class TestDeleteDescendants:
    def _db_with_conn(self, rowcount):
        with patch.object(TaskDatabase, "__init__", lambda self: None):
            db = TaskDatabase()
        conn = MagicMock()
        conn.__enter__ = MagicMock(return_value=conn)
        conn.__exit__ = MagicMock(return_value=False)
        conn.execute.return_value.rowcount = rowcount
        db._get_connection = MagicMock(return_value=conn)
        db._notify_webui = MagicMock()
        return db, conn

    def test_deletes_only_descendants_not_self(self):
        db, conn = self._db_with_conn(rowcount=3)
        db.get_descendants = MagicMock(
            return_value=[{"id": 11}, {"id": 12}, {"id": 13}]
        )
        assert db.delete_descendants(10) == 3
        sql, params = conn.execute.call_args.args
        assert sql.startswith("DELETE FROM tasks WHERE id IN (")
        assert params == [11, 12, 13], "只删后代ID，绝不能包含事务自身"
        db._notify_webui.assert_called_once()
        action, task_id, details = db._notify_webui.call_args.args
        assert action == "deleted" and task_id == 10
        assert details == {"deleted_task_ids": [11, 12, 13]}

    def test_no_descendants_no_sql_no_broadcast(self):
        db, conn = self._db_with_conn(rowcount=0)
        db.get_descendants = MagicMock(return_value=[])
        assert db.delete_descendants(10) == 0
        conn.execute.assert_not_called()
        db._notify_webui.assert_not_called()


# ==================== TaskManager.reset_task_for_timer_restart ====================


class TestResetForTimerRestart:
    def test_non_root_task_untouched(self, tm):
        tm.db.get_task = MagicMock(return_value=_task(20, parent=10))
        assert tm.reset_task_for_timer_restart(20) == 0
        tm.db.get_descendants.assert_not_called()
        tm.db.delete_descendants.assert_not_called()
        tm.db.update_task.assert_not_called()

    def test_missing_task_untouched(self, tm):
        tm.db.get_task = MagicMock(return_value=None)
        assert tm.reset_task_for_timer_restart(99) == 0
        tm.db.update_task.assert_not_called()

    def test_root_with_running_children_kill_then_delete_then_clear(self, tm):
        tm.db.get_task = MagicMock(return_value=_task(10, status="paused"))
        tm.db.get_descendants = MagicMock(
            return_value=[
                _task(11, status="running", parent=10, process_id=4321),
                _task(12, status="completed", parent=11),
                _task(13, status="accepting", parent=10),
                _task(14, status="paused", parent=10),
            ]
        )
        tm.db.delete_descendants = MagicMock(return_value=4)
        killed_order = []
        with (
            patch.object(
                tm, "_cleanup_nest_browser", side_effect=lambda tid: killed_order.append(("browser", tid))
            ),
            patch.object(
                tm,
                "_kill_tasks_processes",
                side_effect=lambda ids, **kw: killed_order.append(("kill", list(ids))),
            ),
            patch.object(
                tm.db,
                "delete_descendants",
                side_effect=lambda tid: killed_order.append(("delete", tid)) or 4,
            ),
        ):
            assert tm.reset_task_for_timer_restart(10) == 4

        # 只对 running/accepting 的子事务清浏览器、杀进程；completed/paused 的不处理
        assert ("browser", 11) in killed_order and ("browser", 13) in killed_order
        assert ("browser", 12) not in killed_order and ("browser", 14) not in killed_order
        kill_calls = [c for c in killed_order if c[0] == "kill"]
        assert kill_calls == [("kill", [11, 13])]
        # 顺序保证：杀进程必须在删除之前（删除后 DB 读不到 process_id）
        assert killed_order.index(("kill", [11, 13])) < killed_order.index(("delete", 10))
        tm.db.update_task.assert_called_once_with(10, checklist="", report="")

    def test_root_without_children_still_clears_checklist_report(self, tm):
        tm.db.get_task = MagicMock(return_value=_task(10, status="completed"))
        with patch.object(tm, "_kill_tasks_processes") as kill, patch.object(
            tm, "_cleanup_nest_browser"
        ) as browser:
            assert tm.reset_task_for_timer_restart(10) == 0
        kill.assert_not_called()
        browser.assert_not_called()
        tm.db.delete_descendants.assert_called_once_with(10)
        tm.db.update_task.assert_called_once_with(10, checklist="", report="")


# ==================== TaskTimer._restart_task ====================


class TestTimerRestart:
    def test_cleanup_runs_before_restart(self, timer, tm):
        calls = []

        def _reset(tid, *a, **kw):
            calls.append(("reset", tid))
            return 2

        async def _restart(tid, keep_context=False, reason="", force=True):
            calls.append(("restart", tid, keep_context, force))
            return True

        tm.reset_task_for_timer_restart = _reset
        tm.restart_task = _restart
        tm.db.update_task = MagicMock(return_value=True)

        output_mod = MagicMock()
        with patch.dict(
            sys.modules, {"peng.task.output_manager": output_mod}
        ):
            timer._restart_task(10, keep_context=True, timer=60, base_time="", status="paused")

        assert calls[0] == ("reset", 10), "周期清理必须在 restart_task 之前"
        assert calls[1] == ("restart", 10, True, False)
        # 清理了 2 个子事务 → 输出新周期提示（吉时已到 + 清理提示）
        written = [c.kwargs["content"] for c in output_mod.get_output_manager.return_value.write_output.call_args_list]
        assert any("吉时已到" in c for c in written)
        assert any("删除子事务 2 个" in c for c in written)

    def test_restart_failure_after_cleanup_does_not_crash(self, timer, tm):
        tm.reset_task_for_timer_restart = MagicMock(return_value=1)

        async def _restart(tid, keep_context=False, reason="", force=True):
            return False

        tm.restart_task = _restart
        tm.db.update_task = MagicMock(return_value=True)
        timer._restart_task(10, keep_context=False, timer=60, base_time="", status="completed")
        tm.reset_task_for_timer_restart.assert_called_once_with(10)
        tm.db.update_task.assert_not_called()
