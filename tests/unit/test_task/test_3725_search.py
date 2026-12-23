"""
task output/context 子命令的 --search 正则搜索（事务#3725）

- output：匹配内容列（TSV 第4列起），先搜索再对匹配行应用范围参数，行首为原文件行号
- context：解析上下文 JSON 按消息展开可搜索文本行，仅显示匹配行并带消息下标/角色前缀
- 无效正则提前报错返回 1；--search 不得与设置/清空上下文同用
"""

from __future__ import annotations

import argparse
import json
import re

import pytest

from peng.cli import _task_impl
from peng.cli._range_args import apply_line_range
from peng.cli._search_args import (
    SEARCH_LINE_LIMIT,
    clip_search_line,
    compile_search_pattern,
    highlight_matches,
)
from peng.cli._task_impl import (
    _cmd_context_search,
    _context_message_search_units,
    _decode_tool_call_for_search,
    _output_line_search_text,
    _parse_output_line,
    build_parser,
    cmd_context,
    cmd_output,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _has_out_line(out: str, line_num: int, text: str) -> bool:
    """输出中是否存在 "行号 + 内容" 行（忽略列间空白）"""
    return re.search(rf"^{line_num}\s+{re.escape(text)}$", out, re.M) is not None


def _has_ctx_line(out: str, idx: int, role: str, text: str) -> bool:
    """输出中是否存在 "#下标 角色 内容" 行（忽略列间空白）"""
    return re.search(rf"^#{idx}\s+{re.escape(role)}\s+{re.escape(text)}$", out, re.M) is not None


def _args(**kw):
    """构造 cmd_output/cmd_context 需要的 argparse namespace（范围参数默认 None）"""
    ns = argparse.Namespace(
        id=7,
        delete=False,
        file=None,
        verbose=False,
        begin=None,
        end=None,
        head=None,
        tail=None,
        line_count=False,
        search=None,
    )
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class _FakeTM:
    def __init__(self, task):
        self._task = task

    def get_task(self, task_id):
        return self._task if task_id == self._task["id"] else None


# ==================== 解析器 ====================
class TestParser:
    def test_output_accepts_search_and_short_alias(self):
        parser = build_parser()
        a = parser.parse_args(["output", "1", "--search", "error|Traceback"])
        assert a.command == "output" and a.search == "error|Traceback" and a.func is cmd_output
        assert parser.parse_args(["output", "1", "-s", "x"]).search == "x"

    def test_context_accepts_search(self):
        parser = build_parser()
        a = parser.parse_args(["context", "1", "-s", "(?i)timeout"])
        assert a.command == "context" and a.search == "(?i)timeout" and a.func is cmd_context
        assert a.context == []  # 未提供上下文内容（仅查看）

    def test_other_subcommands_have_no_search(self):
        parser = build_parser()
        assert getattr(parser.parse_args(["show", "1"]), "search", None) is None

    def test_search_combines_with_range_args(self):
        a = build_parser().parse_args(["output", "1", "--search", "x", "--tail", "5", "-v"])
        assert (a.search, a.tail, a.verbose) == ("x", 5, True)


# ==================== _search_args / _range_args 辅助 ====================
class TestHelpers:
    def test_compile_none_when_not_given(self):
        assert compile_search_pattern(_args()) is None
        assert compile_search_pattern(_args(search="")) is None

    def test_compile_invalid_raises(self):
        with pytest.raises(re.error):
            compile_search_pattern(_args(search="["))

    def test_highlight_wraps_matches(self):
        p = re.compile("err")
        assert highlight_matches("a err b err", p, "<", ">") == "a <err> b <err>"
        assert highlight_matches("a err", p, "", "") == "a err"  # 无颜色配置原样返回

    def test_highlight_zero_width_no_loop(self):
        p = re.compile("^")
        assert highlight_matches("abc", p, "<", ">") == "abc"

    def test_clip_short_line_unchanged(self):
        p = re.compile("needle")
        assert clip_search_line("xx needle yy", p) == "xx needle yy"

    def test_clip_long_line_keeps_match_and_marks_omission(self):
        line = "a" * 5000 + "needle" + "b" * 5000
        p = re.compile("needle")
        out = clip_search_line(line, p)
        assert "needle" in out
        assert len(out) < SEARCH_LINE_LIMIT + 60
        assert out.startswith("…") and re.search(r"…\[\+\d+ 字符\]$", out)

    def test_clip_match_near_start(self):
        line = "needle" + "b" * 5000
        out = clip_search_line(line, re.compile("needle"))
        assert out.startswith("needle") and not out.startswith("…")

    def test_apply_line_range(self):
        items = list(range(10))
        assert apply_line_range(items, _args()) == items
        assert apply_line_range(items, _args(head=2)) == [0, 1]
        assert apply_line_range(items, _args(tail=3)) == [7, 8, 9]
        assert apply_line_range(items, _args(begin=3, end=5)) == [2, 3, 4]
        assert apply_line_range(items, _args(head=2, begin=5, end=8)) == [0, 1]  # head 优先
        assert apply_line_range(items, _args(begin=20)) == []

    def test_parse_output_line(self):
        assert _parse_output_line("ts\tstdout\t7\thello\tworld") == ("ts", "stdout", "7", "hello\tworld")
        assert _parse_output_line("bad line") is None
        assert _output_line_search_text("ts\tstdout\t7\thello") == "hello"
        assert _output_line_search_text("bad line hello") == "bad line hello"

    def test_decode_tool_call_arguments(self):
        tc = {"id": "c", "type": "function", "function": {"name": "read", "arguments": '{"filePath": "/x"}'}}
        decoded = _decode_tool_call_for_search(tc)
        assert decoded["function"]["arguments"] == {"filePath": "/x"}
        assert tc["function"]["arguments"] == '{"filePath": "/x"}'  # 不修改原对象
        # 顶层 arguments（部分 provider 格式）与非 JSON 字符串均兼容
        assert _decode_tool_call_for_search({"name": "b", "arguments": "[1, 2]"})["arguments"] == [1, 2]
        assert _decode_tool_call_for_search({"name": "b", "arguments": "not json"})["arguments"] == "not json"
        assert _decode_tool_call_for_search("plain") == "plain"


# ==================== cmd_output ====================
_OUT_LINES = [
    "2026-01-01 00:00:00\tstdout\t7\thello world",
    "2026-01-01 00:00:01\tstderr\t7\tError: boom",
    "2026-01-01 00:00:02\tstdout\t7\thello again",
    "not tsv line hello",
]


@pytest.fixture
def out_env(tmp_path, monkeypatch):
    """伪造事务 #7 的输出文件与配置（输出目录指向临时目录）"""
    (tmp_path / "task-7.out").write_text("\n".join(_OUT_LINES) + "\n", encoding="utf-8")

    class _Cfg:
        paths = argparse.Namespace(output_dir=str(tmp_path))

    import peng.config.loader as loader

    monkeypatch.setattr(loader, "load_config", lambda: _Cfg())
    monkeypatch.setattr(_task_impl, "get_task_manager", lambda: _FakeTM({"id": 7, "message_id": 3}))
    return tmp_path


class TestCmdOutputSearch:
    def test_search_matches_content_column_only(self, out_env, capsys):
        rc = cmd_output(_args(search="hello"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0
        assert "匹配 3 行" in out
        assert "显示范围: 匹配行 3 行（原文件行 1-4" in out
        assert _has_out_line(out, 1, "hello world")
        assert _has_out_line(out, 3, "hello again")
        assert _has_out_line(out, 4, "not tsv line hello")  # 无法解析的行按原行匹配
        assert "Error: boom" not in out

    def test_search_ignores_timestamp_column(self, out_env, capsys):
        # --search 只匹配内容列：时间戳列的 "2026" 不会被 ^2026 命中
        rc = cmd_output(_args(search="^2026"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "匹配 0 行" in out and "无匹配内容显示" in out

    def test_search_case_insensitive_flag(self, out_env, capsys):
        cmd_output(_args(search="(?i)error"))
        out = _plain(capsys.readouterr().out)
        assert "匹配 1 行" in out and _has_out_line(out, 2, "Error: boom")

    def test_search_with_tail_applies_to_matched_lines(self, out_env, capsys):
        cmd_output(_args(search="hello", tail=1))
        out = _plain(capsys.readouterr().out)
        assert "匹配 3 行" in out and _has_out_line(out, 4, "not tsv line hello")
        assert "hello world" not in out

    def test_search_with_head_and_begin_end(self, out_env, capsys):
        cmd_output(_args(search="hello", head=2))
        out = _plain(capsys.readouterr().out)
        assert _has_out_line(out, 1, "hello world") and _has_out_line(out, 3, "hello again")
        assert "not tsv" not in out
        cmd_output(_args(search="hello", begin=2, end=2))
        out = _plain(capsys.readouterr().out)
        assert _has_out_line(out, 3, "hello again")
        assert "hello world" not in out and "not tsv" not in out

    def test_search_line_count(self, out_env, capsys):
        rc = cmd_output(_args(search="hello", line_count=True))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "总行数: 4" in out and "匹配行数: 3" in out and "hello world" not in out

    def test_search_no_match(self, out_env, capsys):
        rc = cmd_output(_args(search="nothing-here"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "匹配 0 行" in out and "无匹配内容显示" in out

    def test_search_highlight_and_verbose(self, out_env, capsys):
        rc = cmd_output(_args(search="boom", verbose=True))
        captured = capsys.readouterr().out
        assert rc == 0
        assert "\x1b[95mboom\x1b[0m" in captured  # 匹配片段高亮
        plain = _plain(captured)
        assert re.search(r"^2\s+2026-01-01 00:00:01\s+stderr\s+7\s+Error: boom$", plain, re.M)

    def test_invalid_regex_returns_1(self, out_env, capsys):
        rc = cmd_output(_args(search="["))
        err = capsys.readouterr().err
        assert rc == 1 and "无效的正则表达式" in err

    def test_without_search_behaves_as_before(self, out_env, capsys):
        rc = cmd_output(_args())
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "显示范围: 1-4" in out and _has_out_line(out, 2, "Error: boom")
        assert "🔍" not in out
        rc = cmd_output(_args(tail=1))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "显示范围: 4-4" in out and "hello world" not in out


# ==================== cmd_context ====================
_CONTEXT = {
    "messages": [
        {"role": "user", "content": "请处理 workdir=/tmp/a 下的文件\n第二行 timeout 说明"},
        {
            "role": "assistant",
            "content": "我来读取",
            "reasoning_content": "思考：先看 timeout 设置",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"filePath": "/tmp/a/x.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "read", "content": "file content line1\nTimeoutError occurred"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "多模态 workdir 文本"}, {"type": "image_url", "image_url": {"url": "x"}}],
        },
    ],
    "_prompt_tokens": 100,
}


@pytest.fixture
def ctx_env(monkeypatch):
    monkeypatch.setattr(
        _task_impl,
        "get_task_manager",
        lambda: _FakeTM({"id": 7, "message_id": 3, "context": json.dumps(_CONTEXT, ensure_ascii=False)}),
    )


class TestContextSearchUnits:
    def test_units_cover_content_reasoning_toolcalls_tool_name(self):
        units = _context_message_search_units(_CONTEXT["messages"])
        roles = {(idx, role) for idx, role, _ in units}
        assert (0, "user") in roles
        assert (1, "assistant") in roles and (1, "assistant(thinking)") in roles and (1, "assistant(tool_calls)") in roles
        assert (2, "tool(read)") in roles
        assert (3, "user") in roles
        texts = [t for _, _, t in units]
        assert "思考：先看 timeout 设置" in texts
        # tool_calls JSON（arguments 已解码）可按字段名/值直接搜索
        assert any('"name": "read"' in t and '"filePath": "/tmp/a/x.py"' in t for t in texts)
        assert "多模态 workdir 文本" in texts and "[图片]" in texts  # 多模态 content 规范化为逐行文本

    def test_non_dict_message_fallback(self):
        assert _context_message_search_units(["plain text"]) == [(0, "text", "plain text")]


class TestCmdContextSearch:
    def test_search_content_lines_with_prefix(self, ctx_env, capsys):
        rc = _cmd_context_search(_args(search="(?i)timeout"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0
        assert "消息数: 4" in out
        assert "匹配 3 行（3 条消息）" in out
        assert _has_ctx_line(out, 0, "user", "第二行 timeout 说明")
        assert _has_ctx_line(out, 1, "assistant(thinking)", "思考：先看 timeout 设置")
        assert _has_ctx_line(out, 2, "tool(read)", "TimeoutError occurred")
        assert "我来读取" not in out

    def test_search_tool_calls_decoded_arguments(self, ctx_env, capsys):
        rc = _cmd_context_search(_args(search='"filePath": "/tmp/a/x.py"'))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "匹配 1 行（1 条消息）" in out
        assert re.search(r'^#1\s+assistant\(tool_calls\)\s+.*"name": "read"', out, re.M)

    def test_search_range_applies_to_matched_lines(self, ctx_env, capsys):
        cmd_context(_args(search="(?i)timeout", head=1))
        out = _plain(capsys.readouterr().out)
        assert "第二行 timeout 说明" in out and "思考：先看" not in out and "TimeoutError" not in out
        assert "显示范围: 匹配行 1 行" in out
        cmd_context(_args(search="(?i)timeout", tail=1))
        out = _plain(capsys.readouterr().out)
        assert "TimeoutError occurred" in out and "第二行 timeout" not in out

    def test_search_line_count(self, ctx_env, capsys):
        rc = cmd_context(_args(search="workdir", line_count=True))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "匹配 2 行（2 条消息）" in out and "workdir=/tmp/a" not in out

    def test_search_no_match(self, ctx_env, capsys):
        rc = cmd_context(_args(search="nothing-here"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "匹配 0 行（0 条消息）" in out and "无匹配内容显示" in out

    def test_invalid_regex_returns_1(self, ctx_env, capsys):
        rc = cmd_context(_args(search="("))
        assert rc == 1 and "无效的正则表达式" in capsys.readouterr().err

    def test_search_conflicts_with_set_delete_file(self, ctx_env, capsys):
        for kw in ({"delete": True}, {"context": ["new"]}, {"file": "/tmp/x"}):
            rc = cmd_context(_args(search="x", **kw))
            assert rc == 1 and "--search 仅用于查看上下文" in capsys.readouterr().err

    def test_non_json_context_fallback(self, monkeypatch, capsys):
        monkeypatch.setattr(
            _task_impl,
            "get_task_manager",
            lambda: _FakeTM({"id": 7, "message_id": 3, "context": "plain text\nfind me here"}),
        )
        rc = cmd_context(_args(search="find me"))
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "消息数: 1" in out and _has_ctx_line(out, 0, "text", "find me here")

    def test_without_search_shows_raw_context(self, ctx_env, capsys):
        rc = cmd_context(_args())
        out = _plain(capsys.readouterr().out)
        assert rc == 0 and "的上下文" in out and '"_prompt_tokens": 100' in out and "🔍" not in out

    def test_task_not_found(self, monkeypatch, capsys):
        monkeypatch.setattr(_task_impl, "get_task_manager", lambda: _FakeTM({"id": 8, "message_id": 3, "context": "x"}))
        assert cmd_context(_args(search="x")) == 1


# ==================== task 工具：context 子命令的尾部选项分离 ====================
class _CapturedRun:
    def __init__(self):
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()


class TestTaskToolContextOptionSplit:
    """context 属于内容型子命令：--search/-s 与全局范围参数必须从内容中分离为选项，
    否则会被当作新上下文内容经 --file 写入（覆盖真实上下文）"""

    async def test_search_and_range_split_from_content(self, monkeypatch):
        from peng.tools.task import TaskTool

        tool = TaskTool()
        tool.set_context(task_id=3725, workdir="/tmp", task_manager=_FakeTM({"id": 7, "status": "running"}))
        captured = _CapturedRun()
        monkeypatch.setattr("peng.tools.task.subprocess.run", captured)

        await tool.execute(args='context 7 --search "error|Traceback" --tail 5')
        cmd = captured.cmds[0]
        assert "--file" not in cmd  # 选项没有被误当作内容写进临时文件
        assert cmd[cmd.index("--search") + 1] == "error|Traceback"
        assert cmd[cmd.index("--tail") + 1] == "5" and "7" in cmd

    async def test_range_flags_only_split_from_content(self, monkeypatch):
        from peng.tools.task import TaskTool

        tool = TaskTool()
        tool.set_context(task_id=3725, workdir="/tmp", task_manager=_FakeTM({"id": 7, "status": "running"}))
        captured = _CapturedRun()
        monkeypatch.setattr("peng.tools.task.subprocess.run", captured)

        await tool.execute(args="context 7 --line-count")
        assert "--file" not in captured.cmds[0] and "--line-count" in captured.cmds[0]

    async def test_setting_context_still_goes_through_file(self, monkeypatch):
        from peng.tools.task import TaskTool

        tool = TaskTool()
        tool.set_context(task_id=3725, workdir="/tmp", task_manager=_FakeTM({"id": 7, "status": "running"}))
        captured = _CapturedRun()
        monkeypatch.setattr("peng.tools.task.subprocess.run", captured)

        await tool.execute(args="context 7 新的上下文内容")
        assert "--file" in captured.cmds[0] and "7" in captured.cmds[0]
