"""事务#4367：task msg 子命令——未识别字符串参数作为回复内容，回复给根事务的根消息

覆盖：
- 解析器：msg 接受 id + 可变 message + --file/--timeout/--sender
- 无内容：保持原「显示根消息上下文」行为
- 有内容：回复给根事务（沿 root_id 上溯）的根消息，nest/workdir 透传、发送者由 --sender 指定
- --file 优先并与 message 拼接；内容为空白时拒绝
- 发送失败（重复消息/创建失败）返回 1
"""

from __future__ import annotations

import argparse

import pytest

from peng.cli import _task_impl


class _FakeTM:
    def __init__(self, tasks):
        self._tasks = tasks

    def get_task(self, task_id):
        return self._tasks.get(task_id)


@pytest.fixture
def fake_cli_service(monkeypatch):
    """替换 peng.message.cli_service（_cmd_msg_reply 按名延迟导入）"""
    calls = []

    class _FakeCliService:
        result = {"id": 9001, "receiver": "风主🍃", "timestamp": "2027-01-01 18:00:00", "content": "x"}

        @staticmethod
        def send_message(content, reply_to_id, timeout, from_, to, nest, workdir):
            calls.append(
                {
                    "content": content,
                    "reply_to": reply_to_id,
                    "timeout": timeout,
                    "from": from_,
                    "to": to,
                    "nest": nest,
                    "workdir": workdir,
                }
            )
            return dict(_FakeCliService.result)

    import peng.message as msg_pkg

    monkeypatch.setattr(msg_pkg, "cli_service", _FakeCliService, raising=False)
    return calls, _FakeCliService


def _run(monkeypatch, tasks, argv):
    monkeypatch.setattr(_task_impl, "get_task_manager", lambda: _FakeTM(tasks))
    parser = _task_impl.build_parser()
    args = parser.parse_args(argv)
    return _task_impl.cmd_msg(args)


# 根事务 #1 (message 100) -> 子事务 #5 (message 500)
_TASKS = {
    1: {"id": 1, "root_id": None, "message_id": 100},
    5: {"id": 5, "root_id": 1, "message_id": 500},
}


class TestParser:
    def test_msg_without_content(self):
        args = _task_impl.build_parser().parse_args(["msg", "5"])
        assert args.id == 5
        assert args.message == []
        assert args.file is None
        assert args.timeout is None
        assert args.sender is None

    def test_msg_with_joined_content(self):
        args = _task_impl.build_parser().parse_args(["msg", "5", "已完成。", "请审核"])
        assert args.id == 5
        assert args.message == ["已完成。", "请审核"]

    def test_msg_with_trailing_options(self):
        args = _task_impl.build_parser().parse_args(
            ["msg", "5", "已完成。", "--timeout", "30", "--sender", "事务#9", "--file", "/tmp/x"]
        )
        assert args.message == ["已完成。"]
        assert args.timeout == 30
        assert args.sender == "事务#9"
        assert args.file == "/tmp/x"


