"""输出内容搜索参数（事务#3725）

为 task CLI 的 output / context 子命令提供按正则表达式过滤显示内容的参数：
    --search/-s REGEX   仅显示匹配该正则表达式的行（Python re 语法，可用 (?i) 忽略大小写）

语义约定：
- task output：匹配输出文件每一行的内容列（TSV 第4列起；无法解析的行匹配原行）。
- task context：解析上下文 JSON 后把每条消息展开为可搜索文本行（content / reasoning_content /
  tool_calls / tool 名称），仅显示匹配行并带消息下标与角色前缀。
- 与范围控制参数同时使用时先搜索再对匹配行应用范围（同 grep | head/tail），
  --line-count 输出匹配行数。
- 超长匹配行只显示首个匹配附近的内容窗口（见 clip_search_line），避免整行超长内容刷屏。
"""

from __future__ import annotations

import argparse
import re

# 匹配行显示的最大字符数（与 read 工具单行 2000 字符截断上限一致）
SEARCH_LINE_LIMIT = 2000


def add_search_argument(parser: argparse.ArgumentParser) -> None:
    """向子命令解析器添加 --search/-s 参数"""
    parser.add_argument(
        "--search",
        "-s",
        type=str,
        default=None,
        metavar="REGEX",
        help="仅显示匹配该正则表达式的行（Python re 语法，(?i) 忽略大小写）；"
        "与 --head/--tail/--begin/--end 同用时范围作用于匹配行（同 grep | head/tail），"
        "--line-count 显示匹配行数；超长行只显示首个匹配附近的内容",
    )


def compile_search_pattern(args) -> re.Pattern | None:
    """从 args.search 编译正则；未指定返回 None；无效正则抛出 re.error"""
    text = getattr(args, "search", None)
    if not text:
        return None
    return re.compile(text)


def format_regex_error(e: re.error, pattern: str) -> str:
    """格式化无效正则的错误信息（供 CLI 打印）"""
    return f"无效的正则表达式 --search {pattern!r}: {e}"


def highlight_matches(text: str, pattern: re.Pattern, color: str = "", reset: str = "") -> str:
    """把 text 中与 pattern 匹配的片段用 color/reset 包裹（终端高亮）；无颜色配置时原样返回"""
    if not color or not reset:
        return text
    out: list[str] = []
    pos = 0
    for m in pattern.finditer(text):
        if m.end() == m.start():  # 跳过零宽匹配，避免插入空的高亮标记
            continue
        out.append(text[pos : m.start()])
        out.append(f"{color}{m.group(0)}{reset}")
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)


def clip_search_line(line: str, pattern: re.Pattern, limit: int = SEARCH_LINE_LIMIT) -> str:
    """超长匹配行只保留首个匹配附近的内容窗口（两侧各约 limit/2 字符），用 … 标示省略部分。

    行长不超过 limit 时原样返回；保证返回文本一定包含首个匹配片段。
    """
    if len(line) <= limit:
        return line
    m = pattern.search(line)
    if m is None:
        return line
    half = limit // 2
    start = max(0, m.start() - half)
    end = min(len(line), start + limit)
    start = max(0, end - limit)
    prefix = "…" if start > 0 else ""
    suffix = f"…[+{len(line) - end} 字符]" if end < len(line) else ""
    return f"{prefix}{line[start:end]}{suffix}"
