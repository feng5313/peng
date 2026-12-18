"""
事务#3520：list_tasks 默认排除 context 大字段（fly 主进程 OOM 根因修复）

背景：tasks.context 全库约 482MB，心跳监控每 7 秒 list_tasks(status="completed") 用
SELECT t.* 把数千条 completed 事务的 context 全部 detoast 进内存（实测单次 6.6s /
+4.2GB），持续内存 churn 使 glibc arena 堆膨胀到 60GB，主进程被 OOM killer 杀死。
"""

from unittest.mock import MagicMock, patch

import pytest

from peng.task.database import TaskDatabase

pytestmark = pytest.mark.unit


@pytest.fixture
def db():
    return object.__new__(TaskDatabase)


def _captured_sql(db, **kwargs):
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    conn.execute.return_value = cursor
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    with patch.object(db, "_get_connection", return_value=conn):
        db.list_tasks(**kwargs)
    sql = conn.execute.call_args[0][0]
    return " ".join(sql.split())


def test_list_tasks_default_excludes_context(db):
    sql = _captured_sql(db, status="completed")
    assert "t.*" not in sql
    assert "t.context" not in sql
    assert "t.id" in sql and "t.is_archived" in sql
    assert "FROM tasks t" in sql
    # 排除的只是 context，其余 53 列全部保留
    assert sql.count("t.") >= 53


def test_list_tasks_include_context_uses_select_star(db):
    sql = _captured_sql(db, status="completed", include_context=True)
    assert sql.startswith("SELECT t.* FROM tasks t")


def test_list_tasks_exclude_fields_adds_to_default(db):
    sql = _captured_sql(db, exclude_fields=["report", "checklist"])
    assert "t.context" not in sql
    assert "t.report" not in sql
    assert "t.checklist" not in sql
    assert "t.id" in sql