class TestReply:
    def test_reply_goes_to_root_task_message(self, monkeypatch, fake_cli_service, capsys):
        calls, _ = fake_cli_service
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "子事务回复", "根消息"])
        assert rc == 0
        assert len(calls) == 1
        # 回复目标沿 root_id 上溯到根事务#1 的根消息 #100，而非子事务自身消息 #500
        assert calls[0]["reply_to"] == 100
        assert calls[0]["content"] == "子事务回复 根消息"
        # 默认方向 风主🍃→鹏（CLI 调用者=风主；接收者 None 由数据库层 is_agent_side 推导）
        # 禁止留 None：database.create_message 在两者皆空时兜底 鹏→风主，方向相反
        assert calls[0]["from"] == _task_impl.get_master_name()
        assert calls[0]["to"] is None
        assert calls[0]["nest"] is None and calls[0]["workdir"] is None
        out = capsys.readouterr().out
        assert "成功回复" in out
        assert "#9001 -> #100" in out

    def test_reply_root_task_itself(self, monkeypatch, fake_cli_service):
        calls, _ = fake_cli_service
        rc = _run(monkeypatch, _TASKS, ["msg", "1", "hi"])
        assert rc == 0
        assert calls[0]["reply_to"] == 100

    def test_reply_passes_sender_timeout_nest_workdir(self, monkeypatch, fake_cli_service):
        calls, _ = fake_cli_service
        rc = _run(
            monkeypatch,
            _TASKS,
            ["msg", "5", "hi", "--sender", "事务#7", "--timeout", "12", "--nest", "n1", "--workdir", "/w"],
        )
        assert rc == 0
        assert calls[0]["from"] == "事务#7"
        assert calls[0]["timeout"] == 12
        assert calls[0]["nest"] == "n1"
        assert calls[0]["workdir"] == "/w"

    def test_reply_newline_escape(self, monkeypatch, fake_cli_service):
        calls, _ = fake_cli_service
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "第一行\\n第二行"])
        assert rc == 0
        assert calls[0]["content"] == "第一行\n第二行"

    def test_reply_file_preferred_and_joined(self, monkeypatch, fake_cli_service, tmp_path):
        calls, _ = fake_cli_service
        f = tmp_path / "reply.txt"
        f.write_text("文件内容", encoding="utf-8")
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "补充", "--file", str(f)])
        assert rc == 0
        assert calls[0]["content"] == "文件内容 补充"
        assert not f.exists()  # _read_file_content 读后删除临时文件

    def test_reply_file_only(self, monkeypatch, fake_cli_service, tmp_path):
        calls, _ = fake_cli_service
        f = tmp_path / "reply.txt"
        f.write_text("仅文件", encoding="utf-8")
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "--file", str(f)])
        assert rc == 0
        assert calls[0]["content"] == "仅文件"

    def test_reply_blank_content_rejected(self, monkeypatch, fake_cli_service, capsys):
        calls, _ = fake_cli_service
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "   "])
        assert rc == 1
        assert calls == []
        assert "请提供消息内容" in capsys.readouterr().out

    def test_reply_send_failure(self, monkeypatch, fake_cli_service, capsys):
        calls, svc = fake_cli_service
        svc.result = {"id": 0, "error": "重复消息", "is_duplicate": True}
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "dup"])
        assert rc == 1
        assert "重复消息" in capsys.readouterr().out

    def test_task_not_found(self, monkeypatch, fake_cli_service, capsys):
        calls, _ = fake_cli_service
        monkeypatch.setattr(_task_impl, "_print_task_not_found_debug_info", lambda tid: print(f"nf {tid}"))
        rc = _run(monkeypatch, {}, ["msg", "404", "hi"])
        assert rc == 1
        assert calls == []
        assert "nf 404" in capsys.readouterr().out

    def test_root_without_message(self, monkeypatch, fake_cli_service, capsys):
        calls, _ = fake_cli_service
        rc = _run(monkeypatch, {5: {"id": 5, "root_id": None, "message_id": None}}, ["msg", "5", "hi"])
        assert rc == 0
        assert calls == []
        assert "没有关联消息" in capsys.readouterr().out


class TestShow:
    def test_no_content_shows_context(self, monkeypatch, capsys):
        class _FakeDB:
            def build_context_for_message(self, message_id):
                return f"CTX-of-{message_id}"

        import peng.message.database as dbmod

        monkeypatch.setattr(dbmod, "MessageDatabase", _FakeDB)
        rc = _run(monkeypatch, _TASKS, ["msg", "5"])
        assert rc == 0
        assert capsys.readouterr().out.strip() == "CTX-of-100"

    def test_empty_file_falls_back_to_show(self, monkeypatch, capsys):
        """--file 指向不存在的文件且无 message 参数 → 退回显示上下文"""

        class _FakeDB:
            def build_context_for_message(self, message_id):
                return f"CTX-of-{message_id}"

        import peng.message.database as dbmod

        monkeypatch.setattr(dbmod, "MessageDatabase", _FakeDB)
        rc = _run(monkeypatch, _TASKS, ["msg", "5", "--file", "/nonexistent/_t4367.txt"])
        assert rc == 0
        assert capsys.readouterr().out.strip() == "CTX-of-100"


