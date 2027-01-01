"""
测试事务#4370：bin/msg delete 报"删除失败"但实际已删除

根因：MessageManager.delete_message 成功路径硬编码 "success": False，
导致 CLI print_remove_result 永远走失败分支。

测试覆盖：
1. 消息存在且删除成功（deleted_messages > 0）→ success=True，无 error 键
2. 消息不存在 → success=False，error 含"不存在"
3. 消息存在但 DB 层删除 0 条（如并发已删）→ success=False，error 含"删除失败"
4. CLI cmd_delete：成功时返回 0 并打印"✅ 已删除"，失败时返回 1 并打印"❌"
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock

_mock_psycopg2 = MagicMock()
_mock_psycopg2.IntegrityError = type("IntegrityError", (Exception,), {})
sys.modules.setdefault("psycopg2", _mock_psycopg2)
sys.modules.setdefault("psycopg2.extras", MagicMock())
sys.modules.setdefault("psycopg2.pool", MagicMock())
sys.modules.setdefault("psycopg2.errors", MagicMock())
sys.modules.setdefault("asyncpg", MagicMock())

import pytest

from peng.common.types import MetaSingleton
from peng.message.manager import MessageManager


@pytest.fixture(autouse=True)
def _clean_singletons():
    saved = dict(MetaSingleton._instances)
    MetaSingleton._instances.clear()
    yield
    MetaSingleton._instances.clear()
    MetaSingleton._instances.update(saved)


def _make_manager(msg, db_deleted, tasks=None, task_deleted=0):
    """构造绕过 __init__ 的 MessageManager，注入 mock db / task_manager"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(MessageManager, "__init__", lambda self: None)
        mm = MessageManager()
    mm.db = MagicMock()
    mm.db.get_message = MagicMock(return_value=msg)
    mm.db.delete_message_recursive = MagicMock(return_value=db_deleted)
    tm = MagicMock()
    tm.get_tasks_by_message = MagicMock(return_value=tasks or [])
    tm.db.delete_task_recursive = MagicMock(return_value=task_deleted)
    mm._task_manager = tm
    return mm


class TestManagerDeleteMessageResult:
    def test_success_when_deleted(self):
        mm = _make_manager(msg={"id": 5}, db_deleted=3, tasks=[{"id": 9}], task_deleted=2)
        result = mm.delete_message(5)
        assert result["success"] is True
        assert "error" not in result
        assert result["msg_id"] == 5
        assert result["deleted_messages"] == 3
        assert result["deleted_tasks"] == 2
        # 任务删除必须在消息删除之前（传 _delete_message=False）
        mm.db.delete_message_recursive.assert_called_once_with(5, False)
        tm = mm._task_manager
        tm.db.delete_task_recursive.assert_called_once_with(9, False, _delete_message=False)

    def test_success_without_tasks(self):
        mm = _make_manager(msg={"id": 7}, db_deleted=1)
        result = mm.delete_message(7, force=True)
        assert result["success"] is True
        assert result["deleted_messages"] == 1
        assert result["deleted_tasks"] == 0
        mm.db.delete_message_recursive.assert_called_once_with(7, True)

    def test_msg_not_exist(self):
        mm = _make_manager(msg=None, db_deleted=0)
        result = mm.delete_message(42)
        assert result["success"] is False
        assert "不存在" in result["error"]
        mm.db.delete_message_recursive.assert_not_called()

    def test_db_deleted_zero(self):
        """消息存在但 DB 层删了 0 条（如并发已删）→ 失败并带 error"""
        mm = _make_manager(msg={"id": 8}, db_deleted=0)
        result = mm.delete_message(8)
        assert result["success"] is False
        assert "删除失败" in result["error"]
        assert result["deleted_messages"] == 0


class TestCliCmdDelete:
    def _run(self, capsys, result):
        from peng.cli import _msg_impl

        cli_service = MagicMock()
        cli_service.get_message_manager.return_value.delete_message = MagicMock(return_value=result)
        args = MagicMock(id=5, force=False)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_msg_impl, "cli_service", cli_service)
            rc = _msg_impl.cmd_delete(args)
        return rc, capsys.readouterr().out

    def test_cli_success_exit_0(self, capsys):
        rc, out = self._run(capsys, {"success": True, "msg_id": 5, "deleted_messages": 2, "deleted_tasks": 1})
        assert rc == 0
        assert "✅ 已删除 2 条消息" in out
        assert "1 个事务" in out
        assert "❌" not in out

    def test_cli_failure_exit_1(self, capsys):
        rc, out = self._run(capsys, {"success": False, "msg_id": 5, "error": "消息#5不存在。", "deleted_messages": 0})
        assert rc == 1
        assert "❌ 消息#5不存在。" in out

    def test_cli_no_id(self, capsys):
        from peng.cli import _msg_impl

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_msg_impl, "cli_service", MagicMock())
            rc = _msg_impl.cmd_delete(MagicMock(id=None))
        assert rc == 1
        assert "请指定要删除的消息 ID" in capsys.readouterr().out
