"""
LLM 客户端

负责与大模型 API 交互，提供流式和非流式调用能力。
支持多 Provider 配置，可通过模型短名称切换 model、api_key 和 base_url。
支持 Provider 轮换，当大模型不可用时自动切换到下一个 provider。
大模型配置优先级：环境变量 > 参数 > 配置文件 > 默认值
"""

from __future__ import annotations

import asyncio
import copy
import logging
import queue
import re
import threading
import time
import traceback
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel

from peng.common import jsonp as json
from peng.common.colors import ANSI_COLORS
from peng.common.types import ToolCall
from peng.config import load_config
from peng.config.loader import AllProvidersBlockedError, LLMConfig, ProviderConfig
from peng.common.logging_config import setup_llm_logging, should_log
from peng.llm.concurrency import acquire_llm_slots_handle
from peng.llm.rate_gate import rate_domain_key
from peng.llm.prefill_tracker import effective_stall_timeout, first_token_allowance_seconds

logger = logging.getLogger(__name__)
llm_logger = None


class StreamStallError(Exception):
    """SSE流停滞异常：连接已建立但长时间没有新数据返回"""

    def __init__(self, timeout: float, provider: str | None = None):
        self.timeout = timeout
        self.provider = provider
        super().__init__(
            f"SSE流停滞超过{timeout}秒，provider={provider or 'unknown'}，"
            f"连接可能已断开或服务端卡住"
        )


class LLMError(Exception):
    """LLM API 返回错误异常：如上下文长度超限等"""

    def __init__(self, message: str, provider: str | None = None):
        self.provider = provider
        super().__init__(message)


class TaskCancelledError(Exception):
    """🔧 事务#2081：事务在等待LLM流期间（如长prefill首token前）被取消/暂停。

    此时无任何chunk到达，tool_engine的chunk循环内中断检测点永不执行，
    连接保持打开，服务端为已取消的事务prefill整个上下文（实测102秒僵尸
    prefill）。client侧消费循环检测到事务终态后抛出本异常：不重试、不切换
    provider，穿透finally链关闭连接（服务端watcher检测EOF后立即停止prefill）。
    """


# 🔧 事务#3098：流式 thinking 标签候选集合。
# 旧实现把开始/结束标签写成损坏常量（"༌"=U+0F0C 与 "pmat"），实际永远匹配不到，
# 只能靠"仅有 </think>"的 sglang 兼容分支误打误撞生效；且不识别 <thinking> 变体
# （实测 Strata 引擎上的 qwen4-35b 在长上下文+高温下会自发输出 </thinking>，
# 导致思考永远不结束，正文与工具调用全部滞留 thinking 通道 → 空响应）。
_THINK_START_TAGS = ("<think>", "<thinking>")
_THINK_END_TAGS = ("</think>", "</thinking>")

# 🔧 事务#3098：文本形态工具调用（部分后端不解析成结构化 tool_calls，直接以文本返回）。
# 两种形态：
#   1) sglang 风格  <function=grep><parameter=path>..</parameter></function>
#   2) JSON 风格    <tool_call>{"name": "grep", "arguments": {...}}</tool_call>
_XML_FUNC_CALL_RE = re.compile(r"<function=([A-Za-z_][\w.\-]*)\s*>(.*?)</function>", re.DOTALL)
_XML_PARAM_RE = re.compile(r"<parameter=([A-Za-z_][\w.\-]*)\s*>(.*?)</parameter>", re.DOTALL)
_XML_TOOL_CALL_JSON_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
# 工具名合法性（从文本里恢复调用前先校验，避免把思考里的伪代码/示例当真实调用）
_TOOL_NAME_SAFE_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")

_ALL_THINK_TAGS = _THINK_START_TAGS + _THINK_END_TAGS
# 🔧 事务#4481 §2.3：小模型调用思考档位合法集合（与 tool_engine._parse_think_override
# 的 @think 档位同一套：auto/enabled/disabled/low/medium/high/xhigh/max）
_SMALL_MODEL_THINKING_LEVELS = frozenset(
    {"auto", "enabled", "disabled", "low", "medium", "high", "xhigh", "max"}
)


def resolve_small_model_thinking(
    task: dict[str, Any] | None, config: LLMConfig | None
) -> str | None:
    """事务#4481 §2.3：解析小模型调用的思考档位（纯函数，可单测）。

    仅对带 prompt 模板的事务（小模型调用路径，如 assistant_prompt/
    task_manager_prompt）生效；无模板/无配置返回 None（行为与现状完全一致）。

    规则：
    - llm.small_model_thinking != "auto"：直接用该值（须为合法档位，非法忽略）；
    - == "auto"：用 prompt 模板的 thinking 字段（prompts.jsonp，同一套档位）；
    - 模板无 thinking 字段 → None（默认不改）。
    """
    if not task:
        return None
    prompt_name = task.get("prompt")
    if not prompt_name:
        return None
    cfg_val = "auto"
    if config is not None:
        cfg_val = str(getattr(config, "small_model_thinking", "auto") or "auto").lower()
    if cfg_val != "auto":
        if cfg_val in _SMALL_MODEL_THINKING_LEVELS:
            return cfg_val
        logger.warning(
            f"[LLM Client] llm.small_model_thinking 值非法: '{cfg_val}'，忽略"
            f"（合法值: {', '.join(sorted(_SMALL_MODEL_THINKING_LEVELS))}）"
        )
        return None
    # auto：读取 prompt 模板的 thinking 字段
    try:
        from peng.config import get_path

        prompts_path = get_path("prompts_json")
        with open(prompts_path, encoding="utf-8") as f:
            prompts_config = json.load(f)
        prompts_dict = prompts_config.get("prompts", prompts_config)
        entry = prompts_dict.get(prompt_name)
        if not isinstance(entry, dict):
            return None
        val = str(entry.get("thinking") or "").lower()
        if not val:
            return None
        if val in _SMALL_MODEL_THINKING_LEVELS:
            return val
        logger.warning(
            f"[LLM Client] 模板 {prompt_name} 的 thinking 值非法: '{val}'，忽略"
        )
        return None
    except Exception as e:  # noqa: BLE001 - 读取失败不阻断请求
        logger.debug(f"[LLM Client] 读取模板 thinking 失败(忽略): {e}")
        return None


# 🔧 事务#4481 §5.8-1：显式缓存标记——provider 类型 → 标记字段名
# （refine1 §5.1：anthropic/openrouter→cacheControl、bedrock→cachePoint、
#  openaiCompatible→cache_control；anthropic/bedrock 消息级，其余 content 级）
_CACHE_MARKER_FIELDS = {
    "anthropic_like": "cache_control",
    "bedrock": "cachePoint",
    "openai_compatible": "cache_control",
}
# 进程内记忆：拒绝缓存标记的 provider 类型（4xx 且响应体点名标记字段）
_cache_control_blocked: set[str] = set()


def apply_cache_control(
    messages: list[dict[str, Any]],
    provider_type: str,
    cache_cfg: dict[str, Any] | None,
    system_prompt_as_user: bool = False,
) -> list[dict[str, Any]]:
    """事务#4481 §5.8-1：按 provider 类型注入显式缓存标记（纯函数，可单测）。

    - 默认 disabled（cache_cfg 为空或 enabled=false）或 provider 类型不在
      providers 列表 → 原样返回 messages（对现有行为零影响，返回同一对象）；
    - 标记位置：system 消息（system_prompt_as_user=on 且无 system 时取首条
      user）+ 最后 2 条消息；
    - anthropic_like/bedrock：消息级标记字段；openai_compatible：content 级
      （字符串 content 转 parts 列表并在 part 上挂标记）。
    返回新列表（被标记消息深拷贝，不改动原消息）。
    """
    cfg = cache_cfg or {}
    if not cfg.get("enabled", False):
        return messages
    providers = cfg.get("providers") or []
    if provider_type not in providers:
        return messages
    marker_field = _CACHE_MARKER_FIELDS.get(provider_type)
    if not marker_field:
        return messages
    marker = dict(cfg.get("marker") or {"type": "ephemeral"})
    out = list(messages)
    # 标记位置 1：system（或 system_prompt_as_user=on 时的首条 user）
    target_idx: int | None = None
    for i, m in enumerate(out):
        if m.get("role") == "system":
            target_idx = i
            break
    if target_idx is None and system_prompt_as_user:
        for i, m in enumerate(out):
            if m.get("role") == "user":
                target_idx = i
                break
    # 标记位置 2：最后 2 条消息
    indices = set(range(max(0, len(out) - 2), len(out)))
    if target_idx is not None:
        indices.add(target_idx)
    for i in sorted(indices):
        nm = copy.deepcopy(out[i])
        if provider_type in ("anthropic_like", "bedrock"):
            nm[marker_field] = dict(marker)
        else:
            content = nm.get("content")
            if isinstance(content, str):
                nm["content"] = [
                    {"type": "text", "text": content, marker_field: dict(marker)}
                ]
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        part[marker_field] = dict(marker)
        out[i] = nm
    return out


def strip_cache_control(
    messages: list[dict[str, Any]], provider_type: str
) -> list[dict[str, Any]]:
    """事务#4481 §5.8-1：去除消息中的缓存标记（4xx 回退路径用，纯函数）。"""
    marker_field = _CACHE_MARKER_FIELDS.get(provider_type, "cache_control")
    out: list[dict[str, Any]] = []
    for m in messages:
        nm = copy.deepcopy(m)
        nm.pop(marker_field, None)
        nm.pop("cacheControl", None)
        content = nm.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    part.pop(marker_field, None)
        out.append(nm)
    return out


# 🔧 事务#4481 §5.8-2：缓存命中率可观测——每事务最近一轮 {prompt, cached} 用量，
# 连续 2 轮比率骤降（<0.3 且 prompt_tokens 环比未增 30% 以上）→ logger.warning 一行
# [CacheMiss] 诊断（仅日志，不注入上下文；refine1 §5.8-2）
_cache_usage_last: dict[int | None, tuple[int, int]] = {}
_CACHE_MISS_RATIO = 0.3
_CACHE_MISS_PROMPT_GROWTH = 1.3


def extract_cached_tokens(usage: dict[str, Any] | None) -> tuple[int, int]:
    """从 API usage 字典提取 (prompt_tokens, cached_tokens)（纯函数）。

    缓存字段口径与 tool_engine._update_token_usage 一致：
    DeepSeek prompt_cache_hit_tokens / OpenAI prompt_tokens_details.cached_tokens /
    通用 cached_tokens、cache_hit_tokens。
    """
    if not usage or not isinstance(usage, dict):
        return 0, 0
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = 0
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is not None:
        cached = int(hit)
    else:
        ptd = usage.get("prompt_tokens_details")
        if isinstance(ptd, dict):
            cached = int(ptd.get("cached_tokens", 0) or 0)
        if cached == 0:
            cached = int(usage.get("cached_tokens", 0) or 0)
        if cached == 0:
            cached = int(usage.get("cache_hit_tokens", 0) or 0)
    return prompt, cached


def check_cache_miss(
    task_id: int | None,
    usage: dict[str, Any] | None,
    state: dict[int | None, tuple[int, int]] | None = None,
    ratio_threshold: float = _CACHE_MISS_RATIO,
    growth_threshold: float = _CACHE_MISS_PROMPT_GROWTH,
) -> float | None:
    """事务#4481 §5.8-2：记录本轮 cached/prompt 比率并检测缓存骤降（纯函数，可单测）。

    每轮更新 state[task_id]=(prompt, cached) 并返回本轮比率（无 usage 返回 None）。
    同一事务连续 2 轮比率 < ratio_threshold 且本轮 prompt_tokens 环比未增
    growth_threshold 倍以上 → logger.warning 一行 [CacheMiss] 诊断。
    """
    prompt, cached = extract_cached_tokens(usage)
    if prompt <= 0:
        return None
    ratio = cached / prompt
    store = _cache_usage_last if state is None else state
    prev = store.get(task_id)
    store[task_id] = (prompt, cached)
    if prev is not None:
        prev_prompt, prev_cached = prev
        prev_ratio = prev_cached / prev_prompt if prev_prompt > 0 else 0.0
        grown = prompt >= prev_prompt * growth_threshold
        if ratio < ratio_threshold and prev_ratio < ratio_threshold and not grown:
            logger.warning(
                f"[CacheMiss] task#{task_id} ratio={ratio:.2f} prompt={prompt} "
                f"(prev ratio={prev_ratio:.2f} prompt={prev_prompt}) "
                f"provider缓存连续2轮未命中且上下文未显著增长——检查前缀稳定性"
                f"（工具列表变化/system重渲染/历史重写）"
            )
    return ratio


def _pending_tag_prefix_len(text: str) -> int:
    """返回 text 末尾与任一思考标签前缀重合的最长长度（0=无重合）

    流式输出中标签会被拆到多个 chunk（"<th" + "ink>"），末尾必须缓冲，
    否则标签永远匹配不到，思考无法开始/结束（事务#3098 现场：
    模型输出 <thinking> 而解析器只认损坏常量，正文与工具调用全被吞进思考）。
    """
    best = 0
    for tag in _ALL_THINK_TAGS:
        limit = min(len(tag) - 1, len(text))
        for length in range(limit, 0, -1):
            if text.endswith(tag[:length]):
                if length > best:
                    best = length
                break
    return best