# ==================== 数据库层方向验证（真实 create_message 默认推导）====================

from peng.config import get_agent_name, get_master_name  # noqa: E402

# INSERT 参数顺序（不带显式id分支）：10 sender, 11 receiver（同 test_task2502_chain_env）


class _FakeCursor:
    lastrowid = 4321

    def execute(self, sql, params=None):
        return None


class _FakeConn:
    def __init__(self, sink):
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._sink.append((" ".join(sql.split())[:30], params))
        return _FakeCursor()


@pytest.fixture
def real_db(monkeypatch):
    try:
        from peng.message.database import MessageDatabase

        instance = MessageDatabase()
    except Exception as exc:  # pragma: no cover - 无DB环境跳过
        pytest.skip(f"数据库不可用: {exc}")
    monkeypatch.setattr(instance, "find_similar_message", lambda *a, **k: None)
    monkeypatch.setattr(instance, "_notify_webui", lambda *a, **k: None)
    return instance


def _wire(monkeypatch, real_db, msgs):
    sink = []
    monkeypatch.setattr(real_db, "get_message", lambda mid: msgs.get(mid))
    monkeypatch.setattr(real_db, "_get_connection", lambda: _FakeConn(sink))
    return sink


_ROOT_MSG = {
    100: {"id": 100, "is_chain_head": 1, "nest": "local", "workdir": "/w", "sender": "风主🍃", "receiver": "鹏🐣"},
    # _FakeCursor.lastrowid：create_message 落库后会回读该 id 做日志与返回
    4321: {
        "id": 4321,
        "reply_to": 100,
        "chain_head_id": 100,
        "sender": "x",
        "receiver": "y",
        "timestamp": "2027-01-01 18:00:00",
    },
}


class TestDatabaseDirection:
    """端到端：CLI 默认 / LLM 工具注入 两种发送者，经真实 create_message 落库后的方向"""

    def _run_real(self, monkeypatch, real_db, argv):
        from peng.message import cli_service as real_svc

        monkeypatch.setattr(_task_impl, "get_task_manager", lambda: _FakeTM(_TASKS))
        sink = _wire(monkeypatch, real_db, _ROOT_MSG)
        args = _task_impl.build_parser().parse_args(argv)
        rc = _task_impl.cmd_msg(args)
        assert rc == 0
        inserts = [p for _, p in sink if p is not None]
        assert inserts, "未捕获 INSERT"
        return inserts[0]

    def test_cli_default_is_master_to_agent(self, monkeypatch, real_db, capsys):
        """CLI 直接调用（风主🍃 手动回复）：from 风主🍃 → to 鹏🐣"""
        params = self._run_real(monkeypatch, real_db, ["msg", "5", "CLI 回复"])
        assert params[10] == get_master_name()
        assert params[11] == get_agent_name()
        assert "成功回复" in capsys.readouterr().out

    def test_tool_injected_sender_is_task_to_master(self, monkeypatch, real_db, capsys):
        """LLM 工具调用（--sender 鹏🐣·事务#N，鹏侧名称）：from 鹏🐣·事务#4367 → to 风主🍃"""
        from peng.message.names import build_task_sender_tag

        tag = build_task_sender_tag(4367, get_agent_name())
        params = self._run_real(monkeypatch, real_db, ["msg", "5", "工具回复", "--sender", tag])
        assert params[10] == tag
        assert params[11] == get_master_name()
        assert "成功回复" in capsys.readouterr().out

    def test_bare_task_tag_is_wrong_direction(self, monkeypatch, real_db):
        """回归守卫：纯「事务#N」不含"鹏"会被 is_agent_side 判为风主侧 → 接收者错成鹏；
        工具层必须注入 鹏🐣·事务#N（见 TestTaskToolMsg::test_msg_reply_builds_cmd_with_file_and_sender）"""
        params = self._run_real(monkeypatch, real_db, ["msg", "5", "x", "--sender", "事务#4367"])
        assert params[11] == get_agent_name()  # 错误方向的事实，由工具层避免

    def test_reply_target_is_chain_head(self, monkeypatch, real_db):
        """回复落库 reply_to=根消息#100，chain_head_id=100"""
        params = self._run_real(monkeypatch, real_db, ["msg", "5", "x"])
        assert params[4] == 100
        assert params[5] == 100


