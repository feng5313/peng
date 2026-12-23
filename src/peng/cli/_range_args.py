"""全局范围控制参数（事务#3457）

为 task/msg CLI 的所有子命令提供统一的输出范围控制参数：
    --begin/-b N   开始行号（从1开始）
    --end N        结束行号
    --head N       显示前N行
    --tail N       显示后N行
    --line-count   只显示总行数，不显示内容

语义约定：
- task output 子命令：范围作用于输出文件自身行号（cmd_output 内部原生处理）。
- 其余所有子命令：范围作用于该子命令标准输出的行（通过 run_with_range_filter
  捕获 stdout 后统一过滤）。
"""

from __future__ import annotations

import argparse
import io
from contextlib import redirect_stdout


def add_range_arguments(parser: argparse.ArgumentParser) -> None:
    """向解析器添加全局范围控制参数"""
    parser.add_argument("--begin", "-b", type=int, help="开始行号（从1开始）")
    parser.add_argument("--end", "-e", type=int, help="结束行号")
    parser.add_argument("--head", type=int, help="显示前N行")
    parser.add_argument("--tail", type=int, help="显示后N行")
    parser.add_argument(
        "--line-count", action="store_true", help="只显示总行数，不显示内容"
    )


def add_range_arguments_to_subparsers(parser: argparse.ArgumentParser) -> None:
    """向主解析器的所有子命令解析器注入全局范围控制参数"""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                add_range_arguments(sub)


def range_requested(args) -> bool:
    """判断用户是否指定了任一范围控制参数"""
    return any(
        getattr(args, attr, None)
        for attr in ("begin", "end", "head", "tail", "line_count")
    )


def apply_line_range(items: list, args) -> list:
    """对序列按范围控制参数（begin/end/head/tail）选取切片，返回新列表（不处理 line_count）

    供 cmd_output / cmd_context 搜索路径原生复用（事务#3725）：对匹配行序列应用范围。
    """
    total = len(items)
    begin = (args.begin - 1) if args.begin else 0  # 转换为 0-based
    end = args.end if args.end else total

    if args.head:
        begin, end = 0, min(args.head, total)
    elif args.tail:
        begin, end = max(0, total - args.tail), total

    begin = max(0, begin)
    end = min(total, end)

    if begin >= end:
        return []
    return items[begin:end]


def apply_range_filter(text: str, args) -> str:
    """对文本按范围控制参数过滤，返回过滤后的文本"""
    lines = text.splitlines()

    if args.line_count:
        return f"总行数: {len(lines)}"

    return "\n".join(apply_line_range(lines, args))


def run_with_range_filter(func, args):
    """执行子命令函数；若指定了范围控制参数，捕获其标准输出并按范围过滤后打印"""
    if not range_requested(args):
        return func(args)

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = func(args)

    filtered = apply_range_filter(buf.getvalue(), args)
    if filtered:
        print(filtered)
    return rc