def extract_text_tool_calls(text: str) -> tuple[list[ToolCall], list[tuple[int, int]]]:
    """从任意文本中提取文本形态工具调用（模块级，便于 tool_engine 复用）

    支持两种形态：
      1) sglang 风格：<function=grep><parameter=path>..</parameter></function>
      2) JSON 风格：  <tool_call>{"name": "grep", "arguments": {...}}</tool_call>

    Returns:
        (tool_calls, spans)：spans 为每个调用在原文中的 [start, end) 区间，
        供调用方按需把已恢复的调用文本从 content/thinking 中剥离。
    """
    if not text:
        return [], []

    found: list[tuple[int, int, ToolCall]] = []

    # 形态1：<tool_call>{"name": ..., "arguments": {...}}</tool_call>
    for match in _XML_TOOL_CALL_JSON_RE.finditer(text):
        raw_json = match.group(1)
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            logger.debug(f"[LLM Client] tool_call JSON 解析失败: {raw_json[:200]}")
            continue
        if not isinstance(payload, dict):
            continue
        name = payload.get("name") or payload.get("tool") or ""
        arguments = payload.get("arguments", payload.get("parameters", {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {"__raw__": arguments}
        if (
            not isinstance(name, str)
            or not _TOOL_NAME_SAFE_RE.match(name)
            or not isinstance(arguments, dict)
        ):
            continue
        found.append(
            (match.start(), match.end(), ToolCall(id="xml_0", name=name, arguments=arguments))
        )

    # 形态2：<function=name><parameter=k>v</parameter>...</function>
    for match in _XML_FUNC_CALL_RE.finditer(text):
        function_name = match.group(1).strip()
        function_body = match.group(2)
        if not _TOOL_NAME_SAFE_RE.match(function_name):
            continue
        arguments: dict[str, Any] = {
            param_match.group(1).strip(): param_match.group(2).strip("\n")
            for param_match in _XML_PARAM_RE.finditer(function_body)
        }
        if not arguments and function_body.strip():
            # 函数体可能是 JSON 参数：<function=grep>{"pattern": ...}</function>
            try:
                parsed = json.loads(function_body.strip())
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                arguments = parsed
        found.append(
            (
                match.start(),
                match.end(),
                ToolCall(id="xml_0", name=function_name, arguments=arguments),
            )
        )

    if not found:
        return [], []

    found.sort(key=lambda item: item[0])
    tool_calls = [item[2] for item in found]
    spans = [(item[0], item[1]) for item in found]
    for index, tool_call in enumerate(tool_calls):
        tool_call.id = f"xml_{index}"
        logger.debug(
            f"[LLM Client] 从文本解析tool_call: {tool_call.name}({tool_call.arguments})"
        )
    return tool_calls, spans


def strip_text_tool_calls(text: str) -> str:
    """删除文本中已恢复为工具调用的 XML/JSON 块（保留其余正文）

    用途：文本形态调用被采纳后，原始 XML 文本若继续留在 content/thinking 里进入
    下一轮上下文，模型会看到"自己上次既输出了 XML 文本又有 tool_calls"，容易重复
    调用（write/bash 等有副作用的工具尤其危险）。
    """
    if not text:
        return text
    _tool_calls, spans = extract_text_tool_calls(text)
    if not spans:
        return text
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    return text


# 多模态附件part估算token数（与MessageHistory.estimate_tokens保持一致）
_MULTIMODAL_PART_ESTIMATED_TOKENS = 1000

# 🔧 事务#1959：附件触发的vision provider切换最多服务的迭代数（含附件轮
# 本身）。切换后第2个非附件迭代开始强制切回原provider，防止"没有出错就
# 不切换"原则让事务长期滞留在flash等轻量vision模型上。
# 🔧 事务#2728：窗口预算仅由"待发送附件part"刷新（prefer_vision_parts），
# content中的历史文本引用不再锁死窗口。
VISION_SWITCH_MAX_ROUNDS = 2


def estimate_messages_tokens(messages: list[dict] | None) -> int:
    """估算消息列表的输入token数（事务#1807）

    算法与 MessageHistory.estimate_tokens（tool_engine.py）一致：
    JSON序列化字符数 / 3.5（混合中英文平均token比率），多模态content中
    非text part按固定附件token数估算。client不能import tool_engine
    （会循环导入），故此处独立实现，两处算法需保持同步。

    用于chat_stream选择provider时校验目标provider的上下文能力，
    防止切换到装不下当前上下文的provider后必然400超限（事务#1805）。
    """
    if not messages:
        return 0
    total_chars = 0
    part_tokens = 0
    for msg in messages:
        if not msg:
            continue
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            # 多模态消息：text part按字符估算，附件part按固定token估算
            text_chars = 0
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text_chars += len(part.get("text", ""))
                else:
                    part_tokens += _MULTIMODAL_PART_ESTIMATED_TOKENS
            total_chars += text_chars + 100  # 100: 消息结构开销
            continue
        try:
            msg_str = json.dumps(msg, ensure_ascii=False)
        except (TypeError, ValueError):
            msg_str = str(msg)
        total_chars += len(msg_str)

    # 混合中英文：平均约 3.5 字符/token；附件按固定 token 数累加
    return total_chars * 2 // 7 + part_tokens


def call_read_timeout(timeout_read: float, first_token_allowance: float) -> float:
    """🔧 事务#2306：per-call httpx socket读超时必须与应用层首token预算同口径。

    #2304实测：应用窗口放宽后，若socket层仍是timeout_read+1=31s，ReadTimeout会
    抢先触发（07:16-07:20三次"断流但content非空"源头），两层超时任一先炸都会
    打断本可完成的慢prefill请求。取两者较大者+1s。纯函数便于测试锁死。
    """
    return max(float(timeout_read) + 1.0, float(first_token_allowance) + 1.0)


def resolve_stall_timeout(timeout_read: float, override: float | None) -> float:
    """🔧 事务#3616：本次请求的有效停滞阈值——ToolEngine在同请求连续停滞时可按请求放宽。

    仅接受比配置timeout_read更大的override（放宽只会更宽容，绝不收紧）；None/非法值
    一律回落timeout_read。纯函数便于测试锁死。
    """
    base = float(timeout_read)
    if override is None:
        return base
    try:
        val = float(override)
    except (TypeError, ValueError):
        return base
    return val if val > base else base


@dataclass
class StreamChunk:
    """流式响应块"""

    content: str | None = None  # 正常输出内容
    thinking: str | None = None  # 思考/推理内容（GLM-5 等模型）
    tool_calls: list[ToolCall] | None = None
    finish_reason: str | None = None
    usage: dict | None = None  # API返回的token用量 {prompt_tokens, completion_tokens, total_tokens}
    # 🔧 事务#3617：工具调用参数的流式增量片段（JSON文本片段）。
    # 此前参数流只在finish_reason时整包yield，模型在参数内退化复读（事务#3612：
    # purpose复读175KB、持续122秒）期间引擎完全不可见，无法中途熔断。
    tool_args: str | None = None


# ==================== AGENTS.md 加载（事务#1672） ====================

# AGENTS.md 候选文件名（优先级从高到低）
_AGENTS_MD_CANDIDATES = ("AGENTS.md", ".peng/AGENTS.md")

# 远程 nest 读取 AGENTS.md 的超时（秒）：
# nest client 的 _forward_with_retry 对连接类错误会无限重试，
# 这里用 wait_for 限时保护，避免 nest 长时间不可用时阻塞事务启动
_AGENTS_MD_READ_TIMEOUT = 30.0

# (nest_name, workdir) -> (mtime_ns, size, content) 缓存
_agents_md_cache: dict[tuple[str, str], tuple[int, int, str]] = {}


def _read_agents_md_local(workdir: str) -> str | None:
    """在本地文件系统读取 workdir 下的 AGENTS.md（local nest 场景，nest 与 peng 同机）"""
    base = Path(workdir)
    for name in _AGENTS_MD_CANDIDATES:
        path = base / name
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"[LLM Client] 读取本地 {path} 失败(忽略): {e}")
    return None


# nest 端"文件/路径不存在"类业务错误关键词：
# 子进程转发路径（_forward_via_server）会把 nest 业务错误也包装成 NestError
# 抛出（与连接错误同形态），需按关键词识别为"候选文件不存在"→继续尝试下一候选，
# 而非"nest 连接故障"→放弃。主进程路径正常返回 resp.error 不会进入该分支。
_AGENTS_MD_NOT_FOUND_PATTERNS = (
    "文件未找到",
    "文件不存在",
    "路径访问被安全策略拒绝",
    "获取文件信息失败",
)


def _is_agents_md_not_found(exc: Exception) -> bool:
    """判断异常是否为 nest 端文件不存在类业务错误（而非连接层错误）"""
    return any(p in str(exc) for p in _AGENTS_MD_NOT_FOUND_PATTERNS)


async def _read_agents_md_remote(nest_name: str, workdir: str) -> str | None:
    """通过 nest 协议读取远程 nest 工作目录下的 AGENTS.md

    使用 stat+read 组合实现mtime缓存；stat/read 返回业务错误
    （如"文件未找到"）时尝试下一候选；连接层错误经 wait_for 超时保护后放弃。
    """
    from peng.nest.client import send_request
    from peng.nest.protocol import NestError

    for name in _AGENTS_MD_CANDIDATES:
        remote_path = str(Path(workdir) / name)
        try:
            # 1. stat 获取 mtime/size（用于缓存判断）
            stat_resp = await asyncio.wait_for(
                send_request(
                    "stat",
                    {"path": remote_path},
                    timeout=_AGENTS_MD_READ_TIMEOUT,
                    nest_name=nest_name,
                ),
                timeout=_AGENTS_MD_READ_TIMEOUT + 5,
            )
            if stat_resp.error or not isinstance(stat_resp.data, dict):
                continue  # 文件不存在或stat失败 → 尝试下一候选
            # nest stat 返回 mtime（float秒）/size；键归一化为 (mtime_ns, size)
            try:
                mtime_ns = int(float(stat_resp.data.get("mtime", 0) or 0) * 1e9)
            except (TypeError, ValueError):
                mtime_ns = 0
            size = stat_resp.data.get("size", 0) or 0

            # 2. 缓存命中（mtime+size 未变）直接返回缓存内容
            cache_key = (nest_name, workdir)
            cached = _agents_md_cache.get(cache_key)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                logger.debug(f"[LLM Client] AGENTS.md 缓存命中: {nest_name}:{remote_path}")
                return cached[2]

            # 3. read 读取内容（lines 带行号前缀需剥离）
            read_resp = await asyncio.wait_for(
                send_request(
                    "read",
                    {"path": remote_path, "offset": 1, "limit": 2000},
                    timeout=_AGENTS_MD_READ_TIMEOUT,
                    nest_name=nest_name,
                ),
                timeout=_AGENTS_MD_READ_TIMEOUT + 5,
            )
            if read_resp.error or not isinstance(read_resp.data, dict):
                continue
            lines = read_resp.data.get("lines") or []
            # nest _read_file 返回 "N: content" 格式（N=行号，与 offset 起始一致递增），
            # 用确定性前缀匹配剥离行号（split(": ",1) 会误伤以数字开头的内容行）
            content_lines = []
            for i, line in enumerate(lines):
                prefix = f"{i + 1}: "  # 请求 offset=1，前缀即 "1: "、"2: "... 与行号一致递增
                content_lines.append(line[len(prefix) :] if line.startswith(prefix) else line)
            content = "\n".join(content_lines)
            # splitlines 丢失文件末尾换行，与本地 read_text 行为对齐补回，
            # 避免注入后与后续 system 消息（如 skills 提示词）首行粘连
            if read_resp.data.get("end", 0) >= read_resp.data.get("total_lines", 0):
                content += "\n" if content else ""
            if read_resp.data.get("total_lines", 0) > len(lines):
                logger.warning(
                    f"[LLM Client] AGENTS.md 超过2000行已截断: {nest_name}:{remote_path}"
                )
            _agents_md_cache[cache_key] = (mtime_ns, size, content)
            logger.info(
                f"[LLM Client] 已读取远程nest AGENTS.md: {nest_name}:{remote_path} "
                f"({len(content)}字符)"
            )
            return content
        except (NestError, asyncio.TimeoutError) as e:
            if _is_agents_md_not_found(e):
                continue  # nest端文件不存在（子进程转发包装形态）→ 尝试下一候选
            # 连接层错误：AGENTS.md 读取失败不阻塞事务，记录警告后放弃
            logger.warning(
                f"[LLM Client] 读取远程nest AGENTS.md 失败(忽略): {nest_name}:{remote_path}: {e}"
            )
            return None
        except Exception as e:
            logger.warning(
                f"[LLM Client] 读取远程nest AGENTS.md 异常(忽略): {nest_name}:{remote_path}: {e}"
            )
            return None
    return None


async def load_task_agents_md(task: dict | None) -> str | None:
    """读取事务所在 nest 工作目录内的 AGENTS.md 或 .peng/AGENTS.md（事务#1672/#2242）

    - local nest：nest 与 peng 同机，直接本地读取（不走网络，最快且最可靠）
    - 远程 nest：经 nest 协议远程读取（带超时保护与 mtime 缓存）
    - 任一失败静默返回 None（系统提示词不追加该段，不影响事务执行）

    Args:
        task: 事务字典（含 nest、workdir 字段）

    Returns:
        AGENTS.md 内容；不存在或读取失败返回 None
    """
    if not task:
        return None
    workdir = task.get("workdir")
    if not workdir:
        return None
    nest_name = task.get("nest") or "local"

    if nest_name == "local":
        return _read_agents_md_local(workdir)

    try:
        return await _read_agents_md_remote(nest_name, workdir)
    except Exception as e:
        logger.warning(f"[LLM Client] load_task_agents_md 失败(忽略): {e}")
        return None


# ==================== 任务技能远程发现（事务#1827） ====================

# (nest_name, workdir_abs, skill_name) -> (mtime_ns, size, content) 缓存
_skill_md_cache: dict[tuple[str, str, str], tuple[int, int, str]] = {}


def _strip_line_prefix(lines: list[str], offset: int = 1) -> str:
    """剥离 nest read 返回行的行号前缀（"N: content"），按 offset 起始递增"""
    out = []
    for i, line in enumerate(lines):
        prefix = f"{i + offset}: "
        out.append(line[len(prefix) :] if line.startswith(prefix) else line)
    return "\n".join(out)


async def list_remote_skill_dirs(nest_name: str, workdir: str) -> list[str]:
    """通过 nest 协议列出远程 nest 工作目录下 skills/ 子目录名（每个含 SKILL.md 的为一个 skill）

    仅返回目录名列表（不读取内容，内容按需经 read_remote_skill_md 获取）。失败静默返回空列表。
    """
    from peng.nest.client import send_request
    from peng.nest.protocol import NestError

    skills_dir = str(Path(workdir) / "skills")
    try:
        read_resp = await asyncio.wait_for(
            send_request(
                "read",
                {"path": skills_dir, "offset": 1, "limit": 1000},
                timeout=_AGENTS_MD_READ_TIMEOUT,
                nest_name=nest_name,
            ),
            timeout=_AGENTS_MD_READ_TIMEOUT + 5,
        )
        if read_resp.error or not isinstance(read_resp.data, dict):
            return []
        # nest 目录读取返回 {"type":"directory","entries":[{"name","is_dir",...}]}（见 local._read_directory）
        data = read_resp.data
        if data.get("type") != "directory":
            return []
        entries = data.get("entries") or []
        names = [e.get("name") for e in entries if e.get("is_dir") and e.get("name")]
        return [n for n in names if n]
    except (NestError, asyncio.TimeoutError) as e:
        logger.warning(
            f"[LLM Client] 列出远程nest skills目录失败(忽略): {nest_name}:{skills_dir}: {e}"
        )
        return []
    except Exception as e:
        logger.warning(
            f"[LLM Client] 列出远程nest skills目录异常(忽略): {nest_name}:{skills_dir}: {e}"
        )
        return []


async def read_remote_skill_md(nest_name: str, workdir: str, name: str) -> str | None:
    """通过 nest 协议读取远程 nest 工作目录 skills/<name>/SKILL.md 内容（带 mtime+size 缓存）

    stat+read 组合实现缓存；文件不存在/读取失败静默返回 None（不影响事务）。
    """
    from peng.nest.client import send_request
    from peng.nest.protocol import NestError

    skill_md_name = "SKILL.md"
    try:
        from peng.config import load_config

        skill_md_name = load_config().paths.skill_md_name
    except Exception:
        pass

    remote_path = str(Path(workdir) / "skills" / name / skill_md_name)
    try:
        # 1. stat 获取 mtime/size（用于缓存判断）
        stat_resp = await asyncio.wait_for(
            send_request(
                "stat",
                {"path": remote_path},
                timeout=_AGENTS_MD_READ_TIMEOUT,
                nest_name=nest_name,
            ),
            timeout=_AGENTS_MD_READ_TIMEOUT + 5,
        )
        if stat_resp.error or not isinstance(stat_resp.data, dict):
            return None  # 文件不存在或stat失败 → None（调用方跳过）
        try:
            mtime_ns = int(float(stat_resp.data.get("mtime", 0) or 0) * 1e9)
        except (TypeError, ValueError):
            mtime_ns = 0
        size = stat_resp.data.get("size", 0) or 0

        # 2. 缓存命中（mtime+size 未变）直接返回缓存内容
        cache_key = (nest_name, str(Path(workdir).resolve()), name)
        cached = _skill_md_cache.get(cache_key)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            logger.debug(f"[LLM Client] SKILL.md 缓存命中: {nest_name}:{remote_path}")
            return cached[2]

        # 3. read 读取内容（lines 带行号前缀需剥离）
        read_resp = await asyncio.wait_for(
            send_request(
                "read",
                {"path": remote_path, "offset": 1, "limit": 2000},
                timeout=_AGENTS_MD_READ_TIMEOUT,
                nest_name=nest_name,
            ),
            timeout=_AGENTS_MD_READ_TIMEOUT + 5,
        )
        if read_resp.error or not isinstance(read_resp.data, dict):
            return None
        lines = read_resp.data.get("lines") or []
        content = _strip_line_prefix(lines, offset=1)
        if read_resp.data.get("end", 0) >= read_resp.data.get("total_lines", 0):
            content += "\n" if content else ""
        if read_resp.data.get("total_lines", 0) > len(lines):
            logger.warning(f"[LLM Client] SKILL.md 超过2000行已截断: {nest_name}:{remote_path}")
        _skill_md_cache[cache_key] = (mtime_ns, size, content)
        logger.info(
            f"[LLM Client] 已读取远程nest SKILL.md: {nest_name}:{remote_path} ({len(content)}字符)"
        )
        return content
    except (NestError, asyncio.TimeoutError) as e:
        if _is_agents_md_not_found(e):
            return None  # nest端文件不存在 → None（调用方跳过）
        logger.warning(
            f"[LLM Client] 读取远程nest SKILL.md失败(忽略): {nest_name}:{remote_path}: {e}"
        )
        return None
    except Exception as e:
        logger.warning(
            f"[LLM Client] 读取远程nest SKILL.md异常(忽略): {nest_name}:{remote_path}: {e}"
        )
        return None


@dataclass
class LLMResponseStats:
    """LLM 响应统计信息"""

    has_content: bool = False  # 是否有实际内容
    has_thinking: bool = False  # 是否有思考内容
    has_tool_calls: bool = False  # 是否有工具调用
    content_length: int = 0  # 内容长度
    tool_calls_count: int = 0  # 工具调用数量
    finish_reason: str | None = None  # 结束原因

    def is_successful(
        self,
        requested_tools: bool = False,
        requested_thinking: bool = False,
    ) -> bool:
        """
        判断响应是否成功

        Args:
            requested_tools: 是否请求了工具调用
            requested_thinking: 是否请求了思考内容

        Returns:
            是否成功
        """
        # 1. 必须有实际内容或工具调用（不能为空）
        if not self.has_content and not self.has_tool_calls:
            return False

        # 2. 检查 finish_reason
        if self.finish_reason:
            # length: 内容过长被截断 → 失败
            if self.finish_reason == "length":
                return False
            # content_filter: 内容审核失败 → 失败
            if self.finish_reason == "content_filter":
                return False
            # stop/tool_calls: 正常结束 → 继续检查
            # null: 某些模型不返回 finish_reason，也算成功

        # 3. 如果请求了工具，必须有工具调用
        if requested_tools and not self.has_tool_calls:
            return False

        # 4. 思考内容是非强制的（即使请求了也不算失败）
        # if requested_thinking and not self.has_thinking:
        #     logger.debug("请求了思考模式但未返回思考内容")

        return True


class GLMClient:
    """
    LLM 客户端

    支持流式和非流式调用大模型 API。
    支持多 Provider 配置，可通过模型短名称切换 model、api_key 和 base_url。
    大模型配置优先级：环境变量 > 参数 > 配置文件 > 默认值
    """

    @property
    def config(self) -> LLMConfig:
        """动态获取最新的 LLM 配置（每次访问都通过 load_config() 获取，利用 mtime 缓存自动感知配置文件变化）"""
        return load_config().llm

    def __init__(self) -> None:
        """
        初始化 LLM 客户端

        Args:
            config: LLM 客户端配置（可选）
            api_key: API 密钥（可选）
            base_url: API 基础 URL（可选）
            llm_config: LLM 配置（包含多 provider 配置，可选）

        Raises:
            ValueError: API 密钥未设置
        """
        # 当前使用的 provider 名称
        self.provider: str | None = None
        self.error: str = ""
        self.compact_threshold: int = self.config.compact_threshold
        self.thinking_mode: str = "auto"
        self.thinking_type: str | None = None  # 当前 provider 的 thinking 处理类型

        # 系统报错去重：按task_id追踪最近的报错签名，避免重复输出撑爆上下文
        self._recent_error_sigs: dict[int, list[str]] = {}  # task_id -> [signatures]
        self._error_dedup_rounds: int = getattr(self.config, "error_dedup_rounds", 5)

        # 🔧 事务#1959：vision切换回退窗口——附件触发的vision provider切换跟踪
        # _vision_switch_from: 切换前的原provider名（None=窗口关闭）
        # _vision_switch_used: 窗口开启以来的非附件迭代计数
        self._vision_switch_from: str | None = None
        self._vision_switch_used: int = 0

        # 🔧 事务#2204：并发控制改为**跨进程**文件锁槽位信号量
        # （peng/llm/concurrency.py）。旧实现在每个 GLMClient 实例内建
        # asyncio.Semaphore，而每个事务都在独立子进程中运行（各自新建
        # PengAgent/GLMClient），信号量进程私有 ⇒ max_concurrent 对真实
        # provider 并发数毫无约束（用户实测抱怨"毫无效果"）。跨进程槽位
        # 在每次 chat_stream 时按最新配置动态获取，无需实例级缓存。

        # 初始化 LLM 专用日志器
        global llm_logger
        if llm_logger is None:
            try:
                config = load_config()
                # 使用新的日志配置结构，支持向后兼容
                logs_config = config.logging.get_logs_config()
                llm_logger = setup_llm_logging(llm_logs_config=logs_config.llm)
            except Exception as e:
                llm_logger = setup_llm_logging()
                logger.warning(f"加载 LLM 日志配置失败：{e}\n{traceback.format_exc()}")

    def _vision_window_advance(self, prefer_vision_parts: bool) -> str | None:
        """vision切换回退窗口每轮推进（事务#1959；刷新判据修正于事务#2728）

        窗口开启（附件触发过vision切换）时按迭代计数推进：
        - 本轮仍有待发送附件part（prefer_vision_parts）：刷新预算（图片必须
          发给vision provider，不能为回切而丢附件），不强制回切
        - 本轮无待发送附件：计数+1；达到 VISION_SWITCH_MAX_ROUNDS 后返回需
          强制回切的原provider名
        - 🔧 事务#2728：刷新判据由"文本引用或附件part"改为**仅附件part**。
          task.content中的@file=/[附件]文本引用永久存在，而附件发送后已被
          strip_sent_attachments清除，旧判据把"引用文本仍在"误当作"本轮仍有
          附件"，窗口预算每轮被刷新、永不回切（识别图片后永久滞留vision
          provider的根因）。文本引用只负责首次切换与开窗
          （_vision_window_on_selected用合并信号），不锁死窗口。

        Returns:
            需强制回切的原provider名；None=无需强制回切
        """
        if not self._vision_switch_from:
            return None
        if prefer_vision_parts:
            self._vision_switch_used = 0
            return None
        self._vision_switch_used += 1
        if self._vision_switch_used >= VISION_SWITCH_MAX_ROUNDS:
            logger.info(
                f"[LLM Client] vision切换窗口已满{VISION_SWITCH_MAX_ROUNDS}轮，"
                f"强制切回原provider: {self._vision_switch_from}"
            )
            return self._vision_switch_from
        return None

    def _vision_window_on_selected(
        self, prefer_vision: bool, prev_provider: str | None, selected: str
    ) -> None:
        """vision切换回退窗口开合维护（事务#1959）

        - 附件触发provider切换（prefer_vision且切换发生）且窗口未开：
          记住切换前原provider开窗
        - 选中的provider即原provider（强制回切成功/优先级自然回切）：关窗
        """
        if prefer_vision and selected != prev_provider and not self._vision_switch_from:
            if prev_provider:
                self._vision_switch_from = prev_provider
                self._vision_switch_used = 0
                logger.info(
                    f"[LLM Client] 附件触发vision切换 {prev_provider} → {selected}，"
                    f"{VISION_SWITCH_MAX_ROUNDS}个迭代后将切回原provider"
                )
        elif self._vision_switch_from and selected == self._vision_switch_from:
            self._vision_switch_from = None
            self._vision_switch_used = 0
            logger.info("[LLM Client] 已切回原provider，vision切换窗口关闭")

    # ==================== 大模型并发控制（跨进程，事务#2204）====================

    def _get_concurrency_specs(
        self, model: str | None = None, small_model: str | None = None, provider: str | None = None
    ) -> list[tuple[str, int]]:
        """构造本次请求的跨进程并发约束 [(key, limit), ...]

        约束来源（与旧进程内信号量语义一致，只是改为跨进程生效）：
        1. 全局并发：请求使用小模型（model == provider 的 small_model）时用
           llm.small_model_max_concurrent，否则用 llm.max_concurrent；
        2. provider 并发：该 provider 配置了 max_concurrent（>0）时叠加该约束。

        limit 为 None/<=0 表示不限制（该项不入列）。
        """
        specs: list[tuple[str, int]] = []

        small_model_name = small_model or self.config.small_model
        if model is not None and model == small_model_name:
            global_key, global_limit = "global:small_model", self.config.small_model_max_concurrent
        else:
            global_key, global_limit = "global:llm", self.config.max_concurrent
        if global_limit is not None and int(global_limit) > 0:
            specs.append((global_key, int(global_limit)))

        if provider:
            prov_cfg = self.config.providers.get(provider)
            prov_limit = getattr(prov_cfg, "max_concurrent", None) if prov_cfg else None
            if prov_limit is not None and int(prov_limit) > 0:
                specs.append((f"provider:{provider}", int(prov_limit)))

        return specs

    def _slot_heartbeat(self, task_id: int | None) -> None:
        """等待并发槽位期间的事务心跳刷新（由限制器在线程池中调用，防止误杀）"""
        if not task_id or not self.task_manager:
            return
        self.task_manager.update_heartbeat(task_id)

    def _notify_slot_wait(self, task_id: int | None, waited: float, desc: str) -> None:
        """等待并发槽位超过阈值时向事务输出打印提示（用户可见、便于诊断）"""
        if not task_id:
            return
        try:
            from peng.task.output_manager import get_output_manager

            get_output_manager().write_output(
                task_id=task_id,
                source="system",
                content=(
                    f"⏳ {ANSI_COLORS['blue']} 等待大模型并发槽位 {waited:.0f}s"
                    f"（{desc}）{ANSI_COLORS['reset']}\n"
                ),
            )
        except Exception as e:
            logger.debug(f"[LLM Client] 并发等待提示输出失败(忽略): {e}")

    def _notify_rate_wait(self, task_id: int | None, remaining: float, reason: str) -> None:
        """限流闸门排队超过阈值时向事务输出打印提示（事务#2689：用户可见，
        消除"卡死无输出"观感——旧实现429静默重试只写logger，UI毫无动静）"""
        if not task_id:
            return
        try:
            from peng.task.output_manager import get_output_manager

            get_output_manager().write_output(
                task_id=task_id,
                source="system",
                content=(
                    f"⏳ {ANSI_COLORS['blue']} 大模型速率限制排队 {remaining:.0f}s"
                    f"（同账户共享限流窗口，不再高频抢流量）"
                    f"{f'：{reason}' if reason else ''}{ANSI_COLORS['reset']}\n"
                ),
            )
        except Exception as e:
            logger.debug(f"[LLM Client] 限流排队提示输出失败(忽略): {e}")

    def _rate_interrupt(self, task_id: int | None) -> bool:
        """限流排队期间检测控制信号/终态（事务#2689）：被取消/暂停时立刻放弃等待"""
        if not task_id or not self.task_manager:
            return False
        try:
            t = self.task_manager.db.get_task(task_id)
            if t and t.get("status") in (
                "cancelled",
                "paused",
                "interrupted",
                "failed",
                "completed",
            ):
                return True
            controls = self.task_manager.db.get_unprocessed_task_controls()
            if controls and any(c.get("task_id") == task_id for c in controls):
                return True
        except Exception as e:
            logger.debug(f"[LLM Client] 限流等待中断检测失败(忽略): {e}")
        return False

    def _error_signature(self, content: str) -> str:
        """生成报错的标准化签名（用于去重比较）"""
        import re

        sig = re.sub(r"\x1b\[[0-9;]*m", "", content)
        sig = re.sub(r"\d+", "#", sig)
        return sig.strip()

    def _should_report_error(self, content: str, task_id: int | None = None) -> bool:
        """检查报错是否应该被输出（去重检测）

        在最近 error_dedup_rounds 轮内已有类似报错签名时跳过输出。
        按task_id隔离，不同事务的报错互不影响。
        """
        signature = self._error_signature(content)
        tid = task_id if task_id is not None else 0
        recent = self._recent_error_sigs.get(tid, [])
        if signature in recent[-self._error_dedup_rounds :]:
            return False
        recent.append(signature)
        max_keep = self._error_dedup_rounds * 2
        if len(recent) > max_keep:
            recent = recent[-max_keep:]
        self._recent_error_sigs[tid] = recent
        return True

    async def close(self) -> None:
        """关闭实例级长驻客户端（若存在）

        🔧 事务#2178：chat_stream 改用每次调用专属 client 并由自身 finally
        关闭，不再经过本方法；本方法仅保留给实例级 client（若曾创建）。
        """
        client = getattr(self, "_client", None)
        if client is not None:
            await client.aclose()

    def get_system_prompt(self, messages: list[dict]) -> str:
        if messages:
            first = messages[0]
            if first.get("role") == "system":
                return first.get("content", "")
            # 🔧 事务#3328：llm.system_prompt_as_user 开启时系统提示词转为第一条
            # user 消息，fetch_providers 路由（@provider标记匹配）仍需系统提示词内容。
            # on模式第一条即系统提示词；copy模式第一条是system（上方已返回）。
            # getattr防御：测试/旧配置对象可能无此方法（视为off不转换）
            mode_fn = getattr(load_config().llm, "get_system_prompt_as_user_mode", None)
            if (
                first.get("role") == "user"
                and isinstance(first.get("content"), str)
                and mode_fn is not None
                and mode_fn() != "off"
            ):
                return first.get("content", "")
        return ""

    def refresh_provider_vars(self, content: str | None = None) -> None:
        """按当前有效 provider 解析配置并更新临时变量（不发起请求）

        __init__ 只填入全局默认值，provider 专属临时变量
        （provider/compact_threshold/thinking_mode/thinking_type/provider_config）
        在 chat_stream 选中 provider 后才同步。事务恢复后首轮迭代的 compact
        检查发生在首次请求之前，需先调用本方法按当前有效 provider
        更新临时变量，与 chat_stream 连上 provider 后的更新保持同一套字段。

        Args:
            content: 事务content（可选）。传入时解析其中的@<provider>标记
                （favorites/locked/forbidden），使预热与 chat_stream 的 provider
                选择保持一致；否则纯按 priority 自动选择（预热结果会污染
                self.provider，导致 chat_stream 锁定语法@<provider>!失效）
        """
        favorites = None
        locked = False
        forbidden = None
        if content:
            fetch_result = self.config.fetch_providers(content)
            if fetch_result:
                favorites, locked, forbidden = fetch_result
        try:
            provider_data = self.config.get_provider(
                current=self.provider,
                favorites=favorites,
                locked=locked,
                forbidden=forbidden,
                wait_for_usable=False,  # 预热是信息型同步，不被额度恢复时刻挂住
            )
        except AllProvidersBlockedError as e:
            # 🔧 事务#2666：所有provider额度耗尽（硬阻塞，状态已持久化）——预热
            # 不发起请求也无需报错终止，保持当前provider待 chat_stream 等待恢复时刻
            logger.warning(f"[LLM Client] 预热provider：{e}")
            return
        if not provider_data:
            logger.warning("[LLM Client] 预热provider临时变量失败: 无可用provider")
            return
        provider = provider_data["provider"]
        if provider != self.provider:
            logger.info(
                f"[LLM Client] 预热provider临时变量: {self.provider or 'None'} → {provider} "
                f"(compact_threshold={provider_data['compact_threshold']})"
            )
        self.provider = provider
        self.compact_threshold = provider_data["compact_threshold"]
        self.thinking_mode = provider_data["thinking_mode"]
        self.thinking_type = provider_data.get("thinking_type")
        self.provider_config = provider_data  # 保存完整配置（含 price_* 字段）

    async def chat_stream(
        self,
        message_id: int | None = None,
        task_id: int | None = None,
        messages: list[dict] | None = None,
        message_manager=None,
        tools: list[dict] | None = None,
        thinking_mode: str | None = None,
        thinking_budget: int | None = None,
        retry: int | None = None,
        failed: bool | None = None,
        extra_forbidden: list[str] | None = None,
        stall_timeout_override: float | None = None,
    ) -> AsyncGenerator[StreamChunk]:
        """
        流式调用 LLM

        Args:
            messages: 消息列表（OpenAI 格式）
            tools: 工具定义列表（可选）
            model: 模型名称（可选，默认使用配置的模型）
            thinking_mode: 思考模式（可选：auto, enabled, disabled）
            thinking_budget: 思考预算，限制推理过程的最大Token数（可选）

        Yields:
            StreamChunk: 流式响应块
        """
        from peng.message.manager import MessageManager

        self.message_manager = message_manager if message_manager else MessageManager()
        self.task_manager = self.message_manager.get_task_manager()
        # 每次调用都获取最新配置（不缓存）
        # 不传provider参数时，get_provider会自动选择优先级最高的可用provider

        task: dict[str, Any] | None = None
        if self.config:
            task = self.task_manager.get_task(task_id=task_id)
            content = task.get("content")
            fetch_result = self.config.fetch_providers(content + self.get_system_prompt(messages))
            favorite_providers = fetch_result[0] if fetch_result else None
            provider_locked = fetch_result[1] if fetch_result else False
            forbidden_providers = fetch_result[2] if fetch_result else None
            # 🔧 事务#2695：合并事务级停滞熔断禁止列表（ToolEngine传入，
            # 该provider对本事务请求模式持续流中断时禁止选用）
            if extra_forbidden:
                forbidden_providers = list(
                    set(forbidden_providers or []) | set(extra_forbidden)
                )
            # 多模态检测：事务内容/未读info包含 @file=<path>/[附件] 多模态引用时
            # 优先使用支持vision的provider（显式@provider指定优先级更高）
            # 🔧 事务#2728：拆分双信号——
            #   prefer_vision        合并信号：驱动首切vision provider与开窗
            #   prefer_vision_parts  真待发送附件part信号：唯一能刷新vision
            #       回切窗口预算的判据（也是强制回切轮get_provider的prefer_vision值）
            #   原因：task.content中的@file=/[附件]文本引用**永久存在**，而附件
            #   发送成功后已被strip_sent_attachments清除（只发送一次机制）。
            #   旧实现把"文本引用仍在"误当作"本轮仍有附件"，每轮刷新窗口预算，
            #   导致vision切换后永不回切原provider（事务#1959机制失效）。
            prefer_vision = False
            prefer_vision_parts = False
            mm_source = content or ""
            if task:
                try:
                    info_raw = task.get("info") or "[]"
                    if info_raw:
                        info_list = json.loads(info_raw) if isinstance(info_raw, str) else info_raw
                        if isinstance(info_list, list):
                            unread = [
                                i.get("content", "")
                                for i in info_list
                                if isinstance(i, dict) and not i.get("read")
                            ]
                            if unread:
                                mm_source += "\n" + "\n".join(unread)
                except Exception as e:
                    logger.debug(f"[LLM Client] info解析失败(忽略): {e}")
            if mm_source:
                try:
                    from peng.llm.multimodal import extract_file_refs

                    prefer_vision = bool(extract_file_refs(mm_source))
                except Exception as e:
                    logger.debug(f"[LLM Client] 多模态引用检测失败(忽略): {e}")
            # 请求消息中已携带多模态附件part（read等工具结果附件，或上下文恢复的
            # 未发送附件）时必须使用vision provider，否则文本provider收到不支持的
            # 消息格式会报400并误触发该provider冷却
            # 🔧 事务#2728：附件part检测独立执行（旧实现挂在`if not prefer_vision`
            # 之后，文本引用命中时会漏检parts，导致窗口刷新判据失效）
            try:
                from peng.llm.multimodal import messages_have_attachment_parts

                if messages_have_attachment_parts(messages):
                    prefer_vision = True
                    prefer_vision_parts = True
                    logger.info(
                        "[LLM Client] 检测到请求携带多模态附件，优先选择vision provider"
                    )
            except Exception as e:
                logger.debug(f"[LLM Client] 附件part检测失败(忽略): {e}")
            # failed 参数优先级：显式传入 > retry推断
            # 对于429限流错误，调用方可传 failed=False 来保持同一provider
            should_mark_failed = failed if failed is not None else (retry and retry > 0)
            # 上下文能力校验（事务#1807）：估算当前请求输入token，禁止切换到
            # 装不下当前上下文的provider（有效compact_threshold不足者），防止
            # 事务#1805式"切换→400超限→重试→再切换"持续严重错误循环
            min_context_tokens = None
            try:
                est = estimate_messages_tokens(messages)
                if est > 0:
                    # 5%余量覆盖tools schema等未计入的请求开销
                    min_context_tokens = int(est * 1.05)
            except Exception as e:
                logger.debug(f"[LLM Client] 请求token估算失败(忽略，不限制provider选择): {e}")
            # 🔧 事务#1959：vision切换回退窗口——附件触发的vision provider切换
            # 最多服务 VISION_SWITCH_MAX_ROUNDS 个迭代，之后必须切回原provider
            # （get_provider"没有出错就不切换"原则会让current一直复用vision
            # provider，事务长期滞留flash等轻量模型）。本轮仍有**待发送附件part**
            # 时刷新预算（图片必须发给vision provider，不能为回切而丢附件）。
            # 🔧 事务#2728：刷新判据从合并prefer_vision改为仅prefer_vision_parts
            # ——task.content中的文本引用永久存在，若据此刷新预算则窗口永不
            # 到期（识别图片后永久滞留vision provider的根因）
            _vision_return_target = self._vision_window_advance(prefer_vision_parts)
            prev_provider = self.provider
            # failed标记语义作用于"当前实际provider"，强制回切仅在成功路径
            # 覆盖current（失败路径按优先级重选即可达到回切效果）
            _provider_current = self.provider
            if _vision_return_target and not should_mark_failed:
                _provider_current = _vision_return_target
            provider_data = self.config.get_provider(
                current=_provider_current,
                favorites=favorite_providers,
                failed=should_mark_failed,
                task_id=task_id,
                locked=provider_locked,
                forbidden=forbidden_providers,
                # 🔧 事务#2728：强制回切轮必须传parts信号（该轮必然无待发送
                # 附件，故为False）。若传合并prefer_vision，content中残留的
                # 旧文本引用会让get_provider判定"current不支持多模态→切回
                # vision provider"，回切被双重锁死
                prefer_vision=(
                    prefer_vision_parts if _vision_return_target else prefer_vision
                ),
                min_context_tokens=min_context_tokens,
                # 🔧 事务#3616：标记provider失败时把真实原因落盘（SSE停滞/连接错误…），
                # 供冷却提示文案显示——此前启发式冷却原因全丢，提示一律误称"额度"
                failure_reason=(self.error or "") if should_mark_failed else "",
            )
        else:
            provider_data = None
        if provider_data:
            provider = provider_data["provider"]
            try:
                if provider != self.provider:
                    old = "🎲"
                    new = "🎲"
                    if self.provider:
                        p = self.config.providers.get(self.provider)
                        if p:
                            old = p.icon
                    else:
                        self.provider = ""
                    p = self.config.providers.get(provider)
                    if p:
                        new = p.icon
                    from peng.task.output_manager import get_output_manager

                    content = ""
                    is_error_output = False
                    if self.provider and self.error:
                        # 有错误信息：显示"大模型报错"+ 错误详情
                        content = f"💠 {ANSI_COLORS['blue']} 大模型API报错 {ANSI_COLORS['bright_yellow']}{self.error} {ANSI_COLORS['blue']}，已切换： {ANSI_COLORS['reset']}{old} {self.provider} →- {new} {provider} \n"
                        is_error_output = True
                    elif self.provider:
                        # 无错误信息但 provider 发生变化（优先级自动调整/冷却到期等）：显示"切换大模型"
                        content = f"💠 {ANSI_COLORS['blue']} 切换大模型： {ANSI_COLORS['reset']}{old} {self.provider} →- {new} {provider} \n"
                    else:
                        content = f"💠 {ANSI_COLORS.get('blue')} 连接大模型： {ANSI_COLORS.get('reset')} {new} {provider} \n"
                    # 系统报错去重：重复的报错不输出（切换/连接信息不受影响）
                    if not is_error_output or self._should_report_error(content, task_id):
                        get_output_manager().write_output(
                            task_id=task_id, source="system", content=content
                        )
            except Exception as e:
                logger.error(
                    f"[LLM Client] 无法获取大模型provider图标。 {e}\n{traceback.format_exc()}"
                )

            self.provider = provider
            self.compact_threshold = provider_data["compact_threshold"]
            # 🔧 事务#1959：vision切换窗口开合维护
            self._vision_window_on_selected(prefer_vision, prev_provider, provider)
            self.thinking_mode = provider_data["thinking_mode"]
            self.thinking_type = provider_data.get("thinking_type")
            self.provider_config = provider_data  # 保存完整配置（含 price_* 字段）
        else:
            error_msg = "无法获取可用provider配置（所有provider可能都在冷却中或未启用）"
            logger.error(f"[LLM Client] {error_msg}:\nCall Stack:\n{traceback.format_exc()}")
            raise LLMError(error_msg, provider=self.provider or "unknown")
        current_api_key = provider_data["api_key"]
        current_base_url = provider_data["base_url"]
        current_model = provider_data["model"]
        current_small_model = provider_data["small_model"]
        current_thinking_mode = provider_data["thinking_mode"]
        current_temperature = provider_data["temperature"]
        current_max_tokens = provider_data["max_tokens"]
        current_frequency_penalty = provider_data.get("frequency_penalty", 0.0)
        current_presence_penalty = provider_data.get("presence_penalty", 0.0)

        # 🔧 修复: 立即更新事务的provider字段并广播（通过 update_task 统一处理，一次广播含 icon）
        if task_id and self.task_manager:
            try:
                from peng.task.database import TaskDatabase

                # 获取 provider 的 icon 信息（provider_data 在上方已获取，包含 icon 字段）
                provider_icon = provider_data.get("icon", "🤖") if provider_data else "🤖"
                # 通过 _broadcast_extra 将 icon 附带到广播中，避免二次广播竞态导致图标延迟
                TaskDatabase().update_task(
                    task_id,
                    provider=self.provider,
                    _broadcast_extra={"icon": provider_icon},
                )
                logger.debug(f"[LLM Client] 已立即更新事务#{task_id}的provider为: {self.provider}")
            except Exception as e:
                logger.warning(f"[LLM Client] 更新事务provider失败: {e}\n{traceback.format_exc()}")

        # 🔧 事务#2306：首token预算——"首个chunk到达前"的停滞容忍窗口按prefill
        # 估算动态放宽（公式单一可信源在prefill_tracker）。#2304死亡螺旋：长上下
        # 文冷缓存请求真实TTFT>30s（现场socket取证≈33s），固定timeout_read=30s
        # 把正常慢prefill误判为断流→重试→切换provider→缓存全量失效→更慢→
        # 必超时。首chunk之后维持timeout_read原语义（#2289不回退）。
        # tools计入估算（服务端真实prefill含工具schema，#2304实测工具定义~55KB）。
        # 🔧 事务#3616：ToolEngine在**同一请求**连续停滞时可放宽本次请求的停滞容忍
        # （现场取证：z-glm5.4在生成长tool_call参数期间不下发任何流式字节，固定30s
        # 必误判为断流；#3613同一请求原样重试63次、进程崩溃重启6次）。socket read
        # 与应用层stall两层超时必须同口径放宽（#2306教训），首token预算下限同步。
        _stall_timeout = resolve_stall_timeout(self.config.timeout_read, stall_timeout_override)
        if _stall_timeout > float(self.config.timeout_read):
            logger.info(
                f"[LLM Client] provider={self.provider} 本次请求停滞容忍"
                f"由 {self.config.timeout_read:.0f}s 放宽至 {_stall_timeout:.0f}s（事务#3616）"
            )
        _est_first_tokens = estimate_messages_tokens(messages)
        if tools:
            try:
                _est_first_tokens += len(json.dumps(tools, ensure_ascii=False)) * 2 // 7
            except (TypeError, ValueError):
                pass
        _first_token_allowance = first_token_allowance_seconds(
            _est_first_tokens, self.compact_threshold, floor_seconds=_stall_timeout
        )

        # HTTP 客户端
        # 流式请求需要更长的读取超时，因为 LLM 可能需要时间处理
        # 从配置中获取超时时间，支持细粒度控制
        # 🔧 事务#2306：read超时随首token预算同步放宽——否则socket层ReadTimeout
        # 会先于应用层窗口触发（#2304的07:16-07:20三次"ReadTimeout断流但content
        # 非空"正是31s read超时先炸），两层超时口径必须一致。
        timeout_config = httpx.Timeout(
            connect=self.config.timeout_connect,  # 连接超时
            read=call_read_timeout(_stall_timeout, _first_token_allowance),  # 读取超时（事务#2306/#3616同口径）
            write=self.config.timeout_write,  # 写入超时
            pool=self.config.timeout_pool,  # 连接池超时
        )
        # 🔧 事务#3493：provider级代理（provider.proxy 引用的命名代理/直接URL，
        # 由 get_provider 解析为最终URL，""=直连）。类型由URL scheme自动适配
        # （http/https/socks5/socks5h），httpx原生支持，socks5需socksio依赖。
        _provider_proxy = str(provider_data.get("proxy") or "").strip()
        if _provider_proxy:
            logger.info(
                f"[LLM] provider {self.provider} 经代理 "
                f"{provider_data.get('proxy_name') or ''}({_provider_proxy}) 发送请求（事务#3493）"
            )
        # 🔧 事务#2178：本次调用专属 client（旧版赋给 self._client，并发调用互相
        # 覆盖引用、生成器退出时无人关闭，每次 LLM 调用泄漏一个连接池）。
        # 局部化后由本生成器的 finally 显式关闭；self._client 保留给 close()。
        # 🔧 事务#2289：改为同步httpx.Client——SSE读行移入daemon线程（见下方
        # _sse_reader）。此前async读取与主事件循环绑定：主循环被同步操作
        # （DB psycopg2调用/大context序列化/rapidfuzz检测等）阻塞≥10秒时，
        # httpx停读→TCP接收窗口关闭→server写超时(Strata SO_SNDTIMEO=10s)
        # abort连接→ReadError断流（#2288实测65.76元，阻塞注入13.1秒100%复现）。
        _call_client = httpx.Client(
            timeout=timeout_config,
            headers={
                "Authorization": f"Bearer {current_api_key}",
                "Content-Type": "application/json",
            },
            proxy=_provider_proxy or None,  # 事务#3493：显式代理（scheme自动适配类型）
            trust_env=False,  # 禁用系统代理检测：代理只来自provider显式配置，不吃环境变量
        )

        # 获取日志配置
        llm_logs_config = getattr(llm_logger, "llm_logs_config", None) if llm_logger else None

        # 🔧 事务#2204：使用**跨进程**文件锁槽位信号量控制并发
        # （全局 max_concurrent + provider max_concurrent 组合；全有或全无获取）
        effective_model = current_model
        concurrency_specs = self._get_concurrency_specs(
            effective_model, current_small_model, self.provider
        )
        # 🔧 事务#2689：跨进程限流闸门排队（同账户共享RPM池）——旧实现每个事务
        # 各自0.5秒"抢流量"重试，被拒请求同样消耗账户配额窗口，多事务同时打满
        # 形成活锁自锁（实测#2665/#2678/#2683连续数百次429无进展，且该路径不写
        # 事务输出 ⇒ 风主看到"卡死无输出"）。排队放在并发槽位之前：等待期间
        # 不占用 max_concurrent 槽位。
        _rate_domain = rate_domain_key(provider_data)
        self._rate_domain = _rate_domain
        if _rate_domain:
            try:
                from peng.llm.rate_gate import get_rate_gate

                _gate_wait = await get_rate_gate().acquire(
                    _rate_domain,
                    task_id=task_id,
                    heartbeat_cb=lambda: self._slot_heartbeat(task_id),
                    notice_cb=lambda rem, reason: self._notify_rate_wait(task_id, rem, reason),
                    interrupt_cb=lambda: self._rate_interrupt(task_id),
                )
                if _gate_wait > 0:
                    logger.info(
                        f"[LLM Client] 事务#{task_id}限流排队{_gate_wait:.1f}s后发送请求"
                        f"(provider={self.provider}, domain={_rate_domain})"
                    )
            except Exception as _rg_err:
                logger.debug(f"[LLM Client] 限流闸门排队失败(忽略，不阻断请求): {_rg_err}")

        logger.debug(f"[LLM Client] 尝试获取并发槽位: {concurrency_specs}")
        # 槽位必须覆盖"请求发出 → SSE 流式读取结束"的完整窗口：chat_stream 的请求块
        # 位于函数体顶层缩进（见下方 try），无法包进 async with，因此用显式句柄并在
        # 末尾 finally 中**同步**释放（同步释放对 GeneratorExit 展开路径同样安全）。
        _slot_handle = await acquire_llm_slots_handle(
            concurrency_specs,
            task_id=task_id,
            heartbeat_cb=lambda: self._slot_heartbeat(task_id),
            notice_cb=lambda waited, desc: self._notify_slot_wait(task_id, waited, desc),
        )
        try:
            logger.debug("[LLM Client] 已获得并发槽位，准备发送请求")
            url = f"{current_base_url}/chat/completions"

            # 使用传入的 thinking_mode 或配置的值
            effective_thinking = thinking_mode or current_thinking_mode
            # 🔧 事务#4481 §2.3：小模型调用思考控制——无显式 @think 覆盖时按
            # llm.small_model_thinking 解析（auto=用 prompt 模板的 thinking 字段，
            # assistant_prompt/task_manager_prompt 已配 disabled）；无配置返回
            # None，行为与现状完全一致。档位经下方既有 effective_thinking 分支
            # 映射到 provider 参数（与 @think 同一套档位解析）。
            if thinking_mode is None:
                _sm_thinking = resolve_small_model_thinking(task, self.config)
                if _sm_thinking is not None:
                    effective_thinking = _sm_thinking

            # 获取 thinking_type 配置（强制指定 thinking 的处理方式）
            # 从 provider_data 获取最新配置（不缓存）
            current_thinking_type = None
            if provider_data:
                current_thinking_type = provider_data.get("thinking_type")

            logger.debug(
                f"[LLM Client] thinking配置: thinking_mode参数={thinking_mode}, "
                f"provider_thinking_mode={current_thinking_mode}, "
                f"effective_thinking={effective_thinking}, "
                f"thinking_type={current_thinking_type}"
            )

            # 🔧 事务#1819：附件降级闭环 —— 选定的provider不支持多模态时，
            # 把消息中的附件part降级为文本提示再发送。防止附件发给不支持
            # vision的provider导致HTTP 400（content.type参数非法）并误冷却
            # 该provider（事务#1818死循环诱因之一）。vision值已经loader
            # 运行期禁用检查（禁用时为"disabled"）。
            _vision_cfg = str(provider_data.get("vision", "disabled")).lower()
            _provider_vision_ok = _vision_cfg in ("true", "yes", "on", "enabled", "only")
            if not _provider_vision_ok:
                try:
                    from peng.llm.multimodal import (
                        demote_messages_attachments,
                        messages_have_attachment_parts,
                    )

                    if messages_have_attachment_parts(messages):
                        logger.warning(
                            f"[LLM Client] provider {self.provider} 不支持多模态，"
                            f"已将请求中的附件降级为文本提示"
                        )
                        messages = demote_messages_attachments(messages)
                except Exception as e:
                    logger.debug(f"[LLM Client] 附件降级检查失败(忽略): {e}")

            # 🔧 事务#1959：空附件净化最后防线——请求携带附件part时校验
            # payload非空（data URL base64段非空且解码非0字节）。空payload附件
            # （0字节文件透传/历史中毒上下文/旧版本入库坏附件）发给provider
            # 必然400（GLM: file必须传入file_id/file_url/file_data至少之一），
            # 且换provider无法自愈，曾致事务#1955无限重试只能人工回滚。
            try:
                from peng.llm.multimodal import (
                    messages_have_attachment_parts,
                    sanitize_messages_attachments,
                )

                if messages_have_attachment_parts(messages):
                    messages, _invalid_removed = sanitize_messages_attachments(messages)
                    if _invalid_removed:
                        logger.warning(
                            f"[LLM Client] 已移除{_invalid_removed}个空数据附件part"
                            f"(0字节/无效payload)，防止API 400"
                        )
            except Exception as e:
                logger.debug(f"[LLM Client] 空附件净化检查失败(忽略): {e}")

            # 🔧 事务#4481 §5.8-1：显式缓存标记（llm.cache_control 默认 enabled=false，
            # 对现有行为零影响；provider 需配 cache_type 且类型在 providers 列表内）
            _cache_cfg = getattr(self.config, "cache_control", None) if self.config else None
            _cache_applied = False
            _cache_provider_type = ""
            _cache_marker_field = "cache_control"
            if _cache_cfg and _cache_cfg.get("enabled") and provider_data:
                _cache_provider_type = str(provider_data.get("cache_type") or "")
                if _cache_provider_type and _cache_provider_type not in _cache_control_blocked:
                    _marked = apply_cache_control(
                        messages or [],
                        _cache_provider_type,
                        _cache_cfg,
                        system_prompt_as_user=bool(
                            getattr(self.config, "system_prompt_as_user", False)
                        ),
                    )
                    if _marked is not messages:
                        messages = _marked
                        _cache_applied = True
                        _cache_marker_field = _CACHE_MARKER_FIELDS.get(
                            _cache_provider_type, "cache_control"
                        )
                        logger.debug(
                            f"[LLM Client] Applied cache markers for "
                            f"{_cache_provider_type} provider (last 2 + system/first-user marked)"
                        )

            payload: dict[str, Any] = {
                "model": effective_model,
                "messages": messages,
                "temperature": current_temperature,
                "max_tokens": current_max_tokens,
                "stream": True,
                "stream_options": {
                    "include_usage": True
                },  # 请求API在streaming末尾返回真实token用量
            }

            # 添加重复惩罚参数（防止模型输出重复/死循环内容）
            # 部分模型后端可能不支持这些参数，值为0时不传递以避免不必要的报错
            if current_frequency_penalty and current_frequency_penalty != 0.0:
                payload["frequency_penalty"] = current_frequency_penalty
            if current_presence_penalty and current_presence_penalty != 0.0:
                payload["presence_penalty"] = current_presence_penalty

            # 添加思考模式参数
            # 使用配置文件中的 thinking_type 字段决定参数格式：
            # - thinking_type = "thinking": 使用 thinking: {"type": "enabled"|"disabled"}
            #   并支持 reasoning_effort 推理强度档位
            #   （low/medium/high/xhigh/max，GLM 风格支持 low/high/max，
            #    Qwen3/vLLM 风格如 s-qwen3.8 支持 xhigh/medium/low）
            # - thinking_type = "chat_template_kwargs": 使用 chat_template_kwargs: {"enable_thinking": true|false}
            # - thinking_type = "glm": 使用 thinking 参数（兼容旧配置）
            # - thinking_type = "qwen": 使用 chat_template_kwargs 参数（兼容旧配置）
            # 注意：阿里云API不支持 chat_template_kwargs 参数，应配置为 "thinking" 或 "glm"
            #
            # thinking_mode 支持思考级别：
            # - auto: 不带参数，模型自己决定（过度思考由 tool_engine 干预）
            # - disabled: 禁用思考；若模型不支持禁用（reasoning_disabled_fallback 配置），
            #   降级为 enabled + 该档位推理强度（如 GLM-5.3 只支持 low/high/max 档位）
            # - enabled: 开启思考（标准档，显式配置 reasoning_effort 时应用该档位）
            # - low/medium/high/xhigh/max: 开启思考并设置对应推理强度档位（从轻到重）
            current_reasoning_effort = (
                provider_data.get("reasoning_effort") if provider_data else None
            )
            current_disabled_fallback = (
                provider_data.get("reasoning_disabled_fallback") if provider_data else None
            )
            use_template_kwargs = current_thinking_type in ("chat_template_kwargs", "qwen")
            # 推理强度档位（从轻到重）: low < medium < high < xhigh < max
            # GLM 风格支持 low/high/max；Qwen3.8/vLLM/SGLang 风格支持 xhigh/medium/low
            _EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

            def _apply_effort_via_ctk(payload: dict[str, Any], effort: str) -> None:
                """推理强度档位经 chat_template_kwargs.reasoning_effort 传递。

                事务#1610根因：SGLang/vLLM 后端顶层 reasoning_effort 是
                Literal["none","low","medium","high","max"]（不含 xhigh），直接传
                xhigh 报 HTTP 400；传 max 又被 Qwen3.8 模板拒绝（仅支持
                xhigh/medium/low）。而 serving_chat.py 会把
                chat_template_kwargs.reasoning_effort pop 后直接赋给 request
                （绕过 Literal 校验）再注入模板，xhigh 等档位可正常生效
                （已 curl 实测验证）。
                """
                ctk = payload.setdefault("chat_template_kwargs", {})
                ctk["reasoning_effort"] = effort

            if effective_thinking == "enabled":
                if use_template_kwargs:
                    # 使用 chat_template_kwargs.enable_thinking 参数
                    payload["chat_template_kwargs"] = {"enable_thinking": True}
                    # enabled 模式的推理强度：显式配置 reasoning_effort 时应用
                    if current_reasoning_effort:
                        _apply_effort_via_ctk(payload, current_reasoning_effort)
                else:
                    # 使用 thinking 参数（默认、glm、thinking等）
                    payload["thinking"] = {"type": "enabled"}
                    # enabled 模式的推理强度：显式配置 reasoning_effort 时应用
                    # （"high" 级别映射为配置的 effort，如未配置则用默认档位）
                    if current_reasoning_effort:
                        payload["reasoning_effort"] = current_reasoning_effort
            elif effective_thinking in _EFFORT_LEVELS:
                # 推理档位模式（low/medium/high/xhigh/max）：开启思考并设置对应推理强度
                if use_template_kwargs:
                    # chat_template_kwargs 风格：档位经 ctk.reasoning_effort 传递
                    # （Qwen3.8 等模型 xhigh 档位只有该通路可表达，见上方注释）
                    payload["chat_template_kwargs"] = {"enable_thinking": True}
                    _apply_effort_via_ctk(payload, effective_thinking)
                else:
                    payload["thinking"] = {"type": "enabled"}
                    payload["reasoning_effort"] = effective_thinking
            elif effective_thinking == "disabled":
                if current_disabled_fallback:
                    # 模型不支持真正禁用思考（如 GLM-5.3）：
                    # 降级为最低/配置档位的思考强度，实现"最接近禁用"的效果
                    if use_template_kwargs:
                        payload["chat_template_kwargs"] = {"enable_thinking": True}
                        _apply_effort_via_ctk(payload, current_disabled_fallback)
                    else:
                        payload["thinking"] = {"type": "enabled"}
                        payload["reasoning_effort"] = current_disabled_fallback
                    logger.info(
                        f"[LLM Client] 模型不支持禁用思考，已降级为 "
                        f"enabled + reasoning_effort={current_disabled_fallback}"
                    )
                elif use_template_kwargs:
                    # 使用 chat_template_kwargs.enable_thinking 参数
                    payload["chat_template_kwargs"] = {"enable_thinking": False}
                else:
                    # 使用 thinking 参数（默认、glm、thinking等）
                    payload["thinking"] = {"type": "disabled"}
            elif effective_thinking == "auto":
                # auto 模式不设置 thinking 参数，让模型自己决定；
                # 但显式配置 reasoning_effort 时仍发送（作为该 provider 的默认推理深度，
                # 与 thinking_budget 在 auto 模式下仍生效的行为保持一致），
                # 仅 thinking 风格支持档位（chat_template_kwargs 风格走 ctk.reasoning_effort）
                if current_reasoning_effort:
                    if use_template_kwargs:
                        _apply_effort_via_ctk(payload, current_reasoning_effort)
                    else:
                        payload["thinking"] = {"type": "enabled"}
                        payload["reasoning_effort"] = current_reasoning_effort

            # 🔧 事务#2185：chat_template_kwargs 风格（Qwen3.8 系列）preserve_thinking=true
            # 时显式注入模板变量，确保后端渲染行为与 peng 配置语义一致。
            # 官方依据（Qwen3.8 chat_template.jinja L116）：
            #   {%- if preserve_thinking is undefined or preserve_thinking is true
            #        or loop.index0 > ns.last_query_index %}
            #       渲染 '<think>\n' + message.reasoning_content + '\n</think>'（保留）
            #   {%- else %} 剥离历史轮 thinking（仅保留当前工具循环轮）
            # 思考内容的唯一正确通道是 assistant 消息的 reasoning_content 字段
            # （模板 L112 只读 message.reasoning_content，不解析 content 内嵌 <think> 标签，
            # tool_engine.to_api_format 的序列化格式已正确）。
            # 不显式注入时依赖后端默认值：llama.cpp --reasoning-preserve 默认 enabled
            # （caps.cpp caps_apply_preserve_reasoning 注入 preserve_thinking 模板变量），
            # 但服务器若以 --no-reasoning-preserve 启动则历史思考被剥离，与配置背离；
            # SGLang 则完全依赖请求显式传参。故两种别名都注入：
            #   preserve_thinking=true  → Qwen3.8/vLLM/SGLang 模板直读（SGLang 将
            #                              chat_template_kwargs 全部键作为模板变量注入）
            #   preserve_reasoning=true → llama.cpp caps 机制（chat.cpp 触发
            #                              caps_apply_preserve_reasoning 同步设置
            #                              preserve_thinking/clear_thinking 等四个变量）
            if use_template_kwargs and provider_data and provider_data.get("preserve_thinking"):
                ctk = payload.setdefault("chat_template_kwargs", {})
                ctk["preserve_thinking"] = True
                ctk["preserve_reasoning"] = True
                logger.debug(
                    "[LLM Client] preserve_thinking=true: 已注入 chat_template_kwargs "
                    "{preserve_thinking: true, preserve_reasoning: true}（确保后端保留历史思考渲染）"
                )

            # 应用 provider 级别采样参数覆盖（按模型作者要求）
            # 部分模型（如 Qwen3）在不同 thinking 模式下需要不同的 temperature/top_p
            # 配置示例: {"thinking_on": {"temperature": 0.6, "top_p": 0.95}, "thinking_off": {"temperature": 0.001, "top_p": 1.0}}
            provider_sampling = provider_data.get("sampling_params") if provider_data else None
            if provider_sampling:
                # enabled/auto 模式下模型可能进行思考推理，使用 thinking_on 参数（更安全的采样）
                # disabled 模式下模型不做推理，使用 thinking_off 参数（低温精确）
                mode_key = "thinking_off" if effective_thinking == "disabled" else "thinking_on"
                mode_params = provider_sampling.get(mode_key)
                if mode_params:
                    if "temperature" in mode_params:
                        payload["temperature"] = mode_params["temperature"]
                    if "top_p" in mode_params:
                        payload["top_p"] = mode_params["top_p"]
                    logger.debug(
                        f"[LLM Client] 应用provider采样参数覆盖: mode={mode_key}, params={mode_params}"
                    )

            # 添加思考预算参数（限制推理过程的最大Token数）
            # 支持Qwen3（思考模式）、GLM与Kimi模型
            # 使用全局配置的thinking_budget作为唯一来源（与WebUI同步）
            effective_thinking_budget = getattr(self.config, "thinking_budget", 0)
            if effective_thinking_budget is not None and effective_thinking_budget > 0:
                # 互斥保护：Qwen3.8 等模型不支持 reasoning_effort 与 thinking_budget 同时设置
                # （同时传入会报错，见千问AI平台文档"控制推理深度"）；
                # 已设置 reasoning_effort 档位（顶层或 chat_template_kwargs 内）时跳过
                # thinking_budget，以档位方式控制推理深度
                if "reasoning_effort" in payload or (
                    "reasoning_effort" in (payload.get("chat_template_kwargs") or {})
                ):
                    logger.debug(
                        "[LLM Client] reasoning_effort 已设置，跳过 thinking_budget "
                        "（两者互斥，档位方式控制推理深度）"
                    )
                else:
                    payload["thinking_budget"] = effective_thinking_budget

            # 记录 thinking 相关的 payload 参数
            thinking_payload = {
                k: v
                for k, v in payload.items()
                if "think" in k.lower() or "effort" in k.lower() or "chat_template" in k.lower()
            }
            if thinking_payload:
                logger.debug(f"[LLM Client] thinking相关payload参数: {thinking_payload}")
            else:
                logger.debug(f"[LLM Client] 无thinking相关payload参数（auto模式或无参数）")

            if tools:
                payload["tools"] = tools

            # 🔧 事务#2204：原实现此处另起一个 try 块（缩进8），导致请求块落在并发
            # 槽位的 async with 之外——槽位在 payload 构建后、请求发出前就被释放，
            # 并发限制形同虚设（连进程内限制也失效）。现已合并到上面的 try 中，
            # 使槽位窗口覆盖"请求发出 → SSE 流式读取结束"全过程。
            # 同步更新 HTTP 客户端的 headers（立即生效）
            _call_client.headers["Authorization"] = f"Bearer {current_api_key}"
            logger.debug(f"[LLM Client] 发送POST请求: {url}")
            logger.debug(f"[LLM Client] payload keys: {list(payload.keys())}")
            # 🔧 事务#1864：prefill阶段追踪——请求发出前启动。本地大模型
            # （如s-qwen3.8）长上下文prefill期间SSE流无任何chunk返回，
            # chunk驱动的心跳会停更导致超时误杀。追踪线程定期更新心跳+
            # 写prefill状态文件（webui/CLI显示百分比），首个SSE行到达即停止。
            _prefill_est_tokens = 0
            try:
                _prefill_est_tokens = int(estimate_messages_tokens(messages))
            except Exception:
                pass
            try:
                from peng.llm.prefill_tracker import get_prefill_tracker

                get_prefill_tracker().start_request(
                    task_id=task_id,
                    est_tokens=_prefill_est_tokens,
                    provider=self.provider,
                    compact_threshold=self.compact_threshold,
                )
            except Exception as _pf_err:
                logger.debug(f"[LLM Client] prefill追踪启动失败(忽略): {_pf_err}")
            # 🔧 事务#2289：SSE读取线程化——主事件循环阻塞≥10秒时（同步DB调用/
            # 大context的json序列化/rapidfuzz重复检测等），async读取停摆→TCP
            # 接收窗口关闭→server的写超时(Strata SO_SNDTIMEO=10s)触发abort连接
            # →ReadError断流（事务#2288实测65.76元；注入12秒事件循环阻塞13.1
            # 秒100%复现）。读行移入daemon线程：主循环阻塞期间socket仍被持续
            # 排空，连接不再被server掐断；async侧改为queue轮询消费（50ms间隔，
            # stall/异常语义不变）。队列无界：极端长流(数万行×~100B=数MB)可
            # 接受，换取读线程永不阻塞在put（消费者退出后线程能正常走到异常/
            # 结束路径退出，不泄漏）。
            _line_q: queue.Queue = queue.Queue()
            _stream_end = object()  # 流正常结束哨兵
            _sse_state: dict = {"cm": None}  # 读线程回填的response上下文管理器

            def _sse_reader() -> None:
                """daemon线程：同步发送请求+流式读行入队（不依赖主事件循环）

                状态码错误构造HTTPStatusError（含响应体），其他异常原样入队
                （保留异常类型，供tool_engine按TransportError子类分类处理）。
                """
                try:
                    resp_cm = _call_client.stream("POST", url, json=payload)
                    resp = resp_cm.__enter__()
                    _sse_state["cm"] = resp_cm
                    if resp.status_code >= 300:
                        body = b""
                        try:
                            body = resp.read()
                        except Exception:
                            pass
                        error_text = body.decode("utf-8", errors="ignore")[:1000] if body else ""
                        # 🔧 事务#4481 §5.8-1：4xx 且响应体点名缓存标记字段 →
                        # 去标记重发一次，并按 provider 类型记忆（进程内，
                        # 参照 alma cacheControlFallback）
                        if (
                            _cache_applied
                            and 400 <= resp.status_code < 500
                            and (
                                _cache_marker_field in error_text
                                or "cache_control" in error_text
                                or "cachePoint" in error_text
                            )
                        ):
                            _cache_control_blocked.add(_cache_provider_type)
                            logger.warning(
                                f"[LLM Client] provider={self.provider} 拒绝缓存标记"
                                f"(HTTP {resp.status_code})，去标记重发一次并记忆该类型"
                            )
                            try:
                                _sse_state["cm"].__exit__(None, None, None)
                            except Exception:
                                pass
                            payload["messages"] = strip_cache_control(
                                payload["messages"], _cache_provider_type
                            )
                            resp_cm = _call_client.stream("POST", url, json=payload)
                            resp = resp_cm.__enter__()
                            _sse_state["cm"] = resp_cm
                            if resp.status_code < 300:
                                body = b""
                                error_text = ""
                            else:
                                try:
                                    body = resp.read()
                                except Exception:
                                    pass
                                error_text = (
                                    body.decode("utf-8", errors="ignore")[:1000] if body else ""
                                )
                        if resp.status_code >= 300:
                            logger.warning(
                                f"[LLM Client] API返回HTTP {resp.status_code}, "
                                f"provider={self.provider}, model={effective_model}, "
                                f"响应体: {error_text[:500] if error_text else '(空)'}"
                            )
                            _line_q.put(
                                httpx.HTTPStatusError(
                                    error_text
                                    or f"HTTP {resp.status_code} (响应体为空)",
                                    request=resp.request,
                                    response=resp,
                                )
                            )
                            return
                    # 🔧 事务#2689：响应头已到达且状态<300 ⇒ 服务端接受了本次请求
                    # （429在响应头阶段抛出），据此清零限流退避状态恢复全速。
                    # 只在真正被接受时清零，避免"重试也被拒"时误恢复全速抢流量。
                    if _rate_domain:
                        try:
                            from peng.llm.rate_gate import get_rate_gate

                            get_rate_gate().record_success(_rate_domain)
                        except Exception as _rg_err:
                            logger.debug(f"[LLM Client] 限流状态清零失败(忽略): {_rg_err}")
                    # 🔧 事务#2667：响应头已到达（连接真实建立、服务存活），
                    # 解除prefill提示门控。此前连接阶段不显示"prefill中"——
                    # 本地provider关闭时ConnectTimeout等满timeout_connect（30s）
                    # 恰达提示阈值，每轮重试刷一条假进度掩盖"服务已死"的真相。
                    try:
                        from peng.llm.prefill_tracker import get_prefill_tracker

                        get_prefill_tracker().mark_connected(task_id)
                    except Exception:
                        pass
                    for line in resp.iter_lines():
                        _line_q.put(line)
                    _line_q.put(_stream_end)
                except BaseException as e:  # noqa: BLE001 - 原样透传给async侧
                    _line_q.put(e)

            _reader_thread = threading.Thread(
                target=_sse_reader, daemon=True, name=f"sse-reader-{self.provider}"
            )
            _reader_thread.start()
            try:
                current_content = ""
                current_thinking = ""  # 累积 thinking 内容
                current_tool_calls: dict[int, dict[str, Any]] = {}

                # Thinking 标签缓冲（处理跨 chunk 的标签）
                thinking_buffer = ""
                in_thinking = False
                sse_error_pending = False  # SSE error 事件待处理标记

                line_count = 0
                stall_timeout = _stall_timeout  # 事务#3616：含ToolEngine按请求放宽的override

                def _effective_stall_timeout() -> float:
                    """🔧 事务#2306：首个chunk前用动态首token预算，之后维持原阈值"""
                    return effective_stall_timeout(line_count, stall_timeout, _first_token_allowance)

                logger.debug(
                    f"[LLM Client] 开始读取SSE流, stall_timeout={stall_timeout}s, "
                    f"first_token_allowance={_first_token_allowance:.0f}s "
                    f"(est_tokens={_est_first_tokens})"
                )

                # 🔧 记录请求开始时间（用于计算真实响应时间）
                request_start_time = time.time()
                # 🔧 事务#3162：首token到达时刻——用于计算decode时长（首token→结束），
                # 使吞吐率校准速率=真实生成速率，避免长上下文prefill污染钳制上限
                _first_token_time = None
                try:
                    from peng.llm.throughput_tracker import get_throughput_tracker

                    get_throughput_tracker().start_request(self.provider)
                except Exception:
                    pass

                # 🔧 事务#2289：queue轮询消费读线程的行（替代asyncio.wait_for包装
                # aiter_lines）。stall计时只统计"队列真空无数据"的时段——主循环
                # 阻塞恢复后队列若有积压数据立即消费，不会误报stall（读线程持续
                # 排空socket，server侧连接健康）。50ms轮询间隔：SSE行吞吐~130行/s，
                # 批量取行摊薄开销，延迟可忽略。
                _stall_deadline = time.monotonic() + _effective_stall_timeout()
                # 🔧 事务#2081：取消/暂停检测节流基准（每500ms查一次DB，见下方empty分支）
                _cancel_check_at = time.monotonic()
                while True:
                    if _line_q.empty():
                        if time.monotonic() >= _stall_deadline:
                            # SSE流停滞：连接已建立但长时间没有新数据
                            # 🔧 事务#2277：抛出异常后由tool_engine决定重试策略——
                            # 默认同provider重新请求，仅3分钟窗口内停滞累计占比
                            # 过半（>=90s）才切换provider
                            # 🔧 事务#2306：首个chunk前按动态预算判定，避免误杀
                            # 正常的长上下文冷prefill（#2304死亡螺旋触发点）
                            _fired_timeout = _effective_stall_timeout()
                            logger.warning(
                                f"[LLM Client] SSE流停滞超过{_fired_timeout:.1f}秒, "
                                f"provider={self.provider}, 抛出StreamStallError重新请求"
                            )
                            raise StreamStallError(
                                timeout=_fired_timeout,
                                provider=self.provider,
                            )
                        # 🔧 事务#2081：首token前（长prefill）0 chunk，tool_engine的
                        # chunk循环内中断检测点永不执行，取消/暂停的事务连接保持打开，
                        # 服务端为已取消请求prefill整个上下文（实测102秒僵尸prefill，
                        # 风主#11675）。每500ms节流查事务状态，终态/暂停→抛
                        # TaskCancelledError（不重试语义），finally链关闭连接，服务端
                        # watcher检测EOF后STOP→prefill在chunk边界(~2s)中止，端到端<4秒。
                        # 查询失败静默跳过（不阻断正常流）。
                        if task_id is not None and time.monotonic() >= _cancel_check_at:
                            _cancel_check_at = time.monotonic() + 0.5
                            try:
                                _t = self.task_manager.db.get_task(task_id)
                                if _t and _t.get("status") in (
                                    "cancelled",
                                    "paused",
                                    "interrupted",
                                    "failed",
                                    "completed",
                                ):
                                    raise TaskCancelledError(
                                        f"事务#{task_id}已{_t.get('status')}，"
                                        f"中止等待中的LLM流（连接关闭，服务端prefill随之停止）"
                                    )
                            except TaskCancelledError:
                                raise
                            except Exception:
                                pass
                        await asyncio.sleep(0.05)
                        continue
                    item = _line_q.get_nowait()
                    if item is _stream_end:
                        # 流正常结束
                        break
                    if isinstance(item, BaseException):
                        # 读线程透传的异常（HTTPStatusError/TransportError等），
                        # 原样抛出保留类型（tool_engine按类型分类处理重试策略）
                        raise item
                    line = item
                    # 🔧 事务#2306：先计数再重置——首个chunk到达后，停滞判定立即
                    # 回归timeout_read原阈值（首token预算只宽限"首个chunk前"窗口）
                    line_count += 1
                    _stall_deadline = time.monotonic() + _effective_stall_timeout()
                    if line_count == 1:
                        # 🔧 事务#3162：记录首token时刻（decode时长起点，与prefill结束语义一致）
                        _first_token_time = time.time()
                        # 🔧 事务#1864：SSE流首个数据行到达，prefill阶段结束，
                        # 停止prefill追踪（心跳恢复正常chunk驱动语义）
                        try:
                            from peng.llm.prefill_tracker import get_prefill_tracker

                            get_prefill_tracker().finish_request(task_id)
                        except Exception:
                            pass
                        logger.debug(f"[LLM Client] 第一行: {line[:200]}")
                    if line_count <= 3 or line_count % 100 == 0:
                        logger.debug(f"[LLM Client] 第{line_count}行: {line[:200]}")
                    if not line:
                        continue

                    # 处理 SSE error 事件（如 LM Studio 返回的 event: error）
                    # 格式：event: error\ndata: {"error":{"message":"..."}}
                    if line.startswith("event:"):
                        event_type = line[6:].strip()
                        if event_type == "error":
                            # 下一行应该包含 error data，但我们先标记
                            sse_error_pending = True
                            logger.warning(
                                f"[LLM Client] 收到SSE error事件, provider={self.provider}"
                            )
                        continue

                    if not line.startswith("data: "):
                        continue

                    data = line[6:]  # 移除 "data: " 前缀

                    # 检查是否是 SSE error 的 data 行
                    if sse_error_pending or (data.startswith("{") and '"error"' in data[:50]):
                        try:
                            error_data = json.loads(data)
                            if "error" in error_data:
                                error_msg = error_data["error"]
                                if isinstance(error_msg, dict):
                                    error_msg = error_msg.get("message", str(error_msg))
                                logger.error(
                                    f"[LLM Client] SSE流错误, provider={self.provider}: {error_msg}"
                                )
                                raise LLMError(f"SSE error from {self.provider}: {error_msg}")
                        except json.JSONDecodeError:
                            pass
                        sse_error_pending = False
                        continue
                    if data == "[DONE]":
                        # 处理缓冲区中残留的内容（未闭合的 thinking 标签）
                        if thinking_buffer:
                            if in_thinking:
                                # 🔧 事务#3098：缓冲区里就是未闭合的思考文本（不含标签），
                                # 直接作为 thinking 输出。旧实现误判 buffer 会以开始标签
                                # 开头（且该标签常量本身是损坏的 "༌"），残留思考被整段丢弃。
                                if thinking_buffer.strip():
                                    yield StreamChunk(thinking=thinking_buffer)
                            else:
                                # 非思考态残留（正常流程不会出现）：按普通内容输出，避免丢字
                                yield StreamChunk(content=thinking_buffer)
                        logger.debug(f"[LLM Client] SSE流结束，共读取{line_count}行")
                        break

                    try:
                        chunk_data = json.loads(data)
                    except json.JSONDecodeError as e:
                        logger.debug(f"[LLM Client] JSON解析失败: {data[:100]}, error={e}")
                        continue

                    choices = chunk_data.get("choices", [])
                    if not choices:
                        # stream_options.include_usage=true 时，[DONE]前会发一个 choices=[] 但带 usage 的 chunk
                        usage_data = chunk_data.get("usage")
                        if usage_data:
                            logger.info(
                                f"[LLM Response] streaming usage chunk: "
                                f"prompt_tokens={usage_data.get('prompt_tokens')}, "
                                f"completion_tokens={usage_data.get('completion_tokens')}, "
                                f"total_tokens={usage_data.get('total_tokens')}"
                            )
                            # 修复: yield usage chunk, 让 tool_engine 能接收到真实token用量
                            # sglang/vLLM等后端在 finish_reason chunk 中不包含 usage
                            # 而是在单独的 choices=[] chunk 中返回
                            yield StreamChunk(usage=usage_data)
                        continue

                    delta = choices[0].get("delta", {})
                    finish_reason = choices[0].get("finish_reason")

                    # 处理文本内容
                    content = delta.get("content", "")
                    if content:
                        current_content += content
                        # 记录吞吐率（用于前端动画帧率调节）
                        try:
                            from peng.llm.throughput_tracker import get_throughput_tracker

                            get_throughput_tracker().record(self.provider, len(content))
                        except Exception as _tp_err:
                            logger.debug(f"[ThroughputTracker] record失败: {_tp_err}")
                        try:
                            # 根据 thinking_type 决定如何处理 thinking
                            if current_thinking_type == "glm":
                                # 强制使用 GLM 方式：不解析 标签
                                # content 全部作为普通内容返回
                                yield StreamChunk(content=content)
                            elif current_thinking_type == "qwen":
                                # 强制使用 Qwen 方式：解析 标签
                                thinking_parts, content_parts = self._parse_thinking_tags_streaming(
                                    content, thinking_buffer, in_thinking
                                )
                                thinking_buffer = thinking_parts.get("buffer", "")
                                in_thinking = thinking_parts.get("in_thinking", False)

                                # 如果有思考内容且非空，单独返回
                                thinking_content = thinking_parts.get("content", "")
                                if thinking_content and thinking_content.strip():
                                    current_thinking += thinking_content  # 累积 thinking
                                    yield StreamChunk(thinking=thinking_content)

                                # 返回普通内容
                                if content_parts:
                                    yield StreamChunk(content="".join(content_parts))
                            else:
                                # 自动检测：两种方式都尝试
                                # 先解析 标签（Qwen 方式）
                                thinking_parts, content_parts = self._parse_thinking_tags_streaming(
                                    content, thinking_buffer, in_thinking
                                )
                                thinking_buffer = thinking_parts.get("buffer", "")
                                in_thinking = thinking_parts.get("in_thinking", False)

                                # 如果有思考内容且非空，单独返回
                                thinking_content = thinking_parts.get("content", "")
                                if thinking_content and thinking_content.strip():
                                    current_thinking += thinking_content  # 累积 thinking
                                    yield StreamChunk(thinking=thinking_content)

                                # 返回普通内容
                                if content_parts:
                                    yield StreamChunk(content="".join(content_parts))
                        except GeneratorExit:
                            # 🔧 事务#2178：本次调用专属client由外层finally统一关闭
                            return

                    try:
                        # 处理思考/推理内容（GLM-5 等模型支持）
                        if current_thinking_type != "qwen":
                            # 检查思考/推理字段（不同后端字段名不同）：
                            # - OpenAI/阿里云: reasoning_content
                            # - vLLM: reasoning
                            # - GLM: thinking
                            thinking = (
                                delta.get("reasoning_content", "")
                                or delta.get("reasoning", "")
                                or delta.get("thinking", "")
                            )
                            if thinking:
                                current_thinking += thinking  # 累积 thinking
                                # 记录 thinking token 的吞吐率
                                try:
                                    from peng.llm.throughput_tracker import get_throughput_tracker

                                    get_throughput_tracker().record(self.provider, len(thinking))
                                except Exception:
                                    pass
                                yield StreamChunk(thinking=thinking)
                    except GeneratorExit:
                        # 🔧 事务#2178：本次调用专属client由外层finally统一关闭
                        return

                    # 处理工具调用（流式累加）
                    tool_calls_delta = delta.get("tool_calls", [])
                    if tool_calls_delta:
                        for tc in tool_calls_delta:
                            index = tc.get("index", 0)
                            if index not in current_tool_calls:
                                current_tool_calls[index] = {
                                    "id": tc.get("id", ""),
                                    "type": tc.get("type", "function"),
                                    "function": {"name": "", "arguments": ""},
                                }

                            # 记录 tool_call 各部分的吞吐率
                            tc_len = 0
                            if tc.get("id"):
                                current_tool_calls[index]["id"] = tc["id"]
                                tc_len += len(tc["id"])

                            func = tc.get("function", {})
                            if func.get("name"):
                                current_tool_calls[index]["function"]["name"] = func["name"]
                                tc_len += len(func["name"])
                            if func.get("arguments"):
                                arg_str = func["arguments"]
                                current_tool_calls[index]["function"]["arguments"] += arg_str
                                tc_len += len(arg_str)
                                # 🔧 事务#3617：参数增量实时yield给引擎——模型在工具参数内
                                # 退化复读（#3612 purpose复读175KB/122秒）此前只在finish时整包
                                # 到达，引擎的输出有效性检查器看不到参数流，无法中途熔断
                                yield StreamChunk(tool_args=arg_str)
                            if tc_len > 0:
                                try:
                                    from peng.llm.throughput_tracker import get_throughput_tracker

                                    get_throughput_tracker().record(self.provider, tc_len)
                                except Exception:
                                    pass

                    # 处理结束
                    if finish_reason:
                        # 提取API返回的真实token用量
                        current_usage = chunk_data.get("usage")
                        # 🔧 事务#4481 §5.8-2：缓存命中率可观测——每轮记录 cached/prompt，
                        # 连续骤降时 logger.warning [CacheMiss]（仅日志，不注入上下文）
                        try:
                            check_cache_miss(task_id, current_usage)
                        except Exception as _cm_err:
                            logger.debug(f"[CacheMiss] 缓存命中率检测失败(忽略): {_cm_err}")

                        # 记录响应统计信息
                        content_length = len(current_content)
                        tool_calls_count = len(current_tool_calls)
                        logger.debug(
                            f"[LLM Response] finish_reason={finish_reason}, "
                            f"content_length={content_length}, tool_calls={tool_calls_count}"
                        )
                        if current_usage:
                            logger.info(
                                f"[LLM Response] usage: prompt_tokens={current_usage.get('prompt_tokens')}, "
                                f"completion_tokens={current_usage.get('completion_tokens')}, "
                                f"total_tokens={current_usage.get('total_tokens')}"
                            )

                        # 记录完整的响应日志（根据配置）
                        if llm_logger:
                            if (
                                should_log("llm", "response.content", llm_logs_config)
                                and current_content
                            ):
                                content_preview = current_content[:1000] + (
                                    "..." if len(current_content) > 1000 else ""
                                )
                                llm_logger.debug(f"[RESPONSE] content: {content_preview}")
                            if (
                                should_log("llm", "response.thinking", llm_logs_config)
                                and current_thinking
                            ):
                                thinking_preview = current_thinking[:2000] + (
                                    "..." if len(current_thinking) > 2000 else ""
                                )
                                llm_logger.debug(f"[RESPONSE] thinking: {thinking_preview}")
                            if (
                                should_log("llm", "response.tool_calls", llm_logs_config)
                                and current_tool_calls
                            ):
                                tool_calls_json = json.dumps(
                                    current_tool_calls, ensure_ascii=False, indent=2
                                )
                                llm_logger.debug(f"[RESPONSE] tool_calls: {tool_calls_json}")
                            if should_log("llm", "response.metadata", llm_logs_config):
                                llm_logger.debug(
                                    f"[RESPONSE] metadata: finish_reason={finish_reason}, "
                                    f"content_length={content_length}, "
                                    f"thinking_length={len(current_thinking)}, "
                                    f"tool_calls={tool_calls_count}"
                                )

                        # 如果有完整的工具调用，返回它们
                        if current_tool_calls:
                            tool_calls = []
                            for idx in sorted(current_tool_calls.keys()):
                                tc_data = current_tool_calls[idx]
                                try:
                                    args = json.loads(tc_data["function"]["arguments"])
                                except json.JSONDecodeError:
                                    args = {}
                                tool_call_obj = ToolCall(
                                    id=tc_data["id"],
                                    name=tc_data["function"]["name"],
                                    arguments=args,
                                )
                                tool_calls.append(tool_call_obj)
                                logger.debug(
                                    f"[LLM Response] tool_call: "
                                    f"{tc_data['function']['name']}({args})"
                                )

                            yield StreamChunk(
                                tool_calls=tool_calls,
                                finish_reason=finish_reason,
                                usage=current_usage,
                            )
                        else:
                            # 如果没有标准tool_call，尝试从 content/thinking 文本恢复工具调用
                            # （部分后端不解析，直接以 XML/JSON 文本返回；事务#3098）
                            xml_tool_calls = self._recover_text_tool_calls(
                                current_content, current_thinking
                            )
                            if xml_tool_calls:
                                yield StreamChunk(
                                    tool_calls=xml_tool_calls,
                                    finish_reason=finish_reason,
                                    usage=current_usage,
                                )
                            else:
                                yield StreamChunk(finish_reason=finish_reason, usage=current_usage)

                    # 🔧 记录真实usage数据（completion_tokens和响应时间）- 在yield之后统一处理，避免遗漏
                    if finish_reason:
                        try:
                            completion_tokens = (
                                current_usage.get("completion_tokens", 0) if current_usage else 0
                            )
                            # 🔧 事务#3162：优先用decode时长（首token→结束），使校准速率
                            # =真实生成速率；无首token时刻时回退总时长（含prefill）
                            if _first_token_time is not None:
                                duration_seconds = time.time() - _first_token_time
                            else:
                                duration_seconds = (
                                    time.time() - request_start_time
                                    if "request_start_time" in dir()
                                    else 0
                                )
                            from peng.llm.throughput_tracker import get_throughput_tracker

                            get_throughput_tracker().record_usage(
                                self.provider, completion_tokens, duration_seconds
                            )
                            logger.debug(
                                f"[LLM Client] record_usage: provider={self.provider}, "
                                f"completion_tokens={completion_tokens}, duration={duration_seconds:.2f}s"
                            )
                        except Exception as e:
                            logger.debug(f"[ThroughputTracker] record_usage失败: {e}")

                        # 如果有结束标志且内容不以换行符结尾，则添加换行符
                        if current_content and not current_content.endswith("\n"):
                            yield StreamChunk(content="\n")

                # SSE流正常结束，标记provider成功
                if self.provider and self.config:
                    self.config.mark_success(self.provider)
            finally:
                # 🔧 事务#1864：流结束（正常/异常/中断）兜底停止prefill追踪，
                # 防止请求失败后追踪线程残留持续更新心跳掩盖真卡死（幂等操作）
                try:
                    from peng.llm.prefill_tracker import get_prefill_tracker

                    get_prefill_tracker().finish_request(task_id)
                except Exception:
                    pass
                # 🔧 事务#1941：流结束（正常/异常/中断）配对结束吞吐率追踪，
                # 活跃请求归零时速率清0，消除空闲进程的幽灵速率残留
                try:
                    from peng.llm.throughput_tracker import get_throughput_tracker

                    get_throughput_tracker().end_request(self.provider)
                except Exception:
                    pass
                # 🔧 事务#2289：同步清理（读线程方案）——关闭response与client是
                # 同步操作：主循环阻塞/GeneratorExit展开路径均安全；close会中断
                # 读线程阻塞中的iter_lines（daemon线程随后异常入队退出，队列无人
                # 消费由GC回收，无界队列不阻塞线程退出）
                try:
                    _rcm = _sse_state.get("cm")
                    if _rcm is not None:
                        _rcm.__exit__(None, None, None)
                except Exception:
                    pass
                # 🔧 事务#2178：关闭本次调用的专属client（连接池）——旧版每次LLM调用
                # new一个AsyncClient却只有GeneratorExit路径才关，正常/break结束都泄漏
                try:
                    _call_client.close()
                except Exception:
                    pass
        except asyncio.CancelledError:
            text = f"⚠️  [llm.client]检测到中断。\n"
            logger.debug(text)
            pass
        except GeneratorExit:
            pass
        except Exception as e:
            raise
        finally:
            # 🔧 事务#2204：释放跨进程并发槽位（正常/异常/中断/取消/生成器关闭
            # 各路径均覆盖）。release() 为同步操作，GeneratorExit 展开路径安全。
            _slot_handle.release()

    def _parse_thinking_tags_streaming(
        self, content: str, buffer: str = "", in_thinking: bool = False
    ) -> tuple[dict[str, Any], list[str]]:
        """
        流式解析思考标签（<think> / <thinking>），支持跨 chunk 处理

        不同模型/后端的思考标签写法不一：Qwen 用 <think>...</think>；实测 Strata 引擎上的
        qwen4-35b 在长上下文+高温下会自发写 <thinking>/</thinking>；sglang 剥离开始标签后
        只留 </think>。三类都要正确切分——否则思考永远不结束，正文与（文本形态的）工具调用
        全部滞留 thinking 通道，最终被判"空响应"重试（事务#3098 根因之一）。

         🔧 事务#3098：旧实现把标签写成损坏常量（thinking_start="༌" U+0F0C、
        thinking_end="pmat"），实际永远匹配不到，只剩"仅 </think>"兼容分支误打误撞生效。

        Args:
            content: 当前 chunk 的内容字符串
            buffer: 上一个 chunk 留下的缓冲区（thinking 态下为已累积的思考文本，不含标签）
            in_thinking: 是否正处于 thinking 标签内

        Returns:
            (thinking_info, content_parts):
                - thinking_info: {"content": 思考文本, "buffer": 缓冲, "in_thinking": 状态}
                - content_parts: 普通内容列表

        示例:
            输入："<think>思考内容</think>正式回答"
            输出：({"content": "思考内容", "buffer": "", "in_thinking": False}, ["正式回答"])

            输入："<think>思考" (未闭合)
            输出：({"content": "", "buffer": "思考", "in_thinking": True}, [])

            输入："<think></think>" (空标签)
            输出：({"content": "", "buffer": "", "in_thinking": False}, [])
        """

        def _find_first(text: str, tags: tuple[str, ...]) -> tuple[int, str | None]:
            """返回最早出现的标签位置与标签文本（无则 (-1, None)）"""
            best_pos: int = -1
            best_tag: str | None = None
            for tag in tags:
                pos = text.find(tag)
                if pos != -1 and (best_pos == -1 or pos < best_pos):
                    best_pos, best_tag = pos, tag
            return best_pos, best_tag

        full_content = (buffer or "") + content
        thinking_result: dict[str, Any] = {
            "content": "",
            "buffer": "",
            "in_thinking": in_thinking,
        }
        content_parts: list[str] = []

        while full_content:
            if in_thinking:
                end_pos, end_tag = _find_first(full_content, _THINK_END_TAGS)
                if end_pos == -1:
                    # 思考还未结束：整段留在缓冲区等下一 chunk（避免重复输出）
                    thinking_result["buffer"] = full_content
                    thinking_result["in_thinking"] = True
                    return thinking_result, content_parts
                thinking_result["content"] += full_content[:end_pos]
                full_content = full_content[end_pos + len(end_tag) :]
                in_thinking = False
                continue

            start_pos, start_tag = _find_first(full_content, _THINK_START_TAGS)
            end_pos, end_tag = _find_first(full_content, _THINK_END_TAGS)
            if start_pos != -1 and (end_pos == -1 or start_pos < end_pos):
                # 有开始标签：标签前的普通内容先输出，然后进入思考态
                if start_pos > 0:
                    content_parts.append(full_content[:start_pos])
                full_content = full_content[start_pos + len(start_tag) :]
                in_thinking = True
                continue
            if end_pos != -1:
                # 只有结束标签（后端剥离了开始标签，如 sglang）：之前的内容视为思考
                thinking_result["content"] += full_content[:end_pos]
                full_content = full_content[end_pos + len(end_tag) :]
                continue
            # 无任何标签：全部是普通内容——但末尾若是某个标签的前缀（标签被拆到下一个
            # chunk，如 "<th" + "ink>"），必须缓冲起来等下一 chunk，否则标签永远匹配不到。
            keep_len = _pending_tag_prefix_len(full_content)
            if keep_len:
                if len(full_content) > keep_len:
                    content_parts.append(full_content[:-keep_len])
                thinking_result["buffer"] = full_content[-keep_len:]
                thinking_result["in_thinking"] = False
                return thinking_result, content_parts
            content_parts.append(full_content)
            break

        thinking_result["in_thinking"] = in_thinking
        return thinking_result, content_parts

    def _recover_text_tool_calls(
        self, content: str, thinking: str = ""
    ) -> list[ToolCall]:
        """
        🔧 事务#3098：从 content / thinking 文本中恢复文本形态的工具调用

        优先级：content > thinking（content 是模型"正式输出"，更可信）。
        模型把工具调用写进思考（reasoning_content / 标签内思考）时，provider 未解析成
        结构化 tool_calls，此类响应旧实现必然被判"空响应"重试，白烧数万 tokens
        （实测 #3093 连续约 10 轮空响应，每次 2~4 万 prompt tokens）。
        思考内容不进入下一轮上下文（thinking_type="thinking" 保留模式除外），
        因此恢复出的调用不会与下一轮重复执行。
        """
        tool_calls = self._parse_xml_tool_calls(content)
        if tool_calls:
            logger.debug(
                f"[LLM Response] 从content解析到文本形态tool_call: {len(tool_calls)}个"
            )
            return tool_calls
        if thinking:
            tool_calls = self._parse_xml_tool_calls(thinking)
            if tool_calls:
                logger.warning(
                    f"[LLM Response] 从思考内容恢复文本形态tool_call: {len(tool_calls)}个"
                    f"({', '.join(tc.name for tc in tool_calls)})，provider={self.provider}"
                )
        return tool_calls

    def _parse_xml_tool_calls(self, content: str) -> list[ToolCall]:
        """
        解析文本中的工具调用（兼容两种文本形态）

        部分后端不会把模型输出的工具调用解析成结构化 tool_calls，而是原样以文本返回：
          1) sglang 风格：
             <function=read>
             <parameter=filePath>
             /tmp/webui.log
             </parameter>
             </function>
          2) JSON 风格：
             <tool_call>{"name": "grep", "arguments": {"pattern": "...", "path": "..."}}</tool_call>

        Args:
            content: 包含文本形态 tool_call 的内容字符串（content 或 thinking 均可）

        Returns:
            ToolCall 对象列表
        """
        tool_calls, _spans = self._extract_xml_tool_calls(content)
        return tool_calls

    def _extract_xml_tool_calls(
        self, text: str
    ) -> tuple[list[ToolCall], list[tuple[int, int]]]:
        """🔧 事务#3098：从任意文本中提取文本形态工具调用（委托模块级实现）"""
        return extract_text_tool_calls(text)