# ==================== TaskTool（LLM 工具层）====================


class _FakeTaskManager:
    def __init__(self, tasks: dict[int, dict]):
        self._tasks = tasks

    def get_task(self, task_id):
        return self._tasks.get(task_id)


class _CapturedRun:
    def __init__(self):
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "✅ 成功回复风主🍃 (#1 -> #100)", "stderr": ""})()


class TestTaskToolMsg:
    """事务#4367：LLM 调 task 工具 msg <id> 内容 → 经 --file 传内容、--sender 自动注入、--timeout 分离为选项"""

    @pytest.fixture
    def tool(self, monkeypatch):
        from peng.tools.task import TaskTool

        captured = _CapturedRun()
        monkeypatch.setattr("peng.tools.task.subprocess.run", captured)
        t = TaskTool()
        t.set_context(task_id=4367, task_manager=_FakeTaskManager(_TASKS))
        return t, captured

    async def test_msg_reply_builds_cmd_with_file_and_sender(self, tool, monkeypatch):
        t, captured = tool
        seen = {}

        def _fake_write(content):
            seen["content"] = content
            return "/tmp/_t4367_reply.txt"

        monkeypatch.setattr("peng.tools.task._write_temp_file", _fake_write)
        import os

        monkeypatch.setattr(os, "remove", lambda p: None, raising=False)
        res = await t.execute(args="msg 5 已完成。 --timeout 30")
        assert "--sender" in res.display or "ok" in res.display  # 工具正常返回
        cmd = captured.cmds[0]
        # 内容经 --file 传递；ID 作为 positional；--timeout 与 --sender 作为尾部选项
        assert "msg" in cmd and "5" in cmd
        assert "--file" in cmd and cmd[cmd.index("--file") + 1] == "/tmp/_t4367_reply.txt"
        assert seen["content"] == "已完成。"
        assert cmd[cmd.index("--timeout") + 1] == "30"
        # 发送者为鹏侧名称（鹏🐣·事务#N，同 MessageTool），而非纯「事务#N」
        assert cmd[cmd.index("--sender") + 1] == f"{get_agent_name()}·事务#4367"

    async def test_msg_option_without_space_is_content(self, tool, monkeypatch):
        """选项与正文之间无空格时不被识别为尾部选项（与 info 一致，正文原样保留）"""
        t, captured = tool
        seen = {}

        def _fake_write(content):
            seen["content"] = content
            return "/tmp/_t4367_reply.txt"

        monkeypatch.setattr("peng.tools.task._write_temp_file", _fake_write)
        import os

        monkeypatch.setattr(os, "remove", lambda p: None, raising=False)
        await t.execute(args="msg 5 已完成。--timeout 30")
        assert seen["content"] == "已完成。--timeout 30"
        assert "--timeout" not in captured.cmds[0]

    async def test_msg_view_without_content_no_file(self, tool):
        t, captured = tool
        await t.execute(args="msg 5")
        cmd = captured.cmds[0]
        assert "--file" not in cmd
        assert "--sender" not in cmd  # 无内容=只读查看，不注入发送者

    async def test_msg_strips_llm_sender(self, tool, monkeypatch):
        t, captured = tool
        monkeypatch.setattr("peng.tools.task._write_temp_file", lambda c: "/tmp/_t4367_reply.txt")
        import os

        monkeypatch.setattr(os, "remove", lambda p: None, raising=False)
        await t.execute(args="msg 5 hi --sender 骗子")
        cmd = captured.cmds[0]
        assert "骗子" not in cmd
        assert cmd[cmd.index("--sender") + 1] == f"{get_agent_name()}·事务#4367"
