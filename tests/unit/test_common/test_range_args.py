"""
测试全局范围控制参数（事务#3457）

背景：task output 的范围控制参数（--begin/-b、--end/-e、--head、--tail、
--line-count）改为全局通用，所有子命令可用；msg 添加同样的全局参数。
本模块测试 _range_args 的注入与过滤逻辑。
"""

import argparse

from peng.cli._range_args import (
    add_range_arguments_to_subparsers,
    apply_range_filter,
    range_requested,
    run_with_range_filter,
)


class _Args:
    """模拟 argparse 命名空间"""

    def __init__(self, **kw):
        self.begin = kw.get("begin")
        self.end = kw.get("end")
        self.head = kw.get("head")
        self.tail = kw.get("tail")
        self.line_count = kw.get("line_count", False)


_TEXT = "\n".join(f"line{i}" for i in range(1, 11))


class TestApplyRangeFilter:
    def test_head(self):
        assert apply_range_filter(_TEXT, _Args(head=3)) == "line1\nline2\nline3"

    def test_tail(self):
        assert apply_range_filter(_TEXT, _Args(tail=2)) == "line9\nline10"

    def test_begin_end(self):
        assert apply_range_filter(_TEXT, _Args(begin=3, end=5)) == "line3\nline4\nline5"

    def test_head_overrides_begin(self):
        # head 优先于 begin/end（与 cmd_output 语义一致）
        assert apply_range_filter(_TEXT, _Args(head=2, begin=5, end=8)) == "line1\nline2"

    def test_line_count(self):
        assert apply_range_filter(_TEXT, _Args(line_count=True)) == "总行数: 10"

    def test_out_of_range(self):
        assert apply_range_filter(_TEXT, _Args(begin=20, end=30)) == ""

    def test_boundary_clamp(self):
        assert apply_range_filter(_TEXT, _Args(begin=-5, end=100)) == _TEXT


class TestRangeRequested:
    def test_no_args(self):
        assert not range_requested(_Args())

    def test_with_head(self):
        assert range_requested(_Args(head=5))

    def test_with_line_count(self):
        assert range_requested(_Args(line_count=True))


class TestSubparserInjection:
    def test_inject_all_subparsers(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        p1 = sub.add_parser("foo")
        p1.add_argument("id", type=int)
        p2 = sub.add_parser("bar")
        p2.add_argument("name", type=str)
        add_range_arguments_to_subparsers(parser)

        args = parser.parse_args(["foo", "1", "--head", "2"])
        assert args.head == 2
        args = parser.parse_args(["bar", "x", "--tail", "3"])
        assert args.tail == 3
        args = parser.parse_args(["foo", "1"])
        assert not range_requested(args)


class TestRunWithRangeFilter:
    def test_filter_applied(self, capsys):
        def func(args):
            print(_TEXT)
            return 0

        rc = run_with_range_filter(func, _Args(head=2))
        assert rc == 0
        assert capsys.readouterr().out == "line1\nline2\n"

    def test_no_range_passthrough(self, capsys):
        def func(args):
            print("full output")
            return 7

        rc = run_with_range_filter(func, _Args())
        assert rc == 7
        assert capsys.readouterr().out == "full output\n"