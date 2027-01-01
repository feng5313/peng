"""事务#4375：task 子命令检测机制回归测试

事故：main() 手工维护的 subcommands 检测列表与 build_parser() 注册脱节
（缺 rules/subtask/compact/provider/nest/title），"task rules 123 --all"
被误判为无子命令扩展查询；叠加当时的未识别参数改写机制更导致
"task rules 4372" 递归创建名为 "rules 4372" 的新事务。

机制修复：子命令检测集合从 parser 自动提取（单一事实来源），
本测试锁定该机制，防止回退到手工列表。
"""

import io
import contextlib
import sys
from unittest import mock

import pytest

import peng.cli._task_impl as ti


def _run_main(argv):
    """运行 main()，返回 (rc, stdout)"""
    sys.argv = argv
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        with mock.patch.object(ti, "should_use_remote", create=True, side_effect=[None]):
            try:
                rc = ti.main()
            except SystemExit as e:
                rc = f"exit({e.code})"
    return rc, buf.getvalue()


def test_registered_subcommands_matches_parser():
    """_registered_subcommands 与 build_parser 注册的子命令完全一致"""
    parser = ti.build_parser()
    registered = set(parser._subparsers._group_actions[0].choices.keys())
    assert set(ti._registered_subcommands()) == registered
    assert set(ti._registered_subcommands(parser)) == registered
    # 历史事故子命令必须在集合中
    for name in ("rules", "subtask", "compact", "provider", "nest", "title", "new"):
        assert name in registered, f"子命令 {name} 未注册"


def test_no_hardcoded_subcommand_list():
    """main() 源码中不允许再出现手工子命令列表（防止机制回退）"""
    import inspect
    import re

    src = inspect.getsource(ti.main)
    assert not re.search(r"subcommands\s*=\s*\[", src), "main() 中出现手工子命令列表，应使用 _registered_subcommands()"


def test_rules_subcommand_not_hijacked():
    """回归："task rules 4372" 必须分发到 cmd_rules，不得创建新事务"""
    created = {}

    def fake_new(args):
        created["content"] = args.content
        return 0

    with mock.patch.object(ti, "cmd_new", fake_new), mock.patch.object(
        ti, "cmd_rules", create=True, new=lambda a: 42
    ):
        rc, _ = _run_main(["task", "rules", "4372"])
    assert created == {}, f"rules 被误改写为新事务: {created}"
    assert rc == 42


def test_rules_with_all_not_treated_as_list():
    """回归："task rules 4372 --all" 不得因 --all 被误判为扩展列表查询

    rules 子命令不支持 --all，正确行为是 argparse 报 unrecognized
    arguments（exit 2），而非被 cmd_trees 接管输出列表。
    """
    trees_called = []
    with mock.patch.object(ti, "cmd_rules", create=True, new=lambda a: 42), mock.patch.object(
        ti, "cmd_trees", lambda a: trees_called.append(1) or -1
    ):
        rc, _ = _run_main(["task", "rules", "4372", "--all"])
    assert trees_called == [], "--all 导致 rules 子命令被误判为扩展列表"
    assert rc == "exit(2)", f"期望 argparse 拒绝 --all(exit 2)，实际 {rc}"


def test_subtask_with_all_not_treated_as_list():
    """回归："task subtask 123 -c x --all" 不得被误判为扩展列表查询

    subtask 子命令不支持 --all，正确行为是 argparse 报 unrecognized
    arguments（exit 2），而非被 cmd_trees 接管输出列表。
    """
    trees_called = []
    with mock.patch.object(ti, "cmd_subtask", create=True, new=lambda a: 43), mock.patch.object(
        ti, "cmd_trees", lambda a: trees_called.append(1) or -1
    ):
        rc, _ = _run_main(["task", "subtask", "123", "-c", "x", "--all"])
    assert trees_called == [], "--all 导致 subtask 子命令被误判为扩展列表"
    assert rc == "exit(2)", f"期望 argparse 拒绝 --all(exit 2)，实际 {rc}"


def test_no_args_still_trees():
    """无参数仍显示事务列表"""
    with mock.patch.object(ti, "cmd_trees", lambda a: 99):
        rc, _ = _run_main(["task"])
    assert rc == 99


def test_all_only_still_trees():
    """仅 --all 仍走扩展列表查询"""
    with mock.patch.object(ti, "cmd_trees", lambda a: 77):
        rc, _ = _run_main(["task", "--all"])
    assert rc == 77


def test_explicit_new_dispatch():
    """显式 new 子命令正常分发"""
    created = {}

    def fake_new(args):
        created["content"] = args.content
        return 0

    with mock.patch.object(ti, "cmd_new", fake_new):
        rc, _ = _run_main(["task", "new", "我的需求"])
    assert created == {"content": ["我的需求"]}
    assert rc == 0


def test_parser_built_once_in_main():
    """main() 全程只构建一次 parser（检测与解析共用实例）"""
    orig = ti.build_parser
    count = {"n": 0}

    def counted():
        count["n"] += 1
        return orig()

    with mock.patch.object(ti, "build_parser", counted), mock.patch.object(
        ti, "cmd_rules", create=True, new=lambda a: 0
    ):
        _run_main(["task", "rules", "4372"])
    assert count["n"] == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
