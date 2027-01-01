"""工具调用确定性自修复（🔧 事务#4372，refine1 §2.2）

背景：弱模型常以畸形参数调用工具——数字参数写成字符串（"50"）、明显错误的
参数名（path/file/filename→file_path）、缺失有安全默认值的必填字段、坏 JSON。
把这些校验错误抛回模型要烧一个往返，且弱模型重试常以同样方式再失败。

与 alma tools/toolCallRepair.ts 同原则：**只修复"确定性可逆"的错误，凡需猜测一律不修**。
本模块全部为纯函数、零 I/O 依赖，便于单测；配置（安全默认值表）由调用方注入。

- :func:`heal_tool_input`   按 JSON Schema 修复一次工具调用的参数（返回新 dict，不改入参）
- :func:`resolve_tool_name` 四级解析工具名（精确→归一化键→别名表→命名空间剥离）
- :func:`repair_json_arguments` 保守修复坏 JSON 参数串（markdown 围栏/尾逗号/Python 字面量）
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

# ============================================================
# 参数名别名表
# ============================================================

# 规范名 → 常见错误写法（匹配时两侧都做归一化：小写、去 _ 与 -）。
# 只收录"语义唯一"的别名；例如 path/file 只在 schema 没有 path 属性时才映射到 file_path，
# Grep/LSP 等真实声明了 path 参数的工具永远不会被改（见 heal_tool_input 规则②）。
KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "file_path": (
        "path",
        "file",
        "filename",
        "filepath",
        "file_name",
        "targetfile",
        "targetpath",
        "target_file",
        "target_path",
    ),
    "old_string": ("oldstring", "old_text", "old_content", "find_text", "search_text"),
    "new_string": ("newstring", "new_text", "new_content", "replace_text", "replacement"),
    "replace_all": ("replaceall", "replace_every"),
    "start_line": ("startline", "from_line", "startline_number", "first_line"),
    "end_line": ("endline", "to_line", "last_line", "endline_number"),
    "content": ("contents", "new_content", "text_content"),
    "pattern": ("search_pattern", "regex_pattern"),
    "purpose": ("edit_purpose", "write_purpose", "tool_purpose"),
}
# 注：old/new/find/search/replace/all/to/from/start/end 等短词语义不唯一，故意不收录——
# "仅修确定性错误"原则：一个 schema 没有 end 参数的工具收到 end 时，无法确定作者指 end_line 还是别的。

# ============================================================
# 工具名别名表（resolve_tool_name 第三级）
# ============================================================

# 规范工具名 → 常见别名（同样做归一化匹配：小写、去 _ 与 -）
TOOL_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "read": ("read_file", "readfile", "cat", "view_file", "open_file"),
    "write": ("write_file", "writefile", "create_file", "save_file", "put_file"),
    "edit": ("edit_file", "editfile", "str_replace", "replace_in_file", "apply_edit", "patch"),
    "line_edit": ("lineedit", "edit_lines", "editlines", "line_edit_file"),
    "bash": (
        "run_bash",
        "runbash",
        "shell",
        "execute_command",
        "exec",
        "run_command",
        "run",
        "cmd",
    ),
    "glob": ("find_file", "findfile", "list_dir", "ls", "glob_files", "search_files"),
    "grep": ("find_in_file", "ripgrep", "rg", "content_search", "grep_search"),
    "web_search": ("websearch", "search_web", "google", "bing", "internet_search"),
    "web_fetch": ("webfetch", "fetch", "fetch_url", "http_get", "get_url", "browse"),
}
# 注：裸 "search" 同时可能指 grep / web_search，语义不唯一，故意不收录。

# 命名空间分隔符：Gemini "default_api:AttemptCompletion"、OpenAI 兼容 "functions.Read"、
# MCP "mcp__server__tool"、通用 "ns.tool"——按最后一段剥离后递归解析
_NS_SEPARATORS = (":", ".", "/", "__")


def normalize_key(name: str) -> str:
    """参数名/工具名归一化：小写并去掉 _ 与 -（file_path/filePath/File-Path → filepath）"""
    return re.sub(r"[_\-\s]", "", name).lower()


# ============================================================
# 数字参数修复
# ============================================================

_INT_RE = re.compile(r"^[+-]?\d+$")
# 科学计数/小数：JSON 允许的形式（不允许下划线、nan、inf、前后空白）
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")


def _lossless_number(value: str, schema_type: str) -> int | float | None:
    """把字符串安全转为 schema 要求的数字类型；不可无损转换则返回 None

    - integer：仅接受整数串（"50"、"+50"）或整值科学计数（"1e3"→1000）；
      "1.5"、"0x10"、"1_000"、" 50 "、"nan"、"1e400" 一律不修
    - number ：接受 JSON 合法的整数/小数/科学计数（"1e3"→1000.0，"2.5"→2.5）；
      同样拒绝 nan/inf/下划线/空白/十六进制
    """
    if not isinstance(value, str) or value == "":
        return None
    if _INT_RE.match(value):
        return int(value)
    if not _FLOAT_RE.match(value):
        return None
    try:
        num = float(value)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    if schema_type == "integer":
        # "1e3"→1000 可修；"1.5" 不是整数，不修
        if num.is_integer():
            return int(num)
        return None
    # number：若原串本身就是整数字面量（如 "50"）返回 int 更贴近 JSON 语义，已在 _INT_RE 分支处理
    return num


def _schema_type(prop_schema: Any) -> list[str]:
    """取 JSON Schema 属性的 type（可能是字符串或列表），统一返回列表"""
    if not isinstance(prop_schema, dict):
        return []
    t = prop_schema.get("type")
    if isinstance(t, str):
        return [t]
    if isinstance(t, list):
        return [x for x in t if isinstance(x, str)]
    return []


# ============================================================
# HealResult
# ============================================================


@dataclass
class HealResult:
    """自修复结果

    Attributes:
        input:   修复后的参数 dict（未改动时为入参的浅拷贝）
        changed: 是否发生了任何修复
        notes:   每处修复的可读说明（如 ``timeout: "50"→50(int)``），供日志诊断
    """

    input: dict[str, Any]
    changed: bool = False
    notes: list[str] = field(default_factory=list)


# ============================================================
# heal_tool_input
# ============================================================


def heal_tool_input(
    schema: dict[str, Any],
    raw_input: dict[str, Any],
    tool_name: str = "",
    heal_defaults: dict[str, dict[str, Any]] | None = None,
) -> HealResult:
    """按 JSON Schema 确定性修复一次工具调用的参数

    三条规则（全部"仅修可逆的确定性错误"，其余一律原样保留）：

    ① 数字参数字符串 → 数字：仅当 schema type 为 integer/number 且字符串可无损转换
       （见 :func:`_lossless_number`）。
    ② 参数名别名：错误键 **不是** schema 属性、而候选名 **是** 时才重命名。匹配分两级——
       先按归一化键（file_path→filePath、oldstring→oldString），再查 :data:`KEY_ALIASES`
       （path/file/filename→file_path …）。schema 真实声明的参数永不被改（Grep 的 path）；
       候选名已在入参中存在时不覆盖（正确名优先）。
    ③ 缺失必填字段的安全默认值：仅当 ``heal_defaults`` 中为该工具（或 ``"*"``）显式
       配置了该字段的默认值，且字段在 ``required`` 中而入参缺失时补入；默认表为空则不补。

    Args:
        schema:        工具的 JSON Schema（``tool.parameters``）
        raw_input:     模型给出的参数 dict（不会被修改）
        tool_name:     工具名（用于查 heal_defaults 与日志）
        heal_defaults: 安全默认值表 ``{tool_name|"*": {param: value}}``，None 等价于空表

    Returns:
        HealResult：修复后的参数、是否改动、逐条说明
    """
    notes: list[str] = []
    if not isinstance(raw_input, dict):
        return HealResult(input={}, notes=notes)
    props = schema.get("properties") if isinstance(schema, dict) else None
    props = props if isinstance(props, dict) else {}
    required = schema.get("required") if isinstance(schema, dict) else None
    required = [r for r in required if isinstance(r, str)] if isinstance(required, list) else []

    # ---- ② 参数名别名 / 归一化键（先于①，使改名后的键也能享受数字修复）----
    normalized_props: dict[str, str] = {}
    for pname in props:
        norm = normalize_key(pname)
        # 归一化后冲突（极少见）时保留先出现者，避免歧义
        normalized_props.setdefault(norm, pname)

    renamed: dict[str, Any] = {}
    for key, value in raw_input.items():
        if key in props:
            renamed[key] = value
            continue
        target: str | None = None
        how = ""
        # 第一级：归一化键匹配（filepath → filePath）
        cand = normalized_props.get(normalize_key(key))
        if cand is not None and cand != key:
            target, how = cand, "归一化键"
        else:
            # 第二级：别名表（path/file/filename → file_path），规范名按归一化映射到 schema
            # 实际声明的属性名（file_path → filePath）；schema 没有该属性则不改
            norm_key = normalize_key(key)
            for canon, aliases in KEY_ALIASES.items():
                if norm_key in {normalize_key(a) for a in aliases}:
                    real = normalized_props.get(normalize_key(canon))
                    if real is not None and real != key:
                        target, how = real, "别名"
                    break
        if target is not None and target not in raw_input and target not in renamed:
            renamed[target] = value
            notes.append(f"{key}→{target}({how})")
        else:
            # 候选已存在或无候选：原样保留（正确名优先，不猜测）
            renamed[key] = value

    # ---- ① 数字参数字符串 → 数字 ----
    healed: dict[str, Any] = {}
    for key, value in renamed.items():
        if key in props and isinstance(value, str):
            types = _schema_type(props[key])
            if "integer" in types or "number" in types:
                want = "integer" if "integer" in types else "number"
                num = _lossless_number(value, want)
                if num is not None and not isinstance(num, str):
                    healed[key] = num
                    notes.append(f'{key}: "{value}"→{num!r}')
                    continue
        healed[key] = value

    # ---- ③ 缺失必填字段的安全默认值 ----
    if heal_defaults and required:
        table: dict[str, Any] = {}
        table.update(heal_defaults.get("*", {}) or {})
        table.update(heal_defaults.get(tool_name, {}) or {})
        for req in required:
            if req in table and req not in healed:
                healed[req] = table[req]
                notes.append(f"{req}: 补默认值 {table[req]!r}")

    return HealResult(input=healed, changed=bool(notes), notes=notes)


# ============================================================
# resolve_tool_name
# ============================================================


def _strip_namespace(name: str) -> str | None:
    """剥离一层命名空间：functions.Read→Read，default_api:X→X，mcp__srv__tool→tool，a/b→b"""
    for sep in _NS_SEPARATORS:
        if sep in name:
            tail = name.rsplit(sep, 1)[1]
            if tail:
                return tail
    return None


def resolve_tool_name(requested: str, available: list[str], *, _depth: int = 0) -> str | None:
    """四级解析模型请求的工具名到已注册工具名，解析不到返回 None

    1. 精确匹配；
    2. 归一化键匹配（READ/read-file/Read_File → read）；
    3. 别名表（:data:`TOOL_NAME_ALIASES`：read_file→read、run_command→bash …），
       别名指向的规范名必须在 available 中；
    4. 命名空间剥离（"functions.Read"、"default_api:AttemptCompletion"、"mcp__srv__tool"）
       取最后一段后**递归**重新走 1–4（最多 4 层，防止无分隔符时无限递归）。

    候选多于一个时（归一化后歧义）视为不可确定，返回 None。
    """
    if not isinstance(requested, str) or not requested or _depth > 4:
        return None
    if requested in available:
        return requested

    norm = normalize_key(requested)
    candidates = [a for a in available if normalize_key(a) == norm]
    if len(candidates) == 1:
        return candidates[0]

    for canon, aliases in TOOL_NAME_ALIASES.items():
        if norm in {normalize_key(x) for x in aliases} and canon in available:
            return canon

    stripped = _strip_namespace(requested)
    if stripped is not None and stripped != requested:
        return resolve_tool_name(stripped, available, _depth=_depth + 1)
    return None


# ============================================================
# 坏 JSON 保守修复
# ============================================================

_FENCE_RE = re.compile(r"^```(?:json|JSON)?\s*\n?(.*?)\n?\s*```$", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_PY_LITERAL_RE = re.compile(r"(?<![\w\"'])(True|False|None)(?![\w\"'])")


def repair_json_arguments(raw: str) -> dict[str, Any] | None:
    """保守修复模型给出的坏 JSON 参数串，返回 dict；修不好返回 None（绝不猜测）

    只做三类确定性修复（逐级尝试，成功即止）：
    1. 去掉 markdown 代码围栏（```json … ```）；
    2. 去掉尾逗号（{"a":1,} → {"a":1}）；
    3. Python 字面量 True/False/None（仅在字符串外，按 token 边界匹配）→ true/false/null。
    不做：截断 JSON 的自动闭合（会静默丢参数——需猜测，违背原则）、单引号转双引号
    （与字符串内容冲突风险）。空串/非对象（如裸数组）返回 None。
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    def _try(s: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(s)
        except (ValueError, TypeError):
            return None
        return obj if isinstance(obj, dict) else None

    result = _try(text)
    if result is not None:
        return result

    m = _FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()
        result = _try(text)
        if result is not None:
            return result

    no_comma = _TRAILING_COMMA_RE.sub(r"\1", text)
    if no_comma != text:
        text = no_comma
        result = _try(text)
        if result is not None:
            return result

    fixed_literals = _PY_LITERAL_RE.sub(
        lambda mm: {"True": "true", "False": "false", "None": "null"}[mm.group(1)], text
    )
    if fixed_literals != text:
        result = _try(fixed_literals)
        if result is not None:
            return result
    return None


__all__ = [
    "KEY_ALIASES",
    "TOOL_NAME_ALIASES",
    "HealResult",
    "heal_tool_input",
    "normalize_key",
    "repair_json_arguments",
    "resolve_tool_name",
]
