"""工具结果密钥脱敏（🔧 事务#4372，refine1 §4.2）

背景（alma secretRedaction.ts）："要求模型不重复 API key"是错误层——模型决定说什么时
key 已在 transcript/DB/用户贴的 bug 报告里（用户排障读 ``~/.config/alma/mcp.json`` 把
GitHub PAT 与 Brave key 直接带进对话）。正确层是：**工具结果到达模型前剥离凭据**。

设计：
- 只匹配**高置信形状**（前缀 + 长度 + 字符集），命中替换为 ``[REDACTED:<type>]``；
- 误伤控制：示例代码中的占位 key（``sk-xxxx``、``YOUR_API_KEY``、``<token>``）因长度/
  字符集不满足而不命中；键值对形式要求值 ≥16 字符且为裸 token 字符集；
- 纯函数、零 I/O：``redact_secrets(text) -> (redacted_text, count)``；
- 调用方（ToolRegistry.execute）只对进入模型上下文的 summary / 字符串结果脱敏，
  ``DualOutput.display`` 全文落盘保留原文（本地可查）。
"""

from __future__ import annotations

import re
from typing import Any

# ============================================================
# 高置信密钥形状
# ============================================================

# (类型标签, 正则)。各形状均要求 provider 真实前缀 + 足够长度 + 严格字符集，
# 天然排除 sk-xxxx / YOUR_API_KEY / ghp_xxx 这类占位符。
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # OpenAI 风格：sk- 后 ≥20 个 base62（兼容 sk-proj-… 的中段连字符）
    ("sk", re.compile(r"\bsk-[A-Za-z0-9](?:[A-Za-z0-9\-]{18,}[A-Za-z0-9])?\b")),
    # GitHub：ghp_（PAT）/ gho_（OAuth）/ ghu_（user-to-server）/ ghs_（server）/ ghr_（refresh）≥30
    ("github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    # Slack：xoxb/xoxa/xoxp/xoxr/xoxs- 后 ≥10（token 含连字符）
    ("slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    # AWS Access Key ID：AKIA + 16 位大写字母/数字
    ("aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # Google API key：AIza 后 ≥30 位
    ("google", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b")),
    # PEM 私钥块：-----BEGIN (RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY----- … END 块整体
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----.*?-----END (?:[A-Z]+ )?PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    # 键值对：api_key/apikey/token/secret/password [:|=] 'x' ≥16 字符裸 token（不吞空白/引号/尖括号）
    (
        "key_value",
        re.compile(
            r"\b(api[_\-]?key|apikey|access[_\-]?token|auth[_\-]?token|token|secret|client[_\-]?secret|password)"
            r"(\s*[:=]\s*)['\"]?[A-Za-z0-9_\-\.]{16,}['\"]?",
            re.IGNORECASE,
        ),
    ),
    # Bearer token：Authorization: Bearer xxx（≥20，RFC 6750 b64token 字符集，可含 = 结尾）
    # 捕获 "Bearer " 前缀以便保留（阅读时仍能看出这是一段 Bearer 凭据）
    ("bearer", re.compile(r"\b(Bearer\s+)[A-Za-z0-9\-_\.=]{20,}", re.IGNORECASE)),
)

# 键值对形式只替换值部分，保留键名与分隔符便于阅读（"api_key=[REDACTED:key_value]"）


def redact_secrets(text: str) -> tuple[str, int]:
    """脱敏文本中的高置信密钥，返回 (脱敏后文本, 替换次数)

    - 不可变输入、无副作用；同一文本幂等（已脱敏的 ``[REDACTED:xxx]`` 不会再被匹配）；
    - 非 str 输入按 ``str()`` 处理（None → 空串，0 次）；
    - 替换次数按命中片段累计（PEM 块整体算 1 次）。
    """
    if text is None:
        return "", 0
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text, 0

    total = 0
    result = text
    for label, pattern in _SECRET_PATTERNS:
        if not pattern.search(result):
            continue

        if label == "key_value":
            # 只替换值，保留键名与分隔符
            def _kv_sub(m: re.Match[str], _label: str = label) -> str:
                return f"{m.group(1)}{m.group(2)}[{_placeholder(_label)}]"

            result, n = pattern.subn(_kv_sub, result)
        elif label == "bearer":
            # 保留 "Bearer " 前缀，只替换 token
            def _bearer_sub(m: re.Match[str], _label: str = label) -> str:
                return f"{m.group(1)}[{_placeholder(_label)}]"

            result, n = pattern.subn(_bearer_sub, result)
        else:
            result, n = pattern.subn(f"[{_placeholder(label)}]", result)
        total += n
    return result, total


def _placeholder(label: str) -> str:
    """命中后的占位文本 ``REDACTED:<type>``（调用方加方括号构成 ``[REDACTED:<type>]``）"""
    return f"REDACTED:{label}"


def contains_secrets(text: str) -> bool:
    """快速判断文本是否含有高置信密钥（不生成脱敏文本）"""
    if not text or not isinstance(text, str):
        return False
    return any(p.search(text) for _, p in _SECRET_PATTERNS)


def redact_mapping(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """对 dict 的所有字符串值脱敏（嵌套 dict/list 递归），返回 (新 dict, 替换次数)

    工具返回结构化结果（dict/list）时使用；键名不脱敏。
    """
    out: dict[str, Any] = {}
    total = 0
    for k, v in data.items():
        if isinstance(v, str):
            out[k], n = redact_secrets(v)
            total += n
        elif isinstance(v, dict):
            nested_dict, n_dict = redact_mapping(v)
            out[k] = nested_dict
            total += n_dict
        elif isinstance(v, list):
            nested_list, n_list = redact_sequence(v)
            out[k] = nested_list
            total += n_list
        else:
            out[k] = v
    return out, total


def redact_sequence(data: list[Any]) -> tuple[list[Any], int]:
    """对 list 的所有字符串元素脱敏（嵌套递归），返回 (新 list, 替换次数)"""
    out: list[Any] = []
    total = 0
    for v in data:
        if isinstance(v, str):
            item, n = redact_secrets(v)
            out.append(item)
            total += n
        elif isinstance(v, dict):
            item_dict, n_dict = redact_mapping(v)
            out.append(item_dict)
            total += n_dict
        elif isinstance(v, list):
            item_list, n_list = redact_sequence(v)
            out.append(item_list)
            total += n_list
        else:
            out.append(v)
    return out, total


__all__ = ["contains_secrets", "redact_mapping", "redact_secrets", "redact_sequence"]
