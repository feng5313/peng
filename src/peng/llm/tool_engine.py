"""
工具执行引擎

从 Agent 中抽取的核心能力，提供可复用的工具调用循环：
1. LLM 流式调用
2. 工具调用检测
3. 工具执行（并行）
4. 迭代循环控制
5. 内容注入机制
6. 钩子系统支持

被以下模块复用：
- Agent: 完整对话执行
"""

import sys
import os
import asyncio
import hashlib
import logging
import posixpath
import queue
import re
import threading
import time
import traceback

import httpx
from abc import ABC
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Protocol

from peng.common.paths import get_working_directory

from peng.common.utils import generate_colored_diff
from peng.service.tool_backup import ToolBackupManager

# from peng.common import json as json
import json
from peng.common.colors import ANSI_COLORS, colorize, get_colors
from peng.config import get_agent_name, get_master_name, load_config
from peng.config.loader import (
    AllProvidersBlockedError,
    AllProvidersForbiddenError,
    parse_quota_reset_time,
)
from peng.llm.rate_gate import RATE_GATE_MAX_WINDOW_SECONDS, get_rate_gate, rate_domain_key
from peng.hooks.manager import HookManager
from peng.llm.client import (
    GLMClient,
    LLMError,
    StreamStallError,
    TaskCancelledError,
    strip_text_tool_calls,
)
from peng.task.info import is_urgent_content
from peng.task.output_manager import get_output_manager
from peng.tools.base import (
    DualOutput,
    Tool,
    ToolError,
    check_args_too_long,
    is_error_result,
    shrink_args_to_budget,
)
from peng.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# 完成信号常量
_COMPLETION_SIGNALS = frozenset({"ANALYSIS_DONE", "TASK_DONE", "ACCEPTANCE_DONE", "DONE"})

# 退化循环检测安全验证行：用于检测pattern是否过于宽泛（会误报正常思考行）
# 例如未转义的字符类 [STOP LOOP] 会匹配任意S/T/O/P/空格/L字符，导致几乎每行都命中
_SAFE_THINKING_LINE = "This is a normal thinking line about the current task."


# 🔧 事务#3166：中文短词组重复检测正则按threshold缓存预编译。
# 原实现在_scan_repeated_phrases内每个thinking/content chunk重新compile
# 同一pattern（仅靠re内部缓存兜底），思考流高频chunk下是纯重复开销
@lru_cache(maxsize=32)
def _cjk_phrase_repeat_pattern(threshold: int):
    """编译"2-4字CJK短词组连续重复threshold次"检测正则（lru_cache缓存）"""
    return re.compile(r"([\u4e00-\u9fff\u3400-\u4dbf]{2,4})\1{" + str(threshold - 1) + "}")


# 🔧 事务#1959 提取为模块级常量（原为HTTP 400处理分支内的局部变量，
# 单元测试只能维护副本、无法感知真实代码漂移）。分类命中后接入逐级清除
# 自愈策略（多模态附件→user消息→尾部轮次），避免换provider必然重复失败。
# 内容审核拦截类关键词（优先于解析类判定）
CONTENT_FILTER_KEYWORDS = [
    "不安全或敏感内容",
    "敏感内容",
    "内容审核",
    "内容可能包含不安全",
    "content_filter",
    "sensitive content",
    "安全审核",
    "违规内容",
]
# 内容解析失败类关键词 —— 上下文中的图片/附件损坏或provider不支持该内容
# 类型时，换provider必然同样失败（事务#1818：损坏BMP导致3个provider全部
# 400无限轮换2.5小时），正确做法：接入逐级清除策略（级1清附件）。
#
# 🔧 事务#3152 Fix2：拆分为两个子类（零重试语义只作用于"附件内容类"）：
#   a) CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS 附件**内容/格式**类：
#      图片字节损坏/格式不在 PNG/JPEG/WebP/GIF/BMP 内（"image is not a
#      supported ..."、decode 失败族）。**确定性失败**：任何 provider 收到同样
#      字节都失败 → 零重试，立即定向移除出错附件 + 报错返回给大模型。
#   b) CONTENT_PROTOCOL_CAPABILITY_KEYWORDS 协议/能力类：该 provider 后端
#      不支持多模态 content 结构（"content.type 参数非法，取值范围 ['text']"，
#      事务#3154：z-glm5.3 对**正常PNG**返回此错）。**换 provider 可能成功**
#      → 保留原有2次重试：#1819 已对该类错误 disable_provider_vision(provider,
#      600s)，重试时 get_provider(prefer_vision) 会切换到真正支持vision的
#      provider，正常图片得以送达（若零重试会直接清掉有效附件丢失视觉信息）。
CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS = [
    "could not decode image",
    "loading image",
    "imagedata",
    "image data",
    "invalid image",
    "image parse",
    "failed to load image",
    # 🔧 事务#2119：provider 读不出附件图片（本地 Strata 引擎对无法按声明解码的
    # 附件返回 400 "the image could not be read: cannot read the image <path>"；
    # 外部 API 对不支持格式亦有同类文案）。这是**请求内容问题**（附件字节与其
    # 声明格式不符/该 provider 读不了该图），换 provider 必然同样失败——此前
    # 不匹配任何关键词被当普通 4xx：重试2次→切换 provider→5轮全部失败→等待
    # 循环，事务卡死（事务#2081 实测）。必须归入内容解析类：不冷却不切换
    # provider，清附件并把 provider 报错**返回给大模型**（提示其重新读取/转码）。
    "could not be read",
    "cannot read the image",
    "cannot read image",
    "could not read the image",
    "could not read image",
    "failed to read the image",
    "failed to read image",
    "unable to read the image",
    "unable to read image",
    "图片无法读取",
    "无法读取图片",
    "无法读取该图片",
    "无法解析图片",
    "图片格式",
    "图片解析",
    "图片输入格式",
    # 🔧 事务#3152：provider 只接受 PNG/JPEG/WebP/GIF/BMP 位图，收到 SVG 等
    # 其他格式（read 曾把 .svg 当图片附件注入）直接 400：
    #   messages[44].content[1]: image is not a supported PNG, JPEG, WebP,
    #   GIF or BMP file
    # 此前不匹配任何关键词 → 按普通 4xx 重试2次后跳出重试循环（事务#3151
    # 反复失败）。归入内容解析类：零重试，定向移除出错附件、把 provider
    # 报错返回给大模型后立即重试。
    "image is not a supported",
    "not a supported png",
    "supported png, jpeg",
    "supported png/jpeg",
    "supported image format",
    "unsupported image format",
    "unsupported image type",
    "image format is not supported",
    "invalid image format",
    "not a supported image",
    "not a valid image",
    "unsupported media type",
    "media type is not supported",
    "could not process image",
    "cannot process image",
    "unable to process image",
    "图片格式不支持",
    "不支持的图片格式",
    "图片格式错误",
    "无法识别图片格式",
]
# 协议/能力类关键词（换 provider 可能成功，保留重试让 provider 切换生效）：
# - image_url/base64/b64_：请求字段/编码校验类报错（部分 provider 严格校验，
#   其他 provider 可接受同样附件）
# - content.type：provider 后端不支持多模态 content 结构（#1819/#3154）
# - file_id/file_url/file_data：GLM 对 file part 的专有要求（#1959）
CONTENT_PROTOCOL_CAPABILITY_KEYWORDS = [
    "image_url",
    "base64",
    "b64_",
    "content.type",
    # 🔧 事务#1959：GLM对空payload附件的报错"messages[0].content[0].file
    # 必须传入file_id、file_url、file_data至少之一"——0字节图片透传触发，
    # 此前不匹配任何关键词被当普通4xx无限重试（事务#1955），必须接入
    # 逐级清除自愈
    "file_id",
    "file_url",
    "file_data",
]
CONTENT_PARSE_ERROR_KEYWORDS = (
    CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS + CONTENT_PROTOCOL_CAPABILITY_KEYWORDS
)
# 🔧 事务#2002：上下文长度超标类关键词 —— 请求token数超过provider模型
# 最大上下文长度时，换provider必然同样失败（上下文是provider无关的），
# 正确做法：compact压缩上下文后重试，而非切换provider。
# 此前不匹配任何关键词被当普通4xx处理（事务#1993：glm额度耗尽→切换
# s-qwen3.8→400上下文长度超标→按普通4xx重试2次→跳出→全provider不可用
# →等待循环），必须接入compact自愈策略。
CONTEXT_LENGTH_KEYWORDS = [
    "context length",
    "context_length",
    "maximum context",
    "exceeds the model",
    "exceeds the maximum",
    "token count exceeds",
    "requested token count",
    "reduce the number of!",
    "reduce the number of tokens",
    "上下文长度",
    "上下文超限",
    "超出上下文",
    "上下文长度超标",
    "token limit",
    "max tokens",
    "too many tokens",
]

# 🔧 事务#2277：SSE流停滞重试策略参数。
# 停滞默认同provider重新请求（failed=False禁止标记provider失败），
# 仅当3分钟滚动窗口内停滞累计时长占比过半（>=90秒）时判定该provider
# 当前不可用，才切换provider并清空窗口重新计时。
# 每次停滞消耗时长=停滞检测阈值（timeout_read，默认30s），连续3次停滞
# 即达90秒阈值触发切换；孤立偶发停滞（窗口内仅1~2次）同provider重试。
_STALL_WINDOW_SECONDS = 180.0
_STALL_SWITCH_THRESHOLD_SECONDS = 90.0
_STALL_SWITCH_MIN_STALLS = 3  # 事务#3616：切换阈值=max(90s, 3×停滞容忍)，窗口随之缩放

# 🔧 事务#3616：同一请求连续停滞的停滞容忍放宽——现场取证（#3613）：z-glm5.4在生成
# 长tool_call参数（整文件write）期间不下发任何流式字节，固定30s必判停滞；而同一请求
# 原样重试是**确定性复现**（63次停滞、6次进程崩溃重启、零进展），毫无意义。
#   第1次停滞：原样重试（偶发停滞可恢复）；
#   第2次停滞：本次请求的停滞容忍放宽为 停滞阈值×倍增（上限cap），给provider完成
#             长tool_call生成的时间（两层超时在client内同口径放宽）；
#   放宽后仍停滞（第_STALL_OVERRIDE_BREAK_RETRY次）：判定"该provider对本请求必然停滞"
#             →事务级禁止列表切换其他provider，不再耗满5次×30s。
_STALL_RETRY_TIMEOUT_MULTIPLIER = 6.0
_STALL_RETRY_TIMEOUT_MAX = 300.0
_STALL_OVERRIDE_BREAK_RETRY = 3

# 🔧 事务#2289：断流保留响应熔断阈值——连续N轮"断流但content非空保留响应"
# （#2235路径）判定服务器持续性在tool_calls传输阶段断流，转长冷却限频重试。
# 背景：保留的半截content（工具调用前导文本）每轮无tool_calls，空响应熔断
# 与transient熔断均被绕过（content非空重置_consecutive_empty、保留路径重置
# _transient_rounds），钩子block防结束 → 无限迭代烧钱（#2288实测65.76元）。
_STREAM_KEPT_BREAKER_THRESHOLD = 3
# 限频等待上限（秒），线性退避 30s×超限轮数
_STREAM_KEPT_WAIT_MAX_SECONDS = 300

# 🔧 事务#3280：空参数工具调用重试熔断上限（连续 pop+hint 重试的最大轮数）。
# #3279 实测根因：window 工具 required=[]（query 可选，不传=列出全部窗口），
# window{} 是**合法**调用，却被空参数检测一律驳回——pop 抹除 assistant 消息
# （模型看不到自己调了什么）+ 注入与 schema 矛盾的泛泛提示（"包含所有必填
# 字段的有效值"，而 window 根本没有必填字段），模型无从自纠、按原意图再调
# window{}；且该 continue 路径在工具执行之前，完全绕过 _check_cross_
# iteration_loop（工具执行后才检测），流内容检测也不命中（thinking 是正常
# 英文思考），max_iterations 默认 65536 形同虚设 → "参数为空重试"↔window{}
# 无限循环（R77~R95 连续19+轮、5~6秒/轮持续烧钱）。
# 熔断策略：连续重试达到上限后放弃 pop+hint 循环，放行执行——让工具自身的
# 参数校验报错作为**确切报错**返回大模型（错误反馈闭环，与#2119 附件拒绝
# 同哲学），走正常迭代流程让跨迭代死循环检测自然接管。
_EMPTY_ARGS_RETRY_MAX = 3

# wait 工具（等待外部进度）与本批其他工具同批调用时延后到最后串行执行（见
# _execute_tools_parallel）：wait 计时不能与启动/查询外部进度的工具同时开始。
WAIT_TOOL_NAME = "wait"


def _stream_kept_breaker_wait(rounds: int) -> int:
    """断流保留响应熔断：按连续保留轮数计算限频等待秒数（0=不等待）

    rounds < 阈值：0（不等待，服务器可能只是偶发断流，保留响应后正常继续）；
    达到阈值：30s起线性退避（第3轮30s、第4轮60s…封顶300s），持续故障时限频
    重试防烧钱，流完整成功后计数重置自然恢复全速。
    """
    if rounds < _STREAM_KEPT_BREAKER_THRESHOLD:
        return 0
    return min(30 * (rounds - _STREAM_KEPT_BREAKER_THRESHOLD + 1), _STREAM_KEPT_WAIT_MAX_SECONDS)


def _repair_json_arguments_safe(raw: str) -> dict[str, Any] | None:
    """🔧 事务#4372：tool_repair.repair_json_arguments 的防御包装。

    repair_json_arguments 只做三类确定性修复（代码围栏/尾逗号/Python 字面量），
    截断或畸形内容返回 None 绝不猜测；本包装再把任何异常收敛为 None，保证
    参数解析路径永不因修复模块自身问题阻断主流程。
    """
    try:
        from peng.llm.tool_repair import repair_json_arguments

        return repair_json_arguments(raw)
    except Exception:
        return None


def _resolve_and_heal_tool_call(
    registry: Any, name: str, arguments: dict[str, Any]
) -> tuple[str, dict[str, Any], list[str]]:
    """🔧 事务#4372：引擎层工具名解析 + 参数确定性自修复（registry 已内置同样逻辑，此处幂等）。

    引擎在 _execute_tool 之前按工具名分支（line_edit 前置检查、compact 门控、
    wait 延后等），名字解析必须在这些分支之前完成；heal 后的参数由调用方
    _replace_tool_call_args 回写历史，让模型看到修复后的参数而非自己的畸形输入。

    Returns:
        (解析后的工具名, 修复后的参数, 修复说明列表；无修复时为空列表)
    """
    notes: list[str] = []
    try:
        from peng.llm.tool_repair import heal_tool_input, resolve_tool_name

        available = list(getattr(registry, "_tools", {}).keys()) or []
        resolved = resolve_tool_name(name, available) if available else None
        if resolved and resolved != name:
            notes.append(f"name {name!r}→{resolved!r}")
            name = resolved
        tool = registry.get(name) if hasattr(registry, "get") else None
        if tool is not None:
            defaults_getter = getattr(registry, "_get_heal_defaults", None)
            heal_defaults = defaults_getter() if callable(defaults_getter) else None
            healed = heal_tool_input(tool.parameters, arguments, name, heal_defaults=heal_defaults)
            if healed.changed:
                notes.extend(healed.notes)
                arguments = healed.input
    except Exception as e:  # 修复模块自身异常绝不阻断工具执行
        logger.debug(f"[tool_repair] 引擎层解析/修复跳过: {e}")
    return name, arguments, notes


# 🔧 事务#2084：从错误消息中提取服务端声称的上下文窗口大小（tokens）。
# 用于识别"伪上下文超标"：自研推理服务（如epyc的Strata server）在引擎
# 未就绪/重载中时返回 "prompt (X tokens) + max tokens (Y) exceeds the
# context (0); requests are never truncated"——声称的context为0，与
# /v1/models报告的n_ctx=262144矛盾。此类错误被"max tokens"关键词误匹配
# 为上下文超标，导致compact无效→restart死循环（事务#2080实测93次）。
_SERVER_CONTEXT_LIMIT_PATTERNS = [
    # Strata格式：exceeds the context (0) / exceeds the context (262144)
    re.compile(r"exceeds\s+the\s+context\s*\((\d+)\)", re.IGNORECASE),
    # 通用格式：context length is 8192 / context_size: 4096 / context = 32768
    re.compile(r"context[\s_-]*(?:length|size|limit)?[\s_-]*(?:is|=|:)\s*(\d+)", re.IGNORECASE),
    # vllm/ollama格式：maximum context length is 8192 / maximum context of 32768
    re.compile(r"maximum\s+context(?:\s*length)?(?:\s+is|\s+of)\s*(\d+)", re.IGNORECASE),
]
# 任何LLM的上下文窗口都≥2048；声称值低于此下限必然是服务端状态异常
# （引擎未就绪/配置损坏），绝非真实上下文容量。
SERVER_CONTEXT_LIMIT_SANITY_FLOOR = 1024


# 🔧 事务#2666：额度耗尽（429配额）确定性硬阻塞的等待参数
#: 全provider额度耗尽时的分段等待上限（秒）。每段结束重新检测持久化状态与
#: 中断信号，避免一次死等数小时期间错过配置热改/紧急info/额度提前恢复。
QUOTA_WAIT_CHUNK_SECONDS = 3600

#: 临时限流(429)带明确等待时长超过此值时改为硬阻塞等待（不再高频抢流量）：
#: 服务端已声明"要等这么久"，高频空转只会烧token与时间
RATE_LIMIT_HAMMER_MAX_SECONDS = 5.0

# 🔧 事务#2689（消息#12863）：速率限制(RPM节流)特征关键词——必须**优先于**配额
# 关键词判定。现场取证：智谱429响应 {"code":"1302","message":"您的账户已达到
# 速率限制，请您控制请求频率"}，响应头无 retry-after/x-ratelimit（独立curl实测
# 单独一次请求也429）——这是账户级速率限制，绝非额度耗尽。旧实现只用
# quota_keywords("exceeded"/"limit reached")分类，英文"Rate limit exceeded"这类
# 文案会被误判成配额耗尽并持久化硬阻塞整个provider（明明没到额度却被所有事务
# 放弃），而中文"速率限制"文案则落入0.5秒高频抢流量路径（活锁自锁）。
RATE_LIMIT_KEYWORDS = [
    "速率限制",
    "请求频率",
    "请求过于频繁",
    "频率限制",
    "限流",
    "rate limit",
    "too many requests",
    "ratelimit",
    "throttl",
    "requests per minute",
    "per minute",
    "rpm",
    "tpm",
]

#: 同限流域连续重试轮数上限：超过则走公共路径（切换其他账户provider/长等待）
RATE_LIMIT_RETRY_ROUNDS = 12


def is_rate_limit_message(err_msg: str) -> bool:
    """429是否为**速率限制**（RPM节流）而非配额耗尽（纯函数便于测试锁死语义）

    事务#2689根因之一：配额关键词含"exceeded"/"limit reached"，英文限流文案
    "Rate limit exceeded"命中后被当成额度耗尽→持久化硬阻塞provider。速率限制
    是可恢复的短期节流，必须走跨进程闸门退避（llm/rate_gate.py），绝不当配额。
    """
    low = (err_msg or "").lower()
    return any(k in low for k in RATE_LIMIT_KEYWORDS)


def compute_http_error_max_retry(
    *,
    status_code: int,
    is_rate_limited: bool = False,
    provider_blocked: bool = False,
    is_context_overflow: bool = False,
    is_content_filtered: bool = False,
    is_content_parse_error: bool = False,
) -> int:
    """HTTP 错误的重试次数上限（纯函数，便于单元测试锁死语义）

    🔧 事务#3152：附件**内容/格式**类 400（如 provider 只支持 PNG/JPEG/WebP/
    GIF/BMP，请求里却有 SVG 图片）是**确定性**失败——重发同一请求必然再次 400。
    风主指示"此类格式错误不应该反复重试或终止"，故上限=0：首次失败立即跳出
    内层重试循环，由外层执行定向移除出错附件 + 把 provider 报错返回给大模型
    后重试。注意：协议/能力类错误（content.type 等该 provider 不支持多模态
    content 结构，正常附件也会被拒）**不适用零重试**——换 provider 可能成功，
    保留2次重试让 disable_provider_vision 后的 provider 切换生效（事务#3154）。

    Args:
        status_code: HTTP 状态码
        is_rate_limited: 429 临时限流（走限流域退避轮数）
        provider_blocked: 该 provider 已持久化额度/限流硬阻塞
        is_context_overflow: 400 上下文长度超标（确定性，只能compact）
        is_content_filtered: 400 内容类错误（审核拦截/解析失败）
        is_content_parse_error: 附件内容/格式类错误（确定性，非provider能力问题）

    Returns:
        内层重试循环的重试次数上限
    """
    if status_code == 429 and is_rate_limited:
        return RATE_LIMIT_RETRY_ROUNDS
    if status_code == 429:
        # 额度状态已落盘为确定性硬阻塞：立即跳出内层循环转公共路径切换/等待
        return 0 if provider_blocked else 2
    if status_code == 400 and is_context_overflow:
        # 确定性超标：首次即跳出，由外层 compact 压缩上下文
        return 0
    if status_code == 400 and is_content_filtered:
        # 解析/格式类：确定性失败，不重复重试，直接进入清除+错误反馈自愈
        return 0 if is_content_parse_error else 2
    if 400 <= status_code < 500:
        return 2
    return 5


def fmt_wait_duration(seconds: float) -> str:
    """把等待秒数格式化为可读中文时长（用于用户可见提示，事务#2666）"""
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}秒"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m}分{sec}秒" if sec else f"{m}分钟"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"{h}小时{m}分" if m else f"{h}小时"


def quota_eta_text(epoch: float | None) -> str:
    """额度恢复时刻的可读文本（本地时间 + 距今时长），None=未知"""
    if not epoch:
        return "恢复时刻未知"
    local = datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
    return f"{local}（约{fmt_wait_duration(epoch - time.time())}后）"


def is_service_unavailable_error(e: BaseException) -> bool:
    """🔧 事务#2667：传输错误"服务不可用"分类（纯函数便于测试锁死语义）

    ConnectError（连接被拒绝）/ ConnectTimeout（连接超时）/ RemoteProtocolError
    （对端异常断开）三者语义等同：TCP连接无法建立或建立后被异常断开，服务进程
    大概率已崩溃/关闭——本地provider（localhost）尤其如此，不存在"网络抖动"。

    🔧 事务#2667根因：原分类漏掉ConnectTimeout。WSL2 NAT环境下宿主机服务关闭
    时SYN包被丢弃（不回RST），表现为ConnectTimeout而非ConnectError（现场取证：
    swift-qwen3.8-iq3关闭后，#2642/#2663连续65+次ConnectTimeout循环30分钟，
    is_transient_error=True→failed=False→永不mark_failed/冷却/切换，直到人工
    禁用provider才恢复）。ConnectTimeout归入服务不可用后走#2474路径：同provider
    快速重试3次→全败→切换provider（mark_failed 30s冷却起步，服务恢复自动切回）。
    云端provider偶发连接抖动由3次快速重试窗口兜底，3次全败才切换，风险可控。
    """
    return isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError))


def extract_server_context_limit(err_msg: str) -> int | None:
    """从错误消息提取服务端声称的上下文窗口大小。

    Returns:
        int: 成功提取的context值（tokens）
        None: 消息中无context数值信息
    """
    if not err_msg:
        return None
    for pattern in _SERVER_CONTEXT_LIMIT_PATTERNS:
        m = pattern.search(err_msg)
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                continue
    return None


# ==================== 事件类型 ====================


@dataclass
class EngineEvent:
    """引擎事件基类"""


@dataclass
class ContentEvent(EngineEvent):
    """内容事件"""

    content: str


@dataclass
class ThinkingEvent(EngineEvent):
    """思考事件"""

    content: str


@dataclass
class ToolCallEvent(EngineEvent):
    """工具调用事件"""

    call: Any  # ToolCall


@dataclass
class ToolResultEvent(EngineEvent):
    """工具结果事件"""

    call: Any  # ToolCall
    result: str  # summary（发送给 LLM）
    display: str | None = None  # display（显示给用户，如 diff）
    injections: list[str] = field(default_factory=list)  # 注入的内容列表
    rollback_meta: dict | None = None  # 回退元数据（用于一键回退）


@dataclass
class CompleteEvent(EngineEvent):
    """完成事件"""

    content: str
    iterations: int


# ==================== 消息历史管理 ====================


class MessageHistory:
    """
    消息历史管理

    管理 LLM 对话的消息历史，支持添加各种类型的消息并转换为 API 格式。

    内部存储格式统一使用 reasoning_content 字段存储 thinking 内容，
    不再使用 @思考记录： 前缀的 hack 方式。

    thinking 消息存储为: {"role": "assistant", "reasoning_content": "..."}
    assistant 消息可选带: {"role": "assistant", "content": "...", "reasoning_content": "...", "tool_calls": [...]}
    """

    # 内部标记字段：表示此消息是纯 thinking 消息（没有 content/tool_calls）
    _THINKING_ONLY = "_thinking_only"

    # 🔧 事务#3653/#3657/#3659：时间戳格式（模型据此用compact工具按 ts+part 寻址精简）：
    # - user/tool 正文开头 "[YYYY-MM-DD HH:MM:SS] "（模型不产出 user/tool 消息，不会被模仿）
    # - ⚠️ assistant 消息（正文 content 与思考 reasoning_content）**不带任何可见时间戳/标记**：
    #   事务#3657 实测模型会模仿 reasoning_content 里渲染回 prompt 的 "[ts] thinking: " 头部
    #   并幻觉时间戳，引擎每轮再加前缀 → 90 层嵌套链；改到 content 头部后（#3659）模型照样
    #   回显 "[ts] output: " 并陷入 "I am repeating myself..." 复读循环（#3540/#3660 实测
    #   每任务上百次）。assistant 的输出/思考改用"锚点 ts"寻址：取该轮之后最近一条带时间戳
    #   消息（工具结果/user 消息）的 ts + part=thinking/output（见 compact_by_ts）。
    _TS_FORMAT = "[%Y-%m-%d %H:%M:%S]"
    _THINKING_MARK = "thinking: "  # 仅用于寻址语义（part=thinking），不写入 reasoning_content
    _OUTPUT_MARK = "output: "  # 同上（part=output）
    # 模型回显的头部链（"[ts] " / "[ts] thinking: " / "[ts] output: " 任意组合，含嵌套，
    # 含旧版本写入的 content/reasoning 头部）：入历史前与恢复时剥离
    _ECHO_HEADER_RE = re.compile(
        r"^(?:\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*(?:thinking:|output:)?\s*)+"
    )
    # compact按ts寻址的格式：精确到秒或分钟（分钟级前缀匹配该分钟内任意秒）
    _COMPACT_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")
    _COMPACT_PARTS = ("user", "thinking", "output", "tool")

    @classmethod
    def _now_ts(cls) -> str:
        return datetime.now().strftime(cls._TS_FORMAT)

    @classmethod
    def _strip_echoed_headers(cls, text: str) -> str:
        """剥离模型回显在输出开头的头部链（时间戳/thinking:/output: 任意组合，含嵌套）"""
        if not text or not text.startswith("["):
            return text
        return cls._ECHO_HEADER_RE.sub("", text)

    @classmethod
    def _normalize_restored_assistant(cls, content, reasoning: str) -> tuple[Any, str]:
        """恢复历史时清洗旧版本写入 assistant 的时间戳头部（兼容事故期间的持久化上下文）

        - reasoning_content / content 开头的头部链（含嵌套）整体剥离，恢复为纯文本
        """
        reasoning = cls._strip_echoed_headers(reasoning) if reasoning else reasoning
        if isinstance(content, str) and content.startswith("["):
            content = cls._strip_echoed_headers(content)
        return content, reasoning

    @classmethod
    def _prefix_text(cls, content: Any, prefix: str) -> Any:
        """给 str / 多模态列表首个 text part 前置 prefix（无 text part 则前置一个）

        多模态列表原地修改（与 add_tool_result 的时间戳写入方式一致）。
        """
        if isinstance(content, str):
            return f"{prefix}{content}"
        if isinstance(content, list):
            text_part = next(
                (p for p in content if isinstance(p, dict) and p.get("type") == "text"), None
            )
            if text_part is not None:
                text_part["text"] = f"{prefix}{text_part.get('text', '')}"
                return content
            return [{"type": "text", "text": prefix.rstrip()}] + list(content)
        return content

    def __init__(self):
        self._messages: list[dict] = []
        self._system_message: dict | None = None
        self._prompt_tokens: int = 0  # API返回的真实prompt token数（最近一次LLM调用）
        # 🔧 事务#3679：最近一次 clear_all_thinking 的前后估算 token（含思考口径），供引擎折算精简后
        # 上下文并校正过期的 _prompt_tokens（事务#3684：过期 API 值导致提醒立刻重复触发）
        self._last_clear_thinking_est: dict[str, int] | None = None
        self._total_tokens_consumed: int = 0  # 事务累计总token消耗（所有LLM调用的total_tokens之和）
        # 费用和分项token统计
        self._total_cost: float = 0.0  # 事务累计费用（元）
        self._total_input_hit_tokens: int = 0  # 累计命中缓存的输入tokens
        self._total_input_miss_tokens: int = 0  # 累计未命中缓存的输入tokens
        self._total_output_tokens: int = 0  # 累计输出tokens
        self._pricing: dict = {}  # provider定价配置 {price_input_hit, price_input_miss, price_output}
        self._provider_name: str = ""  # 当前provider名称（用于按provider记账）
        self._cost_breakdown: dict[
            str, dict
        ] = {}  # 按provider分别记录费用 {name: {cost, input_hit, input_miss, output, calls}}
        self._last_usage: dict = {}  # 最近一次API返回的usage（用于费用校验）
        self._user_merge_floor: int = 0  # 迭代边界：只允许合并此索引之后的user消息
        # 🔧 事务#2114：迭代边界索引记录（每次mark_iteration_start记录len(_messages)，
        # 保留最近8条）。供compact工具定位"上一轮迭代"（最近一批工具结果所在迭代），
        # 禁止跨多个迭代清理，只修改上下文尾部区域以保护前缀缓存
        self._iteration_marks: list[int] = []
        # 🔧 事务#4368（风主#17805）：history 累计迭代次数（每次 mark_iteration_start +1，
        # 不截断；与只留最近8条的 _iteration_marks 不同）。总迭代数 < llm.
        # compact_free_window_iterations（默认16）时 compact 工具不限制远迭代的 id
        # （_compact_window_unlimited）。随 to_context/from_str 持久化，resume 后不丢；
        # clear/reset_messages_keep_stats 清零。
        self._total_iterations: int = 0
        # 🔧 事务#3328修复：标记history是否从task.context恢复（resume）。
        # engine.run_stream据此判断fresh start是否需注入任务上下文/消息链——
        # on模式_prepare_prompt已把系统提示词注入_messages[0]，原len(_messages)==0
        # 判断失效导致任务信息丢失；恢复标志与模式无关，精确区分fresh/resume
        self._restored_from_context: bool = False

    def size(self):
        return len(self._messages) + 1

    def add_system(self, content: str) -> None:
        """添加系统消息

        🔧 事务#3328：llm.system_prompt_as_user 模式决定系统提示词形态：
        - "on"：系统提示词完全作为用户提示词第一项（_system_message保持为空，
          内容直接累积到首条user消息；需求原文"用history.add_user改为上下文
          用户提示词第一项"）。绕过add_user的merge机制独立累积，并设
          _user_merge_floor=1保护首条不被后续任务上下文/用户消息合并。
        - "copy"/"off"：累积到_system_message（copy模式由to_api_format输出层
          复制一份为第一条user消息，from_api_format恢复时按全等去重）。
        """
        try:
            mode = load_config().llm.get_system_prompt_as_user_mode()
        except Exception:
            mode = "off"
        if mode == "on":
            # 系统提示词完全作为用户提示词第一项（_system_message保持为空）
            if (
                self._messages
                and self._messages[0].get("role") == "user"
                and isinstance(self._messages[0].get("content"), str)
                and not self._system_message
            ):
                # 累积到首条user消息（绕过merge机制，独立维护）
                self._messages[0]["content"] += "\n" + content
            else:
                self._messages.append({"role": "user", "content": content})
                # 保护首条：后续任务上下文/用户消息不得合并进系统提示词条目
                self._user_merge_floor = 1
            return
        if not self._system_message:
            self._system_message = {"role": "system", "content": content}
        else:
            self._system_message["content"] += "\n" + content

    def get_system(self) -> str:
        if self._system_message and self._system_message["content"]:
            return self._system_message["content"]
        # 🔧 事务#3328：on模式持久化转换后系统提示词以首条user消息形态存在，
        # 恢复（from_api_format）后_system_message为空，provider路由/预热
        # （get_system用途）仍需系统提示词内容，从首条user兜底读取
        if self._messages:
            first = self._messages[0]
            if first.get("role") == "user" and isinstance(first.get("content"), str):
                try:
                    if load_config().llm.get_system_prompt_as_user_mode() != "off":
                        return first["content"]
                except Exception:
                    pass
        return ""

    def mark_iteration_start(self) -> None:
        """标记新迭代开始，防止跨迭代合并user消息破坏上下文前缀缓存

        同时记录迭代边界索引（事务#2114），供compact工具限定只能清理
        上一轮迭代的工具结果（禁止跨迭代，且只修改上下文尾部区域以保护前缀缓存）
        """
        self._user_merge_floor = len(self._messages)
        self._iteration_marks.append(len(self._messages))
        if len(self._iteration_marks) > 8:
            self._iteration_marks = self._iteration_marks[-8:]
        # 🔧 事务#4368：累计迭代次数（不截断），供 compact 窗口放宽判定
        self._total_iterations += 1

    def add_user(self, content: Any, merge: bool = True, *, add_timestamp: bool = True) -> None:
        """添加用户消息

        🔧 事务#3653：新消息正文前置当前时间戳 "[YYYY-MM-DD HH:MM:SS] "（与工具结果
        同格式；多模态列表写入首个text part），供模型按 ts+part 用compact工具精简。
        同迭代合并的后续内容不单独加时间戳（整条消息以首段时间戳为寻址单位）。
        从历史恢复（from_api_format）时 add_timestamp=False，避免二次加戳。

        Args:
            content: 用户消息内容（str 或 OpenAI 多模态 content part 列表；
                     多模态列表不参与合并，独立成消息）
            merge: 是否允许合并到上一条user消息（同一迭代内合并多条info，
                    跨迭代禁止合并以保护上下文前缀缓存）
            add_timestamp: 是否在正文前添加时间戳（从历史恢复时应为False）
        """
        if (
            merge
            and not isinstance(content, list)
            and self._messages
            and self._messages[-1]["role"] == "user"
            and isinstance(self._messages[-1].get("content"), str)
            and (len(self._messages) - 1) >= self._user_merge_floor
        ):
            # 同一迭代内的user消息合并
            self._messages[-1]["content"] += "\n" + content
        else:
            if add_timestamp and content:
                content = self._prefix_text(content, f"{self._now_ts()} ")
            self._messages.append({"role": "user", "content": content})

    _THINKING_MAX_LINES = 300  # 非 DeepSeek 保留最后 N 行 thinking

    def _trim_thinking(self, thinking: str, max_lines: int = 300) -> str:
        """截断 thinking 内容，保留最后 max_lines 行，头部添加截断提示"""
        if not thinking:
            return thinking
        lines = thinking.split("\n")
        if len(lines) <= max_lines:
            return thinking
        # 保留最后 max_lines 行，头部添加截断提示
        truncated_count = len(lines) - max_lines
        template = load_config().llm.prompts.thinking_truncated
        result = (
            template.format(truncated_count=truncated_count) + "\n" + "\n".join(lines[-max_lines:])
        )
        return result

    def add_thinking(self, thinking: str, is_deepseek: bool = False) -> None:
        """添加思考内容到历史

        使用标准 reasoning_content 字段存储，兼容所有大模型 API。

        🔧 事务#3653/#3657：reasoning_content 不带可见的时间戳/标记头部（模型会把渲染回
        prompt 的 reasoning 当作可续写格式模仿，导致逐轮嵌套）；同一轮的思考用该轮
        assistant 消息 "[ts] output:" 头部的时间戳 + part=thinking 寻址。模型回显在开头的
        头部链在入历史前剥离。

        Args:
            thinking: thinking 文本内容
            is_deepseek: 是否为 DeepSeek（DeepSeek 保留完整 thinking，其他截断到最后300行）
        """
        # 先剥离回显头部再截断（截断会在头部前置提示，导致回显头部不在开头而漏剥）
        thinking = self._strip_echoed_headers(thinking)
        if not thinking:
            return
        # 非 DeepSeek 截断到最后 300 行
        if not is_deepseek:
            thinking = self._trim_thinking(thinking, max_lines=self._THINKING_MAX_LINES)
        if not thinking:
            return
        # 存储为标准格式
        msg = {"role": "assistant", "reasoning_content": thinking, self._THINKING_ONLY: True}
        self._messages.append(msg)

    def add_assistant(
        self, content: str, tool_calls: list[Any] | None = None, _reasoning: str = ""
    ) -> None:
        """添加助手消息

        🔧 事务#3653/#3657/#3659：assistant 消息（content 与 _reasoning）不带任何可见
        时间戳/标记——模型会模仿自身轮次上的时间戳头部，回显并幻觉时间戳，陷入复读循环
        （#3657 嵌套链 / #3659 "I am repeating myself..."）。compact 精简 assistant 的
        输出/思考用"锚点 ts"寻址（该轮之后最近一条带时间戳消息的 ts + part=thinking/output）。
        模型回显在 content/_reasoning 开头的头部链先剥离，防止污染历史。

        Args:
            content: 助手消息内容
            tool_calls: 工具调用列表
            _reasoning: reasoning_content 内容（与 tool_calls 合并到同一条消息）
        """
        content = self._strip_echoed_headers(content) if isinstance(content, str) else content
        msg = {"role": "assistant", "content": content}
        if tool_calls:
            msg["tool_calls"] = [
                tc.to_api_format() if hasattr(tc, "to_api_format") else tc for tc in tool_calls
            ]
        if _reasoning:
            msg["reasoning_content"] = self._strip_echoed_headers(_reasoning)
        self._messages.append(msg)

    def replace_tool_call_arguments(self, tool_call_id: str, arguments: dict[str, Any]) -> bool:
        """把指定 tool_call 在历史 assistant 消息中的参数替换为 arguments

        用于超长参数占位（参数超长被拒绝/目的超长被拒绝）和错误调用的参数截断，
        避免超长参数每次请求都占用上下文。

        Args:
            tool_call_id: 工具调用ID
            arguments: 新参数（将按历史存储格式序列化为 function.arguments）

        Returns:
            是否找到并替换
        """
        if not tool_call_id:
            return False
        serialized = json.dumps(arguments, ensure_ascii=False)
        for msg in reversed(self._messages):
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id") == tool_call_id:
                    tc.setdefault("function", {})["arguments"] = serialized
                    return True
        return False

    def add_tool_result(
        self,
        tool_call_id: str,
        tool_name: str,
        content: str | list,
        *,
        add_timestamp: bool = True,
    ) -> None:
        """添加工具结果消息

        Args:
            tool_call_id: 工具调用ID
            tool_name: 工具名称
            content: 结果内容（str 或 OpenAI 多模态 content part 列表，
                     如 read 工具返回的图片/PDF附件）
            add_timestamp: 是否在内容前添加时间戳（从历史恢复时应为False）
        """
        if add_timestamp:
            timestamp = datetime.now().strftime("[%Y-%m-%d %H:%M:%S]")
            if isinstance(content, str):
                content = f"{timestamp} {content}"
            elif isinstance(content, list):
                # 多模态：时间戳写入首个text part（无text part则前置一个）
                text_part = next(
                    (p for p in content if isinstance(p, dict) and p.get("type") == "text"), None
                )
                if text_part is not None:
                    text_part["text"] = f"{timestamp} {text_part.get('text', '')}"
                else:
                    content = [{"type": "text", "text": timestamp}] + list(content)
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": tool_call_id,
                "name": tool_name,
                "content": content,
            }
        )

    def find_tool_result(self, tool_name: str, reverse=False) -> int:
        if reverse:
            i = len(self._messages) - 1
            while i > 0:
                if "name" in self._messages[i] and self._messages[i]["name"] == tool_name:
                    return i
                i -= 1
        else:
            i = 0
            while i < len(self._messages):
                if "name" in self._messages[i] and self._messages[i]["name"] == tool_name:
                    return i
                i += 1
        return -1

    # compact工具精简后replace为空时的回退占位文案（事务#2114，单一事实源）
    _COMPACTED_PLACEHOLDER = "内容已由compact工具精简。"

    # 事务#3276：预期节省字符数超过该阈值时，精简窗口放宽到最多8次迭代
    _COMPACT_BIG_SAVINGS_CHARS = 60_000
    _COMPACT_BIG_SAVINGS_MAX_ITERATIONS = 8

    @staticmethod
    def _content_text(content) -> str:
        """提取消息content的纯文本（多模态列表取text part拼接）"""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(p.get("text", ""))
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        return str(content) if content else ""

    def _compact_window_iterations(self) -> int:
        """compact可精简窗口的迭代批次数N（事务#2521，热更新读取配置）

        读取 llm.compact_window_iterations（默认3，peng.json可配）；
        非法值回退3，钳制下限1（1=仅上一轮迭代的原始行为）。
        """
        try:
            n = int(getattr(load_config().llm, "compact_window_iterations", 3))
        except Exception:
            n = 3
        return max(1, n)

    def _compact_free_window_iterations(self) -> int:
        """compact 不限制远迭代的总迭代数阈值（llm.compact_free_window_iterations，默认16）

        🔧 事务#4368（风主#17805）：history 总迭代次数小于该值时，compact 按id/ts精简
        放开迭代窗口起点限制。peng.json llm 内可调；非法值回退16；<0钳制0（等价关闭）。

        Returns:
            阈值（迭代次数）
        """
        try:
            n = int(
                getattr(
                    load_config().llm, "compact_free_window_iterations", 16
                )
            )
        except Exception:
            n = 16
        return max(0, n)

    def _compact_window_unlimited(self) -> bool:
        """当前是否放开 compact 迭代窗口起点限制（事务#4368）

        history 总迭代次数 < llm.compact_free_window_iterations 时为真：事务早期上下文短、
        前缀缓存价值低，而模型刚读过的远迭代长结果往往正是要精简的对象，3批窗口在早期
        会频繁误拦。放开后窗口起点覆盖全部历史迭代；当前迭代终点边界不变（当前迭代的
        工具结果模型尚未见过，仍不可精简）。

        Returns:
            True=不限制远迭代（窗口起点钳制到历史开头）
        """
        return self._total_iterations < self._compact_free_window_iterations()

    def get_compact_window(
        self, n: int | None = None, *, unlimited: bool = False
    ) -> tuple[int, int] | None:
        """获取compact可精简窗口的消息索引范围 [start, end)（事务#2114；事务#2521放宽为最近N批迭代）

        end = 最后一次mark（当前迭代的消息——含正在执行的工具批次——全部在其后，
        天然被排除）；start = 最近第N批工具结果所在迭代的起始边界
        （N = llm.compact_window_iterations，默认3，peng.json可配；N=1 即原始
        "仅上一轮迭代"行为）。

        从模型视角，窗口覆盖"最近N批工具结果所在的迭代"：中间隔着的无工具
        空转迭代（空响应重试/纯文本轮/中断跳过等）不产生工具结果，不应把窗口
        顶到错过最近批次；而更早批次的内容（隔着超过N次真实工具迭代）不允许
        精简（"不得跨迭代compact"，同时保护上下文前缀缓存）。

        🔧 事务#3653：批次按"迭代"计而非按 tool 消息条数计——原实现倒序数第N条
        tool 消息，并行工具调用一批产生多条 tool 消息时窗口被压缩到不足N个迭代
        （实测一批7条结果时N=3只剩最后一批），违背"最近N次迭代"语义。现按mark
        划分的迭代区间倒序扫描，数到第N个含 tool 消息的区间为止。

        🔧 事务#4368（风主#17805）：unlimited=True 时不限制远迭代——start 钳制到 0，
        覆盖全部历史迭代（调用方按 _compact_window_unlimited 决定：history 总迭代数
        < llm.compact_free_window_iterations，默认16）。end 不变：当前迭代的结果模型
        尚未见过，仍不可精简。无工具结果时仍返回 None。

        Args:
            n: 窗口包含的最近工具迭代批次数（None=读配置 llm.compact_window_iterations）
            unlimited: True=放开起点限制，覆盖全部历史迭代（终点边界不变）

        Returns:
            (start, end)：可精简的消息索引范围（已按当前消息数钳制）；
            None：无迭代边界或历史中尚无工具结果
        """
        if not self._iteration_marks:
            return None
        end = min(self._iteration_marks[-1], len(self._messages))
        if end <= 0:
            return None
        # 🔧 事务#4368：不限制远迭代——起点钳制到历史开头，终点（当前迭代边界）不变
        if unlimited:
            if not any(m.get("role") == "tool" for m in self._messages[:end]):
                return None  # 历史中尚无工具结果
            return (0, end)
        if n is None:
            n = self._compact_window_iterations()
        # 当前迭代之前的各迭代起点（递增），倒序逐区间检查是否含 tool 消息
        prev_marks = [m for m in self._iteration_marks if m < end]
        start = None
        batches = 0
        for idx in range(len(prev_marks) - 1, -1, -1):
            seg_start = prev_marks[idx]
            seg_end = prev_marks[idx + 1] if idx + 1 < len(prev_marks) else end
            if any(self._messages[k].get("role") == "tool" for k in range(seg_start, seg_end)):
                batches += 1
                start = seg_start
                if batches >= n:
                    break
        if start is not None:
            if batches >= n:
                return (start, end)
            # 保留的迭代区间内不足N批：若最旧mark之前还有 tool 消息（第N批所在的mark
            # 已被截断挤出），钳制到最旧保留mark（纳入全部保留迭代，宁宽勿漏，
            # 与事务#2521原语义一致）；更早的远古内容仍不放开（需模型加 force）
            if not any(m.get("role") == "tool" for m in self._messages[: prev_marks[0]]):
                return (start, end)
            return (prev_marks[0], end)
        if not any(m.get("role") == "tool" for m in self._messages[:end]):
            return None  # 历史中尚无工具结果
        if not prev_marks:
            return None  # 恢复的历史尚无迭代边界（首次mark即为当前迭代）：无可精简窗口
        # 保留的迭代区间内无 tool 消息但更早有：恢复的历史（tool消息全在首个mark之前）
        # 或被空转挤出——不放开远古历史（破坏前缀缓存保护），需模型加 force
        return (prev_marks[0], end)


    def compact_by_id(self, compact_id: str, replace: str, force: bool = False) -> tuple[bool, str]:
        """按id精简最近N批迭代内的工具返回结果（事务#2114；事务#2521窗口放宽为N批）

        只允许精简最近N批工具结果所在迭代（N=llm.compact_window_iterations，
        默认3，见get_compact_window；事务#3276：预期节省>60K字符时放宽到最多8批）：
        命中的 tool 消息 content 整体替换为精简文字（同时清除多模态附件part，
        节省视觉token），不改动 assistant 消息中的 tool_calls 与参数。
        更早批次的结果禁止精简（不得跨迭代compact，保护上下文前缀缓存）。
        replace 为空/纯空白时回退为占位文案。

        🔧 事务#3653：force=True 时无视迭代窗口的起点限制——由大模型自行判断
        窗口外的旧结果是否属于"有混淆判断风险的垃圾上下文"（已被推翻/过时的
        结论、会误导当前判断的信息），确有风险时强制精简，代价是该位置之后的
        上下文前缀缓存失效。force 不放开的两条边界不变：当前迭代的工具结果
        （模型尚未见过，id只能是猜的）与 compact 自身结果（防假目标）。

        🔧 事务#4368（风主#17805）：history 总迭代数 < llm.compact_free_window_iterations
        （默认16）时不限制远迭代的 id——窗口起点放开到历史开头（_compact_window_unlimited），
        远迭代结果无需 force 即可精简；终点边界（当前迭代）不变。

        Args:
            compact_id: 4位数字ID（来自工具结果末尾compact提示中的 "id xxxx"）
            replace: 替换文字（精简摘要或"无用信息"等标记）
            force: True=无视迭代窗口限制强制精简更早迭代的工具结果（跨迭代）

        Returns:
            (是否成功, 说明文本)
        """
        compact_id = str(compact_id).strip()
        if not re.fullmatch(r"\d{4}", compact_id):
            return False, f"错误：id必须为4位数字（收到 '{compact_id}'）。"
        replace = str(replace)
        if not replace.strip():
            replace = self._COMPACTED_PLACEHOLDER
        marker = f"id {compact_id}"

        # 🔧 事务#2521防假目标：只匹配非compact工具的结果消息。compact自身的结果
        # （尤其是"未找到 id XXXX"错误消息文本）天然含有marker子串，若不排除会
        # 被下一轮重试的同id精简命中——"虚假成功"（如65字符错误消息被替换成更长
        # 的replace文本），真正想精简的大结果纹丝不动（事务#2520实测1066/1047）。
        def _is_compactable_target(msg: dict) -> bool:
            return msg.get("role") == "tool" and msg.get("name") != "compact"

        # 🔧 事务#3276：先全历史定位目标结果，按预期节省字符数决定窗口宽度：
        # 预期节省 > 60K 字符时窗口放宽到最多8次迭代（默认N=3）
        # 🔧 事务#3653：倒序取最后一条命中（最新的结果）。恢复的历史中可能残留上一轮
        # 运行的同 id 提示（引擎重启后 id 从 1000 重新分配），取最早命中会命中旧结果
        # 而误判"不在窗口内"（事务#3653 resume 实测）；与 compact_by_ts 的"取最后一条"一致。
        target_idx = -1
        target_len = 0
        for i in range(len(self._messages) - 1, -1, -1):
            msg = self._messages[i]
            if _is_compactable_target(msg) and marker in self._content_text(msg.get("content")):
                target_idx = i
                target_len = len(self._content_text(msg.get("content")))
                break
        if target_idx < 0:
            return (
                False,
                # 🔧 事务#2521：id#XXXX格式不构成marker
                f"错误：未找到 id#{compact_id} 对应的工具结果。请核对工具结果末尾提示中的4位数字ID。",
            )

        n_eff = self._compact_window_iterations()
        if target_len - len(replace) > self._COMPACT_BIG_SAVINGS_CHARS:
            n_eff = max(n_eff, self._COMPACT_BIG_SAVINGS_MAX_ITERATIONS)
        # 🔧 事务#4368：总迭代数不足阈值时不限制远迭代（起点放开到历史开头，终点不变）
        unlimited = self._compact_window_unlimited()
        window = self.get_compact_window(n_eff, unlimited=unlimited)
        # 终点边界：当前迭代（最后一次mark之后）的工具结果模型尚未见过，force 也不放开；
        # 无mark时（无当前迭代概念）终点取历史末尾
        end = (
            min(self._iteration_marks[-1], len(self._messages))
            if self._iteration_marks
            else len(self._messages)
        )
        # 🔧 事务#3214：目标结果字符数与实际迭代偏移量（供统计展示）
        offset = sum(1 for m in self._iteration_marks if m > target_idx)
        in_window = window is not None and window[0] <= target_idx < window[1]
        # 🔧 事务#3653：force 仅放开起点限制（更早迭代，含恢复的历史尚无窗口边界的情形），
        # 终点边界（当前迭代）不放开
        forced = force and not in_window and target_idx < end
        if window is None and not forced:
            return (
                False,
                "错误：当前不存在可精简的上一轮迭代内容。"
                + (
                    "如该工具结果属于有混淆判断风险的垃圾上下文，可加 force=true 强制精简"
                    "（无视迭代窗口限制，代价：该位置之后的上下文前缀缓存失效）。"
                    if target_idx < end
                    else ""
                ),
            )

        if in_window or forced:
            msg = self._messages[target_idx]
            msg["content"] = replace
            logger.info(
                f"[MessageHistory] compact工具已精简"
                f"{'迭代窗口外(force强制)' if forced else '迭代窗口内'}工具结果 "
                f"id={compact_id} (消息#{target_idx}, 原{target_len}字符, 偏移{offset}次迭代)"
            )
            # 成功消息前缀"已精简：id X 对应的工具返回结果，从A字符精简到B字符"是
            # 事务详情页统计解析（_task_impl._COMPACT_OK_RE）的契约，force说明只能追加在后
            note = (
                f"（force强制精简：位于{n_eff}次迭代窗口之外（偏移{offset}次迭代），"
                f"该位置之后的上下文前缀缓存已失效）"
                if forced
                else ""
            )
            return (
                True,
                f"已精简：id {compact_id} 对应的工具返回结果，"
                f"从{target_len}字符精简到{len(replace)}字符{note}。",
            )
        # 窗口内未命中：区分"id不存在"与"存在但不在精简窗口内"两种情况，给出精确报错
        # 🔧 事务#3653：更早迭代的结果提示可用force强制精简（由模型判断混淆风险）；
        # 当前迭代（offset=0）的结果模型尚未见过，force也无能为力，不给提示
        force_hint = (
            "如该内容属于有混淆判断风险的垃圾上下文（已被推翻/过时的结论、会误导当前判断的信息），"
            "可加 force=true 强制精简，无视迭代窗口限制（代价：该位置之后的上下文前缀缓存失效）。"
            if target_idx < end
            else ""
        )
        return (
            False,
            f"错误：id#{compact_id} 对应的工具结果（{target_len}字符，偏移{offset}次迭代）"
            f"不在最近{n_eff}次迭代精简窗口内（消息#{target_idx}），"
            f"禁止跨迭代清理。只能精简最近{n_eff}次迭代中带compact提示的工具结果。{force_hint}",
        )

    def compact_by_ts(
        self, ts: str, part: str | None, replace: str, force: bool = False
    ) -> tuple[bool, str]:
        """按消息开头的时间戳（+ 部位）精简上下文内容（事务#3653/#3657/#3659）

        上下文中每条 user/tool 消息正文开头带 "[YYYY-MM-DD HH:MM:SS] "；assistant 消息
        不带任何可见时间戳/标记（事务#3657/#3659 事故：模型会模仿自身轮次上的时间戳头部，
        在思考/正文里回显并幻觉时间戳，进而陷入"复读"循环，严重时思考退化为
        "I am repeating myself..."）：
        - part=user：ts 匹配的 user 消息正文（整条替换，多模态附件一并清除）
        - part=tool：ts 匹配的工具结果（同秒并行结果不唯一时取最后一条；工具结果优先用 id 寻址）
        - part=thinking / part=output：assistant 无可见时间戳，用"锚点"定位——ts 取该轮
          之后最近一条带时间戳消息（工具结果或 user 消息）的时间戳，向前跳过 tool 消息
          取该轮的 assistant 消息：thinking 替换其 reasoning_content（或紧邻其前的
          thinking-only 消息），output 替换其 content
        - part 缺省：按 ts 匹配 user/tool 消息正文
        ts 精确到秒或分钟（"2026-12-22 04:30" 匹配该分钟内任意秒），多个候选取最后一条。
        替换后 user/tool 正文保留原时间戳；assistant 输出/思考为纯文本（不带头部）。
        窗口语义：非 force 仅限最近N批迭代窗口内（与 compact_by_id 一致）；force 无限制
        （含当前迭代注入的 user 消息——模型已见过且知道其时间戳）。

        Args:
            ts: 锚点消息（user/tool）开头的时间戳（可带方括号，精确到秒或分钟）
            part: 部位 user/thinking/output/tool（缺省=user/tool 正文）
            replace: 替换文字（精简摘要或"无用信息"等标记）
            force: True=无视迭代窗口限制强制精简

        Returns:
            (是否成功, 说明文本)
        """
        ts_norm = str(ts or "").strip().strip("[]").strip().replace("T", " ")
        if not self._COMPACT_TS_RE.match(ts_norm):
            return False, (
                f"错误：ts 格式应为 [YYYY-MM-DD HH:MM:SS] 或 [YYYY-MM-DD HH:MM]（收到 '{ts}'）。"
            )
        part_norm = (part or "").strip().lower()
        if part_norm and part_norm not in self._COMPACT_PARTS:
            return False, f"错误：part 只能为 user/thinking/output/tool（收到 '{part}'）。"
        part_label = part_norm or "正文"
        replace = str(replace)
        if not replace.strip():
            replace = self._COMPACTED_PLACEHOLDER
        marker = f"[{ts_norm}"

        # 全历史定位候选：倒序扫描，记住最后一条命中并统计命中数（同秒并行结果等）
        target_idx = -1
        target_field = ""
        target_len = 0
        target_ts = ""
        matches = 0
        if part_norm in ("thinking", "output"):
            # assistant 无可见时间戳：以该轮之后最近一条带时间戳消息（user/tool）为锚点，
            # 向前跳过 tool 消息取该轮的 assistant 消息
            anchors = [
                i
                for i, m in enumerate(self._messages)
                if m.get("role") in ("user", "tool")
                and self._content_text(m.get("content")).startswith(marker)
            ]
            matches = len(anchors)
            for anchor in reversed(anchors):
                atext = self._content_text(self._messages[anchor].get("content"))
                a = anchor - 1
                while a >= 0 and self._messages[a].get("role") == "tool":
                    a -= 1
                if a < 0:
                    continue
                am = self._messages[a]
                if part_norm == "output":
                    if (
                        am.get("role") == "assistant"
                        and not am.get(self._THINKING_ONLY)
                        and am.get("content")
                    ):
                        target_idx, target_field = a, "content"
                        target_len = len(self._content_text(am["content"]))
                        target_ts = atext[: atext.index("]") + 1]
                        break
                else:  # thinking
                    if (
                        am.get("role") == "assistant"
                        and not am.get(self._THINKING_ONLY)
                        and "reasoning_content" in am
                    ):
                        target_idx, target_field = a, "reasoning_content"
                        target_len = len(am.get("reasoning_content") or "")
                        target_ts = atext[: atext.index("]") + 1]
                        break
                    if (
                        a > 0
                        and self._messages[a - 1].get("role") == "assistant"
                        and self._messages[a - 1].get(self._THINKING_ONLY)
                    ):
                        target_idx, target_field = a - 1, "reasoning_content"
                        target_len = len(self._messages[a - 1].get("reasoning_content") or "")
                        target_ts = atext[: atext.index("]") + 1]
                        break
        else:
            for i in range(len(self._messages) - 1, -1, -1):
                msg = self._messages[i]
                role = msg.get("role")
                if role == "user" and part_norm in ("", "user"):
                    field = "content"
                elif role == "tool" and part_norm in ("", "tool"):
                    field = "content"
                else:
                    continue
                text = self._content_text(msg.get(field))
                if not text.startswith(marker):
                    continue
                matches += 1
                if target_idx < 0:
                    target_idx, target_field, target_len = i, field, len(text)
                    target_ts = text[: text.index("]") + 1]  # 原始秒级时间戳 "[...]"
        if target_idx < 0:
            if part_norm in ("thinking", "output"):
                return False, (
                    f"错误：未找到时间戳 [{ts_norm}] 对应轮次的{part_label}消息。"
                    f"assistant 消息不带时间戳：part=thinking/output 需用该轮之后最近一条带时间戳"
                    f"消息（工具结果或 user 消息）的 ts 定位。"
                )
            return False, (
                f"错误：未找到时间戳 [{ts_norm}] 开头的{part_label}消息。"
                f"请核对消息开头的时间戳（精确到秒或分钟）与 part（user/thinking/output/tool）；"
                f"无时间戳的旧消息不能按ts精简，工具结果请用 id 寻址。"
            )

        n_eff = self._compact_window_iterations()
        if target_len - len(replace) > self._COMPACT_BIG_SAVINGS_CHARS:
            n_eff = max(n_eff, self._COMPACT_BIG_SAVINGS_MAX_ITERATIONS)
        # 🔧 事务#4368：总迭代数不足阈值时不限制远迭代（起点放开到历史开头，终点不变）
        unlimited = self._compact_window_unlimited()
        window = self.get_compact_window(n_eff, unlimited=unlimited)
        offset = sum(1 for m in self._iteration_marks if m > target_idx)
        in_window = window is not None and window[0] <= target_idx < window[1]
        # 🔧 事务#3653：force 无限制（模型已见过的任意消息，含恢复的历史尚无窗口边界的情形）；
        # 非 force 限窗口内
        forced = force and not in_window
        if not in_window and not force:
            if window is None:
                return (
                    False,
                    "错误：当前不存在可精简的上一轮迭代内容。"
                    "如该内容属于有混淆判断风险的垃圾上下文，可加 force=true 强制精简"
                    "（无视迭代窗口限制，代价：该位置之后的上下文前缀缓存失效）。",
                )
            return (
                False,
                f"错误：[{ts_norm}] {part_label}消息（{target_len}字符，偏移{offset}次迭代）"
                f"不在最近{n_eff}次迭代精简窗口内（消息#{target_idx}），禁止跨迭代清理。"
                f"如该内容属于有混淆判断风险的垃圾上下文（已被推翻/过时的结论、会误导当前判断的信息），"
                f"可加 force=true 强制精简，无视迭代窗口限制（代价：该位置之后的上下文前缀缓存失效）。",
            )

        # 执行替换：user/tool 保留原时间戳；assistant 输出/思考为纯文本（不带头部）
        msg = self._messages[target_idx]
        if msg.get("role") == "assistant":
            new_text = replace
        else:
            new_text = f"{target_ts} {replace}"
        msg[target_field] = new_text
        logger.info(
            f"[MessageHistory] compact工具已精简{'迭代窗口外(force强制)' if forced else '迭代窗口内'}"
            f"消息 ts={target_ts} part={part_label} (消息#{target_idx}, 原{target_len}字符, 偏移{offset}次迭代)"
        )
        multi_note = f"（同时间戳命中{matches}条，已精简最后一条）" if matches > 1 else ""
        forced_note = (
            f"（force强制精简：位于{n_eff}次迭代窗口之外（偏移{offset}次迭代），"
            f"该位置之后的上下文前缀缓存已失效）"
            if forced
            else ""
        )
        return (
            True,
            f"已精简：{target_ts} {part_label}消息（消息#{target_idx}），"
            f"从{target_len}字符精简到{len(new_text)}字符{multi_note}{forced_note}。",
        )

    def from_api_format(self, messages):
        """从 API 格式加载消息，兼容旧格式（@思考记录：前缀）和标准格式（reasoning_content）"""
        self.clear()
        for msg in messages:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "system":
                self.add_system(content)
            elif role == "user":
                # 🔧 事务#3328：copy模式持久化格式为[system, user副本(全等), ...]，
                # 恢复时跳过该副本（首条user且内容与_system_message完全相同），
                # 后续to_api_format按当前配置重新复制，避免恢复后副本重复。
                if (
                    self._system_message
                    and not self._messages
                    and isinstance(content, str)
                    and content == self._system_message.get("content")
                ):
                    continue
                # 🔧 事务#3328：on模式持久化的首条user是系统提示词（_system_message
                # 为空）：独立成消息并把_user_merge_floor提升到1，禁止后续恢复
                # 及运行期的user消息合并进来（保持系统提示词独立成条，避免
                # 与真实用户输入混合破坏"用户提示词第一项"语义）
                if not self._messages and not self._system_message and isinstance(content, str):
                    self._messages.append({"role": "user", "content": content})
                    self._user_merge_floor = 1
                    continue
                # content 可能为多模态列表（list[dict]），add_user 直接透传（不合并）
                # 🔧 事务#3653：持久化内容已含时间戳/标记，恢复时不加戳
                self.add_user(content, merge=not isinstance(content, list), add_timestamp=False)
            elif role == "assistant":
                tool_calls = msg.get("tool_calls")
                reasoning = msg.get("reasoning_content", "")
                # 🔧 事务#3657：清洗事故期间写入的嵌套头部（thinking 不带头部；正文保留首个 output 头部）
                content, reasoning = self._normalize_restored_assistant(content, reasoning)
                if reasoning and not tool_calls and not content:
                    # 纯 thinking 消息（标准格式）
                    self._messages.append(
                        {
                            "role": "assistant",
                            "reasoning_content": reasoning,
                            self._THINKING_ONLY: True,
                        }
                    )
                elif reasoning and tool_calls:
                    # 带工具调用 + thinking 的合并消息
                    self._messages.append(
                        {
                            "role": "assistant",
                            "content": content,
                            "tool_calls": tool_calls,
                            "reasoning_content": reasoning,
                        }
                    )
                elif reasoning and content:
                    # 带 thinking 但无 tool_calls：拆分为 thinking + assistant
                    self._messages.append(
                        {
                            "role": "assistant",
                            "reasoning_content": reasoning,
                            self._THINKING_ONLY: True,
                        }
                    )
                    self._messages.append({"role": "assistant", "content": content})
                else:
                    # 无 reasoning 的普通 assistant 消息（最常见情况）
                    # 必须保留 tool_calls，否则后续 tool 消息找不到前驱
                    msg_dict: dict = {"role": "assistant", "content": content}
                    if tool_calls:
                        msg_dict["tool_calls"] = tool_calls
                    self._messages.append(msg_dict)
            elif role == "tool":
                self.add_tool_result(
                    msg.get("tool_call_id", ""), msg.get("name", ""), content, add_timestamp=False
                )

    def clear_all_thinking(self, keep_recent: int = 0) -> tuple[bool, str]:
        """清空全历史 assistant 消息的思考内容（reasoning_content 整体置空串；事务#3679，风主#17302）

        上下文达 compact_hint_high_ratio 提醒后，模型先把重要决策依据与结论记入 checklist，
        再用本操作一次性清空全部历史思考（逐条按 ts+part=thinking 寻址成本高）。保留思考模式
        （thinking_type="thinking" 或 preserve_thinking=true）下 reasoning_content 每轮随请求
        回传、累计体积可观，清空后直接减少请求 token。
        - 只把 reasoning_content 的值置为 ""，不删键、不删消息、不动 content/tool_calls：
          glm/DeepSeek 严格思考模式要求带 tools 请求中每条 assistant 消息都携带
          reasoning_content 字段（空串可接受，缺失 400，见 to_api_format）；thinking-only
          消息保留（非保留模式序列化本就跳过，保留模式合并到下一条 assistant 或独立输出）
        - 不受迭代窗口限制：思考内容不承载工具契约，当前迭代（正在产出本轮工具调用）的
          思考一并清空——模型须先输出正式内容总结/记入 checklist，思考不再需要
        - 🔧 事务#3938（风主#17490/#17558）：keep_recent>0 时保留最近 keep_recent 条**带思考的**
          assistant 消息不清（含 thinking-only）。实测 Qwen（qwen4-35b/seppia）在工具循环中
          是否思考由历史最近若干条 assistant 是否带思考决定（in-context 模式延续）：全部清空
          后历史成为"从不思考、直接调工具"的示范，模型延续该模式，此后每轮
          reasoning_tokens=0 且自我强化永不恢复（#3936/#3995/#3996 三例实锤）。
          死循环干预（_break_reasoning_priming）须删掉全部 priming 样本，调用时 keep_recent=0。

        Args:
            keep_recent: 保留最近多少条带思考的 assistant 消息不清（0=全部清空）

        Returns:
            (是否清空了内容, 说明文本)。成功文案以"已清空全部历史思考内容"开头，
            并含"从N字符清空到M字符"（M=保留的思考锚点字符数，无锚点时为 0；
            cli._task_impl._COMPACT_OK_CLEAR_RE 统计契约，事务#4025）
        """
        keep_recent = max(int(keep_recent or 0), 0)
        # 从尾向头收集带思考的 assistant 索引，前 keep_recent 条受保护
        protected: set[int] = set()
        if keep_recent:
            found = 0
            for i in range(len(self._messages) - 1, -1, -1):
                m = self._messages[i]
                if m.get("role") == "assistant" and m.get("reasoning_content"):
                    protected.add(i)
                    found += 1
                    if found >= keep_recent:
                        break
        count = 0
        saved = 0
        kept = 0
        kept_chars = 0
        before_est = self.estimate_tokens(thinking_type="thinking")  # 含思考口径的精简前估算
        for i, m in enumerate(self._messages):
            if m.get("role") == "assistant" and m.get("reasoning_content"):
                if i in protected:
                    kept += 1
                    kept_chars += len(m["reasoning_content"])
                    continue
                saved += len(m["reasoning_content"])
                count += 1
                m["reasoning_content"] = ""
        if not count:
            self._last_clear_thinking_est = None
            return (
                False,
                "历史中无需清空的思考内容（assistant 消息均无 reasoning_content 或已清空）。",
            )
        self._last_clear_thinking_est = {
            "before": before_est,
            "after": self.estimate_tokens(thinking_type="thinking"),
        }
        kept_note = f"（保留最近 {kept} 条/{kept_chars}字符作为思考模式锚点）" if kept else ""
        return (
            True,
            f"已清空全部历史思考内容：{count} 条 assistant 消息的 reasoning_content，"
            f"从{saved}字符清空到{kept_chars}字符{kept_note}。",
        )

    def to_api_format(
        self,
        thinking_type: str | None = None,
        vision: bool = False,
        preserve_thinking: bool = False,
        apply_system_prompt_as_user: bool = True,
        thinking_persistence: bool = True,
    ) -> list[dict]:
        """转换为 API 格式

        Args:
            thinking_type: 当前 provider 的 thinking 处理类型
                - "thinking" (DeepSeek/OpenAI): reasoning_content 字段
                - None/其他 (如 "glm"): 不输出 reasoning_content（直接忽略 thinking 消息）
                  实测 GLM5.2 等不会复用 history 中的 thinking 内容，总是重新思考，
                  所以转换为 content 只是浪费上下文 token，不如直接跳过
            vision: 当前 provider 是否支持多模态（vision）
                - True: 保留 user 消息中的多模态 content part 列表
                - False: 将多模态列表降级为纯文本（提取 text part，保留提示文字）
            preserve_thinking: 是否保留思考内容（事务#2111，qwen 系列可选）
                - True: 非 "thinking" 风格（如 qwen/chat_template_kwargs）也保留
                  reasoning_content。实机验证 swift/llama.cpp 后端会把 assistant
                  消息中的 reasoning_content 渲染回 prompt（模型可复用上轮思考），
                  代价是消耗额外输入 token，故默认 False 剥离以节省 token
            thinking_persistence: provider 配置 thinking_persistence（默认 True）。
                thinking_type="thinking" 时是否把历史 reasoning_content 回传给模型：
                - True: DeepSeek 风格，API 要求所有 assistant 消息携带该字段，始终保留
                - False: GLM-5.x 等——响应带 reasoning_content 字段但实测不复用历史思考，
                  回传只会让模型被自身退化思考 priming 复读（事务#3875 根治#3874
                  "I'm repeating myself..." 144 轮字节级相同死循环），与 thinking_type=None
                  同款路径剥离
            apply_system_prompt_as_user: 是否应用 llm.system_prompt_as_user 转换
                （事务#3328，默认 True=发送API请求与持久化to_context均应用）：
                - "on": 系统提示词改为上下文用户提示词第一项（不发送 system role）
                - "copy": system role 保留，同时复制一份为第一条 user 消息
                - "off": 原行为（仅 system role）
                持久化同样应用转换（task.context 首条即转换后形态）；copy 模式
                的副本经 from_api_format 恢复时去重（首条 user 与 _system_message
                全等时跳过），再序列化重新复制，不会重复。

        输出规则：
        1. 纯 thinking 消息（_thinking_only=True）：
            - 保留模式（thinking_type="thinking" 或 preserve_thinking=True）时，
              如果下一条是 assistant 消息则合并（后端对独立空 content 的 thinking
              消息读不到，合并形式实测有效）；否则独立输出
            - 非保留模式时：跳过（GLM 等不复用 thinking）
        2. 带 reasoning_content 的 assistant + tool_calls 消息：保留模式直接输出，
           非保留模式去掉 reasoning_content
        3. 普通 assistant 消息：直接输出（"thinking" 风格补空串满足 DeepSeek 要求）
        4. user 消息 content 为多模态列表时：按 vision 参数保留或降级
        """
        result = []
        if self._system_message:
            # 🔧 事务#3328：llm.system_prompt_as_user 模式转换（发送API请求与
            # 持久化to_context均应用，上下文第一条即转换后形态，风主查看
            # task.context时user第一项就是系统提示词）：
            # - "on": 系统提示词改为上下文用户提示词第一项（不发送 system role，
            #   等效于 history.add_user 注入到用户提示词最前面）
            # - "copy": system role 保留，同时复制一份为第一条 user 消息
            #   （恢复时 from_api_format 按全等去重，再序列化重新复制不重复）
            # - "off": 原行为（仅 system role）
            system_mode = "off"
            if apply_system_prompt_as_user:
                try:
                    system_mode = load_config().llm.get_system_prompt_as_user_mode()
                except Exception as e:
                    logger.debug(
                        f"[MessageHistory] 读取system_prompt_as_user配置失败(按off处理): {e}"
                    )
            if system_mode == "on":
                result.append({"role": "user", "content": self._system_message.get("content", "")})
            elif system_mode == "copy":
                result.append(self._system_message)
                result.append({"role": "user", "content": self._system_message.get("content", "")})
            else:
                result.append(self._system_message)

        # 是否在序列化中保留思考内容（事务#2111：qwen 系列 preserve_thinking 可选，
        # 默认 False；DeepSeek 风格 "thinking" 因 API 强制要求始终保留）
        # 🔧 事务#3875：thinking_type="thinking" 只决定"响应里 reasoning_content 字段的
        # 解析方式"，是否把历史思考回传给模型还须看 provider 的 thinking_persistence：
        # GLM-5.x 响应同样带 reasoning_content 字段却配置 thinking_persistence=false
        # （实测 GLM 不复用历史思考，每次重新思考），此前仍被逐轮原样回传——一旦某轮
        # 思考退化（#3874 实测：616 字符退化思考原样回传 13 轮、72 字符
        # "I'm repeating myself. Let me stop thinking and give a direct answer now."
        # 原样回传 144 轮，字节级完全相同），模型被自身复读模式 priming，后续每轮
        # thinking 都是同一串模式补全，tool 结果再长也不读，死循环提示全部无效。
        keep_reasoning = bool(preserve_thinking) or (
            thinking_type == "thinking" and thinking_persistence
        )

        # 跟踪最近一次带 tool_calls 的 assistant 在 result 中的索引
        pending_tc_idx = -1
        last_tc_ids = set()

        def _cleanup_unanswered_tool_calls(asst_msg: dict, responded_ids: set):
            """清理 assistant 消息中没有对应 tool 响应的 tool_calls"""
            tool_calls = asst_msg.get("tool_calls", [])
            if not tool_calls:
                return
            # 只保留有响应的 tool_calls
            answered = [tc for tc in tool_calls if tc.get("id") in responded_ids]
            if len(answered) < len(tool_calls):
                logger.debug(
                    f"[MessageHistory] 清理 {len(tool_calls) - len(answered)}/{len(tool_calls)} "
                    f"未响应的 tool_calls"
                )
                if answered:
                    asst_msg["tool_calls"] = answered
                else:
                    # 全部无响应：移除 tool_calls，变为普通 assistant
                    asst_msg.pop("tool_calls", None)

        def _flush_pending_cleanup():
            """在添加新的非 tool 消息之前，清理待处理 assistant 的未响应 tool_calls"""
            nonlocal pending_tc_idx, last_tc_ids
            if pending_tc_idx >= 0 and pending_tc_idx < len(result):
                asst = result[pending_tc_idx]
                if asst.get("role") == "assistant" and "tool_calls" in asst:
                    _cleanup_unanswered_tool_calls(asst, last_tc_ids)
            pending_tc_idx = -1
            last_tc_ids = set()

        i = 0
        while i < len(self._messages):
            msg = self._messages[i]

            # 构建输出消息（过滤内部字段）
            def _clean_output(m: dict) -> dict:
                """去除内部字段，生成干净的 API 输出"""
                out = {}
                for k, v in m.items():
                    if not k.startswith("_"):
                        out[k] = v
                return out

            is_thinking_only = msg.get("role") == "assistant" and msg.get(self._THINKING_ONLY)

            # 🔧 事务#3938（风主#17490）：思考已被清空（clear_all_thinking 置空串，或模型
            # 本轮未产出思考）的 thinking-only 消息在保留模式下同样跳过——否则合并进相邻
            # assistant 会把空串 reasoning_content 注入一条本无思考的消息，独立输出则产生
            # content:"" + reasoning_content:"" 的空 assistant。#3936 实测：clear 后 95 条
            # assistant 带空串 rc，Qwen3.8 模板（preserve_thinking=true）渲染为
            # '<think>\n\n</think>\n\n' 空块——与模板关闭思考时的格式完全相同，连续数十轮
            # 空块把模型 priming 成"不需要思考"，此后再也不输出思考（88 轮新消息 rc 全空）
            if is_thinking_only and not (msg.get("reasoning_content") or "").strip():
                i += 1
                continue

            if is_thinking_only:
                if not keep_reasoning:
                    # 非保留模式：跳过纯 thinking 消息
                    # 实测 GLM5.2 等不会复用转换的 thinking 内容，总是重新思考
                    i += 1
                    continue
                # 保留模式（"thinking" 或 preserve_thinking）：检查是否可以合并到
                # 下一条 assistant 消息（事务#2111实机验证：qwen 后端对独立空
                # content 的 thinking 消息读不到，合并进相邻 assistant 才有效）
                next_msg = self._messages[i + 1] if i + 1 < len(self._messages) else None
                if (
                    next_msg
                    and next_msg.get("role") == "assistant"
                    and not next_msg.get(self._THINKING_ONLY)
                    and "reasoning_content" not in next_msg
                ):
                    # 合并到下一条 assistant 消息（带 tool_calls 或普通消息均合并，
                    # 避免产生两条连续 assistant 消息——DeepSeek 等后端不支持）
                    # 先清理前一条 assistant 的未响应 tool_calls
                    _flush_pending_cleanup()
                    merged = _clean_output(next_msg)
                    merged["reasoning_content"] = msg.get("reasoning_content", "")
                    result.append(merged)
                    if "tool_calls" in next_msg:
                        pending_tc_idx = len(result) - 1
                    i += 2
                    continue
                else:
                    # 独立输出（后面没有可合并的 assistant 消息）
                    _flush_pending_cleanup()
                    out = _clean_output(msg)
                    # 纯 thinking 消息需要 content 字段（DeepSeek 要求）
                    if "content" not in out:
                        out["content"] = ""
                    result.append(out)
                    i += 1
                    continue

            # 带 reasoning_content 的 assistant 消息
            if msg.get("role") == "assistant" and "reasoning_content" in msg:
                _flush_pending_cleanup()
                out = _clean_output(msg)
                if keep_reasoning:
                    # 🔧 事务#3938（风主#17490）：空串 reasoning_content 只在 DeepSeek 风格
                    # （API 强制每条 assistant 携带该字段）保留；qwen/preserve_thinking 路径
                    # 剥离空串键——Qwen3.8 模板对空串渲染 '<think>\n\n</think>\n\n' 空块，
                    # 与关闭思考格式相同，clear_all_thinking 后连续数十轮空块把模型
                    # priming 成不再思考（#3936 实测）。剥离后与模型未思考时的自然形态
                    # 一致（无 rc 键），模板按无思考轮渲染（见 test2111 no_empty_backfill）
                    if not (out.get("reasoning_content") or "").strip() and not (
                        thinking_type == "thinking" and thinking_persistence
                    ):
                        out.pop("reasoning_content", None)
                else:
                    # 非保留模式：去掉 reasoning_content
                    out.pop("reasoning_content", None)
                result.append(out)
                if "tool_calls" in msg:
                    pending_tc_idx = len(result) - 1
                i += 1
                continue

            # tool 消息：必须前一条是带 tool_calls 的 assistant
            if msg.get("role") == "tool":
                if pending_tc_idx >= 0 and pending_tc_idx < len(result):
                    out = _clean_output(msg)
                    # 多模态降级：tool 结果 content 为多模态列表时，
                    # 非 vision provider 降级为纯文本（提取 text part）
                    if not vision and isinstance(out.get("content"), list):
                        from peng.llm.multimodal import strip_multimodal_content

                        out["content"] = strip_multimodal_content(out["content"])
                    result.append(out)
                    # 将 tool_call_id 标记为已响应
                    last_tc_ids.add(msg.get("tool_call_id"))
                else:
                    # 孤立 tool 消息：跳过（历史损坏/compact导致）
                    logger.debug(
                        f"[MessageHistory] 跳过孤立 tool 消息: name={msg.get('name')}, "
                        f"tool_call_id={msg.get('tool_call_id')}"
                    )
                i += 1
                continue

            # 普通 assistant/user/system 消息
            _flush_pending_cleanup()
            out = _clean_output(msg)

            # 多模态降级：user 消息 content 为多模态列表时，
            # 非 vision provider 降级为纯文本（提取 text part）
            if not vision and isinstance(out.get("content"), list):
                from peng.llm.multimodal import strip_multimodal_content

                out["content"] = strip_multimodal_content(out["content"])

            # 🔧 事务#2002：DeepSeek thinking mode 要求 —— 带 tools 参数的请求中，
            # **所有** assistant 消息（含无 tool_calls 的普通消息）都必须携带
            # reasoning_content（空串 "" 可接受，缺失则 400）。官方文档（Tool Calls）：
            # "for requests carrying the tools parameter, the reasoning_content must
            # be fully passed back to the API in all subsequent requests — even for
            # turns where the model did not perform a tool call. If your code does not
            # correctly pass back reasoning_content, the API will return a 400 error."
            # 实测（deepseek-flash）：tool_calls 消息与普通 assistant 消息只要有一个
            # 缺失 reasoning_content 即报 400 "The `reasoning_content` in the thinking
            # mode must be passed back to the API."；补空串 "" 后 200。
            # 事务#1997 事故：report 钩子注入的普通 assistant 消息（"🪝 我需要确认…"）
            # 无 reasoning_content → 下一轮 400 → 换 provider 无法自愈 → 全 provider
            # 失败死循环（20:08~20:19 连续 7 轮）。
            if (
                thinking_type == "thinking"
                and keep_reasoning  # 事务#3875：不回传思考的模型（GLM thinking_persistence=false）走 thinking_type=None 同款路径，不补空串
                and msg.get("role") == "assistant"
                and "reasoning_content" not in msg
                and "reasoning_content" not in out
            ):
                # 尝试回溯合并：检查前一条是否是独立输出的 thinking 消息
                if (
                    result
                    and result[-1].get("role") == "assistant"
                    and result[-1].get("reasoning_content")
                    and not result[-1].get("content")
                    and "tool_calls" not in result[-1]
                ):
                    # 回溯合并：将 reasoning_content 合并到当前 assistant 消息
                    out["reasoning_content"] = result[-1].pop("reasoning_content", "")
                    result.pop()  # 移除独立的 thinking 消息
                else:
                    # 无前置 thinking 可合并（模型直接输出 tool_calls/普通消息无 thinking，
                    # 或钩子注入的 assistant 消息）：补空串满足 DeepSeek API 要求
                    out["reasoning_content"] = ""

            result.append(out)
            if msg.get("role") == "assistant" and "tool_calls" in msg:
                pending_tc_idx = len(result) - 1
            i += 1

        # 尾部清理：最后一条如果是带 tool_calls 的 assistant
        _flush_pending_cleanup()

        return result

    def to_context(
        self,
        thinking_type: str | None = None,
        vision: bool = True,
        preserve_thinking: bool = False,
    ) -> list | dict:
        """转换为可持久化的context格式（包含元数据）

        Args:
            thinking_type: 当前 provider 的 thinking 处理类型
            vision: 持久化默认保留多模态内容（True），上下文恢复后再按
                    当前 provider 决定是否降级
            preserve_thinking: 是否保留思考内容（事务#2111）。持久化与请求
                    序列化使用同一开关：开启时 DB context 中保留 reasoning_content
                    （重启/恢复后模型仍可复用），关闭时剥离节省存储与token

        Returns:
            新格式 dict: {"messages": [...], "_prompt_tokens": N, "_total_tokens_consumed": N}
        """
        return {
            "messages": self.to_api_format(
                thinking_type=thinking_type,
                vision=vision,
                preserve_thinking=preserve_thinking,
                # 🔧 事务#3328：持久化同样应用system_prompt_as_user转换（上下文
                # 第一条就是转换后形态，风主查看task.context时user第一项即系统
                # 提示词）。copy模式的副本经from_api_format恢复时去重（内容与
                # _system_message全等时跳过），再序列化重新复制，不会重复。
            ),
            "_prompt_tokens": self._prompt_tokens,
            "_total_tokens_consumed": self._total_tokens_consumed,
            # 🔧 事务#4368：累计迭代次数随上下文持久化（resume 后 compact 窗口放宽判定不丢）
            "_total_iterations": self._total_iterations,
            "_total_cost": self._total_cost,
            "_total_input_hit_tokens": self._total_input_hit_tokens,
            "_total_input_miss_tokens": self._total_input_miss_tokens,
            "_total_output_tokens": self._total_output_tokens,
            "_pricing": self._pricing,
            "_cost_breakdown": self._cost_breakdown,
        }

    def from_str(self, text: str):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                # 新格式：{"messages": [...], "_prompt_tokens": N, "_total_tokens_consumed": N}
                messages = data.get("messages", [])
                self._prompt_tokens = data.get("_prompt_tokens", 0)
                self._total_tokens_consumed = data.get("_total_tokens_consumed", 0)
                # 🔧 事务#4368：累计迭代次数（旧context无此字段→0；恢复的历史本就无迭代边界，
                # 窗口起点本已钳制，总迭代数0时同样不限制远迭代，语义一致）
                try:
                    self._total_iterations = int(data.get("_total_iterations", 0))
                except Exception:
                    self._total_iterations = 0
                self._total_cost = data.get("_total_cost", 0.0)
                self._total_input_hit_tokens = data.get("_total_input_hit_tokens", 0)
                self._total_input_miss_tokens = data.get("_total_input_miss_tokens", 0)
                self._total_output_tokens = data.get("_total_output_tokens", 0)
                # 恢复pricing（作为兜底，正常流程会在每次LLM调用前重新设置）
                self._pricing = data.get("_pricing", {}) or {}
                # 恢复按provider费用明细
                self._cost_breakdown = data.get("_cost_breakdown", {}) or {}
            else:
                # 旧格式：[...] 纯消息数组
                messages = data
                self._prompt_tokens = 0
                self._last_clear_thinking_est = None
            self.from_api_format(messages)
            self.remove_empty_tail()
            # 🔧 事务#3328修复：仅恢复后有实际消息才置标志。restart场景context为
            # {"messages":[],统计}（非空dict但消息空），from_str成功但_messages空，
            # agent判断to_api_format()空走_prepare_prompt（fresh start），engine需注入
            # 任务上下文；若此处置True则engine不注入，导致task content/消息链丢失。
            # 正常resume（context含消息）→_messages非空→标志True→engine不重复注入。
            if self._messages:
                self._restored_from_context = True
            return True
        except Exception as e:
            logger.debug(f"❌ ♻️ [MessageHistory] 从字符串转换历史上下文失败。{e}")
            return False

    def remove_empty_tail(self):
        """移除末尾的空 assistant 消息（不含 reasoning_content 的）"""
        while self._messages:
            last = self._messages[-1]
            if (
                last.get("role") == "assistant"
                and not last.get("content")
                and not last.get("reasoning_content")
                and not last.get("tool_calls")
            ):
                self._messages.pop()
            else:
                break

    # 多模态附件 part 类型集合（OpenAI/qwen 兼容格式的多模态 content part）
    _ATTACHMENT_PART_TYPES = frozenset(
        {
            "image_url",
            "video_url",
            "input_audio",
            "input_image",
            "input_video",
            "input_file",
            "file",
            "audio",
        }
    )

    # 附件清除后的占位说明（告知模型附件只发送一次，需重看时用read工具）
    _ATTACHMENT_REMOVED_NOTICE = (
        "[系统提示：本消息附带的多模态附件（图片/视频/音频/PDF）已随上一轮请求发送给你，"
        "现已从上下文清除（多模态数据只允许发送一次以节省token）。"
        "请基于此前已查看的附件内容继续工作；如需再次查看，请重新调用read工具读取原文件。]"
    )

    # _inject_multimodal_files 注入时附加的系统提示前缀（清除附件时同步替换，避免误导）
    _INJECT_NOTICE_PREFIX = "[系统提示：上方/下方附加的多模态文件"

    def has_pending_attachments(self) -> bool:
        """history中是否存在尚未发送的多模态附件part（图片/视频/音频/PDF等）

        用于 provider 选择与请求构建：存在待发送附件时应选择支持vision的
        provider，并在 to_api_format 中保留附件part（vision=True），否则
        vision provider也看不到图片。
        """
        from peng.llm.multimodal import has_attachment_part

        return any(has_attachment_part(m.get("content")) for m in self._messages)

    # 🔧 事务#2119：附件被 provider **拒绝读取**（400 图片读不出/解析失败）时的
    # 占位说明。与上方"已发送"说明语义完全不同：附件从未成功送达，模型从未
    # 看到内容，绝不能沿用"已随上一轮请求发送给你、基于已查看内容继续"的提示
    # （会诱导模型臆测图片内容）。此处把 provider 的报错**返回给大模型**，
    # 并给出可执行的补救方向（重新读取/转码），实现错误反馈闭环。
    _ATTACHMENT_REJECTED_NOTICE_TEMPLATE = (
        "[系统提示：本消息附带的多模态附件（图片/视频/音频/PDF）无法被大模型"
        "provider 读取，已被 provider 拒绝并从此请求中移除（provider 报错：{error}）。"
        "你尚未看到该附件内容，禁止臆测其内容。如需该信息，请重新调用 read 工具"
        "读取该文件（必要时先转换为 PNG/JPEG 等通用格式再读取），或改用文字方式获取。]"
    )

    @classmethod
    def attachment_rejected_notice(cls, error: str = "") -> str:
        """构建"附件被 provider 拒绝读取"的说明（把报错返回给大模型）"""
        return cls._ATTACHMENT_REJECTED_NOTICE_TEMPLATE.format(error=error or "未知错误")

    # 🔧 事务#3152：**定向**移除出错附件时的占位说明（区别于上方全量清除）。
    # 只移除 provider 明确拒绝的附件（本地验证无法解码），其余有效附件保留，
    # 因此说明必须写清"被移除的是哪几个/其余保留"并附 provider 报错原文，
    # 把错误返回给大模型（风主指示），避免模型臆测丢失的附件内容。
    _ATTACHMENT_PART_REJECTED_NOTICE_TEMPLATE = (
        "[系统提示：本消息中 {count} 个多模态附件无法被大模型 provider 读取"
        "（provider 报错：{error}），已从上下文中移除；其余有效附件保留。"
        "你尚未看到被移除附件的内容，禁止臆测其内容。如需该信息，请重新调用 read "
        "工具读取该文件（必要时先转换为 PNG/JPEG 等通用格式再读取），或改用文字方式获取。]"
    )

    @classmethod
    def attachment_part_rejected_notice(cls, error: str = "", count: int = 1) -> str:
        """构建"部分附件被 provider 拒绝读取"的说明（把报错返回给大模型）"""
        return cls._ATTACHMENT_PART_REJECTED_NOTICE_TEMPLATE.format(
            count=count, error=error or "未知错误"
        )

    def strip_sent_attachments(self, notice: str | None = None) -> int:
        """清除history中已发送的多模态附件part（只发送一次机制）

        多模态附件（base64图片/视频/音频/PDF）体积大且多数provider的视觉token
        不享受缓存折扣，留在history中会导致后续每轮LLM调用重复发送。
        在LLM调用成功完成后调用本方法，将已随本次请求发送的附件part移除：

        1. text part保留，追加附件清除说明（同步替换原"已直接注入"提示，
           避免清除附件后误导模型以为仍能看到附件）
        2. 只剩单个text part时content简化为str（与普通消息格式一致）
        3. 纯附件消息content替换为清除说明（防御性，正常总有text part）

        Args:
            notice: 附件清除说明文案（None=默认"已随上一轮请求发送给你"说明）。
                🔧 事务#2119：附件被 provider **拒绝读取**（400 图片读不出）时
                必须传 attachment_rejected_notice(...) —— 把 provider 报错
                返回给大模型，而不是谎称附件已送达。

        Returns:
            清除的附件part总数（0表示无附件被清除）
        """
        _notice = notice or self._ATTACHMENT_REMOVED_NOTICE
        removed = 0
        for msg in self._messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            attachment_parts = [
                p
                for p in content
                if isinstance(p, dict) and p.get("type") in self._ATTACHMENT_PART_TYPES
            ]
            if not attachment_parts:
                continue
            removed += len(attachment_parts)
            texts = [
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            text = "\n".join(t for t in texts if t)
            # 替换注入时的"已直接注入"提示：附件已清除，原提示会误导模型幻觉图片内容
            if self._INJECT_NOTICE_PREFIX in text:
                text = text.split(self._INJECT_NOTICE_PREFIX, 1)[0].rstrip()
            text = (text + "\n" if text else "") + _notice
            msg["content"] = text
        return removed

    # 多模态附件 part 的估算 token 数（qwen-vl 图像约数百token，
    # base64字符长度/3.5 会严重高估，按每附件固定值估算）
    _MULTIMODAL_PART_ESTIMATED_TOKENS = 1000

    def estimate_tokens(
        self,
        begin=0,
        end=-1,
        thinking_type: str | None = None,
        preserve_thinking: bool = False,
        thinking_persistence: bool = True,
    ) -> int:
        """估算 token 数量（基于实际 API payload 大小）

        使用消息的 JSON 序列化大小来估算，确保与 API 发送内容一致。
        估算规则：JSON 字符长度 / 3.5（混合中英文的平均 token 比率）
        多模态 content part（image_url/video_url/input_audio/file）按固定
        附件 token 数估算（provider 按视觉token计费，非文本字符数）。

        🔧 事务#2114：与 to_api_format 序列化语义对齐——preserve_thinking=false
        且 thinking_type 非 "thinking" 时，实际请求会剥离 assistant 消息的
        reasoning_content 并跳过纯thinking消息，估算同样不计入，否则会系统性
        高估上下文长度，导致"上下文紧张"误报（催促compact/restart提前触发）。
        同时剔除 `_` 前缀内部字段（实际请求不发送）。

        Args:
            thinking_type: 当前provider的thinking处理类型（None/其他=剥离思考）
            preserve_thinking: 是否保留思考内容（与to_api_format同义）
        """
        # 事务#3875：与 to_api_format 同口径——thinking_type="thinking" 还须 thinking_persistence
        keep_reasoning = bool(preserve_thinking) or (
            thinking_type == "thinking" and thinking_persistence
        )
        all_msgs = ([self._system_message] if self._system_message else []) + self._messages
        if end == -1:
            sliced = all_msgs[begin:]
        else:
            sliced = all_msgs[begin:end]

        total_chars = 0
        part_tokens = 0
        for msg in sliced:
            if not msg:
                continue
            # 对齐to_api_format：非保留模式跳过纯thinking消息（实际请求不发送）
            if (
                not keep_reasoning
                and msg.get("role") == "assistant"
                and msg.get(self._THINKING_ONLY)
            ):
                continue
            # 只估算实际发送内容：剔除内部字段与非保留模式的reasoning_content
            est_msg = {k: v for k, v in msg.items() if not k.startswith("_")}
            if not keep_reasoning and "reasoning_content" in est_msg:
                est_msg.pop("reasoning_content", None)
            content = est_msg.get("content") if isinstance(est_msg, dict) else None
            if isinstance(content, list):
                # 多模态消息：text part 按字符估算，附件 part 按固定 token 估算
                text_chars = 0
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text_chars += len(part.get("text", ""))
                    else:
                        part_tokens += self._MULTIMODAL_PART_ESTIMATED_TOKENS
                total_chars += text_chars + 100  # 100: 消息结构开销
                continue
            try:
                msg_str = json.dumps(est_msg, ensure_ascii=False)
            except (TypeError, ValueError):
                msg_str = str(est_msg)
            total_chars += len(msg_str)

        # 混合中英文：平均约 3.5 字符/token；附件按固定 token 数累加
        return total_chars * 2 // 7 + part_tokens

    def set_pricing(self, pricing: dict | None, provider_name: str = "") -> None:
        """设置provider定价配置，用于费用计算

        Args:
            pricing: {"price_input_hit": float, "price_input_miss": float, "price_output": float}
                     单位：元/百万tokens
            provider_name: 当前provider名称（用于按provider记账）
        """
        self._pricing = pricing or {}
        if provider_name:
            self._provider_name = provider_name

    def update_usage(self, usage: dict | None) -> None:
        """更新API返回的真实token用量，并累加事务总token消耗和费用

        支持多种API格式的缓存命中字段：
        - DeepSeek: prompt_cache_hit_tokens, prompt_cache_miss_tokens
        - OpenAI: prompt_tokens_details.cached_tokens
        - 通用: cached_tokens, cache_hit_tokens

        Args:
            usage: API返回的usage字典，包含 prompt_tokens, completion_tokens, total_tokens
        """
        if usage and isinstance(usage, dict):
            prompt_tokens = usage.get("prompt_tokens")
            if prompt_tokens is not None:
                self._prompt_tokens = int(prompt_tokens)
            # 累加总token消耗（以API返回的total_tokens为准，不做估算）
            total_tokens = usage.get("total_tokens")
            if total_tokens is not None:
                self._total_tokens_consumed += int(total_tokens)

            # 提取输出tokens
            completion_tokens = usage.get("completion_tokens", 0) or 0
            self._total_output_tokens += int(completion_tokens)

            # 提取缓存命中/未命中输入tokens
            cached_tokens = 0
            # DeepSeek格式
            cache_hit = usage.get("prompt_cache_hit_tokens")
            cache_miss = usage.get("prompt_cache_miss_tokens")
            if cache_hit is not None:
                cached_tokens = int(cache_hit)
                uncached_tokens = (
                    int(cache_miss)
                    if cache_miss is not None
                    else (int(prompt_tokens or 0) - cached_tokens)
                )
            else:
                # OpenAI/GLM格式: prompt_tokens_details.cached_tokens
                ptd = usage.get("prompt_tokens_details")
                if isinstance(ptd, dict):
                    cached_tokens = int(ptd.get("cached_tokens", 0) or 0)
                # 通用格式
                if cached_tokens == 0:
                    cached_tokens = int(usage.get("cached_tokens", 0) or 0)
                if cached_tokens == 0:
                    cached_tokens = int(usage.get("cache_hit_tokens", 0) or 0)
                uncached_tokens = int(prompt_tokens or 0) - cached_tokens

            self._total_input_hit_tokens += cached_tokens
            self._total_input_miss_tokens += uncached_tokens

            # 计算费用（单位：元/百万tokens → 元/token = 价格/1,000,000）
            price_hit = self._pricing.get("price_input_hit", 0) or 0
            price_miss = self._pricing.get("price_input_miss", 0) or 0
            price_out = self._pricing.get("price_output", 0) or 0
            cost = (
                cached_tokens * price_hit / 1_000_000
                + uncached_tokens * price_miss / 1_000_000
                + int(completion_tokens) * price_out / 1_000_000
            )
            self._total_cost += cost

            # 按provider分别记账
            p_name = self._provider_name or "unknown"
            if p_name not in self._cost_breakdown:
                self._cost_breakdown[p_name] = {
                    "cost": 0.0,
                    "input_hit": 0,
                    "input_miss": 0,
                    "output": 0,
                    "calls": 0,
                }
            bd = self._cost_breakdown[p_name]
            bd["cost"] += cost
            bd["input_hit"] += cached_tokens
            bd["input_miss"] += uncached_tokens
            bd["output"] += int(completion_tokens)
            bd["calls"] += 1

            # 记录最近一次usage（用于费用校验）
            self._last_usage = {
                "prompt_tokens": int(prompt_tokens or 0),
                "completion_tokens": int(completion_tokens),
                "total_tokens": int(total_tokens or 0),
                "cached_tokens": cached_tokens,
                "cost": cost,
            }

            # 缓存命中率日志（优化1：GLM缓存命中监控）
            pt_val = int(prompt_tokens or 0)
            if pt_val > 0:
                cache_rate = cached_tokens / pt_val * 100
                logger.info(
                    f"[MessageHistory] {p_name}: "
                    f"prompt={pt_val}(缓存命中{cached_tokens}/{cache_rate:.0f}%), "
                    f"output={completion_tokens}, 本次费用={cost:.6f}元, "
                    f"累计={self._total_cost:.4f}元"
                )
            else:
                logger.debug(
                    f"[MessageHistory] 更新token用量: output={completion_tokens}, "
                    f"累计消耗={self._total_tokens_consumed}, 累计费用={self._total_cost:.4f}元"
                )

    def get_token_count(
        self,
        begin=0,
        end=-1,
        estimate=True,
        thinking_type: str | None = None,
        preserve_thinking: bool = False,
    ) -> int:
        """获取当前上下文的token数量

        优先使用API返回的真实prompt_tokens（反映完整上下文长度），
        如果没有真实数据则回退到estimate_tokens估算。

        注意：_prompt_tokens 是最近一次LLM调用时API报告的prompt token数，
        它包含了发送给API的完整消息列表（system + 所有messages）。
        由于工具执行后messages可能增长，实际token数会大于等于此值。
        为了保守起见，直接使用此值即可（compact/阈值检查都是在LLM调用前进行的，
        此时_prompt_tokens反映的就是当前上下文的真实大小）。

        Args:
            begin: 起始消息索引（仅用于fallback估算）
            end: 结束消息索引（仅用于fallback估算）
            thinking_type: 当前provider的thinking处理类型（fallback估算用，
                默认None=按剥离思考估算，与主流provider实际请求一致）
            preserve_thinking: 是否保留思考内容（fallback估算用，默认False）
        """
        if self._prompt_tokens > 0 or not estimate:
            return self._prompt_tokens
        return self.estimate_tokens(
            begin, end, thinking_type=thinking_type, preserve_thinking=preserve_thinking
        )

    def get_total_tokens_consumed(self) -> int:
        """获取事务累计总token消耗（所有LLM调用的total_tokens之和）"""
        return self._total_tokens_consumed

    def get_total_cost(self) -> float:
        """获取事务累计费用（元）"""
        return self._total_cost

    def get_input_hit_tokens(self) -> int:
        """获取累计命中缓存的输入tokens"""
        return self._total_input_hit_tokens

    def get_input_miss_tokens(self) -> int:
        """获取累计未命中缓存的输入tokens"""
        return self._total_input_miss_tokens

    def get_output_tokens(self) -> int:
        """获取累计输出tokens"""
        return self._total_output_tokens

    def get_cost_breakdown(self) -> dict:
        """获取按provider分别记录的费用明细

        Returns:
            {provider_name: {cost, input_hit, input_miss, output, calls}}
        """
        return self._cost_breakdown

    def get_last_usage(self) -> dict:
        """获取最近一次API返回的usage信息（用于费用校验）

        Returns:
            {prompt_tokens, completion_tokens, total_tokens, cached_tokens, cost}
        """
        return self._last_usage

    def clear(self) -> None:
        """清空历史

        注意：不清零 _total_iterations（事务#4368）——from_api_format 恢复历史时
        先调本方法再逐条重建，若在此清零会抹掉 from_str 刚恢复的累计迭代数。
        真正的重启清零在 reset_messages_keep_stats（keep_context=False）。
        """
        self._messages.clear()
        self._system_message = None
        # 迭代边界随之失效（事务#2114）
        self._iteration_marks = []
        self._restored_from_context = False  # 🔧 事务#3328：清空后非恢复态

    def reset_messages_keep_stats(self) -> dict:
        """清空对话消息但保留累计统计（费用、token用量），返回新的context字典。

        用于事务重启（keep_context=False）场景：对话历史需要清除重新开始，
        但累计费用和token消耗应该跨重启持续累积。

        Returns:
            包含空消息但保留统计数据的context字典（会被update_tasks自动序列化为JSON）
        """
        self._messages.clear()
        self._system_message = None
        self._prompt_tokens = 0  # 重置当前上下文token数（统计是累计的）
        self._last_clear_thinking_est = None
        # 迭代边界随之失效（事务#2114）
        self._iteration_marks = []
        # 🔧 事务#4368：历史清空重新开始，累计迭代数随之归零（compact 窗口放宽从头计）
        self._total_iterations = 0
        self._restored_from_context = False  # 🔧 事务#3328：重启清空后非恢复态
        return self.to_context()

    # compact 时截断长参数的工具名称
    _COMPACT_TRUNCATE_TOOLS: frozenset[str] = frozenset(
        {"edit", "write", "checklist", "report", "message"}
    )
    # content 最大保留字节数
    _COMPACT_CONTENT_MAX = 2048
    # tool_call 单个参数最大保留字节数
    _COMPACT_ARG_MAX = 1024

    def _truncate_str(self, s: str, max_len: int = 2048) -> str:
        """将字符串截断到指定长度，保留前后部分"""
        if not isinstance(s, str) or len(s) <= max_len:
            return s
        half = (max_len - 5) // 2
        return s[:half] + "\n...\n" + s[-(max_len - half - 5) :]

    def _truncate_tool_call_args(
        self, tool_calls: list[dict], max_arg_len: int = 1024
    ) -> list[dict]:
        """截断 tool_call 中的长参数"""
        result = []
        for tc in tool_calls:
            tc = dict(tc)
            func = tc.get("function", {})
            if func and "arguments" in func:
                args_str = func["arguments"]
                if isinstance(args_str, str) and len(args_str) > max_arg_len:
                    try:
                        args = json.loads(args_str)
                    except (json.JSONDecodeError, TypeError):
                        args = None
                    if isinstance(args, dict):
                        truncated = False
                        for key, val in args.items():
                            if isinstance(val, str) and len(val) > max_arg_len:
                                args[key] = self._truncate_str(val, max_arg_len)
                                truncated = True
                        if truncated:
                            func = dict(func)
                            func["arguments"] = json.dumps(args, ensure_ascii=False)
                            tc["function"] = func
            result.append(tc)
        return result

    def compact(self, compact_threshold, compact_ratio) -> tuple[int, int]:
        """压缩历史上下文：不删除消息元素，只截短 content 和 tool_call 参数

        策略：
        1. 保护头部消息（原始需求上下文）
        2. 保护尾部消息（最新对话上下文）
        3. 中间消息：截短大 content 和长参数工具调用的参数
        4. 截短顺序：按消息大小降序处理
        """
        original = compacted = self.get_token_count()
        if original <= compact_threshold:
            return original, compacted

        total = len(self._messages)
        if total < 6:
            return original, compacted

        target = int(compact_threshold * compact_ratio)

        # 保护头尾
        protected_head = 5
        protected_tail = 6

        # 收集中间消息及其大小
        mid_indices = list(range(protected_head, total - protected_tail))
        if not mid_indices:
            return original, compacted

        # 按消息大小降序排列
        msg_sizes = []
        for i in mid_indices:
            msg = self._messages[i]
            if not msg:
                continue
            content = msg.get("content", "")
            if isinstance(content, str) and "@no-compact!" in content:
                continue
            try:
                size = len(json.dumps(msg, ensure_ascii=False))
            except (TypeError, ValueError):
                size = len(str(msg))
            msg_sizes.append((size, i))

        msg_sizes.sort(key=lambda x: -x[0])

        # 从大到小截短
        saved_chars = 0
        for size, i in msg_sizes:
            if compacted - saved_chars <= target:
                break

            msg = self._messages[i]
            old_size = len(json.dumps(msg, ensure_ascii=False))

            # 多模态消息：截短 text part（保留附件 part 不动，
            # 附件由 LLM 按需引用；旧附件若需要可通过 @file= 重新注入）
            if isinstance(msg.get("content"), list):
                new_parts = []
                for part in msg["content"]:
                    if (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and isinstance(part.get("text"), str)
                        and len(part["text"]) > self._COMPACT_CONTENT_MAX
                    ):
                        part = dict(part)
                        part["text"] = self._truncate_str(part["text"], self._COMPACT_CONTENT_MAX)
                    new_parts.append(part)
                msg["content"] = new_parts
                new_size = len(json.dumps(msg, ensure_ascii=False))
                saved_chars += old_size - new_size
                continue

            # 截短 content
            content = msg.get("content")
            if isinstance(content, str) and len(content) > self._COMPACT_CONTENT_MAX:
                msg["content"] = self._truncate_str(content, self._COMPACT_CONTENT_MAX)

            # 截短 tool_call 参数（仅限长参数工具）
            tool_calls = msg.get("tool_calls")
            if tool_calls:
                needs_truncate = False
                for tc in tool_calls:
                    tc_name = tc.get("function", {}).get("name", "")
                    if tc_name in self._COMPACT_TRUNCATE_TOOLS:
                        needs_truncate = True
                        break
                if needs_truncate:
                    msg["tool_calls"] = self._truncate_tool_call_args(
                        tool_calls, self._COMPACT_ARG_MAX
                    )

            # 截短 reasoning_content
            reasoning = msg.get("reasoning_content")
            if isinstance(reasoning, str) and len(reasoning) > self._COMPACT_CONTENT_MAX:
                msg["reasoning_content"] = self._truncate_str(reasoning, self._COMPACT_CONTENT_MAX)

            # 截短 tool result content
            if msg.get("role") == "tool":
                tool_content = msg.get("content")
                if isinstance(tool_content, str) and len(tool_content) > self._COMPACT_CONTENT_MAX:
                    msg["content"] = self._truncate_str(tool_content, self._COMPACT_CONTENT_MAX)

            new_size = len(json.dumps(msg, ensure_ascii=False))
            saved_chars += old_size - new_size

        # 清理 @compact! 标记：不删除消息，只清空 content
        for m in self._messages:
            content = m.get("content")
            if isinstance(content, str) and "@compact!" in content:
                m["content"] = ""

        compacted = self.get_token_count()
        return original, compacted


# ==================== 输出内容异步检查器（事务#3166） ====================


class _StreamContentChecker:
    """🔧 事务#3166：输出内容异步检查器（后台daemon线程）。

    风主指示"各种对输出内容的检查，应该异步执行避免拖慢速度"。thinking/content流的
    有效性检查（纯符号/重复词/重复短语/死循环相似行/ wait精神分裂/退化循环）此前在
    chunk输出关键路径内同步执行，阻塞后续chunk消费拖慢输出。本检查器将这些检查剥离
    到后台daemon线程：主循环yield输出后立即feed入队并轮询stop标志（O(1)），后台线程
    执行检查，检测到问题置位stop，主循环下个chunk边界break跳过迭代。

    设计要点：
    - 检查逻辑完全复用ToolExecutionEngine既有方法（_scan_*/_detect_duplicate_lines/
      _process_thinking_chunk），检测语义与同步版本一致（仅检测时机延迟≤1个chunk）
    - 检查状态（缓冲/计数/窗口行）由本检查器独占持有，仅后台线程读写，无竞态
    - stop标志为布尔，主线程读/后台线程写，GIL下原子安全
    - 每次LLM流调用创建独立实例（fresh状态，无跨调用竞态），调用方finally中stop()清理
    - cfg（阈值+预编译退化pattern）创建时固化，运行期只读
    """

    def __init__(self, engine, task_id: int, cfg: dict):
        self.engine = engine
        self.task_id = task_id
        self._cfg = cfg  # 阈值 + deg_compiled（预编译退化pattern列表），只读
        self._q: queue.Queue = queue.Queue()
        self._stop = False
        self._stop_reason = ""
        self._thread: threading.Thread | None = None
        # 检测标志（后台线程写，主线程在流结束后读取用于迭代后干预处理）
        self.symbol_detected = False
        self.repeated_word_detected = False
        self.degenerate_detected = False
        self.content_loop_detected = False
        # 🔧 事务#3617：工具参数流复读检测标志（参数在finish时才整包到达，检测到即
        # 熔断整轮：tool_calls尚未产生，垃圾参数不会被执行、不会进入history）
        self.tool_args_loop_detected = False
        self.wait_hit_count = 0
        self.thinking_duplicate_count = 0
        # 检查状态（仅后台线程读写）
        self.thinking_symbol_run = 0
        self.content_symbol_run = 0
        self.thinking_repeated_state: dict = {}
        self.content_repeated_state: dict = {}
        self.thinking_phrase_state: dict = {}
        self.content_phrase_state: dict = {}
        self.tool_args_repeated_state: dict = {}
        self.tool_args_phrase_state: dict = {}
        self.tool_args_fed = 0  # 本轮流式参数累计字符数（两级阈值切换依据）
        self.thinking_recent_lines: list = []
        self.thinking_buffer = ""
        self.content_dup_count = 0
        self.content_recent_lines: list = []
        self.content_buffer = ""

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name=f"content-checker-{self.task_id}"
        )
        self._thread.start()

    def stop(self) -> None:
        """停止后台线程（幂等）。发送哨兵并join，确保流结束后线程退出无泄漏。"""
        if self._thread is not None:
            self._q.put(None)
            try:
                self._thread.join(timeout=2.0)
            except Exception:
                pass
            self._thread = None

    def feed(self, kind: str, text: str) -> None:
        """入队一个chunk文本（kind: thinking/content），不阻塞主循环。"""
        self._q.put((kind, text))

    def stop_requested(self) -> bool:
        return self._stop

    def stop_reason(self) -> str:
        return self._stop_reason

    def _mark_stop(self, reason: str) -> None:
        if not self._stop:
            self._stop = True
            self._stop_reason = reason

    def _worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                break
            # 🔧 事务#3166：已检测到问题（stop置位）后跳过后续检查——主循环即将break，
            # 避免残余队列chunk设置额外检测标志改变循环后干预选择（与同步版本"首个
            # 检测即break"语义对齐）
            if self._stop:
                continue
            kind, text = item
            try:
                if kind == "thinking":
                    self._check_thinking(text)
                elif kind == "tool_args":
                    self._check_tool_args(text)
                else:
                    self._check_content(text)
            except Exception as e:
                logger.debug(f"[StreamContentChecker] 事务#{self.task_id}检查异常(忽略): {e}")

    def _check_thinking(self, text: str) -> None:
        cfg = self._cfg
        # 1. 纯符号无效输出
        if cfg["symbol_threshold"] > 0 and not self.symbol_detected:
            self.thinking_symbol_run = self.engine._scan_consecutive_symbols(
                text, self.thinking_symbol_run, cfg["symbol_threshold"]
            )
            if self.thinking_symbol_run >= cfg["symbol_threshold"]:
                self.symbol_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到思考纯符号无效输出"
                    f"(连续{self.thinking_symbol_run}个非字母字符)，丢弃最后2行"
                )
                self._mark_stop("symbol")
                return
        # 2. 重复词语无效输出
        if (
            cfg["repeated_word_threshold"] > 0
            and not self.repeated_word_detected
            and not self.symbol_detected
        ):
            if self.engine._scan_repeated_words(
                text, self.thinking_repeated_state, cfg["repeated_word_threshold"]
            ):
                self.repeated_word_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到思考重复词语无效输出"
                    f"(连续{cfg['repeated_word_threshold']}个相同词语)，丢弃最后2行"
                )
                self._mark_stop("repeated_word")
                return
        # 3. 重复短语无效输出
        if (
            cfg["repeated_phrase_maxlen"] >= 2
            and not self.repeated_word_detected
            and not self.symbol_detected
        ):
            if self.engine._scan_repeated_phrases(
                text,
                self.thinking_phrase_state,
                cfg["thinking_dead_loop_threshold"],
                cfg["repeated_phrase_maxlen"],
            ):
                self.repeated_word_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到思考重复短语无效输出"
                    f"(连续{cfg['thinking_dead_loop_threshold']}个相同短语，"
                    f"≤{cfg['repeated_phrase_maxlen']}字符)，丢弃最后2行"
                )
                self._mark_stop("repeated_phrase")
                return
        # 4. 死循环相似行 + wait精神分裂（复用_process_thinking_chunk）
        (
            skip,
            self.thinking_duplicate_count,
            self.thinking_recent_lines,
            self.thinking_buffer,
            self.wait_hit_count,
        ) = self.engine._process_thinking_chunk(
            text,
            self.task_id,
            False,
            self.thinking_duplicate_count,
            self.thinking_recent_lines,
            self.thinking_buffer,
            wait_hit_count=self.wait_hit_count,
            wait_threshold=cfg["overthinking_threshold"],
            dead_loop_threshold=cfg["thinking_dead_loop_threshold"],
        )
        if skip:
            self._mark_stop("dead_loop_or_wait")
            return
        # 5. 退化循环（预编译pattern逐完整行search）
        deg_compiled = cfg["deg_compiled"]
        if deg_compiled:
            scan = text
            while "\n" in scan:
                line_end = scan.index("\n") + 1
                line = scan[:line_end]
                scan = scan[line_end:]
                for pat in deg_compiled:
                    if pat.search(line):
                        self.degenerate_detected = True
                        logger.info(
                            f"⚡ [ToolEngine] 事务#{self.task_id}检测到思考退化循环"
                            f"(pattern={pat.pattern!r}): {line.strip()[:80]}"
                        )
                        self._mark_stop("degenerate")
                        return

    def _check_content(self, text: str) -> None:
        cfg = self._cfg
        # 1. 纯符号无效输出
        if cfg["symbol_threshold"] > 0 and not self.symbol_detected:
            self.content_symbol_run = self.engine._scan_consecutive_symbols(
                text, self.content_symbol_run, cfg["symbol_threshold"]
            )
            if self.content_symbol_run >= cfg["symbol_threshold"]:
                self.symbol_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到content纯符号无效输出"
                    f"(连续{self.content_symbol_run}个非字母字符)，丢弃最后2行"
                )
                self._mark_stop("symbol")
                return
        # 2. 重复词语无效输出
        if (
            cfg["repeated_word_threshold"] > 0
            and not self.repeated_word_detected
            and not self.symbol_detected
        ):
            if self.engine._scan_repeated_words(
                text, self.content_repeated_state, cfg["repeated_word_threshold"]
            ):
                self.repeated_word_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到content重复词语无效输出"
                    f"(连续{cfg['repeated_word_threshold']}个相同词语)，丢弃最后2行"
                )
                self._mark_stop("repeated_word")
                return
        # 3. 重复短语无效输出（阈值用content_dead_loop_threshold，更保守防误报）
        if (
            cfg["repeated_phrase_maxlen"] >= 2
            and not self.repeated_word_detected
            and not self.symbol_detected
        ):
            if self.engine._scan_repeated_phrases(
                text,
                self.content_phrase_state,
                cfg["content_dead_loop_threshold"],
                cfg["repeated_phrase_maxlen"],
            ):
                self.repeated_word_detected = True
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{self.task_id}检测到content重复短语无效输出"
                    f"(连续{cfg['content_dead_loop_threshold']}个相同短语，"
                    f"≤{cfg['repeated_phrase_maxlen']}字符)，丢弃最后2行"
                )
                self._mark_stop("repeated_phrase")
                return
        # 4. content死循环相似行（相似度阈值0.75，复用_detect_duplicate_lines）
        (
            self.content_dup_count,
            self.content_recent_lines,
            self.content_buffer,
            content_loop,
        ) = self.engine._detect_duplicate_lines(
            text,
            self.task_id,
            self.content_dup_count,
            self.content_recent_lines,
            self.content_buffer,
            dead_loop_threshold=cfg["content_dead_loop_threshold"],
            similarity_threshold=0.75,
            label="content",
        )
        if content_loop:
            self.content_loop_detected = True
            self._mark_stop("content_dead_loop")

    def _check_tool_args(self, text: str) -> None:
        """🔧 事务#3617：工具调用参数流复读检测（事务#3612漏检根因修复）。

        模型在生成工具参数时退化复读（#3612：bash purpose 把一句中文复读成
        157KB/175KB，第二次持续122秒才自行结束），此前参数流不经过本检查器，
        只能靠事后 purpose 长度校验兜底——复读若发生在 write/edit 的 content 等
        无上限字段，垃圾会被原样写盘并进入history每轮重发。

        只启用复读类检测（重复词语 + 重复短语，阈值用 content_dead_loop_threshold
        与 thinking/content 同套算法），不启用纯符号检测：文件内容/命令里合法出现
        长串非字母字符（框线表格、数字序列、缩进）的概率远高于自然语言输出。
        unit资格校验（首字符字母/CJK + 含词干）天然排除JSON语法与代码片段误报。
        """
        cfg = self._cfg
        # 两级阈值：参数流累计 <8KB 时用 50——参数常承载文件内容/数据行，几十行完全
        # 相同的内容（markdown表格同值行、JSON数组同构元素、CSV同值行）合法概率远高
        # 于自然语言输出；累计 ≥8KB 后收紧回 content阈值——正常参数极少超过8KB（bash
        # command≤4096字节；write单次建议≤500行），超长参数流里再出现8次连续复读几乎
        # 必是退化（几百行同值表格本就该用脚本生成）。两级都能在复读开始后数KB内熔断
        # （#3612实测175KB/122秒，损失<5%）。重复词语检测沿用全局阈值（6个连续相同
        # 词在任何文本里都是退化）。
        if self.tool_args_fed < 8192:
            phrase_threshold = max(cfg["content_dead_loop_threshold"], 50)
        else:
            phrase_threshold = cfg["content_dead_loop_threshold"]
        self.tool_args_fed += len(text)
        # 1. 重复词语
        if cfg["repeated_word_threshold"] > 0 and not self.repeated_word_detected:
            if self.engine._scan_repeated_words(
                text, self.tool_args_repeated_state, cfg["repeated_word_threshold"]
            ):
                self._mark_tool_args_stop(f"连续{cfg['repeated_word_threshold']}个相同词语")
                return
        # 2. 重复短语
        if cfg["repeated_phrase_maxlen"] >= 2 and not self.repeated_word_detected:
            if self.engine._scan_repeated_phrases(
                text,
                self.tool_args_phrase_state,
                phrase_threshold,
                cfg["repeated_phrase_maxlen"],
            ):
                self._mark_tool_args_stop(
                    f"连续{phrase_threshold}个相同短语(≤{cfg['repeated_phrase_maxlen']}字符)"
                )

    def _mark_tool_args_stop(self, detail: str) -> None:
        self.repeated_word_detected = True
        self.tool_args_loop_detected = True
        logger.warning(
            f"⚡ [ToolEngine] 事务#{self.task_id}检测到工具参数复读无效输出"
            f"({detail})，熔断本轮：丢弃未完成参数，保留已输出的thinking/content"
        )
        self._mark_stop("tool_args_loop")


# ==================== 工具执行引擎 ====================
class ToolExecutionEngine:
    """
    工具执行引擎

    从 Agent 中抽取的核心能力，提供可复用的工具调用循环。
    支持流式输出、并行工具执行、内容注入和钩子系统。
    """

    def __init__(
        self,
        llm_client: GLMClient,
        tool_registry: ToolRegistry,
        max_iterations: int | None = None,
        message_manager=None,
    ):
        """
        初始化引擎

        Args:
            llm_client: LLM 客户端
            tool_registry: 工具注册表
            max_iterations: 最大迭代次数（None 则从配置读取）
            message_manager: 消息管理器（可选，用于钩子系统）
        """
        from peng.message.manager import MessageManager

        self.message_manager = message_manager if message_manager else MessageManager()
        self.task_manager = self.message_manager.get_task_manager()

        self.llm = llm_client
        self.tools = tool_registry
        # 如果没有传入 max_iterations，尝试从 llm_client.config 获取
        if max_iterations is None:
            max_iterations = getattr(llm_client.config, "max_iterations", 65536)
        self.max_iterations = max_iterations

        self._iteration = 0  # 当前迭代次数
        self._consecutive_blocks = 0  # 连续被flow:complete钩子block的次数
        self._max_consecutive_blocks = 3  # 连续block上限，超过则强制完成
        self._announced_continues = 0  # 🔧 事务#4482：宣布下一步续跑连续命中计数
        self._turn_unfinished_continues = 0  # 🔧 事务#4482：finish_reason=length 续跑计数（上限3）

        # 钩子系统 v3.0（延迟初始化）
        self._hook_manager = None

        # 阶段9：暂停检测支持
        self._message_id = None
        self._task_id = None

        # Checklist调用检测
        self._checklist_reminded_id = -1

        # 🔧 事务#3598：子事务→父事务info通知支持。
        # _parent_task_id 在run_stream入口从task缓存（子事务被删除后db查不到父id，仍需能通知父事务）；
        # _parent_notified 保证每个处理进程最多向父事务发送一次结束/状态变化通知（多条退出路径去重）。
        self._parent_task_id: int = 0
        self._parent_notified: bool = False

        # 迭代备份去重：上次成功备份的指纹（sha256(history_context+NUL+checklist)）。
        # 下一轮迭代开始时若指纹相同（如API受限重试期间history无任何变化），
        # 跳过回滚备份记录等操作。None 表示尚无成功备份基线。
        self._last_backup_fingerprint: str | None = None
        # 🔧 事务#3903：迭代快照后台 task（与 LLM 流式并行，首个工具执行前 join）
        self._iter_snap_task: asyncio.Future | None = None
        self._iter_snap_started: float = 0.0
        self._iter_snap_budget: float = 0.0

        # 系统报错去重：追踪最近的系统报错签名，避免重复报告撑爆上下文
        self._recent_system_errors: list[str] = []

        # 🔧 事务#2061续：上次注入"上下文紧张"提示的迭代号（-极大值保证首轮注入）。
        # context_too_large是持续状态型告警，用迭代节流（每3轮一次）替代报错去重，
        # 防止单一签名永久卡死去重窗口导致一次注入后永久静默（task#2077事故）
        self._last_context_tight_iter: int = -1_000_000
        # 🔧 事务#3653：上下文达压缩阈值80%的 compact 提醒只发一次（run_stream 重入时重置，
        # 恢复的历史已含提醒标记则不再重复注入，见 check_progress_and_compact）
        self._compact_force_hint_shown: bool = False
        # 🔧 事务#3679：最近一次 compact 提醒（首次/催促）所在迭代号；None=无待办。提醒后
        # compact_hint_nag_iterations 轮内模型未调用 clear_thinking 的 compact → 循环催促直到调用
        self._compact_hint_pending_iter: int | None = None
        # 🔧 事务#3729：②待办（风主#17348 强制顺序：①checklist→②force 精简→③clear_thinking）——最近一次
        # 提醒/催促之后模型尚未成功 force 精简窗口外旧内容；None=无待办（已完成，或提醒时窗口外无任何可精简
        # 目标）。未结束时拒绝执行③ clear_thinking（_compact_clear_thinking_blocked），并与③待办独立按 nag 轮催促
        self._compact_force_pending_iter: int | None = None

        # 思考过载检测：跨迭代累积thinking字节数，超阈值且无有效编辑工作时强制关闭思考模式
        self._thinking_overload_bytes: int = 0  # 累积thinking字节数
        self._force_thinking_disabled: bool = False  # 是否强制关闭思考模式（仅影响当前事务）

        # thinking回顾扫描游标：上次已消费的输出文件行号（提醒时从游标后扫描thinking行，
        # run_stream 每轮开始重置为当前文件行数以跳过历史内容）
        self._thinking_scan_line: int = 0

        # 🔧 事务#3166：控制信号检测节流状态（_has_pending_interrupts每chunk调用，
        # 0.5s节流窗口内复用DB查询结果，消除思考流每chunk一次全表查询的瓶颈）
        self._last_pending_check_ts: float = 0.0
        self._last_pending_interrupt_result: bool = False

        # 🔧 事务#3166：退化循环pattern编译缓存（(patterns签名, 编译后列表)）。
        # 编译+安全验证只在pattern列表变化时执行一次，thinking chunk循环内直接复用
        self._deg_loop_compiled_cache: tuple[tuple[str, ...], list] | None = None

        # 🔧 事务#3166：chunk循环内心跳/任务状态检查节流游标。此前每chunk执行
        # update_heartbeat（实测10.4ms：2次DB写+2次DB读）+ exit_on_unexpected_status
        # （实测12.5ms：2次get_task读），合计≈22.9ms/chunk，content/tool阶段消费
        # 吞吐仅~44 chunk/s，远慢于大模型实际生成速度。心跳超时300s（executor亦60s
        # 更新一次），30s节流完全安全；任务停止/重复进程检测响应延迟≤1s。
        self._last_chunk_heartbeat_ts: float = 0.0
        self._last_chunk_status_ts: float = 0.0

        # 🔧 事务#2114：compact精简提示的唯一4位数字ID分配器（1000-9999顺序分配，
        # 跳过已用ID；用尽后重新扫描复用最旧ID——由于compact只允许精简上一轮迭代的
        # 内容，相隔9000次分配的同ID提示不可能同处一个窗口，无冲突风险）。
        # 注意：不随 run_stream 重入重置，避免resume后与history中已存提示ID撞车
        self._compact_id_seq: int = 9999
        self._used_compact_ids: set[int] = set()

    @property
    def _error_dedup_rounds(self) -> int:
        """动态获取报错去重轮数（从最新配置读取，支持热更新）"""
        return getattr(self.llm.config, "error_dedup_rounds", 5)

    # ==================== 重复行检测（相似度匹配） ====================
    # 相似度检测配置
    _DUP_LINE_THRESHOLD = 16  # 行最短长度（短行不检测）
    _DUP_LINE_WINDOW = 25  # 窗口大小（保留最近N行）
    _SIMILARITY_THRESHOLD = 0.80  # thinking/content相似度阈值：超过此值视为重复

    @staticmethod
    def _line_similarity(a: str, b: str) -> float:
        """计算两个字符串的相似度（0.0~1.0）

        使用 rapidfuzz 的 Levenshtein 归一化相似度。
        比 difflib.SequenceMatcher.ratio() 更准确：
        - SequenceMatcher 基于最长公共子序列，对'大部分相同中间小段不同'过于宽容
        - Levenshtein 基于编辑距离，精确反映实际差异量

        时间戳等微小差异对长字符串影响极小，不影响检测。
        """
        if not a or not b:
            return 0.0
        from rapidfuzz.distance import Levenshtein

        return Levenshtein.normalized_similarity(a, b)

    # 纯代码符号白名单：只含这些字符的短行（如 } { }; () 等）不参与死循环检测。
    # 这类符号在正常代码中高频出现（大括号配对、分号等），若参与检测会大量误报。
    _SYMBOL_ONLY_CHARS = frozenset("{}()[];,.:=+-*/<>!&|?%^~#@ \t")

    @classmethod
    def _is_symbol_only_line(cls, line: str) -> bool:
        """判断是否纯代码符号行（如 } { }; 等），这类行应跳过死循环检测"""
        return bool(line) and all(c in cls._SYMBOL_ONLY_CHARS for c in line)

    @staticmethod
    def _scan_consecutive_symbols(text: str, run: int, threshold: int) -> int:
        """纯符号无效输出检测：跟踪连续非字母字符（无字母、无中文）计数

        模型退化时会产生符号垃圾流（如 "!!!!!..."、"))))))..."），
        连续 threshold 个字符中无任何字母/中文时判定为无效输出。

        字符分类：str.isalpha()（含中英文等所有语言字母）视为有效内容并重置计数；
        其他字符（标点/运算符/空白/数字等）累加计数。
        正常代码/JSON输出中几百个连续非字母字符几乎不可能出现
        （大括号配对、缩进等通常几十字符内必混有字母）。

        Args:
            text: 流式chunk文本
            run: 当前连续符号计数（跨chunk累积，由调用方持有状态）
            threshold: 判定阈值（peng.json:llm.symbol_output_threshold）

        Returns:
            更新后的连续符号计数（达到threshold后提前返回，调用方应停止累加）
        """
        for c in text:
            if c.isalpha():
                run = 0
            else:
                run += 1
                if run >= threshold:
                    return run
        return run

    # ==================== 重复词语无效输出检测 ====================

    @staticmethod
    def _is_cjk_char(c: str) -> bool:
        """判断是否为CJK统一汉字（含扩展A）"""
        return "\u4e00" <= c <= "\u9fff" or "\u3400" <= c <= "\u4dbf"

    @staticmethod
    def _scan_repeated_words(text: str, state: dict, threshold: int) -> bool:
        """检测流式文本中连续N个完全相同的英文单词或中文词语（含单字）。

        分词策略：
        - 英文token：连续ASCII字母+数字混合序列（如"c0"、"x1"、"v2"整体为一个token）
          （事务#1653修复：原先只取字母序列，技术文本"c0=0-15, c1=16-31, c2=32-47..."
          中的c0/c1/c2被切成6个连续"c"token→误判重复词语→正常内容被丢弃）
          字母数字混合后：数字变化的标识符（c0,c1,c2...）token各不相同不再误报；
          完全相同的标识符复读（c0 c0 c0...）仍可检出。
        - 中文单字：单个CJK字符作为一个token
        - 中文短词组（2-4字）：通过正则检测重复模式

        状态通过 state dict 跨chunk保持：
        - 'buf': 跨chunk的未完成英文单词尾部（chunk边界可能截断单词）
        - 'last': 上一个完成的token（小写）
        - 'count': 与last相同的连续出现次数

        Args:
            text: 流式chunk文本
            state: 状态字典（原地修改）
            threshold: 判定阈值（连续相同token达到此数时触发）

        Returns:
            True 表示检测到无效重复输出（达到threshold）
        """
        if threshold <= 0:
            return False

        buf = state.get("buf", "") + text

        last = state.get("last", "")
        count = state.get("count", 0)

        i = 0
        n = len(buf)
        detected = False
        pending_tail = ""  # 跨chunk未完成的英文单词尾部

        while i < n:
            c = buf[i]

            if c.isascii() and (c.isalpha() or c.isdigit()):
                # 英文token：消费连续ASCII字母+数字（c0/x1/rgb8整体，#1653修复）
                j = i + 1
                while j < n and buf[j].isascii() and (buf[j].isalpha() or buf[j].isdigit()):
                    j += 1

                if j == n:
                    # chunk边界截断英文token，保留尾部等待下轮补全
                    # （注意：纯数字前缀如"16bytes"也暂存，下轮若仍是数字字母混合
                    # 仍是一个token；不完整时宁可暂存也不误切分）
                    pending_tail = buf[i:]
                    break

                token = buf[i:j].lower()
                i = j

                # 含数字的字母数字混合token（如c0、十六进制字面量、格式化占位符
                # 片段"4f"等）视为"其他内容"打断重复链（#1739修复，与#1688纯数字
                # token策略一致）：代码/格式串中这类token天然高频重复（如C的fprintf
                # 格式串里浮点占位符片段连续出现），跳过不重置→误判复读→正常代码
                # 输出被丢弃。自然语言的退化复读（the/the/the…、of/of/of…）是纯
                # 字母词连续重复，不受影响；混合标识符的"复读"（c0 c0 c0）在代码
                # 输出中几乎总是合法内容（如函数实参表），放弃检出以根除误报。
                if any(ch.isdigit() for ch in token):
                    last = ""
                    count = 0
                    continue

                # 更新连续计数（分隔符不重置计数，允许"the the the"中间有空格）
                if token == last:
                    count += 1
                else:
                    last = token
                    count = 1

                if count >= threshold:
                    detected = True
                    break

            elif ToolExecutionEngine._is_cjk_char(c):
                # CJK单字作为token（含单字如"的的的的的的"）
                token = c.lower()

                if token == last:
                    count += 1
                else:
                    last = token
                    count = 1

                if count >= threshold:
                    detected = True
                    break

                i += 1

            else:
                # 分隔符（空格、标点、换行等）：不重置计数
                i += 1

        # --- 阶段2：中文短词组重复检测（2-4字模式重复N次） ---
        # 检测如"好的好的好的好的好的好的"这类短词组复读模式。
        # #1739修复：必须基于跨chunk累积缓冲检测，不能用本轮临时buf——
        # 小chunk流式（如2字符/chunk）时每轮buf最多约3个汉字，凑不齐
        # threshold次词组重复所需长度（如6次×2字=12字）→ 永远漏检。
        if not detected and threshold >= 4:
            # 跨chunk原始尾部缓冲：threshold次×4字 + 分隔/标点余量
            keep_len = threshold * 4 + 16
            raw_tail = (state.get("raw_tail", "") + text)[-keep_len:]

            # 匹配：同一2-4字CJK序列连续出现threshold次（无分隔或仅标点分隔）
            # 🔧 事务#3166：正则按threshold缓存预编译（原实现每chunk重新compile）
            if _cjk_phrase_repeat_pattern(threshold).search(raw_tail):
                detected = True
            raw_tail_cleared = False
        else:
            raw_tail = ""
            raw_tail_cleared = True

        # --- 更新状态 ---
        if detected:
            state.clear()  # 检测到后重置全部状态（调用方会break停止流式处理）
        else:
            state["last"] = last
            state["count"] = count
            state["buf"] = pending_tail  # ""=无pending，非空=等待下轮补全英文单词
            if not raw_tail_cleared:
                state["raw_tail"] = raw_tail

        return detected

    # ==================== 重复短语无效输出检测 ====================

    @staticmethod
    def _scan_repeated_phrases(text: str, state: dict, threshold: int, maxlen: int) -> bool:
        """检测流式文本中连续N个完全相同的字符串（英文短语/中文词语，≤maxlen字符）。

        背景（事务#1599漏检场景）：s-qwen3.8思考退化时单行内复读同一英文短语：
        "these are all independent so I'll batch them together now — " × 19次。
        单词不重复（漏过repeated_word检测）、全部在单行内（漏过行重复检测），
        需要短语级检测兜底。

        算法（尾部锚定+贪心反向验证，流式O(n·m)）：
        1. 维护跨chunk累积buf（最长 maxlen*threshold*2 + 分隔符余量）；
        2. 尝试每个候选unit长度L（2..min(maxlen, buf_len//threshold)）：
           假设buf末尾是复读的最后一次出现，unit=buf末尾L个字符；
        3. 从尾端反向贪心匹配：unit外部前导分隔符（空格/标点/换行等非字母数字
           中文，≤8个）跳过后，要求buf[pos-L:pos]==unit，统计连续重复次数；
           注：unit允许自带尾部分隔符（如"now — "），反向匹配时unit外的分隔符
           跳过后窗口自动对齐（unit两侧分隔符自适应）；
        4. 重复次数≥threshold 且 unit满足资格（#1739收紧：首字符为字母/CJK，
           且含≥3连续ASCII字母或含CJK，排除代码格式串片段误报）→ 检出。

        性能：仅对buf尾部操作，每次chunk最多 maxLen × threshold 次比较，
        maxlen=256时约256×10=2560次短字符串比较，微秒级。

        状态通过 state dict 跨chunk保持：
        - 'buf': 跨chunk累积的待检文本尾部

        Args:
            text: 流式chunk文本
            state: 状态字典（原地修改）
            threshold: 连续重复次数阈值（thinking/content_dead_loop_threshold）
            maxlen: 短语最大字符数（repeated_phrase_maxlen，0=禁用）

        Returns:
            True 表示检测到短语级复读（达到threshold次）
        """
        if threshold <= 0 or maxlen < 2:
            return False

        # 累积缓冲：足够容纳 threshold 个最大unit + 分隔符余量
        max_buf = maxlen * threshold + 8 * threshold
        buf = state.get("buf", "") + text
        if len(buf) > max_buf:
            buf = buf[-max_buf:]

        def is_word_char(c: str) -> bool:
            return c.isalpha() or c.isdigit() or ToolExecutionEngine._is_cjk_char(c)

        n = len(buf)
        # unit至少2字符且至少能重复threshold次
        max_unit_len = min(maxlen, n // threshold)
        detected = False

        for unit_len in range(2, max_unit_len + 1):
            unit = buf[n - unit_len :]
            # unit资格（#1739修复收紧）：
            # 1. 含字母或中文（排除纯符号/纯数字/纯空白）；
            # 2. 首字符必须是字母或CJK——代码文本中合法的高频重复片段
            #    （如fprintf格式串里被逗号分隔的浮点占位符序列切片）几乎都以
            #    标点/数字开头，以词首锚定可根除误报；
            # 3. 含≥3个连续ASCII字母或含CJK——真正的自然语言/中文短语复读
            #    （如英文实词短语、中文词组）必然满足，孤立的短字母组合
            #    （十六进制对、单字母参数等）不再触发。
            if not any(c.isalpha() for c in unit):
                continue
            first = unit[0]
            if not (first.isalpha() and first.isascii()) and not ToolExecutionEngine._is_cjk_char(
                first
            ):
                continue
            has_word_core = False
            letter_run = 0
            for c in unit:
                if c.isalpha() and c.isascii():
                    letter_run += 1
                    if letter_run >= 3:
                        has_word_core = True
                        break
                else:
                    letter_run = 0
            if not has_word_core and not any(ToolExecutionEngine._is_cjk_char(c) for c in unit):
                continue
            # 反向贪心验证：从末尾向前数连续重复
            repeats = 1
            pos = n - unit_len
            while pos > 0 and repeats < threshold:
                # 跳过unit外部的分隔符（非字母数字中文字符，最多8个）。
                # 自适应对齐：unit若以分隔符结尾（如"now — "），其前一次出现
                # 尾部的分隔符同属unit，因此跳过前先检查当前pos左侧字符是否
                # 恰好是unit末尾分隔符的延续——统一策略：跳过≤8个分隔符后，
                # 若窗口内容==unit则命中；否则再从原始pos重试一次「不跳分隔符」
                # 的精确对齐（覆盖unit两侧分隔符共享的场景）。
                start = pos
                skipped = 0
                while start > 0 and skipped <= 8 and not is_word_char(buf[start - 1]):
                    start -= 1
                    skipped += 1
                candidates = []
                if skipped > 0 and skipped <= 8:
                    candidates.append(start)  # 跳过分隔符后的对齐点
                candidates.append(pos)  # 不跳分隔符的原始对齐点
                matched = False
                for cand in candidates:
                    if cand < unit_len:
                        continue
                    if buf[cand - unit_len : cand] == unit:
                        pos = cand - unit_len
                        matched = True
                        break
                if not matched:
                    break
                repeats += 1
            if repeats >= threshold:
                detected = True
                break

        if detected:
            state.clear()  # 检测到后重置状态（调用方会break停止流式处理）
        else:
            state["buf"] = buf

        return detected

    def _detect_duplicate_lines(
        self,
        text: str,
        task_id: int,
        dup_count: int,
        recent_lines: list[str],
        buffer: str,
        dead_loop_threshold: int = 3,
        similarity_threshold: float | None = None,
        window_size: int | None = None,
        label: str = "内容",
    ) -> tuple[int, list[str], str, bool]:
        """
        公共重复行检测：窗口内相似度匹配

        将流式chunk拼接成完整行，在滑动窗口内检测相似行重复。
        当连续命中达到阈值时触发。

        被 _process_thinking_chunk 和 content死循环检测 共同复用。

        行匹配策略（v2，修复短行死循环漏检）：
        - 长行（> _DUP_LINE_THRESHOLD）：相似度匹配（≥ sim_thresh）
        - 短行（≤ _DUP_LINE_THRESHOLD）：精确匹配（必须完全相同）
          「让我搜索。」等短行反复输出是典型死循环信号，但相似度匹配
          对短行过于宽松（如「}」vs「{」也可能高分），精确匹配可避免
          正常代码短行误报，同时捕获真正的短行死循环。

        Args:
            text: 流式chunk文本
            task_id: 事务ID（日志用）
            dup_count: 当前连续重复命中计数
            recent_lines: 当前窗口内行列表
            buffer: 未完成行的缓冲
            dead_loop_threshold: 触发阈值
            similarity_threshold: 相似度阈值（None=用_SIMILARITY_THRESHOLD）
            window_size: 窗口大小（None=用_DUP_LINE_WINDOW）
            label: 日志标签（"思考"/"content"）

        Returns:
            (dup_count, recent_lines, buffer, detected)
        """
        sim_thresh = similarity_threshold or self._SIMILARITY_THRESHOLD
        win = window_size or self._DUP_LINE_WINDOW

        buffer += text
        while "\n" in buffer:
            line_end = buffer.index("\n") + 1
            line = buffer[:line_end].rstrip("\n")
            buffer = buffer[line_end:]

            # 空行跳过（不参与计数，也不重置计数）
            if not line:
                continue

            # 纯代码符号行（如 } { }; 等）跳过：正常代码中高频出现，
            # 不是死循环信号，参与检测会误报
            if self._is_symbol_only_line(line):
                continue

            recent_lines.append(line)
            if len(recent_lines) > win:
                recent_lines.pop(0)

            window_without_current = recent_lines[:-1]
            is_similar = False
            if len(line) > self._DUP_LINE_THRESHOLD:
                # 长行：窗口内相似度匹配（变异体重复也检测，如"让我搜索X"vs"让我用grep搜索X"）
                for prev_line in window_without_current:
                    if self._line_similarity(line, prev_line) >= sim_thresh:
                        is_similar = True
                        break
            else:
                # 短行：只与紧邻的上一行精确匹配（必须完全相同）
                # 短行死循环的本质是"连续重复同一短句"（如"让我搜索。"x60），
                # 只比较上一行可避免交替模式（return;/break;/continue;循环）累积误报
                if len(recent_lines) >= 2 and line == recent_lines[-2]:
                    is_similar = True

            if is_similar:
                dup_count += 1
                if dup_count >= dead_loop_threshold:
                    logger.warning(
                        f"⚡ [ToolEngine] 事务#{task_id}检测到{label}重复死循环"
                        f"(窗口{len(recent_lines)}行内相似重复{dup_count}次): {line[:60]}..."
                    )
                    return dup_count, recent_lines, buffer, True
            else:
                dup_count = 0

        return dup_count, recent_lines, buffer, False

    def _process_thinking_chunk(
        self,
        chunk_thinking: str,
        task_id: int,
        should_skip_iteration: bool,
        thinking_duplicate_count: int,
        thinking_recent_lines: list[str],
        thinking_buffer: str,
        wait_hit_count: int = 0,
        wait_threshold: int = 3,
        dead_loop_threshold=3,
    ) -> tuple[bool, int, list[str], str, int]:
        """
        处理thinking流式chunk，检测：
        1. 重复行瓶颈（相似度匹配，复用_detect_duplicate_lines）
        2. 精神分裂式思考模式（wait/等等 行首命中 >= 2）

        Returns:
            (should_skip_iteration, thinking_duplicate_count, thinking_recent_lines, thinking_buffer, wait_hit_count)
        """
        # 公共重复检测（内部管理buffer拼接）
        thinking_duplicate_count, thinking_recent_lines, thinking_buffer, dup_detected = (
            self._detect_duplicate_lines(
                chunk_thinking,
                task_id,
                thinking_duplicate_count,
                thinking_recent_lines,
                thinking_buffer,
                dead_loop_threshold=dead_loop_threshold,
                label="思考",
            )
        )

        # wait/等等检测：从同一buffer中提取的行已经在_detect_duplicate_lines中处理，
        # 但wait检测需要独立扫描完整行。用thinking_buffer的残余+chunk来检测。
        # 简化：直接扫描chunk_thinking中的完整行
        wait_scan = chunk_thinking
        while "\n" in wait_scan:
            line_end = wait_scan.index("\n") + 1
            line = wait_scan[:line_end].rstrip("\n")
            wait_scan = wait_scan[line_end:]

            prefix = line[:30].lower()
            if "wait" in prefix or "等等" in prefix:
                wait_hit_count += 1
                if wait_hit_count >= wait_threshold:
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}检测到精神分裂式思考"
                        f"(wait/等等命中{wait_hit_count}次)"
                    )
                    return (
                        True,
                        thinking_duplicate_count,
                        thinking_recent_lines,
                        thinking_buffer,
                        wait_hit_count,
                    )

        if dup_detected:
            return (
                True,
                thinking_duplicate_count,
                thinking_recent_lines,
                thinking_buffer,
                wait_hit_count,
            )

        return (
            should_skip_iteration,
            thinking_duplicate_count,
            thinking_recent_lines,
            thinking_buffer,
            wait_hit_count,
        )

    # ==================== 退化循环pattern编译缓存（事务#3166） ====================

    def _get_compiled_deg_loop_patterns(self, patterns: list[str]) -> list:
        """退化循环pattern编译+安全验证（签名缓存，thinking chunk循环内复用）

        原实现在thinking chunk循环内**每个chunk**重新_compile_全部pattern，并对每条
        pattern重复执行一次_SAFE_THINKING_LINE安全验证search——纯重复CPU开销。
        patterns签名（tuple）不变时直接返回缓存结果；变化时重新编译：
        1. 无效正则跳过并警告
        2. 安全验证：匹配_SAFE_THINKING_LINE说明pattern过于宽泛（如未转义的字符类
           [STOP LOOP]会匹配任意S/T/O/P/空格/L），会误报正常思考行，跳过并警告

        Args:
            patterns: 配置中的退化循环正则字符串列表

        Returns:
            编译且通过安全验证的正则对象列表
        """
        sig = tuple(patterns)
        cache = self._deg_loop_compiled_cache
        if cache is not None and cache[0] == sig:
            return cache[1]

        compiled = []
        for pat in patterns:
            try:
                _compiled = re.compile(pat, re.IGNORECASE)
            except re.error:
                logger.warning(f"⚠️ [ToolEngine] 退化循环检测pattern无效，已跳过: {pat!r}")
                continue
            # 安全验证：如果pattern匹配普通正常思考行，说明过于宽泛（如未转义的
            # 字符类 [STOP LOOP] 会匹配任意S/T/O/P/空格/L），跳过并警告防误报
            if _compiled.search(_SAFE_THINKING_LINE):
                logger.warning(
                    f"⚠️ [ToolEngine] 退化循环检测pattern过于宽泛，会误报正常思考行，已跳过: {pat!r}"
                )
                continue
            compiled.append(_compiled)

        self._deg_loop_compiled_cache = (sig, compiled)
        return compiled

    # ==================== 精神分裂式思考检测（wait/等等） ====================

    @property
    def _prompts(self):
        """动态获取最新的提示字符串配置（每次调用都重新读取config，支持热更新）"""
        return load_config().llm.prompts

    # ==================== 跨迭代死循环检测 ====================

    # ==================== 迭代 PUA（每 N 轮注入） ====================

    def _iteration_to_str(self, tool_calls: list, tool_results: list) -> str:
        """把一轮迭代的工具调用+结果拼接为完整字符串，用于相似度比较。

        对于编辑类工具（edit/line_edit/write），content不同=有效操作≠死循环。
        签名只保留工具名+content hash，不含文件路径（文件路径过长会主导相似度计算，
        导致对同一文件的不同内容编辑签名相似度≥0.90而误报死循环）。
        完全相同的编辑（包括相同content）才视为可能死循环。
        """

        # 编辑类工具：实际有效操作，content是关键区分维度
        _EDIT_TOOLS = frozenset({"edit", "line_edit", "write"})

        parts = []
        for tc, result in zip(tool_calls, tool_results or []):
            name = tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", "")
            args = tc.arguments if hasattr(tc, "arguments") else {}
            if not isinstance(args, dict):
                try:
                    args = json.loads(args) if isinstance(args, str) else {}
                except Exception:
                    args = {}

            if name in _EDIT_TOOLS:
                # 编辑工具签名：工具名 + content hash（不含文件路径！）
                # 文件路径过长会主导相似度计算，导致同一文件不同编辑误报死循环
                # content不同→hash不同→签名完全不同→不误报
                # content完全相同→hash相同→签名相同→能检测真正的死循环
                content_blob = ""
                for k in ("content", "oldString", "newString"):
                    v = args.get(k, "")
                    if isinstance(v, str):
                        content_blob += v
                if content_blob:
                    content_hash = hashlib.md5(content_blob.encode()).hexdigest()[:12]
                    parts.append(f"{name}:{content_hash}")
                else:
                    # 无内容参数（如write只有filePath）：用文件名做签名
                    fp = args.get("filePath", "")
                    parts.append(f"{name}:{hashlib.md5(fp.encode()).hexdigest()[:12]}")
            else:
                result_str = ""
                if hasattr(result, "summary"):
                    result_str = result.summary or ""
                elif isinstance(result, str):
                    result_str = result
                parts.append(f"{name} {json.dumps(args, ensure_ascii=False)} => {result_str}")
        return "\n".join(parts)

    def _tool_required_fields(self, tool_name: str) -> list[str]:
        """获取工具 schema 的必填字段清单（🔧 事务#3280）

        空参数检测的合法性判定依据：required 非空的工具，空参数调用才是
        "无效响应"（缺必填参数，执行必然失败）；required=[] 的工具（如
        window：query 可选、不传=列出全部窗口）空参数是**合法**调用，
        必须放行正常执行，绝不能驳回（#3279 实测驳回合法空参数调用导致
        无限重试循环）。

        工具未注册/无 schema/查询异常时返回空表（按"无必填"处理放行执行，
        由工具自身的参数校验给出确切报错反馈给大模型）。
        """
        try:
            tool = self.tools.get(tool_name) if self.tools else None
            if tool is None:
                return []
            required = (tool.parameters or {}).get("required") or []
            return [str(r) for r in required if r]
        except Exception:
            return []

    def _empty_args_required_map(self, tool_calls: list) -> dict[str, list[str]]:
        """空参数调用中"存在必填参数"的工具→必填字段清单（🔧 事务#3280，纯函数便于测试锁死语义）

        空参数检测的合法性判定核心：
        - 返回非空 → 空参数是**无效**响应（至少一个被调工具缺必填参数，执行
          必然失败）→ pop+hint 重试 / 达上限熔断放行；
        - 返回空 → 所有被调工具均无必填参数（required=[]，如 window：query
          可选、不传=列出全部窗口），空参数是**合法**调用 → 放行正常执行
          （#3279 实测驳回合法空参数调用导致无限重试死循环）。
        """
        required_map: dict[str, list[str]] = {}
        for tc in tool_calls:
            name = tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", "")
            fields = self._tool_required_fields(name)
            if fields:
                required_map[name] = fields
        return required_map

    def _is_final_report_call(self, tool_calls: list) -> bool:
        """判断本轮迭代是否以 report progress=100 结束（事务即将正常收尾）

        事务总管等监控型事务会周期性 report 汇报监控状态，这是其正常职责。
        且 report progress=100 时 report 钩子会立即强行中止事务，
        此时不应触发死循环检测，否则会打断正常的事务收尾流程。

        Args:
            tool_calls: 本轮迭代的工具调用列表

        Returns:
            True: 本轮以 report progress=100 收尾，应跳过死循环检测
        """
        for tc in tool_calls:
            name = tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", "")
            if name != "report":
                continue
            args = tc.arguments if hasattr(tc, "arguments") else {}
            if not isinstance(args, dict):
                try:
                    args = json.loads(args) if isinstance(args, str) else {}
                except Exception:
                    args = {}
            # report 且 progress>=100：事务即将正常结束
            if int(args.get("progress", 0) or 0) >= 100:
                return True
        return False

    # ==================== 同一文件反复短读取检测（事务#3947） ====================
    # read 窗口与阈值：窗口内对同一文件的 read 次数 / 窗口总 read 次数
    READ_LOOP_WINDOW: int = 8
    READ_LOOP_MIN_SAME_FILE: int = 5
    # 单次读取行数低于此值视为「短读取」
    READ_LOOP_SHORT_LINES: int = 300

    @classmethod
    def _extract_read_calls(cls, tool_calls: list) -> list[tuple[str, dict]]:
        """从本轮工具调用中提取全部 read 调用的 (工具名, 参数) 列表

        兼容对象式（tc.name/tc.arguments）与字典式（tc["function"]）两种格式，
        与 _iteration_to_str 的解析方式保持一致。
        """
        reads: list[tuple[str, dict]] = []
        for tc in tool_calls or []:
            name = getattr(tc, "name", None) or (tc.get("name") if isinstance(tc, dict) else None)
            if name is None and isinstance(tc, dict):
                name = (tc.get("function") or {}).get("name")
            if name != "read":
                continue
            args = getattr(tc, "arguments", None)
            if args is None and isinstance(tc, dict):
                args = tc.get("arguments")
                if args is None:
                    args = (tc.get("function") or {}).get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (TypeError, ValueError):
                    args = {}
            if isinstance(args, dict) and args.get("filePath"):
                reads.append(("read", args))
        return reads

    def _check_repeated_short_reads(
        self,
        tool_calls: list,
        history: MessageHistory,
        task_id: int,
    ) -> bool:
        """检测「同一文件反复短读取」模式并注入针对性提示

        事务#3946 实测：对同一大文件连续 179 次 30~80 行分段读取（offset 逐步
        递增），每轮参数不同，跨迭代相似度签名并不完全相同，但行为本质是
        低效的逐段爬读：既浪费大量轮次，也容易触发通用死循环警告。

        检测方法（与轮次无关，按 read 调用次数计数）：
        1. 维护最近 READ_LOOP_WINDOW 次 read 调用的滑动窗口
        2. 窗口内同一 filePath 的调用占比达到阈值，且多数为短读取 → 命中
        3. 命中后注入「一次读取最多 ReadTool 默认 limit 行 + compact 精简」的针对性提示

        Returns:
            True 表示命中并已注入提示
        """
        reads = self._extract_read_calls(tool_calls)
        if not reads:
            return False
        if not hasattr(self, "_read_calls"):
            self._read_calls = []
        self._read_calls.extend(reads)
        if len(self._read_calls) > self.READ_LOOP_WINDOW:
            self._read_calls = self._read_calls[-self.READ_LOOP_WINDOW :]

        # 统计窗口内各文件的出现次数及短读取次数
        file_count: dict[str, int] = {}
        file_short: dict[str, int] = {}
        for _name, args in self._read_calls:
            fp = args.get("filePath") or ""
            file_count[fp] = file_count.get(fp, 0) + 1
            limit = args.get("limit")
            if isinstance(limit, int) and 0 < limit < self.READ_LOOP_SHORT_LINES:
                file_short[fp] = file_short.get(fp, 0) + 1

        target = max(file_count, key=file_count.get)
        n = file_count[target]
        if n < self.READ_LOOP_MIN_SAME_FILE:
            return False
        # 多数读取必须是短读取（整文件读取属于正常行为，不提示）
        if file_short.get(target, 0) * 2 < n:
            return False

        # {read_limit} 替换为配置的 read_loop_hint_lines（默认与 ReadTool 默认 limit 一致）。
        # 用 replace 而非 str.format：用户自定义提示里若含其他花括号（如 JSON 示例）
        # 会让 format 抛 KeyError/IndexError，导致整个检测路径崩溃。
        hint = self._prompts.read_loop_hint.replace(
            "{read_limit}", str(self._prompts.read_loop_hint_lines)
        )
        logger.warning(
            f"⚡ [ToolEngine] 事务#{task_id}检测到同一文件反复短读取："
            f"{target}（窗口{n}/{len(self._read_calls)}次）"
        )
        history.add_user(hint)
        self._save_history(history)
        get_output_manager().write_output(
            task_id=task_id,
            content=f"{ANSI_COLORS.get('bright_red')}{hint}{ANSI_COLORS.get('reset')}\n",
            source="system",
        )
        # 清空窗口：给模型一个全新的窗口去执行「一次读足 limit 行」的正确行为，
        # 避免正确读取后仍被旧记录立即再次警告
        self._read_calls = []
        return True

    def _check_cross_iteration_loop(
        self,
        tool_calls: list,
        content: str,
        thinking: str,
        history: MessageHistory,
        task_id: int,
        tool_results: list = None,
    ) -> bool:
        """检测跨迭代死循环（完整字符串相似度比较）

        方法极其简单：
        1. 把每轮迭代的工具调用+结果拼成一个完整字符串
        2. 用 SequenceMatcher.ratio() 直接算与历史轮次的纯文本相似度
        3. 窗口内相似轮次达到阈值 → 死循环

        Returns:
            True 表示检测到死循环并已处理
        """
        # report progress=100：事务即将正常收尾（report钩子会立即中止事务），
        # 事务总管等监控型事务周期性report是正常职责，跳过死循环检测
        if self._is_final_report_call(tool_calls):
            return False

        if not hasattr(self, "_iteration_strings"):
            self._iteration_strings: list[str] = []

        current = self._iteration_to_str(tool_calls, tool_results or [])

        # 每轮迭代都纳入相似度比较，不做任何短路
        self._iteration_strings.append(current)

        WINDOW = 8
        if len(self._iteration_strings) > WINDOW:
            self._iteration_strings = self._iteration_strings[-WINDOW:]

        # edit/line_edit/write 是实际有效工作，适度放宽检测参数：
        # 提高相似度阈值(0.90→0.95) + 增加触发轮数(3→5)
        # 配合hash签名，不同内容的编辑相似度远低于0.95，不会误报
        # 但完全相同的编辑连续5轮仍能检测
        _EDIT_TOOLS = frozenset({"edit", "line_edit", "write"})
        is_all_edit = tool_calls and all(
            (tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", ""))
            in _EDIT_TOOLS
            for tc in tool_calls
        )
        if is_all_edit:
            THRESHOLD = 0.95
            MIN_SIMILAR = 8
        else:
            THRESHOLD = 0.90
            MIN_SIMILAR = 3

        if len(self._iteration_strings) <= MIN_SIMILAR:
            return False

        similar_count = 0
        for prev in self._iteration_strings[:-1]:
            sim = self._line_similarity(current, prev)
            if sim >= THRESHOLD:
                similar_count += 1

        if similar_count < MIN_SIMILAR:
            # 窗口内相似轮次不足，说明模型已经跳出了之前的死循环，重置计数器
            self._consecutive_dead_loops = 0
            return False
        self._consecutive_dead_loops += 1
        loop_n = self._consecutive_dead_loops

        logger.warning(
            f"⚡ [ToolEngine] 事务#{task_id}检测到死循环(第{loop_n}次)！"
            f"最近{len(self._iteration_strings)}轮中有{similar_count}轮相似度≥{THRESHOLD}。"
        )

        messages = getattr(history, "_messages", [])

        if loop_n >= 3:
            fail_msg = "干预失败，需🦉 事务总管协助处理"
            logger.warning(f"⚡ [ToolEngine] 事务#{task_id}已连续{loop_n}次死循环，{fail_msg}")
            get_output_manager().write_output(
                task_id=task_id,
                content=f"{ANSI_COLORS.get('bright_red')}{fail_msg}{ANSI_COLORS.get('reset')}\n",
                source="system",
            )
            self._save_history(history)
            self.task_manager.db.update_tasks([task_id], status="failed", process_id=None)
            # 🔧 事务#3598：自写failed属于状态变化，退出前通知父事务
            self._notify_parent_status_change()
            time.sleep(3)
            sys.exit(1)

        # 回滚失败的写操作历史
        rollback_count = similar_count * 3 + (10 if loop_n >= 2 else 0)
        rolled = 0
        while rollback_count > 0 and len(messages) > 10:
            msg = messages[-1]
            if msg.get("role") == "user":
                break
            if msg.get("role") == "tool" and msg.get("name", "") in (
                "write",
                "edit",
                "bash",
                "cmd",
            ):
                tool_content = msg.get("content", "")
                _is_tool_failed = (
                    "❌" in tool_content
                    or '"error"' in tool_content
                    or "未找到" in tool_content
                    or "not found" in tool_content.lower()
                    or "必填" in tool_content
                    or "参数" in tool_content
                    or "失败" in tool_content
                )
                if not _is_tool_failed:
                    break
            messages.pop()
            rollback_count -= 1
            rolled += 1

        import random

        hint = random.choice(self._prompts.dead_loop_hints)
        if loop_n >= 2:
            hint = f"⚠️ 这是第{loop_n}次检测到死循环！行为模式重复。{hint} 如果再次陷入同样的循环，系统将中止事务！"
        else:
            hint = f"⚠️  死循环检测： {similar_count}轮迭代相似度≥{THRESHOLD}。{hint}"
        # 事务#3875：先清空回传的退化思考（priming 样本），再注入提示，否则提示会被
        # 上百份相同 reasoning 模式淹没（#3874 实测 22 次提示全部无效）
        self._break_reasoning_priming(task_id, history, f"跨轮相似度{similar_count}轮≥{THRESHOLD}")
        history.add_user(hint)
        self._save_history(history)
        get_output_manager().write_output(
            task_id=task_id,
            content=f"{ANSI_COLORS.get('bright_red')}{hint}{ANSI_COLORS.get('reset')}\n",
            source="system",
        )
        self._iteration_strings = [current]
        return True

    def _error_signature(self, content: str) -> str:
        """生成系统报错的标准化签名（用于去重比较）

        去除ANSI颜色码、时间戳、具体数字（token计数、重试次数等可变部分），
        保留错误类型和结构特征。

        Args:
            content: 原始报错内容

        Returns:
            标准化后的错误签名字符串
        """
        import re

        # 去除ANSI颜色码
        sig = re.sub(r"\x1b\[[0-9;]*m", "", content)
        # 将所有连续数字替换为 #（token计数、重试次数、HTTP状态码、时间戳等可变部分）
        sig = re.sub(r"\d+", "#", sig)
        return sig.strip()

    # 内容审核逐级清除的下限保护：history消息数（不含system）裁剪到该值仍被
    # 拦截则放弃重试并结束事务，避免死循环空耗
    _CONTENT_FILTER_MIN_MESSAGES = 6

    # 兜底转码的绝对安全图片MIME集合（🔧 事务#1834）。比入口白名单
    # PROVIDER_SAFE_IMAGE_MIMES 更严格：webp/gif 也有 provider 不支持，
    # 兜底救援时统一转码 JPEG（所有vision provider支持度最高且体积最小）
    _REENCODE_SAFE_IMAGE_MIMES = frozenset({"image/jpeg", "image/png"})

    # 🔧 事务#3152：provider vision 能解码的图片格式（PIL识别名）。
    # 精确对应 provider 报错列举的支持集合：
    #   "image is not a supported PNG, JPEG, WebP, GIF or BMP file"
    # 不在此集合的（SVG/AVIF/TIFF/损坏数据等）必须定向移除，否则每轮 400。
    _PROVIDER_VISION_IMAGE_FORMATS = frozenset(
        {"PNG", "JPEG", "JPG", "MPO", "WEBP", "GIF", "BMP", "DIB"}
    )

    # 图片附件 part 类型（OpenAI/qwen 兼容：image_url嵌套/平铺、input_image）
    _IMAGE_ATTACHMENT_PART_TYPES = frozenset({"image_url", "input_image"})

    @staticmethod
    def _image_part_url(part: dict) -> str | None:
        """提取图片附件part的url（image_url嵌套dict/平铺str/part顶层三种格式）"""
        holder = part.get("image_url")
        if isinstance(holder, dict):
            url = holder.get("url")
        elif isinstance(holder, str):
            url = holder
        else:
            url = part.get("url")
        return url if isinstance(url, str) else None

    def _image_part_provider_decodable(self, part: dict) -> bool:
        """图片附件能否被 provider vision 解码（按**实际字节内容**本地判定）

        判定项：
        1. data:image/* base64 URL 可解析且非空
        2. PIL 能全量解码（load）——SVG/缺插件格式/损坏数据在此失败
        3. 实际格式属于 provider 支持的位图格式（PNG/JPEG/WebP/GIF/BMP）
        4. 声明 mime 也是位图 mime（provider 可能按声明选择解码器）

        http(s) 等外部URL无法本地验证，保守视为可解码（保留），由全量清除兜底。
        """
        import base64 as _b64
        import io as _io

        url = self._image_part_url(part)
        if not url:
            return False
        if not url.startswith("data:image/"):
            return True
        header, sep, payload = url.partition(";base64,")
        if not sep or not payload:
            return False
        from peng.common.media import is_raster_image_mime

        if not is_raster_image_mime(header.removeprefix("data:").split(";", 1)[0]):
            return False
        try:
            raw = _b64.b64decode(payload, validate=False)
        except Exception:
            return False
        if not raw:
            return False
        try:
            from PIL import Image

            with Image.open(_io.BytesIO(raw)) as img:
                img.load()  # Image.open 懒加载，必须全量解码才能暴露截断/损坏
                fmt = (img.format or "").upper()
        except Exception:
            return False
        return fmt in self._PROVIDER_VISION_IMAGE_FORMATS

    def _strip_rejected_attachments(self, history) -> int:
        """定向移除 provider 无法解码的**图片附件**（就地修改history）。

        🔧 事务#3152（风主指示"从上下文history中删除出错的多模态数据"）：
        provider 拒绝某个图片附件（400 格式不支持/无法解码）时，只删除
        **本地验证确实无法解码**的图片part，其余有效附件保留——避免单个
        坏附件（如 read 误注入的 SVG）丢掉全部视觉信息。被移除的part替换为
        含 provider 报错原文的占位说明（错误反馈闭环，模型可见）。

        非图片附件（视频/音频/PDF）与外部URL图片不在此处理，交由调用方在
        无可移除附件时回退到全量清除（strip_sent_attachments）。

        Returns:
            移除的图片part数（0=没有可定向移除的坏附件）
        """
        removed_total = 0
        for msg in getattr(history, "_messages", []):
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            bad_ids = {
                id(p)
                for p in content
                if isinstance(p, dict)
                and p.get("type") in self._IMAGE_ATTACHMENT_PART_TYPES
                and not self._image_part_provider_decodable(p)
            }
            if not bad_ids:
                continue
            removed_total += len(bad_ids)
            kept: list = []
            texts: list[str] = []
            for p in content:
                if id(p) in bad_ids:
                    continue
                if isinstance(p, dict) and p.get("type") == "text":
                    texts.append(p.get("text", ""))
                else:
                    kept.append(p)
            text = "\n".join(t for t in texts if t)
            # 替换注入时的"已直接注入"提示：被拒附件已移除，原提示会诱导臆测
            if MessageHistory._INJECT_NOTICE_PREFIX in text:
                text = text.split(MessageHistory._INJECT_NOTICE_PREFIX, 1)[0].rstrip()
            notice = MessageHistory.attachment_part_rejected_notice(
                self.llm.error or "", len(bad_ids)
            )
            text = (text + "\n" if text else "") + notice
            # 有效附件保留：文本在前（与原注入顺序一致），其余part保持原相对顺序
            msg["content"] = [{"type": "text", "text": text}, *kept] if kept else text
        return removed_total

    def _reencode_history_images(self, history) -> int:
        """将history中非绝对安全格式的图片附件转码为JPEG（就地修改）。

        🔧 事务#1834：内容解析失败(HTTP 400图片输入格式/解析错误)的兜底
        救援层——history中可能存有provider不支持的图片格式（如修复前入库
        的BMP附件、provider连webp也不支持等），级1直接清除附件会永久丢失
        视觉信息，转码为provider通用JPEG后重试可完整保留。

        处理范围：content为list的消息中 image_url/input_image part 的
        data:image/* base64 URL（image_url嵌套/平铺两种格式均兼容）。
        转码失败的附件（数据损坏等）跳过，留待级1清除策略处理。

        🔧 事务#2119：是否转码以**实际内容**（PIL识别）判断，而非附件自称的
        mime——文件被误命名时（截图 BMP 存成 .png，事务#2081 实测 w_R1.png
        魔数为 'BM'）附件自称 image/png 而字节是 BMP，provider 按声明解码必然
        失败（400 "the image could not be read"），只看声明会漏判为"安全格式"。

        Returns:
            成功转码的附件数（0=无可转码附件）
        """
        import base64 as _b64
        import io as _io

        from peng.tools.file import PIL_FORMAT_TO_MIME

        reencoded = 0
        for msg in getattr(history, "_messages", []):
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") not in (
                    "image_url",
                    "input_image",
                ):
                    continue
                # 提取 url：image_url嵌套dict/平铺str/part顶层 三种格式
                holder = part.get("image_url")
                if isinstance(holder, dict):
                    url = holder.get("url")
                elif isinstance(holder, str):
                    url = holder
                else:
                    url = part.get("url")
                if not isinstance(url, str) or not url.startswith("data:image/"):
                    continue
                header, _sep, b64_payload = url.partition(";base64,")
                mime = header.removeprefix("data:").split(";", 1)[0]
                if not b64_payload:
                    continue
                try:
                    from PIL import Image

                    img = Image.open(_io.BytesIO(_b64.b64decode(b64_payload)))
                    img.load()
                    # 🔧 事务#2119：是否转码以**实际内容**（PIL识别）判断，而非
                    # 附件自称的 mime。文件被误命名时（截图 BMP 存成 .png，事务
                    # #2081 实测 w_R1.png 魔数为 'BM'）附件自称 image/png 而字节
                    # 是 BMP，provider 按声明解码必然失败（本地引擎 400
                    # "the image could not be read: cannot read the image"）；
                    # 只看声明会漏判为"安全格式"而跳过救援。按内容转码修复，
                    # 既解决 400 又不丢失视觉信息。
                    _actual_mime = PIL_FORMAT_TO_MIME.get((img.format or "").upper())
                    if _actual_mime == mime and mime in self._REENCODE_SAFE_IMAGE_MIMES:
                        # 实际格式与声明一致且属安全格式：无需转码
                        continue
                    # JPEG不支持alpha/CMYK：RGBA/LA/P白底合成，CMYK转RGB
                    if img.mode in ("RGBA", "LA", "P"):
                        img = img.convert("RGBA")
                        bg = Image.new("RGB", img.size, (255, 255, 255))
                        bg.paste(img, mask=img.split()[-1])
                        img = bg
                    elif img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    buf = _io.BytesIO()
                    img.save(buf, format="JPEG", quality=90)
                    new_url = (
                        f"data:image/jpeg;base64,{_b64.b64encode(buf.getvalue()).decode('utf-8')}"
                    )
                    if isinstance(holder, dict):
                        holder["url"] = new_url
                    elif isinstance(holder, str):
                        part["image_url"] = new_url
                    else:
                        part["url"] = new_url
                    reencoded += 1
                except Exception as e:
                    logger.warning(
                        f"[ToolEngine] 图片附件转码救援失败(留待级1清除): mime={mime}: {e}"
                    )
        return reencoded

    def _content_filter_next_action(self, history) -> str:
        """内容审核拦截(HTTP 400敏感内容)的逐级升级清除策略。

        背景：上下文中存在触发provider内容审核的内容时，重试相同内容必然
        再次失败。触发源可能在任意消息中——最常见是多模态图片附件，而附件
        可能位于user消息也可能位于tool结果消息（如read工具读图）；只删
        user消息文本无法消除触发源，会导致无限重试死循环。

        策略：每失败一轮调用本方法执行下一级清除动作（无效动作自动跳级），
        逐级扩大清除范围直至审核通过：
          级0: 🔧 事务#1834 内容解析失败类错误且首次进入（deletions==0）时，
               先尝试转码救援：将history中非安全格式图片附件转码JPEG后重试，
               完整保留视觉信息（级1清除附件会永久丢失视觉，导致模型反复
               read反复失败的死循环）。救援不递增级别编号，转码后仍失败则
               无可转附件（返回0）自然进入下一步。
               🔧 事务#3152：转码救援后，再**定向移除**本地验证无法解码的
               图片附件（SVG/损坏数据等，provider 必 400），仅删坏附件、
               其余有效附件保留，并把 provider 报错原文返回给大模型。该动作
               同样不递增级别编号（可逐轮移除剩余的坏附件），直到没有可
               移除的坏附件才落入级1全量清除。
          级1: 清除history中所有消息的多模态附件part（复用只发送一次机制
               的strip_sent_attachments，覆盖user/tool消息）
          级2: 删除最后一条user消息（可能是触发审核的文本输入）
          级3+: 裁剪最后一个完整轮次（从最后一个user消息到尾部），逐步
               逼近并裁掉更早的可疑内容；轮次整体裁剪天然保持
               assistant(tool_calls)与tool结果的配对完整
        下限保护：消息数裁剪到 _CONTENT_FILTER_MIN_MESSAGES 仍被拦截时，
        说明可疑内容是用户原始任务本身，放弃重试。

        Args:
            history: MessageHistory 对象（就地修改）

        Returns:
            执行的清除动作描述（用于系统消息输出）

        Raises:
            RuntimeError: 所有级别用尽且消息数已到下限仍被拦截
        """
        messages = getattr(history, "_messages", [])
        stage = self._content_filter_deletions
        _is_parse_kind = "内容解析失败" in (getattr(self, "_content_filter_kind", "") or "")

        # 🔧 事务#1834：内容解析失败类错误（图片输入格式/解析错误）优先
        # 转码救援（仅首次，deletions==0）：history中存有provider不支持
        # 的图片格式（如修复前入库的BMP，事务#1822）时，转码为通用JPEG
        # 后重试可完整保留视觉信息。转码后再失败则无可转附件（返回0），
        # 自然落入下方级1清除逻辑，级别序列保持不变。
        if self._content_filter_deletions == 0 and _is_parse_kind:
            reencoded = self._reencode_history_images(history)
            if reencoded > 0:
                return f"转码 {reencoded} 个图片附件为JPEG（provider通用格式）"

        # 🔧 事务#3152：转码后仍失败（或本来就无药可救的附件，如 read 误注入
        # 的 SVG）——**定向移除**provider无法解码的图片附件，只删坏附件、
        # 其余有效附件保留；占位说明带 provider 报错原文（错误返回给大模型）。
        # 可重复执行：每轮至少移除1个坏附件，全部移除后自然落入级1。
        if self._content_filter_deletions == 0 and _is_parse_kind:
            rejected = self._strip_rejected_attachments(history)
            if rejected > 0:
                return (
                    f"定向移除出错的多模态附件 {rejected} 个（provider无法解码，其余有效附件保留）"
                )

        while True:
            if stage == 0:
                # 级1：清除多模态附件（审核拦截最常见触发源，含tool消息中的附件）
                stage += 1
                # 🔧 事务#2119：解析失败类错误（provider 读不出附件/附件字节与声明
                # 不符）用**错误反馈文案**替换附件——把 provider 报错返回给大模型，
                # 让它知道该附件从未送达并自行重新读取/转码；"已随上一轮请求发送
                # 给你"的默认说明在此语义下是假的（会诱导模型臆测图片内容）。
                _notice = None
                if "内容解析失败" in (getattr(self, "_content_filter_kind", "") or ""):
                    _notice = history.attachment_rejected_notice(self.llm.error or "")
                removed = history.strip_sent_attachments(notice=_notice)
                if removed > 0:
                    self._content_filter_deletions = stage
                    return f"清除多模态附件 {removed} 个（图片/音视频/PDF）"
                continue  # 无附件可清，自动跳级
            if stage == 1:
                # 级2：删除最后一条user消息
                stage += 1
                for i in range(len(messages) - 1, -1, -1):
                    if messages[i].get("role") == "user":
                        deleted_msg = messages.pop(i)
                        self._content_filter_deletions = stage
                        content = deleted_msg.get("content", "")
                        desc = (
                            f"{len(content)}字符" if isinstance(content, str) else "多模态content"
                        )
                        return f"删除最后一条user消息({desc})"
                continue  # 无user消息可删，自动跳级
            # 级3+：裁剪最后一个完整轮次（从最后一个user消息到尾部），
            # 每次删除一个轮次逐步逼近更早的可疑内容；user开启的轮次整体
            # 裁剪天然保持assistant(tool_calls)与tool结果的配对完整
            if len(messages) <= self._CONTENT_FILTER_MIN_MESSAGES:
                raise RuntimeError(
                    f"内容审核拦截持续存在：已逐级清除多模态附件/user消息/"
                    f"{max(0, stage - 1)}个尾部轮次，上下文已裁剪至下限"
                    f"({len(messages)}条)仍被provider拦截(400)，疑似用户原始"
                    f"任务内容本身触发审核，停止重试。请人工检查事务上下文。"
                )
            stage += 1
            last_user_idx = -1
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "user":
                    last_user_idx = i
                    break
            if last_user_idx == -1:
                # 无user消息（全为assistant/tool）：清空全部，下次调用触发下限raise
                removed_count = len(messages)
                del messages[:]
            else:
                removed_count = len(messages) - last_user_idx
                del messages[last_user_idx:]
            self._content_filter_deletions = stage
            return f"裁剪上下文尾部 {removed_count} 条消息"

    def _should_report_system_error(self, error_content: str) -> bool:
        """检查系统报错是否应该被报告（去重检测）

        检测最近的系统报错历史中是否已有类似的报错签名。
        如果在最近 error_dedup_rounds 轮内已有类似报错，则不再重复报告。

        Args:
            error_content: 错误内容

        Returns:
            True: 应该报告（首次出现或与最近的报错不同）
            False: 重复报错，应跳过
        """
        signature = self._error_signature(error_content)

        # 检查最近的报错签名中是否已有类似的
        recent = self._recent_system_errors[-self._error_dedup_rounds :]
        if signature in recent:
            return False

        # 记录本次报错签名
        self._recent_system_errors.append(signature)
        # 只保留最近 error_dedup_rounds * 2 条（允许一定的变化窗口）
        max_keep = self._error_dedup_rounds * 2
        if len(self._recent_system_errors) > max_keep:
            self._recent_system_errors = self._recent_system_errors[-max_keep:]

        return True

    def _mark_provider_blocked(self, until_epoch: float | None, reason: str) -> bool:
        """把当前 provider 的额度耗尽/限流状态**持久化**为确定性硬阻塞（事务#2666）

        【风主紧急指示】额度耗尽状态与恢复时刻必须落盘（failed_providers.json），
        让其他事务——包括新启动/restart/resume 的——经 load_failed_providers 继承
        该状态并直接跳过该 provider，绝不重复发起注定再次429的请求。

        Args:
            until_epoch: 恢复时刻（epoch秒），None=服务端未声明恢复时间（保守冷却）
            reason: 原因文案（写入持久化记录，便于诊断）

        Returns:
            True: 已标记且当前处于硬阻塞；False: provider/配置缺失或标记失败
        """
        provider = self.llm.provider or ""
        cfg = getattr(self.llm, "config", None)
        if not provider or cfg is None:
            return False
        try:
            cfg.mark_provider_blocked(provider, until_epoch, reason)
            return cfg.blocked_remaining(provider) > 0
        except Exception as e:
            logger.debug(f"[ToolEngine] 持久化额度硬阻塞标记失败(忽略): {provider}: {e}")
            return False

    def _mark_rate_domain_blocked(self, until_epoch: float, reason: str) -> list[str]:
        """🔧 事务#2689：持续速率限制升级——把**同限流域（同账户）**的启用provider
        一并持久化硬阻塞（旧实现只标记当前provider，切换到同账户的flash必然再次429）

        Returns:
            被标记的provider名列表（配置缺失/异常时返回[]）
        """
        cfg = getattr(self.llm, "config", None)
        provider = self.llm.provider or ""
        if not provider or cfg is None:
            return []
        try:
            marked = cfg.mark_domain_blocked(provider, until_epoch, reason)
            if not marked:
                # 域归组失败兜底：至少标记当前provider
                self._mark_provider_blocked(until_epoch, reason)
                marked = [provider]
            logger.warning(
                f"[ToolEngine] 事务#{self._task_id}限流域整体硬阻塞（同账户共享配额池）: "
                f"{', '.join(marked)}，恢复时刻{quota_eta_text(until_epoch)}"
            )
            return marked
        except Exception as e:
            logger.debug(f"[ToolEngine] 同域硬阻塞标记失败(忽略): {e}")
            self._mark_provider_blocked(until_epoch, reason)
            return [provider]

    def _rate_domain(self) -> str:
        """🔧 事务#2689：当前provider的限流域key（同api_key+base_url归组）

        同一账户的不同模型（如 z-glm5.3 与 z-glm5.3-flash 共用同一api_key）共享
        一个RPM配额池，必须共享一个闸门——分开计数必然各自打满账户配额形成活锁。
        """
        cfg = getattr(self.llm, "provider_config", None)
        if not isinstance(cfg, dict):
            return ""
        try:
            return rate_domain_key(cfg)
        except Exception as e:
            logger.debug(f"[ToolEngine] 限流域key计算失败(忽略): {e}")
            return ""

    def _record_rate_throttle(self, reason: str, declared_wait: float | None) -> dict[str, Any]:
        """🔧 事务#2689：把一次速率限制(429)登记到跨进程限流闸门

        Returns:
            闸门退避状态 {"interval","wait","count","until","throttled_total","escalate"}
        """
        domain = self._rate_domain()
        if not domain:
            # 无法归组（provider配置缺失）：保守按基础窗口退避，绝不放行高频试探
            now = time.time()
            return {
                "interval": 1.0,
                "wait": RATE_GATE_MAX_WINDOW_SECONDS,
                "count": 0,
                "until": now + RATE_GATE_MAX_WINDOW_SECONDS,
                "throttled_total": 0.0,
                "escalate": False,
            }
        try:
            return get_rate_gate().record_throttle(
                domain, reason=reason, declared_wait=declared_wait
            )
        except Exception as e:
            logger.debug(f"[ToolEngine] 限流闸门登记失败(忽略): {e}")
            now = time.time()
            return {
                "interval": 1.0,
                "wait": RATE_GATE_MAX_WINDOW_SECONDS,
                "count": 0,
                "until": now + RATE_GATE_MAX_WINDOW_SECONDS,
                "throttled_total": 0.0,
                "escalate": False,
            }

    def _has_pending_interrupts(self) -> bool:
        """
        检测事务是否有待处理的**控制信号**中断：
        - 未处理的控制信号（cancel/pause/resume/restart）

        注意：新回复消息和未读info**不在此处检测**（用户明确要求：回复消息/info
        不要打断思考）。它们由每轮迭代开始时的 _get_unread_reply/_get_task_info
        自然注入处理——当前思考流和工具调用循环正常完成后，下一轮迭代边界
        才处理新消息/info，不中断、不丢弃当前迭代已产生的思考内容。

        例外：以感叹号开头的新回复消息/未读info是紧急指示，由
        _has_urgent_interrupts 独立检测并打断思考立刻处理（事务#1860）。

        控制信号（pause/cancel等）是系统级控制操作，必须立即响应，
        因此仍在流式循环中检测（thinking每chunk + 每32chunk各一次）。

        Returns:
            True 表示有控制信号中断，应该停止当前思考跳过本次迭代
        """
        # 🔧 事务#4482：getattr 防御——测试用 object.__new__ 绕过 __init__ 构造引擎时无 _task_id
        task_id = getattr(self, "_task_id", None)
        if not task_id:
            return False

        # 🔧 事务#3166：节流——思考流每个thinking chunk都会调用本方法，此前每chunk
        # 一次 get_unprocessed_task_controls() 全表DB查询（实测1.6ms/次，多进程并发
        # 写入时锁竞争会更慢），是思考阶段输出滞后于LLM实际生成速度的主要瓶颈之一。
        # 0.5s节流窗口内复用缓存结果；检测到中断时立即复位节流（消费由迭代边界完成，
        # 复位避免窗口内过期缓存导致重复跳迭代）。控制信号响应延迟≤0.5s，与
        # _has_urgent_interrupts（1s节流）及工具批次watchdog（1s节流）同级，可接受。
        now = time.monotonic()
        if now - self._last_pending_check_ts < 0.5:
            return self._last_pending_interrupt_result
        self._last_pending_check_ts = now

        result = False
        # 检查未处理的控制信号
        try:
            controls = self.task_manager.db.get_unprocessed_task_controls()
            if controls:
                for control in controls:
                    if control["task_id"] == task_id:
                        action = control["action"]
                        if action in ("cancel", "pause", "resume", "restart"):
                            logger.info(
                                f"⚡ [ToolEngine] 事务#{task_id}检测到控制信号[{action}]，停止思考跳过本次迭代"
                            )
                            result = True
                            break
        except Exception as e:
            logger.debug(f"[ToolEngine] 检查控制信号失败: {e}")

        if result:
            # 复位节流：中断将触发跳迭代，复位避免0.5s窗口内的过期缓存
            self._last_pending_check_ts = 0.0
        self._last_pending_interrupt_result = result
        return result

    def _has_urgent_interrupts(self) -> str | None:
        """检测是否有以感叹号开头的**紧急**新回复消息/新info（事务#1860）

        以感叹号（半角 ! 或全角 ！）开头的新回复消息/未读info视为紧急指示，
        优先级等同控制信号，必须立刻响应：
        - 打断当前思考流（调用方设置 should_skip_iteration，与控制信号同路径）
        - 打断正在运行的bash工具调用进程（tools/bash.py _interrupt_monitor）
        - 下一轮迭代边界 _get_unread_reply/_get_task_info 立刻注入处理

        普通消息/info不打断思考，仍由迭代边界自然注入（见 _has_pending_interrupts）。

        消费点唯一性：本方法只做**预览**（不消费），标记已读仍由迭代边界的
        _get_unread_reply/_get_task_info 负责，保证打断后消息必然被处理。
        bash侧监控同样只预览（processing状态/未读info），与消费语义一致。

        Returns:
            紧急中断原因描述（None表示无紧急中断）
        """
        task_id = self._task_id
        if not task_id:
            return None

        # 节流：思考流每个thinking chunk都会调用，DB查询限频1秒；
        # 缓存仅在节流窗口内复用（检测到中断时立刻复位，避免消费后过期缓存）
        now = time.monotonic()
        if now - self._last_urgent_check_ts < 1.0:
            return self._last_urgent_interrupt_reason
        self._last_urgent_check_ts = now

        reason = None

        # 1. 检查未读info（预览，不消费）
        try:
            info_items = self.task_manager.db.get_task_info(task_id, mode="unread")
            for item in info_items:
                content = (item.get("content") or "").replace("\\n", "\n")
                if is_urgent_content(content):
                    reason = f"收到感叹号开头的紧急info：{content.strip()[:100]}"
                    break
        except Exception as e:
            logger.debug(f"[ToolEngine] 检查紧急info失败: {e}")

        # 2. 检查未读回复消息（仅根事务负责，与 _get_unread_reply 一致；预览不消费）
        if not reason and not self.task_manager.get_parent_id(task_id):
            try:
                for reply in self._get_processing_messages(self._message_id):
                    if is_urgent_content(reply.content):
                        reason = (
                            f"收到感叹号开头的紧急消息#{reply.id} "
                            f"[{reply.timestamp}] {reply.sender}：{(reply.content or '').strip()[:100]}"
                        )
                        break
            except Exception as e:
                logger.debug(f"[ToolEngine] 检查紧急回复消息失败: {e}")

        if reason:
            logger.info(f"⚡ [ToolEngine] 事务#{task_id}检测到紧急中断：{reason}")
            # 复位节流：中断将触发跳迭代，消费由迭代边界完成，
            # 复位避免1秒窗口内的过期缓存导致重复跳迭代
            self._last_urgent_check_ts = 0.0

        self._last_urgent_interrupt_reason = reason
        return reason

    def _get_processing_messages(self, current_message_id: int | None) -> list[dict[str, Any]]:
        """
        检查是否有新的待处理回复消息（支持事务执行过程中响应新需求）

        Args:
            current_message_id: 当前处理的根消息ID

        Returns:
            新消息列表（只返回与当前事务相关的消息）
        """
        try:
            # 过滤出与当前消息链相关的消息
            # 策略：只返回当前消息链的回复消息（reply_to指向链首或链中的消息）
            processing_messages = []
            if current_message_id:
                # 获取当前消息的回复链
                chain = self.message_manager.get_message_tree(current_message_id)
                if chain is None:
                    logger.warning(
                        f"📜  事务#{self._task_id}的消息树#{current_message_id} 不存在，可能是消息已被删除。"
                    )
                    return []
                # 过滤：回复给链中任一消息的未读消息
                for msg in chain.all_messages:
                    if (
                        msg.id != current_message_id
                        and msg.status == "processing"
                        and msg.receiver == get_agent_name()
                    ):  # 仅处理发送给agent的消息
                        processing_messages.append(msg)
            logger.debug(
                f"📜  事务#{self._task_id}的消息树#{current_message_id}中待处理消息数量: {len(processing_messages)}"
            )
            return processing_messages

        except Exception as e:
            logger.warning(f"检查事务#{self._task_id}的待定消息失败: {e}\n{traceback.format_exc()}")
            return []

    # Windows 盘符路径模式（D:/... 或 D:\...）：平台未知时据此判定大小写折叠
    _WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

    @staticmethod
    def _workdir_compare_key(workdir: str, platform: str = "") -> str:
        """将 workdir 规范化为可比较键（用于 nest+workdir 冲突检测）

        处理同一目录的多种字符串写法（事务#1920：#1873 的 'D:\\work\\fcc'
        与 #1919 的 'D:/work/fcc' 严格相等比较漏检）：
        - 斜杠方向统一（Windows 反斜杠 ↔ 正斜杠）
        - normpath：合并重复斜杠、解析 . / ..、去尾部斜杠
        - 大小写折叠：Windows/macOS 文件系统不区分大小写；Linux 区分不折叠；
          platform 未知时按盘符路径（^[A-Za-z]:）判定 Windows 风格折叠

        Args:
            workdir: 事务的 workdir 原始字符串
            platform: nest 平台（"Windows"/"Linux"/"Darwin"等，空为未知）

        Returns:
            规范化后的比较键字符串
        """
        w = (workdir or "").strip().replace("\\", "/")
        w = posixpath.normpath(w)
        plat = (platform or "").strip().lower()
        case_insensitive = (
            plat.startswith("win") or plat.startswith("darwin") or plat.startswith("mac")
        )
        if case_insensitive or ToolExecutionEngine._WIN_DRIVE_RE.match(w):
            w = w.casefold()
        return w

    def _check_workdir_conflicts(self):
        """检测并通知 nest+workdir 冲突的运行中事务

        在事务 start/restart/resume 时调用。
        查找与本事务 nest 和 workdir 都相同的其他**根**运行中事务，
        对每个冲突事务注入 info 提示；本事务自身的警告保存到
        self._workdir_conflict_warnings，由迭代循环内 _get_task_info
        中已验证安全的 history.add_user 点注入（不打断当前thinking/操作，
        由迭代自然处理）。

        冲突判定：nest 非空 且 workdir 非空，nest 大小写不敏感相同，
        且 workdir 规范化后相同（_workdir_compare_key：斜杠方向/尾斜杠/
        . / .. / 大小写按 nest 平台折叠，事务#1920）。
        排除子事务（有 parent_task_id 的），因为子事务的文件操作受父事务调度，
        与外部根事务的冲突检测意义不大，反而会造成噪音。
        """
        try:
            task = self._task
            if not task:
                return

            my_nest = (task.get("nest") or "").strip()
            my_workdir = (task.get("workdir") or "").strip()
            # nest 或 workdir 为空时不检测（都未指定不构成实际冲突）
            if not my_nest or not my_workdir:
                return

            my_task_id = self._task_id

            # 事务总管(#2)不参与冲突检测：总管只监控调度、不修改文件，
            # 与其他事务共享 nest+workdir 是正常设计，冲突警告对其纯属噪音
            if my_task_id == 2:
                return

            # 获取所有运行中事务
            running_tasks = self.task_manager.db.get_running_tasks()

            # 本事务的比较键：nest 大小写不敏感（防配置写法差异漏检），
            # workdir 按 nest 平台规范化（斜杠方向/尾斜杠/./../大小写，
            # 事务#1920：同一目录 'D:\\work\\fcc' vs 'D:/work/fcc' 漏检修复）
            my_platform = self._get_nest_platform(my_nest)
            my_nest_key = my_nest.casefold()
            my_workdir_key = self._workdir_compare_key(my_workdir, my_platform)

            # 过滤出 nest 和 workdir 都相同的冲突事务（排除自身和子事务）
            conflict_tasks = []
            for t in running_tasks:
                if t.get("id") == my_task_id:
                    continue
                # 排除子事务：子事务的文件操作受父事务调度，不单独参与冲突检测
                if t.get("parent_task_id"):
                    continue
                # 排除事务总管#2：总管只监控调度、不修改文件，永不构成实际冲突
                if t.get("id") == 2:
                    continue
                t_nest = (t.get("nest") or "").strip()
                t_workdir = (t.get("workdir") or "").strip()
                if not t_nest or not t_workdir:
                    continue
                # nest 相同（大小写不敏感）才比较 workdir（同一 nest 平台语义一致）
                if t_nest.casefold() != my_nest_key:
                    continue
                # workdir 规范化键比较（同一目录不同写法视为冲突）
                if self._workdir_compare_key(t_workdir, my_platform) == my_workdir_key:
                    conflict_tasks.append(t)

            if not conflict_tasks:
                return

            # 构建冲突信息
            conflict_ids = [str(t["id"]) for t in conflict_tasks]
            conflict_list = ", ".join(f"#{tid}" for tid in conflict_ids)

            logger.info(
                f"[ToolEngine] 事务#{my_task_id} 检测到 nest+workdir 冲突: "
                f"nest={my_nest}, workdir={my_workdir}, 冲突事务: {conflict_list}"
            )

            # 本事务的冲突警告：保存到列表，由迭代循环内 _get_task_info 的安全注入点
            # 以 history.add_user 注入（不通过info注入打断当前thinking/操作，由迭代自然处理；
            # 允许重复添加以便 resume 时再次提醒）
            self_info = self._prompts.workdir_conflict_warning_self.format(
                nest=my_nest, workdir=my_workdir, conflict_list=conflict_list
            )
            self._workdir_conflict_warnings.append(f"\n{self_info}\n")

            # 向每个冲突事务注入 info
            for t in conflict_tasks:
                tid = t["id"]
                other_info = self._prompts.workdir_conflict_warning_other.format(
                    task_id=my_task_id, nest=my_nest, workdir=my_workdir
                )
                try:
                    # 事务#2089：记录发送者，接收方知道是哪个事务的冲突警告
                    self.task_manager.db.add_task_info(
                        task_id=tid,
                        info_content=other_info,
                        sender=f"事务#{my_task_id}",
                        dedup=True,
                    )
                except Exception as e:
                    logger.debug(f"[ToolEngine] 向冲突事务#{tid} 注入info失败: {e}")

        except Exception as e:
            logger.warning(f"[ToolEngine] 事务#{self._task_id} 检测workdir冲突失败: {e}")

    def _get_task_full_context(self, history):
        text = ""
        task = self.task_manager.get_task(self._task_id)
        workdir = task.get("workdir")
        if not workdir:
            workdir = get_working_directory()
        # 只有根事务才需获取消息完整上下文
        if not task.get("parent_task_id"):
            message_id = self._message_id
            # 获取消息链头部
            chain_head = self.message_manager.get_chain_head(message_id)
            if chain_head:
                chain_head_id = chain_head.get("id", message_id)
                # 构建消息链上下文
                text = self.message_manager.db.build_context_history(chain_head_id, False)
                if text:
                    # 添加消息树到历史
                    text = self._prompts.task_context_prefix.format(text=text)
            tree = self.task_manager.db.get_tree_text(self._task_id, content_max_len=8192)
            text = self._prompts.task_context_root_suffix.format(
                text=text, workdir=workdir, task_id=self._task_id, detail=tree
            )
        else:
            content = task.get("content") or ""
            text = self._prompts.task_context_root_suffix.format(
                text=text, workdir=workdir, task_id=self._task_id, detail=content
            )
        history.add_user(text)

    def _get_unread_reply(self, history):
        message_id = self._message_id
        task_id = self._task_id
        # 在self.history中添加message_id消息的消息树和最新回复
        self._processing_messages = []
        # 只有根事务负责检查新消息
        if not self.task_manager.get_parent_id(task_id):
            try:
                # 新消息检测仅用于用户通知，实际注入在tool_engine的下一轮LLM调用前处理
                self._processing_messages = self._get_processing_messages(message_id)
                for reply in self._processing_messages:
                    # 单独添加最新回复到历史
                    sender = reply.sender
                    content = reply.content
                    history.add_user(
                        self._prompts.pending_reply_format.format(
                            message_id=reply.id,
                            timestamp=reply.timestamp,
                            sender=sender,
                            content=content,
                        )
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        source="task",
                        content=f"📜 {ANSI_COLORS.get('gray')} 待处理消息#{reply.id} [{reply.timestamp}] {sender} ：{content}{ANSI_COLORS.get('reset')}\n",
                    )
                # 标记为已读
                for reply in self._processing_messages:
                    reply_id = reply.id
                    self.message_manager.db.update_message_status(reply_id, "done")
                self._processing_messages = []
            except Exception as e:
                logger.warning(
                    f"[ToolEngine] 添加最新回复到历史失败: {e}\n{traceback.format_exc()}"
                )
                self._processing_messages = []

    def _get_task_info(self, history, all=False):
        # === Info字段处理机制：检查事务Info字段并注入 ===
        # 只使用未读info，使用后标记为已读（不删除）
        # 通过 TaskDatabase 的 info 管理函数操作，确保与 bin/task info 命令格式一致

        db = self.task_manager.db
        task = db.get_task(self._task_id)
        task_nest = self._task.get("nest") if self._task else None
        task_workdir = self._task.get("workdir") if self._task else None

        if task_nest and task_workdir:
            # 只在首次注入或 nest/workdir 变化时才注入，避免每次迭代重复
            if task_nest != self._last_injected_nest or task_workdir != self._last_injected_workdir:
                # 获取 nest 平台信息（Windows/Linux 等）
                nest_platform = self._get_nest_platform(task_nest)
                platform_str = (
                    self._prompts.nest_platform_info.format(platform=nest_platform)
                    if nest_platform
                    else ""
                )
                history.add_user(
                    self._prompts.nest_workdir_info.format(
                        task_id=self._task_id,
                        nest=task_nest,
                        workdir=task_workdir,
                        platform=platform_str,
                    )
                )
                self._last_injected_nest = task_nest
                self._last_injected_workdir = task_workdir

        # nest+workdir 冲突警告注入：此处位于迭代循环内（mark_iteration_start 之后），
        # history.add_user 的 merge 安全，由迭代自然处理，不打断当前thinking/操作；
        # 注入后清空，保证每次 run_stream 仅注入一次（resume 时重新检测可再次注入）
        if self._workdir_conflict_warnings:
            for warning in self._workdir_conflict_warnings:
                history.add_user(warning)
                get_output_manager().write_output(
                    task_id=self._task_id,
                    source="task",
                    content=f"{ANSI_COLORS.get('bright_red')}{warning.strip()}{ANSI_COLORS.get('reset')}\n",
                )
            self._workdir_conflict_warnings.clear()

        # 获取未读或全部 info 列表
        mode = "all" if all else "unread"
        info_items = db.get_task_info(self._task_id, mode=mode)
        if not info_items:
            return

        # 记住要标记为已读的内容（当前未读项）
        items_to_mark = list(info_items)

        # 提取内容并去重（保留顺序，去除完全相同内容的重复项）
        seen = set()
        deduped_items = []
        for item in items_to_mark:
            content = item["content"].replace("\\n", "\n")
            if content not in seen:
                seen.add(content)
                deduped_items.append(item)

        # 限制注入的最大info数量，只保留最新的条目
        MAX_INFO_INJECT = 10
        if len(deduped_items) > MAX_INFO_INJECT:
            logger.warning(
                f"[ToolEngine] 事务#{self._task_id}有{len(deduped_items)}条未读info，"
                f"仅注入最新{MAX_INFO_INJECT}条"
            )
            deduped_items = deduped_items[-MAX_INFO_INJECT:]

        # 提取内容（事务#2089：带发送者标识 [来自 事务#N/风主🍃]，旧数据无sender不显示）
        # 注意：紧急检测（is_urgent_content）必须用原始内容，前缀会破坏首字符判断
        raw_contents = [item["content"].replace("\\n", "\n") for item in deduped_items]
        contents = []
        for item, raw in zip(deduped_items, raw_contents):
            sender = item.get("sender")
            contents.append(f"[来自 {sender}] {raw}" if sender else raw)
        info_text = "\n".join(contents)

        # 标记**本次读到的未读info**为已读（事务#2064：精确按项标记，
        # 不再用 mode="all"——消费瞬间用户/其他进程新注入的info（含感叹号
        # 紧急指示）会被 all 误标已读导致内容丢失且紧急中断检测永远查不到）
        success = db.mark_info_items_read(self._task_id, items_to_mark, read=True)
        if not success:
            logger.error(
                f"❌[ToolEngine] 严重错误！！！info已读状态更新错误 task_id={self._task_id}"
            )
        else:
            # 同步更新缓存，避免下次调用时从旧缓存读取到未读info导致重复添加
            updated_info_list = db.get_task_info(self._task_id, mode="all")
            from peng.task.info import serialize_info_list

            self._task["info"] = serialize_info_list(updated_info_list)

        if info_text:
            # 🔧 事务#2064：紧急info（感叹号开头）注入用强制性文案——
            # 实测#2077事故：普通"最新指示"文案被模型当成背景噪声无视，
            # 打断4次仍继续死循环（同一脚本写到第31版）。紧急指示必须
            # 以最高优先级措辞注入，明确要求停止当前行为模式。
            # 事务#2089：紧急检测用原始内容（无[来自]前缀），指示人用真实发送者
            _has_urgent = any(is_urgent_content(c) for c in raw_contents)
            if _has_urgent:
                # 紧急指示人：优先取紧急项的发送者（事务#N/风主🍃），旧数据回退master名
                urgent_sender = next(
                    (
                        item.get("sender")
                        for item, raw in zip(deduped_items, raw_contents)
                        if is_urgent_content(raw) and item.get("sender")
                    ),
                    get_master_name(),
                )
                history.add_user(
                    self._prompts.info_injection_urgent.format(
                        info_text=info_text, urgent_sender=urgent_sender
                    )
                )
            else:
                history.add_user(
                    self._prompts.info_injection_normal.format(
                        task_id=self._task_id, info_text=info_text
                    )
                )
        logger.debug(
            f"[ToolEngine] Info字段处理: {len(items_to_mark)}个未读info（去重后{len(deduped_items)}个）已标记为已读"
        )
        get_output_manager().write_output(
            task_id=self._task_id,
            source="task",
            # 事务#2089续：来源由各条[来自]前缀表达（风主反馈"风主🍃 ：[来自 风主🍃]"重复）；
            # 无sender的系统消息不显示来源（此前误标为风主）
            content=f"🏷️  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {ANSI_COLORS.get('bold')}{ANSI_COLORS.get('bright_green')}{info_text}{ANSI_COLORS.get('reset')}\n",
        )

    def _get_nest_platform(self, nest_name: str) -> str:
        """获取指定 nest 的平台信息（Windows/Linux 等）

        使用公共函数 get_nest_platform()（两级查询）：
        1. NestBridgeManager（主服务进程场景）
        2. webui HTTP API（事务子进程场景，NestBridgeManager 无连接）

        Args:
            nest_name: nest 的 display_key

        Returns:
            平台信息字符串（如 "Windows"、"Linux"），获取失败返回空字符串
        """
        try:
            from peng.tools._nest_helper import get_nest_platform

            return get_nest_platform(nest_name)
        except Exception as e:
            logger.debug(f"[ToolEngine] 获取nest平台信息失败: {e}")
            return ""

    def _is_multimodal_provider(self) -> bool:
        """当前 provider 是否具备多模态能力（vision=true/yes/on/enabled/only）

        优先从 self.llm.provider_config 读取 vision 字段（chat_stream 每次
        选取 provider 后更新，provider 切换时自动跟随）。
        首次迭代 provider_config 尚未设置时，通过 chat_stream 相同的选择逻辑
        （get_provider + prefer_vision）预判将要使用的 provider，确保第一轮
        LLM 调用前就能完成多模态注入（否则模型看不到图片会先调read工具）。
        """
        provider_config = getattr(self.llm, "provider_config", None)
        if not provider_config:
            # 预判provider：与 chat_stream 保持一致的选择逻辑
            try:
                task = self._task or {}
                content = task.get("content") or ""
                cfg = load_config().llm
                fetch_result = cfg.fetch_providers(content) or cfg.fetch_providers(
                    self._history.get_system()
                )
                favorites = fetch_result[0] if fetch_result else None
                prefer_vision = False
                if content:
                    from peng.llm.multimodal import extract_file_refs

                    prefer_vision = bool(extract_file_refs(content))
                # 未读info也参与检测（与chat_stream一致）
                info_raw = task.get("info") or "[]"
                try:
                    info_list = json.loads(info_raw) if isinstance(info_raw, str) else info_raw
                    if isinstance(info_list, list):
                        unread = "\n".join(
                            i.get("content", "")
                            for i in info_list
                            if isinstance(i, dict) and not i.get("read")
                        )
                        if unread:
                            prefer_vision = prefer_vision or bool(extract_file_refs(unread))
                except Exception:
                    pass
                provider_data = cfg.get_provider(
                    current=getattr(self.llm, "provider", None),
                    favorites=favorites,
                    prefer_vision=prefer_vision,
                    wait_for_usable=False,  # 能力预判是信息型查询，不等待
                )
                if provider_data:
                    provider_config = provider_data
            except Exception as e:
                logger.debug(f"[ToolEngine] 预判provider失败(忽略): {e}")
        vision = (provider_config or {}).get("vision", "disabled")
        return str(vision).lower() in ("true", "yes", "on", "enabled", "only")

    def _has_vision_provider_available(self) -> bool:
        """配置中是否存在启用的、可承担普通LLM任务的vision provider

        read等工具返回多模态附件时，若当前provider不支持vision但存在可用的
        vision provider，仍将附件注入history（由chat_stream的prefer_vision
        选择逻辑切换到vision provider发送）；若完全没有vision provider则
        丢弃附件避免history堆积大体积base64。
        """
        try:
            cfg = load_config().llm
            from peng.config.loader import is_provider_vision_runtime_disabled

            for _name, p in cfg.providers.items():
                if (
                    getattr(p, "enable", False)
                    and p.is_vision_enabled()
                    and not p.is_vision_only()
                    and not is_provider_vision_runtime_disabled(_name)
                ):
                    return True
        except Exception as e:
            logger.debug(f"[ToolEngine] 检查vision provider可用性失败(忽略): {e}")
        return False

    async def _inject_multimodal_files(self, history: MessageHistory) -> None:
        """多模态注入：将本轮新增 user 消息中引用的多模态文件转为 content part

        仅当当前 provider 具备多模态能力时执行。扫描本轮迭代新增的 user
        消息（自上次注入以来的文本内容），提取 "@file=<path>" 和 webui
        "[附件]" 引用，按扩展名识别类型（image/video/audio/pdf），读取文件
        构建 OpenAI 兼容 content part，替换该消息的 content 为多模态列表。

        已注入的消息（content 为 list）跳过，避免重复加载。
        加载失败时保留纯文本并追加错误提示。
        """
        if not self._is_multimodal_provider():
            return

        from peng.llm.multimodal import extract_file_refs, load_multimodal_parts

        # 本轮新增 user 消息：从上次注入游标开始扫描
        msgs = history._messages
        start = getattr(self, "_mm_scan_cursor", 0)
        if start > len(msgs):
            start = len(msgs)
        task = self._task or {}
        workdir = task.get("workdir") or get_working_directory()
        nest_name = task.get("nest")

        cursor = start
        for i in range(start, len(msgs)):
            msg = msgs[i]
            cursor = i + 1
            if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
                continue
            content = msg["content"]
            refs = extract_file_refs(content)
            if not refs:
                continue

            parts: list[dict] = [
                {
                    "type": "text",
                    "text": (
                        content
                        + "\n[系统提示：上方/下方附加的多模态文件（图片/视频/音频/PDF）已直接注入本消息，"
                        "请直接查看分析其中的内容。]"
                    ),
                }
            ]
            notes: list[str] = []
            loaded = 0
            for ref in refs:
                try:
                    abs_path, part, status = await load_multimodal_parts(
                        ref, workdir=workdir, nest_name=nest_name
                    )
                except Exception as e:
                    logger.warning(f"[ToolEngine] 多模态文件加载异常 {ref}: {e}")
                    notes.append(f"@file={ref} 加载异常: {e}")
                    continue
                if part is not None:
                    parts.append(part)
                    loaded += 1
                    logger.info(
                        f"[ToolEngine] 事务#{self._task_id} 多模态注入: {abs_path} ({status})"
                    )
                else:
                    reason = {
                        "not_found": "文件不存在",
                        "unsupported": "非多模态文件类型",
                        "too_large": "文件超过大小限制",
                        "error": "读取失败",
                        # 🔧 事务#1959：0字节/损坏文件明确反馈（生成未完成的截图等）
                        "empty": "文件为空(0字节)，可能生成/截图未完成",
                        "invalid": "文件数据无效（损坏/过小/格式校验失败），请重新生成",
                    }.get(status, status)
                    notes.append(f"@file={ref} 无法注入: {reason}")

            if loaded:
                if notes:
                    parts[0]["text"] = content + "\n[多模态注入提示]\n" + "\n".join(notes)
                msg["content"] = parts
                get_output_manager().write_output(
                    task_id=self._task_id,
                    source="task",
                    content=f"🖼️ [多模态] 已注入 {loaded} 个多模态文件到上下文\n",
                )
            elif notes:
                # 全部失败：保留文本并追加提示（模型可自行用read工具处理）
                msg["content"] = content + "\n[多模态注入提示]\n" + "\n".join(notes)

        self._mm_scan_cursor = cursor

    def _engine_restart_with_breaker(self, task_id: int, detail: str) -> bool:
        """🔧 事务#2084 Fix3：引擎自触发restart死循环熔断。

        背景：事务#2080因服务端推理引擎未就绪（返回context(0)被误判为上下文
        超标），引擎反复插入restart控制——每次restart清空历史重新请求，服务端
        问题依旧，20分钟内死循环93次，烧钱且刷屏。restart只适用于"上下文
        确实装不下"的自愈场景；若连续多次restart后仍走到本处，说明根因在
        服务端/配置层面，restart永远解决不了，必须停下等待恢复或人工介入。

        熔断规则：15分钟窗口内该事务已有≥2条restart控制记录时，本次不再
        restart，改为插入pause控制并输出明确诊断。服务恢复/人工检查后
        resume即可继续（历史未破坏）。

        Args:
            task_id: 事务ID
            detail: 触发restart的原因描述（写入诊断信息）

        Returns:
            True: 已插入restart控制（事务将被重启）
            False: 已熔断改为pause（事务将被暂停）
        """
        _recent = 0
        try:
            _recent = int(
                self.task_manager.db.count_recent_task_controls(task_id, "restart", minutes=15)
            )
        except Exception as _cnt_err:
            logger.warning(
                f"[ToolEngine] 统计事务#{task_id}近期restart次数失败(按0处理): {_cnt_err}"
            )
        if _recent >= 2:
            _bk_msg = (
                f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                f"{ANSI_COLORS.get('bright_red')}"
                f"事务#{task_id}触发restart熔断：15分钟内已是第{_recent + 1}次restart"
                f"仍失败（{detail}）。继续restart只会清空历史死循环，已自动暂停。"
                f"疑似服务端异常（如推理引擎未就绪/配置错误），请检查provider服务状态，"
                f"恢复后resume即可继续。"
                f"{ANSI_COLORS.get('reset')}\n"
            )
            logger.error(f"⛔ [ToolEngine] 事务#{task_id} {_bk_msg}")
            get_output_manager().write_output(task_id=task_id, content=_bk_msg, source="system")
            try:
                self.task_manager.db.insert_task_control(task_id, "pause")
            except Exception as _ins_err:
                logger.error(f"[ToolEngine] 熔断插入pause控制失败: {_ins_err}")
            return False
        try:
            self.task_manager.db.insert_task_control(task_id, "restart")
        except Exception as _ins_err:
            logger.error(f"[ToolEngine] 插入restart控制失败: {_ins_err}")
        return True

    def _provider_preserve_thinking(self) -> bool:
        """读取当前 provider 的 preserve_thinking 配置（事务#2111）

        provider_config 由 refresh_provider_vars/chat_stream 在选中 provider 后
        同步；缺失时（尚未连接任何 provider）返回 False（默认剥离思考内容省token）。
        """
        cfg = getattr(self.llm, "provider_config", None)
        return bool(cfg.get("preserve_thinking", False)) if isinstance(cfg, dict) else False

    def _provider_thinking_persistence(self) -> bool:
        """读取当前 provider 的 thinking_persistence 配置（事务#3875）

        含义：thinking_type="thinking"（响应带 reasoning_content 字段）的模型是否会复用
        history 中的 reasoning_content。DeepSeek 风格默认 True；GLM-5.x 等配置 false
        （实测不复用、每次重新思考）。provider_config 缺失时按默认 True 处理，
        与 loader.thinking_persistence 默认值一致，保证既有 DeepSeek 行为不变。
        """
        cfg = getattr(self.llm, "provider_config", None)
        return bool(cfg.get("thinking_persistence", True)) if isinstance(cfg, dict) else True

    # ==================== 上下文长度优化（事务#2114） ====================

    def _get_compact_hint_threshold(self) -> int:
        """当前provider的工具结果compact清理提示阈值（字节，事务#2114）

        优先级：provider级 compact_hint_threshold（peng.json llm.providers.<name>）
        > 全局 llm.compact_hint_threshold（默认1024）。<=0 表示禁用。
        """
        cfg = getattr(self.llm, "provider_config", None)
        if isinstance(cfg, dict) and cfg.get("compact_hint_threshold") is not None:
            try:
                return int(cfg["compact_hint_threshold"])
            except (TypeError, ValueError):
                pass
        try:
            return int(getattr(getattr(self.llm, "config", None), "compact_hint_threshold", 1024))
        except (TypeError, ValueError, AttributeError):
            return 1024

    def _get_empty_response_config(self) -> tuple[int, float]:
        """获取空响应重试配置（provider级别优先，None=使用全局值）

        Returns:
            (max_retries, retry_interval): max_retries=0表示无限重试
        """
        cfg = getattr(self.llm, "provider_config", None)
        if isinstance(cfg, dict):
            prov_max = cfg.get("empty_response_max_retries")
            prov_interval = cfg.get("empty_response_retry_interval")
            if prov_max is not None:
                try:
                    max_retries = int(prov_max)
                except (TypeError, ValueError):
                    max_retries = 10
            else:
                max_retries = getattr(self.llm.config, "empty_response_max_retries", 10)
            if prov_interval is not None:
                try:
                    retry_interval = float(prov_interval)
                except (TypeError, ValueError):
                    retry_interval = 10.0
            else:
                retry_interval = getattr(self.llm.config, "empty_response_retry_interval", 10.0)
        else:
            max_retries = getattr(self.llm.config, "empty_response_max_retries", 10)
            retry_interval = getattr(self.llm.config, "empty_response_retry_interval", 10.0)

        return (max_retries, retry_interval)

    def _allocate_compact_id(self) -> str:
        """分配唯一的4位数字ID（1000-9999，事务#2114）

        顺序递增并跳过已用ID；全部用尽时清空已用集重新分配（相隔9000次
        分配的同ID提示不可能同处一个compact窗口，无跨迭代误精简风险）。
        """
        for _ in range(9000):
            self._compact_id_seq += 1
            if self._compact_id_seq > 9999:
                self._compact_id_seq = 1000
            if self._compact_id_seq not in self._used_compact_ids:
                self._used_compact_ids.add(self._compact_id_seq)
                return f"{self._compact_id_seq:04d}"
        # 9000个ID全部在用（理论不可能）：重置已用集重新分配
        self._used_compact_ids = {self._compact_id_seq}
        return f"{self._compact_id_seq:04d}"

    def _seed_compact_ids_from_history(self, history: MessageHistory) -> None:
        """按历史中已存在的 compact id 提示播种分配游标与已用集（事务#3653）

        引擎重启/resume 后 `_compact_id_seq` 回到初始值 9999（新 id 从 1000 起），
        而恢复的历史中仍残留上一轮运行的 "id xxxx" 提示 → 新旧 id 冲突，
        compact_by_id 可能命中旧结果。播种后新分配的 id 不与历史中的提示重复。
        """
        try:
            ids: set[int] = set()
            for m in history._messages:
                if m.get("role") != "tool" or m.get("name") == "compact":
                    continue
                for mm in re.finditer(
                    r"id (\d{4})", MessageHistory._content_text(m.get("content"))
                ):
                    ids.add(int(mm.group(1)))
            if not ids:
                return
            self._used_compact_ids |= ids
            # 游标语义为"上一次分配的id"（分配时先自增）：播种到历史最大id，
            # 使下一个分配值 = max+1，不与历史提示重复。初始游标 9999 是"回绕哨兵"
            # （分配时 >9999 回绕到 1000），不能参与 max 比较，否则播种永不生效
            seq = self._compact_id_seq
            if seq >= 9999:  # 初始/回绕哨兵（下一次分配回绕到 1000）：视为"尚未分配"
                seq = 999
            self._compact_id_seq = max(seq, max(ids))
            logger.debug(
                f"[ToolEngine] compact id 播种：历史中已有{len(ids)}个id，游标={self._compact_id_seq}"
            )
        except Exception as e:
            logger.debug(f"[ToolEngine] compact id 播种失败(忽略): {e}")

    def _append_compact_hint(self, history_content):
        """超长工具结果末尾追加compact清理提示（事务#2114）

        结果字节数超过阈值（provider级可配，默认1024）时追加带唯一4位数字ID的
        清理提示，模型确认结果毫无用处时可调用compact工具清理以节省上下文空间。

        - 多模态列表content：按text part字节数判断并追加到首个text part
          （附件part不计入——附件发送一次后即剥离，非持久上下文负担）
        - 任何异常都静默返回原内容，绝不影响工具结果入history

        Args:
            history_content: 即将进入history的工具结果（str或多模态content part列表）

        Returns:
            追加提示后的内容（未超阈值或禁用时原样返回）
        """
        threshold = self._get_compact_hint_threshold()
        if threshold <= 0:
            return history_content
        try:
            if isinstance(history_content, str):
                if len(history_content.encode("utf-8")) <= threshold:
                    return history_content
                hint = self._prompts.compact_hint.format(
                    compact_id=self._allocate_compact_id(), size=len(history_content)
                )
                return history_content + hint
            if isinstance(history_content, list):
                text_parts = [
                    p for p in history_content if isinstance(p, dict) and p.get("type") == "text"
                ]
                size_bytes = sum(len(str(p.get("text", "")).encode("utf-8")) for p in text_parts)
                if size_bytes <= threshold or not text_parts:
                    return history_content
                size_chars = sum(len(str(p.get("text", ""))) for p in text_parts)
                hint = self._prompts.compact_hint.format(
                    compact_id=self._allocate_compact_id(), size=size_chars
                )
                text_parts[0]["text"] = str(text_parts[0].get("text", "")) + hint
                return history_content
        except Exception as e:
            logger.debug(f"[ToolEngine] 追加compact清理提示失败(忽略): {e}")
        return history_content

    def _remind_thinking_only(
        self, history: MessageHistory, thinking: str, content: str, tool_calls: list
    ) -> bool:
        """思考后无正式内容提醒（事务#2114）

        模型只输出了思考内容（无content无tool_calls）时，思考成果不会保留在
        后续上下文中（to_api_format默认剥离reasoning_content），注入user提醒
        模型补输出正式内容总结，避免思考成果丢失。

        注意：有tool_calls时是正常工具迭代（思考已转化为行动），不提醒；
        且此时注入user消息会破坏 assistant(tool_calls)→tool 的API格式。

        Returns:
            是否注入了提醒
        """
        if thinking and thinking.strip() and not content.strip() and not tool_calls:
            history.add_user(self._prompts.thinking_only_reminder)
            return True
        return False

    def _save_history(self, history):
        try:
            context = json.dumps(
                history.to_context(
                    thinking_type=self.llm.thinking_type,
                    preserve_thinking=self._provider_preserve_thinking(),
                ),
                ensure_ascii=False,
                indent=2,
            )
            if self.task_manager.db.update_task(self._task_id, context=context):
                logger.debug(f"🗃️ ♻️ [ToolEngine] {self._task_id} 保存历史上下文成功。")
                return True
            else:
                logger.debug(f"❌ ♻️ [ToolEngine] {self._task_id} 保存历史上下文失败。")
                return False
        except Exception as e:
            logger.debug(f"❌ ♻️ [ToolEngine] {self._task_id} 保存历史上下文失败。{e}")
            pass
        return False

    async def _create_iteration_backup(self, task_id: int, history: MessageHistory) -> None:
        """每轮迭代开始：创建统一备份快照并输出回滚超链接

        备份内容（复用 ToolBackupManager / HistoryBackupManager / ExternalFileBackup）：
        - 工作目录 git 快照 → 分支 peng_backups/task#id（git）或备份目录 git 仓库（非git）
        - history context + checklist → data/history/task#id
        - 外部文件基线 → data/file_backups/task#id HEAD

        回滚超链接写入 output_manager（xterm 显示），点击走 /api/tool-rollback。
        失败仅记录日志，不阻塞迭代。

        🔧 去重优化：计算指纹 sha256(history_context+NUL+checklist)，
        与上次成功备份的指纹相同时（如API受限重试期间、中断跳过迭代等
        导致上一轮迭代未产生任何history/checklist变化），跳过本次全部
        备份操作，避免冗余的git快照、history空commit和回滚链接输出。

        Args:
            task_id: 事务ID
            history: 消息历史对象
        """
        try:
            # 🔧 事务#3903：先收口上一轮后台快照（正常路径已在首个工具执行前 join，
            # 此处兜底 LLM 重试/钩子阻断等未经工具批次直接进入下一轮的情况，
            # 保证指纹比较与快照串行语义）
            await self._join_iteration_backup(task_id)

            # 🔧 事务#2484：退避期内直接跳过——快照失败后立即重试大概率再超时
            # （每轮烧满预算）；指数退避给系统留出恢复窗口，成功后清零。
            if time.monotonic() < self._iter_snap_skip_until:
                logger.debug(
                    f"迭代备份退避中(task#{task_id}): 剩余 "
                    f"{self._iter_snap_skip_until - time.monotonic():.0f}s "
                    f"(连续失败 {self._iter_snap_fail_count} 次)"
                )
                return

            # 捕获当前 checklist（从 DB 读取，迭代开始时尚未有本批次变更）
            checklist = ""
            try:
                _task_bk = self.task_manager.db.get_task(task_id)
                checklist = (_task_bk.get("checklist", "") or "") if _task_bk else ""
            except Exception:
                pass

            history_context = json.dumps(
                history.to_context(
                    thinking_type=self.llm.thinking_type,
                    preserve_thinking=self._provider_preserve_thinking(),
                ),
                ensure_ascii=False,
            )

            # 指纹去重：history messages 与 checklist 均与上次成功备份相同时跳过。
            # 🔧 指纹只计算 messages+checklist（剥离 to_context 的统计字段：
            # _prompt_tokens/_total_* 等每次LLM调用必变，纳入指纹会导致空转
            # 轮次也判定为"有变化"从而产生冗余备份和回滚链接）。
            # checklist 纳入指纹：用户经webui修改checklist（无工具调用）时仍能重新备份。
            try:
                _ctx = json.loads(history_context)
                _fingerprint_source = (
                    json.dumps(
                        _ctx.get("messages", _ctx) if isinstance(_ctx, dict) else _ctx,
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\x00"
                    + checklist
                )
            except Exception:
                _fingerprint_source = history_context + "\x00" + checklist
            fingerprint = hashlib.sha256(_fingerprint_source.encode("utf-8")).hexdigest()
            if self._last_backup_fingerprint == fingerprint:
                logger.debug(f"迭代备份跳过(task#{task_id}): history/checklist与上次备份相同")
                return

            task_nest = self._task.get("nest") if self._task else None
            task_workdir = self._task.get("workdir") if self._task else None
            if not task_workdir:
                task_workdir = str(get_working_directory())

            iteration = self._iteration + 1  # self._iteration 在工具执行后才自增

            # 🔧 事务#2087：迭代快照受总预算约束——大仓库 add -A 分钟级耗时
            # 超预算跳过本轮快照（无回滚链接为安全降级）+ 指数退避（#2484）。
            # 🔧 事务#3903：快照后台化——与 LLM 流式调用并行。LLM 生成期间不修改
            # 任何文件，快照记录的仍是"本轮起点状态"，语义不变；在首个工具执行前
            # （_run_tool_batch 开头）join，超预算则 cancel（to_thread 线程自然完成、
            # 结果丢弃）+ 退避，与旧版串行超时同口径。
            # epyc 实测（#3902，114 轮）：串行快照每轮 2.3~3.1s 占迭代周期 39%，
            # 而 LLM 输出均 4.2s → 并行后快照耗时基本被 LLM 生成完全掩盖。
            from peng.config.loader import get_snapshot_budget_seconds

            _iter_budget = get_snapshot_budget_seconds()
            self._iter_snap_started = time.monotonic()
            self._iter_snap_budget = _iter_budget
            self._iter_snap_task = asyncio.ensure_future(
                self._iteration_snapshot_bg(
                    task_id=task_id,
                    history_context=history_context,
                    checklist=checklist,
                    iteration=iteration,
                    workdir=task_workdir,
                    nest_name=task_nest,
                    fingerprint=fingerprint,
                )
            )
        except Exception as e:
            logger.debug(f"迭代备份失败(task#{task_id}): {e}", exc_info=True)

    async def _iteration_snapshot_bg(
        self,
        task_id: int,
        history_context: str,
        checklist: str,
        iteration: int,
        workdir: str,
        nest_name: str | None,
        fingerprint: str,
    ) -> None:
        """后台迭代快照（事务#3903）：create_iteration_snapshot → 成功更新指纹基线 +
        写回滚链接；全部备份失败计入退避。超时由 _join_iteration_backup 统一控制
        （cancel 本 task：CancelledError 原样抛出，不更新指纹、不写链接）。"""
        try:
            meta = await asyncio.to_thread(
                ToolBackupManager.create_iteration_snapshot,
                task_id=task_id,
                history_context=history_context,
                checklist=checklist,
                iteration=iteration,
                workdir=workdir,
                nest_name=nest_name,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"迭代备份失败(task#{task_id}): {e}", exc_info=True)
            return
        if not meta:
            # 🔧 事务#2484：全部备份失败同样计入退避（轻度：60s 起步）
            self._iter_snap_fail_count += 1
            _backoff = min(60 * (2 ** (self._iter_snap_fail_count - 1)), 480)
            self._iter_snap_skip_until = time.monotonic() + _backoff
            logger.debug(
                f"迭代备份未生成(task#{task_id}, iter#{iteration})，{_backoff:.0f}s 后重试"
            )
            return

        # 备份成功：更新指纹基线（全部失败时不更新，下一轮自动重试）
        self._last_backup_fingerprint = fingerprint
        self._iter_snap_fail_count = 0
        self._iter_snap_skip_until = 0.0

        display = ToolBackupManager.generate_iteration_backup_display(meta)
        if display:
            get_output_manager().write_output(
                task_id=task_id,
                content=f"{ANSI_COLORS.get('bright_cyan', '')}{display}{ANSI_COLORS.get('reset', '')}\n",
                source="system",
            )

    async def _join_iteration_backup(self, task_id: int | None = None) -> None:
        """等待后台迭代快照完成——快照与主流程之间唯一的同步点（事务#3903）。

        调用时机：①首个工具执行前（_run_tool_batch 开头，保证快照不混入本轮工具
        修改）②下一轮迭代准备前（_create_iteration_backup 开头，LLM 重试/钩子
        阻断等路径兜底）③事务结束前（CompleteEvent 退出点）。
        通常 LLM 已生成数秒、快照早已完成（瞬时返回）；LLM 极快时等待剩余预算；
        超预算 → cancel 后台 task（to_thread 线程自然完成、commit 结果丢弃）+
        指数退避 + 黄字提示，与旧版串行超时行为一致。"""
        task = self._iter_snap_task
        if task is None:
            return
        self._iter_snap_task = None
        if self._iter_snap_budget > 0:
            remaining = max(
                self._iter_snap_budget - (time.monotonic() - self._iter_snap_started), 0.0
            )
        else:
            remaining = None  # 预算 ≤0 = 不限时（与旧版 _iter_budget>0 分支同口径）
        try:
            await asyncio.wait_for(task, timeout=remaining)
        except asyncio.TimeoutError:
            # wait_for 已 cancel task；to_thread 线程后台自然完成，结果丢弃
            self._iter_snap_fail_count += 1
            _backoff = min(60 * (2 ** (self._iter_snap_fail_count - 1)), 480)
            self._iter_snap_skip_until = time.monotonic() + _backoff
            _tid = task_id if task_id is not None else (self._task or {}).get("id")
            logger.warning(
                f"迭代快照超预算{self._iter_snap_budget:.0f}s(task#{_tid})，"
                f"跳过本轮快照，{_backoff:.0f}s 后自动重试"
            )
            _iter_warn = (
                f"⚠️ 迭代备份快照超过 {self._iter_snap_budget:.0f}s 预算已跳过"
                f"（本轮无回滚点，上一轮快照仍可用，{_backoff:.0f}s 后重试）。\n"
            )
            if _tid is not None:
                get_output_manager().write_output(
                    task_id=_tid,
                    content=f"{ANSI_COLORS.get('bright_yellow')}{_iter_warn}{ANSI_COLORS.get('reset')}",
                    source="system",
                )
        except asyncio.CancelledError:
            # 外层（事务取消/生成器关闭）取消主流程：原样传播，后台 task 由 loop 结束
            raise
        except Exception as e:
            # 后台 task 自身异常（_iteration_snapshot_bg 已兜底，此处仅防御）
            logger.debug(f"迭代备份 join 异常(task#{task_id}): {e}", exc_info=True)

    def _count_output_lines(self, task_id: int) -> int:
        """统计事务输出文件当前总行数"""
        try:
            file_path = get_output_manager().get_output_file_path(task_id)
            with open(file_path, "rb") as f:
                return sum(1 for _ in f)
        except FileNotFoundError:
            return 0
        except Exception as e:
            logger.warning(f"[ToolEngine] 事务#{task_id} 统计输出文件行数失败: {e}")
            return 0

    def _find_thinking_lines(self, task_id: int) -> tuple[int, int]:
        """扫描输出文件游标之后的行，返回thinking内容行号范围（1-based闭区间）

        输出文件为TSV格式：{timestamp}\\t{source}\\t{task_id}\\t{content}，
        只认 source=thinking 的行，避免行缓冲时序误差把 system/answer 等
        非思考内容行误算进范围。

        Returns:
            (start_line, end_line)；范围内无thinking行时返回 (0, 0)
        """
        try:
            file_path = get_output_manager().get_output_file_path(task_id)
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except FileNotFoundError:
            return (0, 0)
        except Exception as e:
            logger.warning(f"[ToolEngine] 事务#{task_id} 扫描thinking行失败: {e}")
            return (0, 0)
        start_line, end_line = 0, 0
        for i in range(self._thinking_scan_line, len(lines)):
            parts = lines[i].split("\t", 2)
            if len(parts) >= 2 and parts[1] == "thinking":
                if not start_line:
                    start_line = i + 1
                end_line = i + 1
        return (start_line, end_line)

    def _remind_thinking_in_output(self, history: MessageHistory) -> None:
        """提醒模型上次思考内容在事务输出文件中的行号范围（用于不支持thinking持久化的模型）

        对于 thinking_persistence=False 的模型（如GLM系列），模型不会复用 history 中的
        reasoning_content，每次都重新思考，导致重复思考浪费 token。
        思考内容已经由流式输出链路（ThinkingEvent→executor.write_output source=thinking）
        实时写入事务输出文件（task-{id}.out）。
        此处直接扫描文件中的 thinking 标记行得到精确行号范围：
        扫描不到 thinking 行（本迭代实际没有思考内容）则不提醒。

        Args:
            history: 消息历史对象（用于 add_user 通知模型）
        """
        return  # 暂时禁用
        if not self._task_id:
            return
        try:
            start_line, end_line = self._find_thinking_lines(self._task_id)
            if not start_line or end_line < start_line:
                return
            # 消费后推进游标到当前文件末尾，避免下轮重复扫描已回顾的内容
            self._thinking_scan_line = self._count_output_lines(self._task_id)
            history.add_user(
                f"上次思考内容已记录在事务输出文件第{start_line}-{end_line}行，"
                f"可用 task 工具的 output 子命令回顾：task output {self._task_id} "
                f"--begin {start_line} --end {end_line}，"
                "切勿重复思考相同内容，否则将被投诉欺诈token费用！"
            )
            logger.debug(
                f"[ToolEngine] 事务#{self._task_id} 已提醒思考内容行号范围 {start_line}-{end_line}"
            )
        except Exception as e:
            logger.warning(f"[ToolEngine] 事务#{self._task_id} 注入思考内容回顾提醒失败: {e}")

    def _restore_history(self, history: MessageHistory):
        task = self.task_manager.get_task(self._task_id)
        context = task.get("context")
        if context:
            # 将消息列表恢复为 MessageHistory 对象
            if history.from_str(context):
                logger.debug(f"✅ ♻️ [ToolEngine] {self._task_id} 加载历史上下文成功。")
                return True
        return False

    @staticmethod
    def _parse_compact_override(text: str) -> int | None:
        """从文本中解析 @compact=<number>[K|M] 指令

        支持格式：
        - @compact=128K   → 128 * 1024 = 131072
        - @compact=1M     → 1 * 1048576 = 1048576
        - @compact=300000 → 300000（无后缀=原值）

        如果有多个匹配，取最后一个（最新的）。

        Returns:
            解析出的 compact 阈值，无匹配则返回 None
        """
        import re

        matches = re.findall(r"@compact\s*=\s*(\d+(?:\.\d+)?)\s*([KMkm]?)", text)
        if not matches:
            return None
        value_str, suffix = matches[-1]  # 取最后一个匹配
        value = float(value_str)
        suffix = suffix.upper()
        if suffix == "K":
            value *= 1024
        elif suffix == "M":
            value *= 1024 * 1024
        return int(value)

    @staticmethod
    def _parse_max_iterations_override(text: str) -> int | None:
        """🔧 事务#4372：从文本中解析 @max=<number> 指令（按事务覆盖最大迭代轮数）

        与 @compact= 同格式（纯数字，无 K/M 后缀语义——迭代轮数不以千计），
        多个匹配取最后一个。用于超大型事务临时放宽/收紧 config 的 max_iterations
        （默认 300），避免只能改全局配置。

        Returns:
            解析出的最大迭代轮数（≥1），无匹配或不合法则返回 None
        """
        import re

        # 负向后行：值后不得紧跟字母（排除 @max=1K / @max=2M 等被截断解析为 1/2——
        # 迭代轮数不支持 K/M 后缀，写后缀视为不合法指令整体忽略）
        matches = re.findall(r"@max\s*=\s*(\d+)(?![A-Za-z])", text)
        if not matches:
            return None
        value = int(matches[-1])
        return value if value >= 1 else None

    @staticmethod
    def _parse_think_override(text: str) -> str | None:
        """从文本中解析 @think=<value> 指令（临时改变当前事务思考模式/推理强度）

        支持格式（不区分大小写）：
        - @think=no / off / disable / disabled → 禁用思考（"disabled"）
        - @think=yes / on / enable / enabled   → 开启思考（"enabled"）
        - @think=auto                          → 模型自动决定（"auto"）
        - @think=low / medium / high / xhigh / max → 开启思考并设置对应推理档位

        如果有多个匹配，取最后一个（最新的）。

        Returns:
            解析出的思考模式，无匹配则返回 None
        """
        import re

        matches = re.findall(r"@think\s*=\s*([A-Za-z]+)", text, re.IGNORECASE)
        if not matches:
            return None
        value = matches[-1].lower()  # 取最后一个匹配
        mapping = {
            "no": "disabled",
            "off": "disabled",
            "disable": "disabled",
            "disabled": "disabled",
            "yes": "enabled",
            "on": "enabled",
            "enable": "enabled",
            "enabled": "enabled",
            "auto": "auto",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
        }
        result = mapping.get(value)
        if result is None:
            logger.warning(
                f"[ToolEngine] @think 指令值无效: '{value}'，合法值: {', '.join(mapping)}"
            )
        return result

    def _get_effective_thinking_mode(self) -> str | None:
        """获取 @think 指令的思考模式覆盖（与 @compact 覆盖机制一致）

        每轮迭代 LLM 调用前调用。查询事务最新 content 和所有 info（已读+未读）文本，
        如果包含 @think=<value> 则以此值临时覆盖 provider 的 thinking_mode。

        优先级：info 中最新的 > content 中的 > 无覆盖（None，走 provider 默认+自动干预）

        Returns:
            覆盖的思考模式（disabled/enabled/auto/low/medium/high/xhigh/max），
            无 @think 指令则返回 None
        """
        if not self._task_id:
            return None

        texts_to_check: list[str] = []

        # 1. 事务 content
        try:
            task = self.task_manager.get_task(self._task_id)
            if task:
                content = task.get("content") or ""
                if content:
                    texts_to_check.append(content)
        except Exception:
            pass

        # 2. 所有 info（已读 + 未读）
        try:
            info_items = self.task_manager.db.get_task_info(self._task_id, mode="all")
            if info_items:
                for item in info_items:
                    c = item.get("content", "")
                    if c:
                        texts_to_check.append(c)
        except Exception:
            pass

        # 从所有文本中查找 @think 指令，取最后一个匹配
        for text in reversed(texts_to_check):
            override = self._parse_think_override(text)
            if override is not None:
                logger.info(
                    f"[ToolEngine] 事务#{self._task_id} 检测到 @think 指令覆盖: "
                    f"{override} (provider默认: {self.llm.thinking_mode})"
                )
                return override

        return None

    def _get_effective_compact_threshold(self) -> int:
        """获取有效的 compact_threshold：检查 @compact 指令覆盖

        每轮迭代开始时调用。查询事务最新 content 和所有 info（已读+未读）文本，
        如果包含 @compact=<number>[K|M] 则以此值替代 provider 的 compact_threshold。

        优先级：info 中最新的 > content 中的 > provider 默认值

        Returns:
            有效的 compact_threshold 值
        """
        default = self.llm.compact_threshold
        if not self._task_id:
            return default

        texts_to_check: list[str] = []

        # 1. 事务 content
        try:
            task = self.task_manager.get_task(self._task_id)
            if task:
                content = task.get("content") or ""
                if content:
                    texts_to_check.append(content)
        except Exception:
            pass

        # 2. 所有 info（已读 + 未读）
        try:
            info_items = self.task_manager.db.get_task_info(self._task_id, mode="all")
            if info_items:
                for item in info_items:
                    c = item.get("content", "")
                    if c:
                        texts_to_check.append(c)
        except Exception:
            pass

        # 从所有文本中查找 @compact 指令，取最后一个匹配
        for text in reversed(texts_to_check):
            override = self._parse_compact_override(text)
            if override is not None:
                logger.info(
                    f"[ToolEngine] 事务#{self._task_id} 检测到 @compact 指令覆盖: "
                    f"{override} (provider默认: {default})"
                )
                return override

        return default

    def _compact_hint_ratios(self) -> tuple[float, float]:
        """上下文紧张提醒的触发/清除比例（llm.compact_hint_high_ratio / low_ratio，热更新读配置）

        风主#17298：默认 0.8 / 0.6（compact_threshold 的倍数）。非法值回退默认；
        high 钳制到 (0, 1]，low 钳制到 (0, high)。
        """
        try:
            llm_cfg = load_config().llm
            high = float(getattr(llm_cfg, "compact_hint_high_ratio", 0.8))
            low = float(getattr(llm_cfg, "compact_hint_low_ratio", 0.6))
        except Exception:
            high, low = 0.8, 0.6
        if not (0 < high <= 1):
            high = 0.8
        if not (0 < low < high):
            low = 0.6 if 0.6 < high else high / 2
        return high, low

    def _compact_hint_nag_iterations(self) -> int:
        """compact 提醒后未调用 clear_thinking 时再次催促的间隔迭代数（llm.compact_hint_nag_iterations，热更新读配置）

        事务#3679（风主#17302）：默认 8；非法值（<=0/非整数）回退默认。
        """
        try:
            n = int(getattr(load_config().llm, "compact_hint_nag_iterations", 8))
        except Exception:
            n = 8
        return n if n > 0 else 8

    def _keeps_reasoning_in_context(self) -> bool:
        """历史思考内容是否随请求回传（provider preserve_thinking=true，或 thinking_type="thinking"
        且 provider thinking_persistence=true）

        与 to_api_format/estimate_tokens 的 keep_reasoning 同口径。为 false 时请求序列化本就
        剥离 reasoning_content，clear_thinking 清空不减少请求 token（提醒中注明可跳过、不催促）。
        🔧 事务#3875：thinking_type="thinking" 单独不再意味着回传——GLM-5.x 配置
        thinking_persistence=false，此前退化 reasoning 逐轮回传导致 #3874 复读死循环。
        """
        if self._provider_preserve_thinking():
            return True
        return self.llm.thinking_type == "thinking" and self._provider_thinking_persistence()

    @staticmethod
    def _history_has_thinking(history: MessageHistory) -> bool:
        """历史中是否仍有思考内容（事务#4025，风主#17621）

        任一 assistant 消息带非空 reasoning_content 即为 True。为 False 时 compact(clear_thinking=true)
        必为空操作（"历史中无需清空的思考内容"），上下文紧张提醒不含③、不设③待办、不催促——
        典型场景：刚 clear_thinking 过、上下文随后又因工具结果堆积而再次达 high 比例。
        """
        return any(
            m.get("role") == "assistant" and str(m.get("reasoning_content") or "").strip()
            for m in history._messages
        )

    def _break_reasoning_priming(self, task_id, history, trigger: str) -> bool:
        """死循环干预：清空历史 reasoning_content 的回传，打破模型被自身退化思考 priming 的复读模式（事务#3875）

        根因：历史思考随请求回传时（_keeps_reasoning_in_context），一旦某轮思考退化，prompt 里就
        累积 N 份相同的 reasoning→tool→result 三元组，模型对此只会做模式补全（#3874 实测：
        72 字符 "I'm repeating myself. Let me stop thinking and give a direct answer now."
        字节级相同回传 144 轮，tool 结果再长也不读，22 次死循环提示全部无效）。
        清空回传的 reasoning = 删掉 prompt 里的 priming 样本；仅置空 reasoning_content，
        不动 content/tool_calls（DeepSeek 要求键存在、空串可接受）。provider 本就不回传思考时为空操作。

        Returns:
            是否实际清空了思考内容
        """
        try:
            if not self._keeps_reasoning_in_context():
                return False
            ok, msg = history.clear_all_thinking()
            if not ok:
                return False
            logger.warning(f"🧹 [ToolEngine] 事务#{task_id}死循环干预[{trigger}]：{msg}")
            get_output_manager().write_output(
                task_id=task_id,
                content=(
                    f"{ANSI_COLORS.get('bright_red')}🧹 死循环干预：已清空历史思考回传"
                    f"（{trigger}）。模型此前被自身重复的思考模式锁定，"
                    f"下一轮请基于工具结果重新思考，不要再复述之前的思考。{ANSI_COLORS.get('reset')}\n"
                ),
                source="system",
            )
            return True
        except Exception as e:  # 干预失败不能影响主流程
            logger.debug(f"_break_reasoning_priming failed: {e}")
            return False

    def check_progress_and_compact(self, threshold: int, history: MessageHistory):
        # 🔧 事务#2061：上下文紧张检测取「API真实值」与「估算值」的较大者。
        # 事务#2002曾从 get_token_count(estimate=False) 改为纯 estimate_tokens()
        # （JSON字符/3.5），但该估算对中文内容严重低估（GLM实测约2.6字符/token，
        # task#2060：真实393K token的上下文估算仅288K，低估27%），且估算不含每次
        # 请求都携带的tools schema，导致真实上下文远超阈值时估算值仍低于阈值，
        # "上下文紧张"提示永不触发。
        # _prompt_tokens 是当前provider最近一次成功响应报告的精确prompt token数
        # （含system prompt与tools schema，由update_usage每轮迭代后更新），常态下
        # 是权威值；仅provider切换后首轮短暂过期（旧provider计数，事务#2002要
        # 解决的场景），由estimate_tokens兜底。取max双向保证不漏检：真实值准而
        # 估算低时用真实值，切换期真实值过期时用估算。
        # 🔧 事务#2114：估算按当前provider的thinking_type/preserve_thinking对齐
        # 实际请求序列化语义（剥离思考时不计入思考内容），避免系统性高估
        current = max(
            history.get_token_count(estimate=False),
            history.estimate_tokens(
                thinking_type=self.llm.thinking_type,
                preserve_thinking=self._provider_preserve_thinking(),
                thinking_persistence=self._provider_thinking_persistence(),  # 事务#3875：与请求序列化同口径
            ),
        )
        task = self.task_manager.get_task(self._task_id)
        progress = task.get("progress", 0) or 0
        # 🔧 事务#3653：上下文达压缩阈值 high 比例（默认80%）时提醒——模型用 compact 工具自行精简
        # 历史上下文（窗口外旧内容加 force=true，无视迭代次数限制），尽量避免触发自动压缩/restart。
        # 先于超标判断（>100% 时同样需要该提醒）。
        # 🔧 风主#17298：比例可配（llm.compact_hint_high_ratio/low_ratio，默认0.8/0.6）
        # 🔧 事务#3679（风主#17302）：提醒要求模型 ①checklist 详细记录所有重要决策依据与结论
        # ③compact(clear_thinking=true) 清空全部历史思考（风主#17348：原②，与原③互换并强制顺序）；提醒后 compact_hint_nag_iterations 轮内
        # 未调用 → 循环催促直到调用为止（_compact_hint_pending_iter=最近提醒所在迭代，None=无待办）。
        # 🔧 事务#3695（风主#17316）："已提醒"标记的清除规则——上下文回落到 low 比例以下即清除
        # （无论通过何种精简：clear_thinking / id / ts+part），再次达 high 比例可再次提醒；
        # 带 clear_thinking 的 compact 执行后另按精简后上下文即时清除（_after_compact_clear_thinking），
        # 恢复历史时按"最后一条提醒之后模型是否已精简过"播种（_seed_compact_hint_state）。
        # 当前 provider 不回传思考内容时：提醒中注明可跳过③（clear_thinking），且不催促（清空不减少请求 token）。
        # 🔧 事务#4025（风主#17621）：provider 回传思考但历史中已无思考内容（刚 clear_thinking 过 / provider 近期
        # 未返回思考）时同理——③为空操作，提醒不含③（文案由 {step_clear}/{tail} 按需拼接），不设③待办、不催促；
        # 恢复历史播种时同样按历史是否含思考判定。
        # 🔧 事务#3729（风主#17345）：②（force 精简窗口外旧内容，原③）此前从未被执行——引擎只跟踪③、
        # 模型需全上下文扫描候选成本高。现提醒附带引擎生成的窗口外候选表（_compact_force_candidates），
        # ②独立待办 _compact_force_pending_iter：窗口外有目标才设，force 精简成功后结束
        # （_after_compact_force），催促按②③各自到期项拼接需求（②在前）。
        # 风主#17348 强制顺序：②待办未结束时拒绝执行③ clear_thinking（_compact_clear_thinking_blocked）。
        # getattr 容错：绕过 __init__ 手工构造的引擎（单测惯例）无该属性
        high_ratio, low_ratio = self._compact_hint_ratios()
        nag_iters = self._compact_hint_nag_iterations()
        keep_thinking = self._keeps_reasoning_in_context()
        has_thinking = self._history_has_thinking(history)
        need_clear = keep_thinking and has_thinking  # ③ clear_thinking 仅在有思考可清且回传时才有意义
        if (
            threshold > 0
            and current < threshold * low_ratio
            and (
                getattr(self, "_compact_force_hint_shown", False)
                or getattr(self, "_compact_hint_pending_iter", None) is not None
                or getattr(self, "_compact_force_pending_iter", None) is not None
            )
        ):
            self._compact_force_hint_shown = False
            self._compact_hint_pending_iter = None
            self._compact_force_pending_iter = None
            logger.info(
                f"[ToolEngine] 事务#{self._task_id} 上下文回落到压缩阈值{low_ratio:.0%}以下"
                f"（{current}/{threshold}），清除提醒标记与催促待办，再次达{high_ratio:.0%}可再次提醒"
            )
        shown = getattr(self, "_compact_force_hint_shown", False)
        pending_iter = getattr(self, "_compact_hint_pending_iter", None)
        force_pending = getattr(self, "_compact_force_pending_iter", None)
        fmt = dict(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            task_id=self._task_id,
            current_kb=current // 1024,
            threshold_kb=threshold // 1024,
            percent=int(current * 100 / threshold) if threshold > 0 else 0,
            nag_iters=nag_iters,
        )
        text: str | None = None
        if not shown and threshold > 0 and current >= threshold * high_ratio:
            self._compact_force_hint_shown = True
            # 🔧 事务#3729：②候选表由引擎生成（窗口外带 id 的超长工具结果，按字符数降序），
            # 窗口外无任何可精简目标时不设②待办（无可催促之事，③ clear_thinking 顺序门亦不设限）
            candidates, has_targets = self._compact_force_candidates(history)
            # 事务#4025：③段与结尾催促句按 need_clear 拼接（无思考内容时不含③、只催促②）
            step_clear = self._prompts.compact_hint_step_clear_thinking.format(nag_iters=nag_iters) if need_clear else ""
            tail = (
                self._prompts.compact_hint_tail_both if need_clear else self._prompts.compact_hint_tail_force_only
            ).format(nag_iters=nag_iters)
            text = self._prompts.compact_force_hint.format(
                **fmt, candidates=candidates, step_clear=step_clear, tail=tail
            )
            if not keep_thinking:
                text += self._prompts.compact_hint_no_thinking_note
            elif not has_thinking:
                text += self._prompts.compact_hint_no_history_thinking_note
            self._compact_hint_pending_iter = self._iteration if need_clear else None
            self._compact_force_pending_iter = self._iteration if has_targets else None
        elif shown:
            # 催促（事务#3679/#3729）：②（force 精简窗口外旧内容）与③（clear_thinking）各自按 nag_iters 轮
            # 判定到期，只拼接到期项的要求（②在前，强制顺序）；两项各自在成功调用后结束待办（直到完成为止）
            demands: list[str] = []
            missing: list[str] = []
            due_force = force_pending is not None and self._iteration - force_pending >= nag_iters
            due_clear = pending_iter is not None and self._iteration - pending_iter >= nag_iters
            waited_iter = force_pending if due_force else pending_iter
            if due_force:
                candidates, has_targets = self._compact_force_candidates(history)
                if has_targets:
                    self._compact_force_pending_iter = self._iteration
                    missing.append("② compact(force=true) 精简迭代窗口外的旧内容")
                    demands.append(
                        self._prompts.compact_hint_nag_demand_force.format(candidates=candidates)
                    )
                else:
                    # 恢复播种的②待办复核：窗口外已无任何可精简目标 → 结束待办，不催促
                    self._compact_force_pending_iter = None
            if due_clear:
                self._compact_hint_pending_iter = self._iteration
                missing.append("③ compact(clear_thinking=true) 清空全部历史思考")
                demands.append(self._prompts.compact_hint_nag_demand_clear_thinking)
            if demands:
                waited = self._iteration - waited_iter  # type: ignore[operator]
                logger.info(
                    f"[ToolEngine] 事务#{self._task_id} 提醒后{waited}轮迭代未完成：{'、'.join(missing)}，"
                    f"再次催促（当前 {current}/{threshold}）"
                )
                text = self._prompts.compact_hint_nag.format(
                    **fmt, missing="、".join(missing) + "。", demands="".join(demands)
                )
        if text is not None:
            content = colorize(text, get_colors().message("warning"))
            history.add_user(content)
            get_output_manager().write_output(
                task_id=self._task_id,
                content=content,
                source="system",
            )
        if current > threshold:
            # 🔧 事务#2061续：context_too_large是持续状态型告警（模型执行restart
            # 前每轮迭代都超标），绝不能走_should_report_system_error去重——该机制
            # 跳过时不追加签名，单一签名会永久卡在去重窗口内，一次注入后永久静默
            # （task#2077实测：14:22进程重启首轮注入后，上下文涨到560K+三小时零提示，
            # 模型从未被催促更新checklist重启）。改为迭代节流：每3轮注入一次持续
            # 催促，直至模型restart（上下文清空状态消失）或降回阈值下。
            if self._iteration - self._last_context_tight_iter >= 3:
                content = colorize(
                    self._prompts.context_too_large.format(
                        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        task_id=self._task_id,
                        current_kb=current // 1024,
                        threshold_kb=threshold // 1024,
                        progress=progress,
                    ),
                    get_colors().message("warning"),
                )
                history.add_user(content)
                get_output_manager().write_output(
                    task_id=self._task_id,
                    content=content,
                    source="system",
                )
                self._last_context_tight_iter = self._iteration

    # 🔧 事务#3729：②候选表最多列出的条数（窗口外带 id 的超长工具结果，按字符数降序）
    _COMPACT_FORCE_CANDIDATES_LIMIT = 10
    _COMPACT_ID_RE = re.compile(r"id (\d{4})")
    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

    def _compact_force_candidates(self, history: MessageHistory) -> tuple[str, bool]:
        """提醒②的候选表：迭代窗口外仍带 compact id 的超长工具结果，按字符数降序取前 N 条（事务#3729）

        根因：force 精简步骤（原③，风主#17348 改为②）要求模型自行全上下文扫描候选、判断"确定无用"并
        逐条写摘要，认知成本远高于 clear_thinking，加之此前工具 schema 禁止为省空间用 force → 模型从不执行。
        引擎直接把候选列出来，模型只需挑选。

        窗口外语义与 compact_by_id 的 force 判定一致：窗口 = get_compact_window()，窗口外 = 消息索引
        < 窗口起点（无窗口时 = 当前迭代起点之前的全部）；当前迭代的结果不列（force 也不可精简）。
        id 解析与 compact_by_id 一致：倒序取最后一条含 "id NNNN" marker 的非 compact 工具结果，
        仅当该 id 解析到的消息本身在窗口外且仍不低于 compact_hint_threshold 才列为候选
        （已精简/短结果不列）。
        🔧 事务#4368：总迭代数 < llm.compact_free_window_iterations 时不限制远迭代
        （_compact_window_unlimited），窗口起点放开到历史开头 → 无"窗口外"候选，不再误导
        模型对无需 force 即可精简的结果使用 force。

        Returns:
            (候选表文本, 是否存在窗口外可精简目标)——后者 = 有候选，或窗口外存在带正文/思考的 assistant 输出
        """
        msgs = history._messages
        end = (
            min(history._iteration_marks[-1], len(msgs)) if history._iteration_marks else len(msgs)
        )
        window = history.get_compact_window(
            unlimited=history._compact_window_unlimited()
        )
        outside_end = window[0] if window is not None else end
        threshold = max(self._get_compact_hint_threshold(), 1)
        resolved: dict[str, int] = {}
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if m.get("role") != "tool" or m.get("name") == "compact":
                continue
            for cid in set(
                self._COMPACT_ID_RE.findall(MessageHistory._content_text(m.get("content")))
            ):
                resolved.setdefault(cid, i)
        cands: list[tuple[int, str, int]] = []
        for cid, idx in resolved.items():
            if idx >= outside_end:
                continue
            size = len(MessageHistory._content_text(msgs[idx].get("content")))
            if size < threshold:
                continue
            cands.append((size, cid, idx))
        cands.sort(reverse=True)
        cands = cands[: self._COMPACT_FORCE_CANDIDATES_LIMIT]
        n_old_outputs = sum(
            1
            for m in msgs[:outside_end]
            if m.get("role") == "assistant"
            and (
                MessageHistory._content_text(m.get("content")).strip()
                or str(m.get("reasoning_content") or "").strip()
            )
        )
        if cands:
            lines = []
            for size, cid, idx in cands:
                m = msgs[idx]
                # 恢复的历史尚无迭代边界（_iteration_marks 为空）时偏移恒为 0，无信息量 → 不显示
                offset_note = (
                    f" | 偏移{sum(1 for mk in history._iteration_marks if mk > idx)}轮迭代"
                    if history._iteration_marks
                    else ""
                )
                plain = self._ANSI_RE.sub("", MessageHistory._content_text(m.get("content")))
                preview = re.sub(
                    r"\s+", " ", re.sub(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*", "", plain)
                )
                lines.append(
                    f"- id {cid} | {m.get('name') or '?'} | {size}字符{offset_note} | {preview[:48]}"
                )
            total = sum(c[0] for c in cands)
            text = f"共 {len(cands)} 条，合计约 {total} 字符：\n" + "\n".join(lines)
        else:
            text = "（当前无窗口外超长工具结果候选）"
        if n_old_outputs:
            text += (
                f"\n另有 {n_old_outputs} 条窗口外 assistant 输出可按 ts+part=output 精简"
                "（thinking 已由③ clear_thinking 整体清空，无需逐条处理）。"
            )
        return text, bool(cands) or n_old_outputs > 0

    # 🔧 事务#3653：compact 提醒文案中的去重标记（与 llm.prompts.compact_force_hint 对应）
    # 🔧 事务#3727：标记文案由"【上下文80%提醒】"改为"【上下文精简提醒】"（比例可配置，"80%"字样误导）
    _COMPACT_FORCE_HINT_MARK = "【上下文精简提醒】"
    # 历史检测用的标记集合：改名前注入到持久化历史中的旧标记（运行中/可恢复事务）仍须被识别，
    # 否则 resume 后会重复注入提醒、丢失催促计数播种。旧事务归档后可移除旧标记。
    _COMPACT_FORCE_HINT_MARKS = (_COMPACT_FORCE_HINT_MARK, "【上下文80%提醒】")

    @classmethod
    def _content_has_compact_hint_mark(cls, content) -> bool:
        """content（str 或多模态列表）中是否含有 compact 提醒去重标记（新/旧）"""
        text = MessageHistory._content_text(content)
        return any(mark in text for mark in cls._COMPACT_FORCE_HINT_MARKS)

    def _history_has_compact_force_hint(self, history: MessageHistory) -> bool:
        """历史中是否已存在 compact 精简提醒（恢复/resume 场景防止重复注入）"""
        for m in history._messages:
            if m.get("role") == "user" and self._content_has_compact_hint_mark(m.get("content")):
                return True
        return False

    @staticmethod
    def _is_truthy_arg(value: Any) -> bool:
        """工具布尔参数归一（模型偶尔以字符串传 "true"/"1"）"""
        return str(value).strip().lower() in ("true", "1", "yes", "on")

    def _compact_calls_after_last_hint(self, history: MessageHistory, kind: str = "any") -> bool:
        """恢复的历史中：最后一条 compact 提醒之后，模型是否已调用过指定类别的 compact（事务#3679/#3695）

        Args:
            kind: "any"=任意 compact 调用（"已提醒"标记播种用：模型已精简过 → 可再次提醒）；
                "clear_thinking"=仅统计 clear_thinking=true 的调用（③催促待办播种用）
        """
        last_hint_idx = -1
        for i, m in enumerate(history._messages):
            if m.get("role") == "user" and self._content_has_compact_hint_mark(m.get("content")):
                last_hint_idx = i
        if last_hint_idx < 0:
            return False
        for m in history._messages[last_hint_idx + 1 :]:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                name, args = self._get_tool_call_name_and_args(tc)
                if name != "compact":
                    continue
                if kind == "clear_thinking":
                    if self._is_truthy_arg(args.get("clear_thinking")):
                        return True
                else:
                    return True
        return False

    def _seed_compact_hint_state(
        self, history: MessageHistory
    ) -> tuple[bool, int | None, int | None]:
        """run_stream 启动时按恢复的历史播种 compact 提醒状态（事务#3679/#3695/#3729）

        Returns:
            (_compact_force_hint_shown, _compact_hint_pending_iter, _compact_force_pending_iter)
            - "已提醒"标记：历史中有提醒标记，且最后一条提醒之后模型尚未调用过 compact → 视为已提醒；
              已精简过则清除，再次达 high 比例可再次提醒（事务#3695：提醒后大幅精简、重启恢复时
              上下文再次紧张，却因历史标记而不再提醒）
            - ③催促待办：仍视为已提醒且模型尚未调用 clear_thinking（provider 回传思考且历史中仍有思考内容，
              事务#4025）→ 自恢复起再给 nag 轮催促；历史中无思考内容则③为空操作，不播种
            - ②催促待办（事务#3729，force 精简）：仍视为已提醒（最后一条提醒之后无任何 compact 调用）→
              自恢复起再给 nag 轮催促；窗口外是否仍有目标由 check 按候选表复核，无目标则结束待办。
              模型已精简过（任意 compact）则标记已清除、不播种，再次达 high 比例会重新完整提醒并重新设待办
        """
        shown = self._history_has_compact_force_hint(history)
        if shown and self._compact_calls_after_last_hint(history):
            shown = False  # 模型已精简过 → 再次达 high 比例可再次提醒
        pending = (
            self._iteration
            if shown
            and self._keeps_reasoning_in_context()
            and self._history_has_thinking(history)
            and not self._compact_calls_after_last_hint(history, kind="clear_thinking")
            else None
        )
        force_pending = self._iteration if shown else None
        return shown, pending, force_pending

    def _after_compact_clear_thinking(self, arguments: dict[str, Any], result: Any) -> Any:
        """compact(clear_thinking=true) 执行后的提醒标记处理（事务#3679，风主#17302）

        - 结束催促待办（模型已按要求调用）
        - 统计精简后的上下文（事务#3684）：思考内容随请求回传的 provider 下，按比例折算 API 真实值
          after ≈ api_before × est_after/est_before（估算对中文偏低且不含 tools schema；API 真实值
          含刚清空的思考），并把过期的 _prompt_tokens 校正为该值——否则下一轮 check 的
          max(API过期值, 估算) 仍 ≥ high 比例，提醒会立刻重复触发；不回传思考的 provider 下
          清空不改变请求体积，直接用 estimate_tokens 且不动 _prompt_tokens
        - 低于 compact_threshold × compact_hint_low_ratio → 清除"已提醒"标记，再次达 high 比例
          可再次提醒（替换原"按上下文比例回落清除"的逻辑）
        - 结果为字符串时在末尾附上精简后上下文与标记状态，让模型知晓
        """
        if not self._is_truthy_arg(arguments.get("clear_thinking")):
            return result
        self._compact_hint_pending_iter = None
        threshold = self._get_effective_compact_threshold()
        _, low_ratio = self._compact_hint_ratios()
        hist = self._history
        est = getattr(hist, "_last_clear_thinking_est", None)
        api_before = hist.get_token_count(estimate=False)
        if self._keeps_reasoning_in_context() and est and est["before"] > 0:
            # 🔧 事务#3684：精简后上下文按比例折算 API 真实值——after ≈ api_before × est_after/est_before
            # （估算值对中文偏低且不含 tools schema，纯估算会把仍紧张误判为已回落；API 真实值含刚清空的
            # 思考，直接用会把已回落误判为仍紧张）。同时把过期的 _prompt_tokens 校正为该值：否则下一轮
            # check_progress_and_compact 的 max(API过期值, 估算) 仍 ≥ high 比例，提醒立刻重复触发
            after = (
                max(est["after"], int(api_before * est["after"] / est["before"]))
                if api_before > 0
                else est["after"]
            )
            hist._prompt_tokens = after
        else:
            after = hist.estimate_tokens(
                thinking_type=self.llm.thinking_type,
                preserve_thinking=self._provider_preserve_thinking(),
                thinking_persistence=self._provider_thinking_persistence(),  # 事务#3875：与请求序列化同口径
            )
        pct = (
            f"（压缩阈值 {threshold // 1024}K 的 {int(after * 100 / threshold)}%）"
            if threshold > 0
            else ""
        )
        if threshold > 0 and after < threshold * low_ratio:
            self._compact_force_hint_shown = False
            self._compact_force_pending_iter = None  # 事务#3729：上下文已不紧张，②待办一并结束
            logger.info(
                f"[ToolEngine] 事务#{self._task_id} clear_thinking 后上下文 {after}/{threshold} 低于"
                f"{low_ratio:.0%}，清除提醒标记，再次达 high 比例可再次提醒"
            )
            tail = (
                f"精简后上下文约 {after // 1024}K tokens{pct}，已低于压缩阈值的 {low_ratio:.0%}，"
                "提醒标记已清除（再次紧张会再次提醒）。"
            )
        else:
            logger.info(
                f"[ToolEngine] 事务#{self._task_id} clear_thinking 后上下文 {after}/{threshold} "
                f"未低于 {low_ratio:.0%}，提醒标记保留"
            )
            tail = f"精简后上下文约 {after // 1024}K tokens{pct}，未低于压缩阈值的 {low_ratio:.0%}，提醒标记保留。"
            # 🔧 事务#3729：③完成不等于提醒结束——②待办独立保留（顺序门下通常已先完成②），明确告知继续执行
            if getattr(self, "_compact_force_pending_iter", None) is not None:
                tail += (
                    "③已完成；②仍未完成：请按候选表继续提交 compact(id=…, force=true, replace=精简后的摘要) "
                    "精简迭代窗口外的旧内容，完成前会再次催促。"
                )
        if isinstance(result, str):
            return result + tail
        return result

    def _compact_clear_thinking_blocked(self) -> str | None:
        """③ clear_thinking 的顺序门（事务#3729，风主#17348：强制顺序①→②→③）

        ②待办未结束（提醒后尚无成功的 force 精简）→ 返回拒绝说明（附候选表），_execute_tool 不执行
        clear_thinking；无②待办（提醒周期外 / ②已完成）或复核后窗口外已无目标 → None，放行。
        """
        if getattr(self, "_compact_force_pending_iter", None) is None:
            return None
        candidates, has_targets = ("", False)
        if self._history is not None:
            candidates, has_targets = self._compact_force_candidates(self._history)
        if not has_targets:
            self._compact_force_pending_iter = None
            return None
        return (
            "错误：请先完成②再执行③——提醒后尚未成功 force 精简任何迭代窗口外的旧内容。"
            "请先对下列候选并发提交 compact(id=…, force=true, replace=精简后的摘要)"
            "（窗口外 assistant 输出可按 ts+part=output），②完成后再调用 compact(clear_thinking=true)：\n"
            + candidates
        )

    def _after_compact_force(self, arguments: dict[str, Any], result: Any) -> Any:
        """compact(force=true) 成功精简后的②待办处理（事务#3729）

        - 仅当 force=true 且结果以"已精简："开头（成功；失败/报错的调用不算完成②）时处理
        - 结束②催促待办（并解除③ clear_thinking 的顺序门）；③待办独立保留，二者互不替代
        - 处于提醒周期内（"已提醒"或②待办中）时在结果末尾附上当前上下文估算与剩余待办
        """
        if not self._is_truthy_arg(arguments.get("force")):
            return result
        if not (isinstance(result, str) and result.startswith("已精简：")):
            return result
        was_pending = getattr(self, "_compact_force_pending_iter", None) is not None
        self._compact_force_pending_iter = None
        shown = getattr(self, "_compact_force_hint_shown", False)
        if not (shown or was_pending):
            return result  # 提醒周期之外的常规 force 精简（有混淆风险的垃圾上下文）：不附说明
        threshold = self._get_effective_compact_threshold()
        hist = self._history
        after = (
            hist.estimate_tokens(
                thinking_type=self.llm.thinking_type,
                preserve_thinking=self._provider_preserve_thinking(),
                thinking_persistence=self._provider_thinking_persistence(),  # 事务#3875：与请求序列化同口径
            )
            if hist is not None
            else 0
        )
        pct = (
            f"（压缩阈值 {threshold // 1024}K 的 {int(after * 100 / threshold)}%）"
            if threshold > 0
            else ""
        )
        if getattr(self, "_compact_hint_pending_iter", None) is not None:
            tail = (
                f"②已完成，当前上下文约 {after // 1024}K tokens{pct}；③仍未完成：请调用 "
                "compact(clear_thinking=true) 清空全部历史思考（②已完成，顺序门已解除），完成前会再次催促。"
            )
        elif self._history is not None and self._history_has_thinking(self._history):
            tail = f"本次上下文精简提醒的②③均已完成，当前上下文约 {after // 1024}K tokens{pct}。"
        else:
            # 事务#4025：历史无思考内容时提醒本就不含③
            tail = f"本次上下文精简提醒的待办已全部完成（历史无思考内容，无需③），当前上下文约 {after // 1024}K tokens{pct}。"
        return f"{result}（{tail}）"

    async def run_stream(
        self,
        message_id: int | None = None,
        task_id: int | None = None,
        tools: list[dict] | None = None,
        hook_manager: HookManager | None = None,
        history: MessageHistory | None = None,
    ):
        """
        流式执行带工具支持的对话循环

        Args:
            messages: 消息列表
            tools: 工具定义列表
            history: 消息历史对象
        Yields:
            EngineEvent: 事件流
        """
        logger.debug(
            f"[ToolEngine] run_stream 被调用: message_id={message_id}, task_id={task_id}, tools={len(tools) if tools else 0} hook_manager={hook_manager} history={history} "
        )

        # 阶段9：保存message_id和task_id，用于暂停检测
        self._message_id = message_id
        self._task_id = task_id
        self._task = self.task_manager.get_task(task_id)
        # 🔧 事务#3598：缓存父事务id并重置通知标记（run_stream可重入/resume，每次运行重新建立）。
        # 子事务被删除后db查不到记录，缓存保证退出时仍能把状态变化通知到父事务。
        self._parent_task_id = int((self._task or {}).get("parent_task_id") or 0)
        self._parent_notified = False
        self._iteration = 0
        # 🔧 事务#2061续：重置上下文紧张节流游标（run_stream重入/resume恢复时首轮即注入）
        self._last_context_tight_iter = -1_000_000
        # 🔧 事务#3653 + 风主#17298：80% compact 提醒的"已提醒"标记——每次运行按恢复的历史播种。
        # 🔧 事务#3679/#3695（风主#17316）：标记清除规则——上下文回落到 compact_hint_low_ratio 以下
        # 即清除（无论何种精简），再次达 high 比例可再次提醒；恢复历史时若最后一条提醒之后模型
        # 已精简过（任意 compact 调用）同样清除（#3695：大幅精简后重启恢复，再次紧张却无提醒）；
        # 仍视为已提醒且未调用 clear_thinking → 恢复时继续催促（自恢复起再给 nag 轮；provider
        # 不回传思考内容则不催促）
        # 🔧 事务#3729：②（force 精简窗口外旧内容）独立待办——仍视为已提醒且无成功的 force 精简 → 恢复时继续催促
        (
            self._compact_force_hint_shown,
            self._compact_hint_pending_iter,
            self._compact_force_pending_iter,
        ) = self._seed_compact_hint_state(history)
        self._consecutive_blocks = 0
        self._consecutive_empty = 0  # 连续空响应计数
        _init_max_retries, _ = self._get_empty_response_config()
        self._max_consecutive_empty = _init_max_retries  # 连续空响应上限（可配置，0=无限）
        self._history = history
        # 🔧 事务#4372：@max=<number> 标签按事务覆盖最大迭代轮数（与 @compact=/@think= 同族）。
        # 需求原文（task.content）是最可靠来源：history 首条 user 可能是 system_prompt_as_user
        # 的系统提示词副本，且 resume 恢复时 history 已序列化、不在本次重建。
        # 每次运行重新解析：resume 后 task.content 不变，覆盖值稳定，budget_note 口径一致。
        _max_override = self._parse_max_iterations_override(str((self._task or {}).get("content") or ""))
        if _max_override is not None and _max_override != self.max_iterations:
            logger.info(
                f"[ToolEngine] 事务#{task_id} 检测到 @max 指令覆盖最大迭代: "
                f"{self.max_iterations} → {_max_override}"
            )
            self.max_iterations = _max_override
        # 1000 重新分配，与旧提示冲突 → compact_by_id 命中旧结果误判窗口外），按历史播种
        self._seed_compact_ids_from_history(history)
        self.compact_since_last_progress = 0
        self.last_progress = 0
        # Checklist调用检测初始化
        self._checklist_reminded_id = -1
        # 迭代备份去重指纹重置：run_stream 可能被多次调用（如resume恢复），
        # 每次运行开始重新建立备份基线，避免跨运行误判"无变化"
        self._last_backup_fingerprint = None
        # 🔧 事务#2484：迭代快照失败指数退避——超时/失败后指纹不更新会
        # 导致下一轮立即重试再超时，每轮烧满预算（用户痛点）。退避期间
        # 跳过快照（无回滚点为安全降级），成功后清零。
        self._iter_snap_fail_count: int = 0
        self._iter_snap_skip_until: float = 0.0
        # 🔧 事务#3903：上一轮运行遗留的后台快照 task 不再等待（线程自然完成、
        # 结果丢弃），本次运行重新建立基线
        self._iter_snap_task = None
        # 死循环检测
        self._iteration_strings: list[str] = []
        self._consecutive_dead_loops: int = 0
        # 🔧 事务#3947：read 调用滑动窗口 [(name, args), ...]（与轮次无关，
        # 一轮可能并行多个 read），用于检测「同一文件反复短读取」模式
        self._read_calls: list[tuple[str, dict]] = []
        # 🔧 事务#3280：连续空参数重试轮数（pop+hint 路径熔断计数，
        # 模型生成有效参数或合法空参数放行执行时重置为0）
        self._empty_args_rounds: int = 0
        # 思考过载检测初始化
        self._thinking_overload_bytes: int = 0
        self._force_thinking_disabled: bool = False
        # 内容审核连续删除user消息计数（防止无限删除）
        self._content_filter_deletions: int = 0
        # 内容类错误类型描述（"内容审核拦截"/"内容解析失败..."），用于系统消息文案
        self._content_filter_kind: str = ""
        # 🔧 事务#2002：上下文长度超标连续compact轮次计数（LLM调用成功时重置）。
        # 每轮400上下文长度超标执行一次compact，连续3轮compact后仍超标说明
        # 上下文无法压缩到provider能力内，拒绝处理（重启事务），绝不破坏上下文。
        self._context_overflow_rounds: int = 0
        # 全provider失败等待重试的连续轮次计数（仅用于警告提示，不暂停事务）
        self._all_failed_rounds: int = 0
        # 🔧 事务#2474：服务不可用(ConnectError/ConnectTimeout/RemoteProtocolError)同provider重试
        # 耗尽后待切换标志——重试期间chat_stream传failed=False保持同provider
        # （provider未被标记失败），若耗尽后仅靠retry>0推导failed则公共路径
        # sleep后continue回外层时retry已重置为0，get_provider(failed=False)会
        # 直接复用健康的原provider，导致永不切换死循环。故耗尽break前置True，
        # 下一次chat_stream调用传failed=True显式触发mark_failed+切换后复位。
        self._provider_switch_pending: bool = False
        # 🔧 事务#2695：SSE流停滞事务级熔断（禁止列表）——
        # 背景事故：z-glm5.3对超大上下文(207K+多模态附件)请求流式中途停滞，
        # 停滞路径is_transient_error=True→failed=False→不mark_failed无冷却；
        # 而provider级failure_count被其他事务的小请求成功不断洗白重置，
        # 冷却永远60秒→priority选中→停滞→耗尽→sleep(5)→再选中→死循环
        # （#2693实测107次调用/28.38元零推进）。事务级禁止列表绕开全局状态
        # 互相干扰：本事务确认"该provider对我的请求模式必然失败"后永不回头，
        # 其他事务不受影响。provider成功服务本事务一次即清空（服务恢复自愈）。
        self._stall_banned_providers: set[str] = set()
        self._stall_breaker_rounds: int = 0
        # 🔧 事务#3616：同请求连续停滞时放宽的本次请求停滞容忍（None=未放宽），经
        # chat_stream(stall_timeout_override=...)传入client；流成功一次即复位。
        self._stall_timeout_override: float | None = None
        # 🔧 事务#2235：网络瞬时错误(ReadError等)熔断计数——
        # _transient_rounds：内层5次重试耗尽的连续轮次（成功一次流即重置）。
        # content非空的断流在TransportError分支直接保留响应走正常收尾（不重试），
        # 到达耗尽分支的均为content为空的断流，连续3轮耗尽即熔断转长冷却等待。
        # 背景：#2235事故中is_transient_error耗尽后sleep(5)+continue无限死磕，
        # 单迭代30分钟959次ReadError，服务器每次完整输出后断流，响应全丢重烧
        self._transient_rounds: int = 0
        # 🔧 事务#2289：断流保留响应熔断计数——连续"断流但content非空保留响应"轮数。
        # #2235保留路径的两个绕过漏洞（#2288事故实测65.76元）：
        # 1. 保留路径无条件重置_transient_rounds=0 → transient熔断失效；
        # 2. 保留的半截content（工具调用前导文本）非空 → 空响应处理重置
        #    _consecutive_empty → 空响应熔断失效。服务器持续性在tool_calls
        #    传输阶段断流时：每轮保留无tool_calls的半截响应 → 钩子block防
        #    结束 → 无限迭代烧钱。
        # 本计数器在保留路径+1、流完整成功时重置，连续达到阈值转长冷却限频重试。
        self._stream_kept_rounds: int = 0
        # 有tool_call的迭代计数（用于PUA注入间隔判断）
        self._tool_call_iter_count: int = 0
        # nest+workdir 冲突警告列表：_check_workdir_conflicts 检测并保存，
        # 由迭代循环内 _get_task_info 的 history.add_user 注入（不打断，迭代自然处理）
        self._workdir_conflict_warnings: list[str] = []
        # 跟踪上次注入的 nest/workdir，避免每次迭代重复注入
        self._last_injected_nest: str | None = None
        self._last_injected_workdir: str | None = None
        # 紧急中断（感叹号开头的消息/info）检测节流缓存（事务#1860）：
        # _has_urgent_interrupts 思考流每chunk调用，DB查询限频1秒；
        # 迭代边界消费消息/info后重置，避免过期缓存导致重复跳迭代
        self._last_urgent_check_ts: float = 0.0
        # 🔧 事务#2064：工具批次死循环检测——最近批次签名队列与连续重复计数
        # （#2077事故：同一脚本连写31版仅文件名递增，参数不同模式相同）
        self._tool_batch_sigs: list[str] = []
        self._tool_batch_sig_repeat: int = 0
        self._last_urgent_interrupt_reason: str | None = None
        # 多模态注入游标：记录已扫描过的 history 消息索引（run_stream 重入时重置）
        self._mm_scan_cursor: int = 0
        # thinking回顾扫描游标：重置为当前输出文件行数，跳过历史迭代内容，
        # 本轮提醒只扫描游标之后的 thinking 行（_remind_thinking_in_output 消费后推进）
        self._thinking_scan_line: int = self._count_output_lines(task_id)
        # 🔧 事务#2002：to_api_format序列化键跟踪（provider/vision/thinking_type）。
        # provider切换时thinking_type变化（如glm→qwen）会改变to_api_format输出
        # （reasoning_content被strip/保留），导致"上下文增量异常"前缀比较误报。
        # 序列化键变化时重置history_list基线，避免合法格式变化被误报为上下文破坏。
        self._api_format_key: tuple | None = None
        # 检测 nest+workdir 冲突并向冲突事务发送 info 提示（start/restart/resume 时均触发）
        self._check_workdir_conflicts()
        # 🔧 事务#3328修复：on模式_prepare_prompt已把系统提示词注入_messages[0]
        # （user role），原len(_messages)==0的"fresh start"判断失效，导致任务信息/
        # 消息链丢失。改用_restored_from_context标志：未恢复=fresh start（注入任务
        # 上下文），已恢复=resume（任务信息已在context中，不重复注入）。与模式无关。
        if not self._history._restored_from_context:
            # fresh start（history未从context恢复），获取消息上下文和事务内容
            self._get_task_full_context(self._history)
        # 首轮迭代前预热：新进程尚未连接过provider，client临时变量（compact_threshold等）
        # 仍是__init__填入的全局默认值。按当前有效provider实时解析并更新，
        # 确保首轮compact检查与即将连接的provider一致
        # （事务#1699：flash配置512K被全局320K抢占，重启后首轮即误判上下文紧张无限重启）
        if self.llm.provider is None:
            try:
                # 传入事务content：解析@<provider>标记（含@<provider>!锁定语法），
                # 使预热选中的provider与chat_stream一致（事务#1793：预热按priority
                # 自动选择会污染self.provider，导致chat_stream锁定语法失效）
                warmup_task = self.task_manager.get_task(task_id)
                warmup_content = warmup_task.get("content") if warmup_task else None
                # 🔧 事务#2307（消息#10863）：resume继续运行的事务默认不换provider。
                # task.provider 是粘性记录（chat_stream 每次选中provider都会写回），
                # 进程重启后先恢复到client，get_provider"没有出错就不切换"原则自然
                # 保持原provider；仅当它不可用（未启用/冷却/能力不足）才按空闲度
                # 轮换重选。全新重启(keep_context=False)/start时manager已清除粘性，
                # content显式@provider意图由下面的content解析路径优先决定。
                sticky_provider = (warmup_task or {}).get("provider") or ""
                if sticky_provider and sticky_provider in self.llm.config.providers:
                    self.llm.provider = sticky_provider
                    logger.info(f"[ToolEngine] 事务#{task_id} 恢复粘性provider: {sticky_provider}")
                self.llm.refresh_provider_vars(content=warmup_content + history.get_system())
            except Exception as e:
                logger.debug(f"[ToolEngine] provider临时变量预热失败(忽略): {e}")
        history_list = []  # 增量异常检测用
        # 🔧 事务#3598：本进程结束前插入的控制信号（空响应耗尽走熔断器时为"restart"/"pause"），
        # 决定正常出口处向父事务发送的结束通知措辞（存在控制信号时事务不会直接进入completed）
        exit_control: str | None = None
        while True:
            self._task = self.task_manager.get_task(task_id)
            self.exit_on_unexpected_status()
            # 每轮迭代开始：检查 @compact 指令覆盖
            effective_compact_threshold = self._get_effective_compact_threshold()
            self.check_progress_and_compact(effective_compact_threshold, history)

            # 标记新迭代开始，防止跨迭代合并user消息破坏上下文前缀缓存
            history.mark_iteration_start()
            # 🔧 事务#4035：运行期注册的工具（如 mcp 工具 action=connect 新挂载的 mcp_<server>_<tool>）
            # 需在下一轮进入 LLM 工具定义，否则模型按 connect 返回的工具名调用会"工具不存在"。
            # 仅当注册表定义的名称集合与本轮快照不一致时才刷新（其余路径零影响、零开销）。
            tools = self._refresh_tools_if_changed(tools)

            # 🔧 事务#2289：断流保留响应熔断——连续多轮"#2235保留路径"（断流但
            # content非空，流在tool_calls传输前中断）时，每轮保留的半截content
            # （工具调用前导文本）都无tool_calls，事务无法推进且钩子block防结束，
            # 无限迭代空转烧钱（#2288实测11:02-11:10连续保留、费用65.76元）。
            # 达到阈值转长冷却限频重试（线性退避30s~300s），流完整成功后
            # 重置计数自动恢复全速。等待期间响应紧急中断/控制信号（同#2064）。
            if self._stream_kept_rounds >= _STREAM_KEPT_BREAKER_THRESHOLD:
                _kept_wait = _stream_kept_breaker_wait(self._stream_kept_rounds)
                if self._stream_kept_rounds == _STREAM_KEPT_BREAKER_THRESHOLD:
                    _kept_breaker_msg = (
                        f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                        f"{ANSI_COLORS.get('bright_red')}"
                        f"警告：已连续{self._stream_kept_rounds}轮流式响应在工具调用"
                        f"传输前中断（响应文本保留但工具调用始终未送达，事务无法推进，"
                        f"疑似推理服务在长输出后断流）。已转入限频等待模式防止空转烧钱，"
                        f"每轮等待{_kept_wait}秒后重试，服务恢复后将自动继续。"
                        f"请检查provider服务状态。"
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    logger.error(
                        f"⛔ [ToolEngine] 事务#{task_id} 断流保留响应熔断"
                        f"（连续第{self._stream_kept_rounds}轮，限频{_kept_wait}秒）"
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=_kept_breaker_msg,
                        source="system",
                    )
                else:
                    _kept_wait_msg = (
                        f"⏳  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                        f"{ANSI_COLORS.get('bright_yellow')}"
                        f"断流保留响应限频等待中（连续第{self._stream_kept_rounds}轮，"
                        f"等待{_kept_wait}秒后重试）..."
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    logger.warning(
                        f"⚠️ [ToolEngine] 事务#{task_id} 断流保留响应限频"
                        f"（第{self._stream_kept_rounds}轮，等待{_kept_wait}秒）"
                    )
                    if self._should_report_system_error(_kept_wait_msg):
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=_kept_wait_msg,
                            source="system",
                        )
                # deadline绝对时间等待（复用公共provider失败等待模式，#2064中断检测）
                _kept_deadline = time.monotonic() + _kept_wait
                while time.monotonic() < _kept_deadline:
                    self.exit_on_unexpected_status()
                    _wait_interrupt = self._has_pending_interrupts()
                    _wait_urgent = None if _wait_interrupt else self._has_urgent_interrupts()
                    if _wait_interrupt or _wait_urgent:
                        logger.info(
                            f"⚡ [ToolEngine] 事务#{task_id}断流保留限频等待期间"
                            f"检测到紧急中断/控制信号，立刻中断等待处理"
                        )
                        self._last_urgent_check_ts = 0.0
                        self._last_urgent_interrupt_reason = None
                        break
                    _remaining = _kept_deadline - time.monotonic()
                    if _remaining > 0:
                        await asyncio.sleep(min(1, _remaining))

            # 根事务处理新回复消息
            self._get_unread_reply(history)
            # 所有事务都可以获取临时指示
            self._get_task_info(history)
            # 迭代边界已消费新消息/info，重置紧急中断检测节流缓存（事务#1860）：
            # 强制下一轮思考流重新查询，避免1秒窗口内的过期缓存重复跳迭代
            self._last_urgent_check_ts = 0.0
            self._last_urgent_interrupt_reason = None
            # 多模态注入：@file=<path>/webui附件 引用的文件转为多模态 content part
            # （仅 vision provider 生效；在 _save_history 之前保证持久化保留附件）
            await self._inject_multimodal_files(history)
            self._save_history(history)

            # 每轮迭代开始：统一备份（checklist/history/git快照/外部文件基线）
            # 并在 output_manager（xterm）输出回滚超链接。复用工具备份机制。
            await self._create_iteration_backup(task_id, history)

            metadata = {
                "history": history,
            }
            results = await hook_manager.execute_before_hooks(
                message_id=message_id,
                task_id=task_id,
                category="flow",
                name="prompt",
                metadata=metadata,
            )
            history = metadata["history"]
            for action, reason in results:
                if action == "block":
                    # flow==prompt 时，block 则结束 run_stream
                    if reason:
                        history.add_user(reason)
                    # 🔧 事务#3903：本轮 LLM 未调用、未经工具批次，收口后台快照
                    await self._join_iteration_backup(task_id)
                    yield CompleteEvent(
                        content=reason or "钩子阻止了 LLM 调用",
                        iterations=self._iteration,
                    )
                    return

            if hook_manager and history:
                metadata = {
                    "history": history,
                    "task": self._task,
                }
                results = await hook_manager.execute_after_hooks(
                    message_id=message_id,
                    task_id=task_id,
                    category="flow",
                    name="prompt",
                    metadata=metadata,
                )
                history = metadata["history"]
                for action, reason in results:
                    if action == "block":
                        msg_content = self._prompts.prompt_hook_blocked.format(reason=reason)
                        logger.debug(msg_content)
                        history.add_user(msg_content)
                        should_complete = True

            # 1. 流式调用 LLM（vision provider 保留多模态 content part）
            # 存在待发送附件时强制vision=True（请求携带附件part，chat_stream
            # 检测到后会切换到vision provider），否则vision provider也看不到图片
            _vision_provider = self._is_multimodal_provider() or (
                history.has_pending_attachments() and self._has_vision_provider_available()
            )
            # 🔧 事务#2111：qwen 系列 preserve_thinking=True 时请求中保留
            # reasoning_content（模型可复用上轮思考，代价是额外输入token）
            _preserve_thinking = self._provider_preserve_thinking()
            # 🔧 事务#3875：GLM 等 thinking_persistence=false 的 "thinking" 类型不回传历史思考
            _thinking_persistence = self._provider_thinking_persistence()
            current_messages = history.to_api_format(
                thinking_type=self.llm.thinking_type,
                vision=_vision_provider,
                preserve_thinking=_preserve_thinking,
                thinking_persistence=_thinking_persistence,
            )
            if history.size() > 5:
                # 🔧 事务#2002：序列化键（provider+thinking_type+vision+preserve_thinking）
                # 变化时重置增量检测基线。provider切换（如glm→qwen）会改变thinking_type，
                # to_api_format输出格式随之变化（reasoning_content被strip/保留），
                # 前缀比较必然失败，误报"上下文增量异常"并输出大段history diff。
                # 格式变化是合法的provider适配行为，不是上下文破坏，不应告警。
                # （事务#2111：preserve_thinking 热改配置同样改变序列化格式，纳入键）
                # （事务#3328：system_prompt_as_user 模式改变首条消息role（system↔user），
                # 同样改变序列化格式，纳入键）
                _fmt_key = (
                    self.llm.provider,
                    self.llm.thinking_type,
                    _vision_provider,
                    _preserve_thinking,
                    _thinking_persistence,  # 事务#3875：与 preserve_thinking 同理，热改配置改变序列化格式
                    load_config().llm.get_system_prompt_as_user_mode(),
                )
                if self._api_format_key is not None and _fmt_key != self._api_format_key:
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} to_api_format序列化键变化"
                        f"({self._api_format_key} → {_fmt_key})，重置增量检测基线"
                        f"（provider切换导致格式变化，非上下文破坏）"
                    )
                    history_list.clear()
                self._api_format_key = _fmt_key
                history_list.append(json.dumps(current_messages, ensure_ascii=False, indent=2))
                if len(history_list) > 2:
                    history_list.pop(0)
                    prev = history_list[-2][:-5]  # 需去除尾部 ] }
                    if not history_list[-1].startswith(prev):
                        diff = generate_colored_diff(history_list[-2], history_list[-1], "history")
                        warn_msg = f"[tool_engine]上下文增量异常！\n{diff}"
                        logger.error(warn_msg)
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=f"{ANSI_COLORS.get('bright_red')}{warn_msg}{ANSI_COLORS.get('reset')}\n",
                            source="system",
                        )
            thinking = ""
            content = ""
            tool_calls: list[Any] = []
            # 🔧 事务#4482（refine1 §2.4-2）：捕获 provider 流式 finish_reason（length=截断）
            finish_reason = ""
            chunk_count = 0
            llm_finish = False
            should_quit = False
            # 🔧 事务#2289：本轮流是否为"断流但content非空保留响应"（#2235路径）。
            # 收尾时若无tool_calls，据此注入补发提示（工具调用意图未送达）
            stream_interrupted_kept = False
            retry = 0
            is_rate_limited = False  # 429限流标志：禁止冷却和切换provider，立刻重试抢流量
            is_content_filtered = (
                False  # 400内容审核标志：禁止冷却和切换provider，重试1次后删user输入继续
            )
            is_transient_error = (
                False  # 网络瞬时错误标志(ReadError等)：禁止切换provider，同provider重试
            )
            is_service_unavailable = (
                False  # 🔧 事务#2474：服务不可用标志(ConnectError/ConnectTimeout/RemoteProtocolError)：
                # 同provider重试期间传failed=False保持不切换，连续3次耗尽才切换
            )
            is_context_overflow = (
                False  # 🔧 事务#2002：400上下文长度超标标志：禁止切换provider，
                # compact压缩上下文后重试（上下文是provider无关的，换provider必然同样失败）
            )
            should_skip_iteration = False  # 中断标志：检测到新消息/info/控制信号时跳过本次迭代
            # 🔧 事务#3166：内容有效性检查状态（行缓冲/重复计数/窗口行/符号计数等）已移交
            # 后台 _StreamContentChecker 持有；以下检测标志由checker在流结束后同步回来，
            # 供循环后干预处理（丢弃末2行/注入提醒）使用
            thinking_duplicate_count = 0  # 重复计数（checker同步）
            wait_hit_count = 0  # wait/等等 精神分裂式思考命中计数（checker同步）
            content_loop_detected = False  # content死循环检测标志（checker同步）
            degenerate_loop_detected = False  # 思考退化循环检测标志（checker同步）
            # 纯符号无效输出检测：thinking/content连续N个纯符号字符（无字母无中文）判定无效输出
            _symbol_threshold = self.llm.config.symbol_output_threshold  # 0=禁用
            symbol_output_detected = False  # 纯符号无效输出检测标志（checker同步）
            # 重复词语无效输出检测：thinking/content连续N个相同英文单词或中文词语判定无效
            _repeated_word_threshold = self.llm.config.repeated_word_threshold  # 0=禁用
            repeated_word_detected = False  # 重复词语无效输出检测标志（checker同步）
            # 🔧 事务#3617：工具参数流复读检测标志（checker同步）
            tool_args_loop_detected = False
            # 重复短语无效输出检测（单词级/行级检测的兜底，事务#1599漏检场景）
            _repeated_phrase_maxlen = self.llm.config.repeated_phrase_maxlen  # <2=禁用
            # 🔧 事务#3166：chunk循环内禁止访问self.llm.config——config是property，
            # 每次访问都触发load_config()（缓存命中路径也需12次文件stat，实测0.56ms/次），
            # 思考流每chunk访问4次≈2.2ms/chunk，是输出滞后于LLM实际生成速度的另一主瓶颈。
            # 阈值与pattern在每次LLM调用开始时读取一次（与上方_symbol_threshold等同粒度），
            # 热更新生效粒度从"每chunk"放宽为"每次LLM调用"——流处理中途改配置本就
            # 不应对进行中的流生效。
            _overthinking_threshold = self.llm.config.overthinking_threshold
            _thinking_dead_loop_threshold = self.llm.config.thinking_dead_loop_threshold
            _content_dead_loop_threshold = self.llm.config.content_dead_loop_threshold
            _deg_loop_patterns = self.llm.config.degenerate_loop_patterns or []
            stream = None  # 🔧 事务#2178：本次LLM调用的流生成器引用（异常清理用）
            # 🔧 事务#2277：SSE流停滞事件记录 [(monotonic时间戳, 停滞时长)]，
            # 用于3分钟滚动窗口停滞占比判定（是否切换provider）
            stall_events: list[tuple[float, float]] = []
            while not llm_finish:
                try:
                    thinking = ""
                    content = ""
                    tool_calls: list[Any] = []
                    chunk_count = 0
                    # 纯符号计数在重试时不重置：跨重试累积，尽早检测垃圾流
                    # （重试时模型可能继续输出符号垃圾，重置计数会推迟检测）

                    # 重试时 provider 可能已切换（thinking_type/vision/preserve_thinking
                    # 变化），需重建消息
                    if retry > 0:
                        current_messages = history.to_api_format(
                            thinking_type=self.llm.thinking_type,
                            vision=self._is_multimodal_provider()
                            or (
                                history.has_pending_attachments()
                                and self._has_vision_provider_available()
                            ),
                            preserve_thinking=self._provider_preserve_thinking(),
                            thinking_persistence=self._provider_thinking_persistence(),  # 事务#3875
                        )

                    # 思考模式确定（优先级从高到低）：
                    # 1. @think=<value> 指令覆盖：用户显式指定（事务content/info中），
                    #    与固定模式一样尊重用户显式配置，不做自动干预
                    # 2. 思考过载检测：强制关闭思考模式时传入 disabled
                    #    注意：仅 auto 模式允许干预（auto=自动管理思考模式，发现过度思考时禁用/降级）
                    #    固定模式（enabled/low/high/max/disabled）尊重用户显式配置，不做强制干预
                    effective_thinking_override = self._get_effective_thinking_mode()
                    if effective_thinking_override is None:
                        if self._force_thinking_disabled and self.llm.thinking_mode == "auto":
                            effective_thinking_override = "disabled"

                    # 🔧 事务#2474：_provider_switch_pending（服务不可用同provider
                    # 重试3次耗尽置位）优先级最高，显式failed=True触发mark_failed
                    # +切换provider，然后立刻复位（get_provider在chat_stream内部
                    # 同步执行，返回即已生效）
                    if self._provider_switch_pending:
                        self._provider_switch_pending = False
                        _failed_arg: bool | None = True
                    else:
                        _failed_arg = (
                            # 429限流/400内容审核/网络瞬时错误/服务不可用重试(#2474)：
                            # 禁止标记provider失败，不切换不冷却。
                            # 🔧 事务#3202：400上下文超标→failed=True触发get_provider
                            # 切换到上下文能力足够的provider（风主指示：切换而非压缩）
                            False
                            if (
                                is_rate_limited
                                or is_content_filtered
                                or is_transient_error
                                or is_service_unavailable
                            )
                            else None
                        )
                    stream = self.llm.chat_stream(
                        message_id=message_id,
                        task_id=task_id,
                        messages=current_messages,
                        message_manager=self.message_manager,
                        tools=tools,
                        thinking_mode=effective_thinking_override,
                        retry=retry,
                        failed=_failed_arg,
                        # 🔧 事务#2695：事务级停滞熔断禁止列表（provider对本事务
                        # 请求模式持续流中断时禁止选用，不影响其他事务）
                        extra_forbidden=(
                            list(self._stall_banned_providers)
                            if self._stall_banned_providers
                            else None
                        ),
                        # 🔧 事务#3616：同请求连续停滞时放宽本次请求的停滞容忍
                        stall_timeout_override=self._stall_timeout_override,
                    )
                    logger.debug("[ToolEngine] chat_stream调用成功，开始迭代")
                    # 每次LLM调用前更新定价（provider可能切换）
                    _provider_cfg = getattr(self.llm, "provider_config", None) or {}
                    history.set_pricing(
                        {
                            "price_input_hit": _provider_cfg.get("price_input_hit", 0) or 0,
                            "price_input_miss": _provider_cfg.get("price_input_miss", 0) or 0,
                            "price_output": _provider_cfg.get("price_output", 0) or 0,
                        },
                        provider_name=self.llm.provider or "unknown",
                    )
                    # 🔧 事务#3166：输出内容检查异步化——创建后台检查器（daemon线程），
                    # 用async generator包装器管理其生命周期（finally保证正常耗尽/break/
                    # 异常所有退出路径都stop清理线程，无泄漏）。chunk循环yield输出后立即
                    # feed入队并轮询stop标志（O(1)），内容有效性检查（纯符号/重复词/重复
                    # 短语/死循环相似行/wait精神分裂/退化循环）不再阻塞后续chunk消费。
                    _checker_cfg = {
                        "symbol_threshold": _symbol_threshold,
                        "repeated_word_threshold": _repeated_word_threshold,
                        "repeated_phrase_maxlen": _repeated_phrase_maxlen,
                        "overthinking_threshold": _overthinking_threshold,
                        "thinking_dead_loop_threshold": _thinking_dead_loop_threshold,
                        "content_dead_loop_threshold": _content_dead_loop_threshold,
                        "deg_compiled": (
                            self._get_compiled_deg_loop_patterns(_deg_loop_patterns)
                            if _deg_loop_patterns
                            else []
                        ),
                    }
                    checker = _StreamContentChecker(self, task_id, _checker_cfg)

                    async def _stream_with_checker():
                        checker.start()
                        try:
                            async for chunk in stream:
                                yield chunk
                        finally:
                            checker.stop()

                    async for chunk in _stream_with_checker():
                        chunk_count += 1
                        if chunk_count == 1:
                            logger.debug(
                                f"[ToolEngine] iteration={self._iteration}, 收到第一个chunk: type={type(chunk).__name__}"
                            )
                        # 2. 处理 thinking
                        if chunk.thinking:
                            thinking += chunk.thinking
                            yield ThinkingEvent(content=chunk.thinking)
                            # 🔧 事务#3166：内容有效性检查异步化——纯符号/重复词/重复短语/
                            # 死循环相似行/wait精神分裂/退化循环检测剥离到后台检查器线程，
                            # 主循环yield输出后立即feed入队并轮询stop标志（O(1)），不阻塞
                            # 后续chunk消费。检测语义与同步版本一致（时机延迟≤1chunk）。
                            checker.feed("thinking", chunk.thinking)
                            if checker.stop_requested():
                                should_skip_iteration = True
                                break
                            # thinking阶段：每个chunk检测控制信号中断（仅pause/cancel等控制信号），
                            # 以及感叹号开头的紧急新回复消息/info（打断思考立刻处理，事务#1860）。
                            # 普通新回复消息/info不打断思考，由迭代边界自然处理
                            _interrupt = self._has_pending_interrupts()
                            _urgent_reason = None if _interrupt else self._has_urgent_interrupts()
                            if _interrupt or _urgent_reason:
                                self.exit_on_unexpected_status()
                                if _interrupt:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}thinking阶段检测到控制信号，停止思考保存进度"
                                    )
                                else:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}thinking阶段检测到紧急中断，停止思考立刻处理：{_urgent_reason}"
                                    )
                                should_skip_iteration = True
                            if should_skip_iteration:
                                break

                        # 3. 处理内容
                        if chunk.content:
                            content += chunk.content
                            yield ContentEvent(content=chunk.content)
                            # 🔧 事务#3166：内容有效性检查异步化（同thinking，纯符号/重复词/
                            # 重复短语/content死循环相似行检测剥离到后台检查器线程），主循环
                            # yield后立即feed入队并轮询stop标志（O(1)），不阻塞后续chunk消费。
                            checker.feed("content", chunk.content)
                            if checker.stop_requested():
                                should_skip_iteration = True
                                break

                        # 3.5 🔧 事务#3617：工具参数流增量检查——模型在参数内退化复读
                        # （#3612 purpose复读175KB/122秒）此前参数流对本循环不可见，只能在
                        # finish后靠purpose长度校验兜底；现在client逐段yield参数增量，
                        # feed入检查器检测复读，命中即熔断本轮（tool_calls尚未产生，
                        # 垃圾参数不会被执行、不会进入history）
                        if chunk.tool_args:
                            checker.feed("tool_args", chunk.tool_args)
                            if checker.stop_requested():
                                should_skip_iteration = True
                                break

                        # 4. 收集工具调用
                        if chunk.tool_calls:
                            tool_calls = chunk.tool_calls
                            logger.debug(f"[ToolEngine] 收到tool_calls: {tool_calls}")
                        # 🔧 事务#4482（refine1 §2.4-2）：捕获流式 finish_reason（length=截断）
                        if chunk.finish_reason:
                            finish_reason = chunk.finish_reason
                        # 4.1 收集API返回的真实token用量
                        if chunk.usage:
                            history.update_usage(chunk.usage)
                        # 🔧 事务#3166：心跳与任务状态检查节流——此前每chunk执行，
                        # 实测 update_heartbeat 10.4ms/次（2次DB写+2次DB读+新建
                        # MessageDatabase）、exit_on_unexpected_status 12.5ms/次
                        # （task_stopped+duplicated_process 各1次get_task读），合计
                        # ≈22.9ms/chunk，是content/tool阶段输出远慢于大模型实际
                        # 生成速度的主瓶颈。心跳超时300s（executor亦每60s更新），
                        # 30s节流完全安全；任务停止/重复进程检测响应延迟≤1s，
                        # 与其他中断检测节流同级。中断点（下方%32及兜底检测）仍
                        # 即时调用exit_on_unexpected_status，不受此节流影响。
                        _now = time.monotonic()
                        if _now - self._last_chunk_status_ts >= 1.0:
                            self._last_chunk_status_ts = _now
                            self.exit_on_unexpected_status()
                        if _now - self._last_chunk_heartbeat_ts >= 30.0:
                            self._last_chunk_heartbeat_ts = _now
                            self.task_manager.update_heartbeat(task_id)

                        # 5. 中断检测：每隔32个chunk检查一次控制信号（仅pause/cancel等），
                        # 以及感叹号开头的紧急新回复消息/info（打断思考立刻处理，事务#1860）。
                        # 普通新回复消息/info不打断思考（用户明确要求），由每轮迭代开始的
                        # _get_unread_reply/_get_task_info 在迭代边界自然注入处理
                        if chunk_count % 32 == 0:
                            _interrupt = self._has_pending_interrupts()
                            _urgent_reason = None if _interrupt else self._has_urgent_interrupts()
                            if _interrupt or _urgent_reason:
                                self.exit_on_unexpected_status()
                                if _interrupt:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}检测到中断信号，停止思考跳过本次迭代"
                                    )
                                else:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}检测到紧急中断，停止思考立刻处理：{_urgent_reason}"
                                    )
                                should_skip_iteration = True
                                break
                        # 🔧 事务#2064：每chunk兜底检测（复用_has_urgent_interrupts
                        # 内置1秒节流，DB开销可控）——补齐两个盲区：①短响应
                        # （chunk数<32）整轮零检测；②非thinking响应（无thinking
                        # chunk不触发上方检测）。检测到紧急info/消息立刻打断，
                        # 不留到下一轮迭代边界
                        if not should_skip_iteration:
                            _interrupt = self._has_pending_interrupts()
                            _urgent_reason = None if _interrupt else self._has_urgent_interrupts()
                            if _interrupt or _urgent_reason:
                                self.exit_on_unexpected_status()
                                if _interrupt:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}流chunk检测到中断信号，停止思考跳过本次迭代"
                                    )
                                else:
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}流chunk检测到紧急中断，停止思考立刻处理：{_urgent_reason}"
                                    )
                                should_skip_iteration = True
                                break
                    # 🔧 事务#3166：同步后台检查器的检测标志到局部变量，供循环后干预处理
                    # （丢弃末2行/注入提醒/degenerate与死循环干预）使用。checker已由包装器
                    # finally停止（线程退出），标志读取稳定无竞态。
                    symbol_output_detected = checker.symbol_detected
                    repeated_word_detected = checker.repeated_word_detected
                    degenerate_loop_detected = checker.degenerate_detected
                    content_loop_detected = checker.content_loop_detected
                    tool_args_loop_detected = checker.tool_args_loop_detected
                    wait_hit_count = checker.wait_hit_count
                    thinking_duplicate_count = checker.thinking_duplicate_count
                    # 🔧 事务#2178：显式关闭本次LLM调用的流生成器（紧急中断/无效输出
                    # 等break跳出async for时Python不会关闭生成器：client侧finally不执行、
                    # httpx连接池与信号量槽位被僵尸请求占用，直到下一轮chat_stream重赋值
                    # 才被GC回收——期间服务端继续往没人读的socket吐字、多事务共享GPU时
                    # KV/批处理槽被僵尸挤占，正是"感叹号紧急info经常导致从头prefill甚至
                    # 卡死"的根因。正常跑完的流aclose为幂等no-op。）
                    await self._aclose_llm_stream(stream)
                    llm_finish = True
                except GeneratorExit:
                    # 🔧 事务#2178：run_stream自身被关闭（yield处收到GeneratorExit）时，
                    # 进行中的流生成器不会被自动关闭，显式清理后再传播退出
                    await self._aclose_llm_stream(stream)
                    # 🔧 事务#3598：生成器被外部关闭（多为stop/cancel），退出前通知父事务状态变化
                    self._notify_parent_status_change()
                    raise
                except asyncio.CancelledError as e:
                    text = f"⚠️  事务#{task_id} [ToolEngine]检测到中断，立刻结束大模型处理{e}。\n"
                    logger.info(text)
                    # 🔧 事务#2178：取消可能发生在yield处（生成器不会自动关闭），显式清理
                    await self._aclose_llm_stream(stream)
                    # 🔧 事务#3598：取消属于状态变化，退出前通知父事务
                    self._notify_parent_status_change()
                    return
                except TaskCancelledError as e:
                    # 🔧 事务#2081（风主#11675）：事务在首token前（长prefill）被取消/
                    # 暂停，client侧消费循环检测到终态抛出——此时连接已在client侧
                    # finally关闭，服务端watcher检测EOF后STOP，prefill在chunk边界
                    # 中止（实测从102秒僵尸prefill降至<4秒）。不重试不切换provider
                    # （事务结果已无人消费），对齐CancelledError语义直接结束本轮。
                    logger.info(
                        f"⚡ 事务#{task_id} [ToolEngine]LLM流等待中检测到事务已取消/暂停，"
                        f"连接已关闭: {e}"
                    )
                    await self._aclose_llm_stream(stream)
                    # 🔧 事务#3598：取消/暂停属于状态变化，退出前通知父事务
                    self._notify_parent_status_change()
                    return
                except StreamStallError as e:
                    # 🔧 事务#2277：SSE流停滞默认同provider重新请求（is_transient_error=True
                    # → chat_stream failed=False 禁止标记provider失败），不直接切换provider；
                    # 仅当3分钟滚动窗口内停滞累计时长占比过半（>=90秒）时判定该provider
                    # 当前不可用，才切换provider并清空窗口重新计时。
                    # 🔧 事务#3616：同一请求的停滞是**确定性**的（#3613：模型每次都在
                    # "一次write整文件"时停滞，同请求原样重试63次零进展、进程崩溃重启6次）：
                    #   第1次停滞：原样重试（偶发停滞可恢复，#3607两次即恢复）；
                    #   第2次停滞：放宽本次请求的停滞容忍（provider生成长tool_call参数期间
                    #             不下发流式字节），而非原样再试；
                    #   放宽后仍停滞：事务级禁止该provider并切换，不再耗满5次×停滞阈值。
                    #   切换只写事务级禁止列表，不标记全局失败/冷却——停滞是本事务请求
                    #   特异的，并发其他事务在同一provider上正常成功（#3613停滞期间
                    #   #3616同provider调用全部成功，却被跨进程冷却拖累每次先等10秒）。
                    retry += 1
                    is_rate_limited = False  # 非429，重置限流标志
                    is_content_filtered = False  # 非内容审核错误，重置标志
                    is_service_unavailable = False  # 非服务不可用错误，重置标志(事务#2474)
                    provider_name = e.provider or self.llm.provider or "unknown"
                    stall_switched, window_stall_seconds = self._register_stall_event(
                        stall_events, e.timeout
                    )
                    _override_just_set, _stall_ban_now, _stall_break = self._plan_stall_retry(
                        retry, e.timeout, provider_name, stall_switched
                    )
                    # 🔧 事务#3616：停滞路径**绝不**标记全局失败/冷却（切换已由事务级禁止
                    # 列表承担）。此前漏设此标志→failed=None→retry>0即should_mark_failed
                    # →每次停滞重试都写跨进程冷却且倍增，所有同provider事务每次调用先等10秒。
                    is_transient_error = True
                    if _override_just_set:
                        # 第2次停滞：放宽本次请求的停滞容忍（事务#3616）
                        _stall_msg = (
                            f"⏳  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                            f"{ANSI_COLORS.get('bright_yellow')}"
                            f"事务#{task_id} provider={provider_name} 同一请求连续{retry}次SSE流停滞"
                            f"（每次静默{e.timeout:.0f}秒，常见于provider生成长tool_call参数期间"
                            f"不下发流式字节），本次请求停滞容忍放宽至"
                            f"{self._stall_timeout_override:.0f}秒后重试，再停滞则切换provider。"
                            f"{ANSI_COLORS.get('reset')}\n"
                        )
                        logger.warning(
                            f"⏳ [ToolEngine] 事务#{task_id} provider={provider_name} 同请求连续"
                            f"{retry}次SSE停滞，停滞容忍 {e.timeout:.0f}s→"
                            f"{self._stall_timeout_override:.0f}s 后重试（事务#3616）"
                        )
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=_stall_msg,
                            source="system",
                        )
                    if stall_switched:
                        logger.warning(
                            f"🤖 事务#{task_id}SSE流停滞3分钟窗口累计{window_stall_seconds:.0f}秒"
                            f"占比过半，切换provider重试(第{retry}次)。"
                        )
                    else:
                        logger.info(
                            f"🤖 事务#{task_id}大模型SSE流停滞超过{e.timeout}秒"
                            f"provider={provider_name}，同provider重新请求"
                            f"(3分钟窗口内停滞累计{window_stall_seconds:.0f}秒)。"
                        )
                    self.llm.error = f"SSE流停滞超过{e.timeout}秒 (provider={provider_name})"
                    if _stall_ban_now and provider_name not in self._stall_banned_providers:
                        self._stall_banned_providers.add(provider_name)
                        logger.warning(
                            f"🤖 事务#{task_id} provider={provider_name}对本请求持续SSE停滞"
                            f"（第{retry}次），加入本事务禁止列表（事务级熔断，不写全局冷却，"
                            f"不影响其他事务），切换其他provider。"
                        )
                    if _stall_break:
                        logger.error(
                            f"🤖 事务#{task_id}SSE流停滞已重试{retry}次仍失败，跳出重试循环。"
                        )
                        break
                    self.exit_on_unexpected_status()
                    continue
                except AllProvidersForbiddenError as e:
                    # 🔧 事务#3616：启用中的provider全部被本事务停滞禁止列表排除（锁定/
                    # 唯一启用的provider）。此前get_provider在此处sys.exit(1)杀死事务进程
                    # →heartbeat强制重启→禁止列表随进程清空→同一请求再停滞（#3613循环
                    # 6次、每次重发72K上下文）。现在：放宽禁止列表（这些provider本身可用，
                    # 只是对本请求停滞），保持已放宽的停滞容忍重试，并把现状醒目写入事务
                    # 输出——风主可紧急info让模型分块输出/激活其他provider/暂停取消。
                    _fb_names = list(getattr(e, "forbidden", []) or [])
                    for _fb in _fb_names:
                        self._stall_banned_providers.discard(_fb)
                    if self._stall_timeout_override is None:
                        self._stall_timeout_override = self._stall_override_for(
                            self.llm.config.timeout_read
                        )
                    _fb_msg = (
                        f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                        f"{ANSI_COLORS.get('bright_red')}"
                        f"事务#{task_id} 无其他可用provider可切换（{', '.join(_fb_names) or '当前provider'}"
                        f"是唯一启用的provider，且对当前请求持续SSE流停滞），已取消事务级禁止，"
                        f"以放宽的停滞容忍{self._stall_timeout_override:.0f}秒继续重试。"
                        f"若持续停滞：可紧急info指示模型把大文件拆成多次小批量写入，"
                        f"或激活其他provider、暂停/取消事务。{ANSI_COLORS.get('reset')}\n"
                    )
                    logger.error(
                        f"⛔ [ToolEngine] 事务#{task_id} provider全部被事务级禁止列表排除："
                        f"{_fb_names}，放宽禁止并以停滞容忍{self._stall_timeout_override:.0f}s重试（事务#3616）"
                    )
                    if self._should_report_system_error(_fb_msg):
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=_fb_msg,
                            source="system",
                        )
                    self.llm.error = f"无其他可用provider切换（{','.join(_fb_names)}对本请求停滞）"
                    self.exit_on_unexpected_status()
                    continue
                except AllProvidersBlockedError as e:
                    # 🔧 事务#2666：所有provider均处于**持久化确定性硬阻塞**（额度
                    # 耗尽带恢复时刻）——chat_stream 根本不发起请求（零注定失败请求），
                    # 此处等待最早恢复时刻后重试。等待分段进行（每段≤
                    # QUOTA_WAIT_CHUNK_SECONDS），每段重新检测持久化状态（额度可能提前
                    # 恢复/其他事务已解除），期间可被感叹号紧急info与控制信号立刻打断，
                    # 并定期刷新心跳保活事务。
                    retry = 0
                    is_rate_limited = False
                    is_content_filtered = False
                    is_transient_error = False
                    is_service_unavailable = False
                    is_context_overflow = False
                    self.llm.error = str(e)
                    logger.warning(
                        f"⛔ [ToolEngine] 事务#{task_id}所有provider额度耗尽/硬阻塞，"
                        f"不发起请求，等待恢复：{e}"
                    )
                    _blk_detail = " | ".join(
                        f"{p}→{quota_eta_text(u)}" for p, u in sorted(e.blocked.items())
                    )
                    _blk_msg = (
                        f"⏳  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                        f"]{ANSI_COLORS.get('bright_yellow')}"
                        f"所有大模型provider额度耗尽（状态已持久化，新事务同样跳过）："
                        f"{_blk_detail}。不发起注定失败的请求，等待最早恢复时刻后重试..."
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    if self._should_report_system_error(_blk_msg):
                        get_output_manager().write_output(
                            task_id=task_id, content=_blk_msg, source="system"
                        )
                    # 无恢复时刻信息时按30秒短等待重新评估（持久化状态可能已被其他事务更新）；
                    # 有恢复时刻则至少等1秒，避免时钟边界导致的空转热循环
                    _wait_seconds = (
                        max(1.0, e.earliest_reset - time.time()) if e.earliest_reset else 30.0
                    )
                    deadline = time.monotonic() + min(_wait_seconds, QUOTA_WAIT_CHUNK_SECONDS)
                    _hb_last = time.monotonic()
                    # 🔧 消息#16269：额度耗尽等待期间"及时切换"探测——用户激活有额度的
                    # provider（配置变更）或其他进程提前解除阻塞时，立刻跳出死等重选，
                    # 不死等chunk截止（最长QUOTA_WAIT_CHUNK_SECONDS=1小时）。初始化为当前
                    # 时刻使首次探测在2秒后（避免重入等待循环时monotonic-0立即命中空转）。
                    _usable_check_last = time.monotonic()
                    # 探测需带本事务forbidden，避免"可用者恰被禁止"误判跳出后被get_provider驳回
                    try:
                        _fetch = self.llm.config.fetch_providers(
                            (self._task or {}).get("content") or ""
                        )
                        _probe_forbidden = _fetch[2] if _fetch else None
                    except Exception:
                        _probe_forbidden = None
                    while time.monotonic() < deadline:
                        self.exit_on_unexpected_status()
                        # 心跳保活：每30秒刷新一次（长等待不被误判为卡死）
                        if task_id and time.monotonic() - _hb_last >= 30:
                            try:
                                self.task_manager.update_heartbeat(task_id)
                            except Exception as _hb_err:
                                logger.debug(f"[ToolEngine] 额度等待心跳更新失败(忽略): {_hb_err}")
                            _hb_last = time.monotonic()
                        # 中断检测：控制信号/感叹号紧急info立刻跳出等待处理
                        _wait_interrupt = self._has_pending_interrupts()
                        _wait_urgent = None if _wait_interrupt else self._has_urgent_interrupts()
                        if _wait_interrupt or _wait_urgent:
                            logger.info(
                                f"⚡ [ToolEngine] 事务#{task_id}额度等待期间检测到"
                                f"{'控制信号' if _wait_interrupt else '紧急中断'}，立刻跳出等待"
                            )
                            self._last_urgent_check_ts = 0.0
                            self._last_urgent_interrupt_reason = None
                            break
                        # 🔧 消息#16269：及时切换探测（2秒节流，轻量不发请求）——一旦有可用
                        # provider立刻跳出等待，回到外层重新选择（get_provider用最新配置选中它）
                        if time.monotonic() - _usable_check_last >= 2.0:
                            _usable_check_last = time.monotonic()
                            try:
                                if self.llm.config.has_usable_provider(forbidden=_probe_forbidden):
                                    logger.info(
                                        f"⚡ [ToolEngine] 事务#{task_id}额度等待期间检测到可用provider"
                                        f"（新激活/额度恢复），立刻跳出等待重新选择（消息#16269）"
                                    )
                                    break
                            except Exception as _probe_err:
                                logger.debug(
                                    f"[ToolEngine] 可用provider探测失败(忽略): {_probe_err}"
                                )
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            await asyncio.sleep(min(1, remaining))
                    continue  # 回到外层 while True：恢复时刻到/状态已更新，重新选择provider

                except LLMError as e:
                    # LLM API 返回错误（如上下文长度超限）：切换provider重试
                    retry += 1
                    is_rate_limited = False  # 非429，重置限流标志
                    is_content_filtered = False  # 非内容审核错误，重置标志
                    is_transient_error = False  # 非网络瞬时错误，重置标志
                    is_service_unavailable = False  # 非服务不可用错误，重置标志(事务#2474)
                    provider_name = e.provider or self.llm.provider or "unknown"
                    logger.warning(f"🤖 事务#{task_id}大模型API错误(provider={provider_name}): {e}")
                    self.llm.error = f"{e} (provider={provider_name})"
                    if retry >= 5:
                        logger.error(
                            f"🤖 事务#{task_id}大模型API错误已重试{retry}次仍失败，"
                            f"跳出重试循环。最后错误: {e}"
                        )
                        break
                    self.exit_on_unexpected_status()
                    continue
                except httpx.HTTPStatusError as e:
                    retry += 1
                    is_rate_limited = False  # 非429，重置限流标志（下方按状态码重新判断）
                    is_content_filtered = False  # 非内容审核错误，重置标志（下方按状态码重新判断）
                    is_transient_error = False  # 非网络瞬时错误，重置标志
                    is_service_unavailable = False  # 非服务不可用错误，重置标志(事务#2474)
                    # 🔧 事务#3152：内容类错误分类标志（429等分支不赋值，后续
                    # compute_http_error_max_retry 统一读取，必须先初始化）
                    _matched_filter = False
                    _matched_parse = False
                    _matched_attachment_format = False
                    icon = self.llm.config.get_icon(self.llm.provider)
                    # 提取详细的HTTP错误信息：状态码、响应体、请求URL
                    status_code = e.response.status_code
                    url = str(e.request.url) if e.request else "unknown"
                    # httpx流式响应需要先aread()才能访问text
                    # 但在同步异常处理中无法await，所以先用content，为空时记录headers辅助调试
                    try:
                        resp_content = e.response.content
                        resp_text = (
                            resp_content.decode("utf-8", errors="ignore")[:500]
                            if resp_content
                            else ""
                        )
                    except Exception:
                        resp_text = ""
                    # 如果响应体为空（流式模式下常见），记录响应头信息辅助调试
                    if not resp_text:
                        resp_headers = dict(e.response.headers) if e.response.headers else {}
                        content_length = resp_headers.get("content-length", "0")
                        content_type = resp_headers.get("content-type", "unknown")
                        resp_text = f"(流式响应体为空, content-length={content_length}, content-type={content_type})"
                    if resp_text:
                        # 尝试解析JSON格式的错误消息
                        try:
                            import json as _json

                            err_json = _json.loads(resp_text)
                            # 提取常见的错误字段
                            err_msg = (
                                err_json.get("error", {}).get("message", "")
                                if isinstance(err_json.get("error"), dict)
                                else err_json.get("error", "")
                                or err_json.get("message", "")
                                or resp_text[:100]
                            )
                        except Exception:
                            err_msg = resp_text[:100]
                    else:
                        err_msg = ""
                    # HTTP状态码具体含义映射
                    HTTP_STATUS_MEANINGS = {
                        400: "请求参数错误",
                        401: "认证失败/API密钥无效",
                        403: "权限不足/访问被拒绝",
                        404: "接口不存在",
                        408: "请求超时",
                        429: "请求过于频繁(限流)",
                        500: "服务器内部错误",
                        502: "网关错误/上游服务异常",
                        503: "服务暂时不可用",
                        504: "网关超时",
                    }
                    status_meaning = HTTP_STATUS_MEANINGS.get(status_code, f"服务器错误")
                    detail = f"HTTP {status_code} {status_meaning}"
                    if err_msg:
                        detail += f" - {err_msg}"
                    self.llm.error = detail
                    # 区分429类型：临时限流 vs 配额耗尽
                    # 临时限流：抢流量重试同一provider（服务端要求久等时改为硬阻塞等待）
                    # 配额耗尽：切换provider（未锁定时）+ **持久化额度状态**
                    # 🔧 事务#2666：先提取服务端声明的"恢复时刻"（响应头 retry-after /
                    # x-ratelimit-reset / anthropic-ratelimit-unified-reset 权威，其次
                    # 文案中的重置时刻/时长），据此建立跨进程持久化硬阻塞。
                    _quota_reset_epoch: float | None = None
                    _quota_reset_src = ""
                    if status_code == 429:
                        _resp_headers = dict(e.response.headers) if e.response.headers else {}
                        _quota_reset_epoch, _quota_reset_src = parse_quota_reset_time(
                            err_msg, _resp_headers
                        )
                        # 🔧 事务#2689：速率限制优先判定（见 is_rate_limit_message）——
                        # 命中限流特征即确定为"短期节流"，绝不落入配额耗尽分支
                        # （配额分支会持久化硬阻塞provider，明明没到额度却被放弃）
                        _is_rate_limit_msg = is_rate_limit_message(err_msg)
                        # 检测配额耗尽特征（中英文关键词）
                        quota_keywords = [
                            "使用上限",
                            "配额",
                            "额度",
                            "quota",
                            "exceeded",
                            "limit reached",
                            "exhausted",
                            "insufficient_quota",
                            "上限",
                            "plan",
                            "subscription",
                            "billing",
                        ]
                        is_quota_exhausted = not _is_rate_limit_msg and any(
                            kw in err_msg.lower() for kw in [k.lower() for k in quota_keywords]
                        )
                        if is_quota_exhausted:
                            # 配额耗尽：确定性不可用（恢复时刻前重试必然再次429）。
                            # 【风主紧急指示】额度状态+恢复时刻立即持久化，期间该
                            # provider 不被任何事务尝试；同一provider重试无意义，
                            # 下方 _max_retry=0 立刻跳出转公共等待/切换路径。
                            is_rate_limited = False
                            _blocked = self._mark_provider_blocked(
                                _quota_reset_epoch,
                                f"额度耗尽(429){'，' + _quota_reset_src if _quota_reset_src else ''}",
                            )
                            _eta = quota_eta_text(_quota_reset_epoch)
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API配额耗尽(429)。"
                                f"已持久化硬阻塞（{_eta}{'，状态已落盘' if _blocked else ''}），"
                                f"恢复前该provider不再被任何事务尝试。详情: {err_msg[:150]}\n"
                            )
                            _q_msg = (
                                f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                                f"]{ANSI_COLORS.get('bright_yellow')}"
                                f"{icon} {self.llm.provider} 额度耗尽(429)，已持久化标记：恢复时刻 "
                                f"{_eta}。在此之前该provider不会被任何事务尝试（不浪费请求）。"
                                f"详情: {err_msg[:150]}{ANSI_COLORS.get('reset')}\n"
                            )
                            if self._should_report_system_error(_q_msg):
                                get_output_manager().write_output(
                                    task_id=task_id, content=_q_msg, source="system"
                                )
                        else:
                            # 临时限流。🔧 事务#2666：服务端声明的等待时长较长时
                            # （retry-after等）不再0.5秒高频抢流量——同样持久化硬阻塞
                            # 等待到恢复时刻，高频空转只会烧时间与token。
                            _wait_declared = (
                                (_quota_reset_epoch - time.time()) if _quota_reset_epoch else 0.0
                            )
                            if (
                                _quota_reset_epoch
                                and _wait_declared > RATE_LIMIT_HAMMER_MAX_SECONDS
                            ):
                                is_rate_limited = False
                                self._mark_provider_blocked(
                                    _quota_reset_epoch, f"限流(429)，{_quota_reset_src}"
                                )
                                logger.warning(
                                    f"{icon} {self.llm.provider} 事务#{task_id}大模型API限流(429)"
                                    f"（服务端要求等待{fmt_wait_duration(_wait_declared)}，"
                                    f"{_quota_reset_src}）。改为持久化硬阻塞等待，不再高频抢流量。"
                                    f"详情: {err_msg[:150]}\n"
                                )
                            else:
                                # 🔧 事务#2689：短暂限流由**跨进程限流闸门**调度退避
                                # （llm/rate_gate.py），废除旧实现的"0.5秒后重试抢流量"——
                                # 三个事务各自每0.5秒向同一账户发请求，被拒请求同样消耗
                                # 账户RPM窗口 ⇒ 每分钟数百请求全落在注定被拒的试探上，
                                # 活锁自锁永远抢不到流量；且该路径只写logger不写事务输出，
                                # UI毫无动静（风主看到的"卡死无输出"）。
                                # 发送时刻排队在 chat_stream 的 gate.acquire() 内统一执行，
                                # 本处只登记被拒事件并按窗口/轮数决定是否升级。
                                _gstate = self._record_rate_throttle(
                                    f"{err_msg[:120] or 'HTTP 429'}", _wait_declared or None
                                )
                                _rl_eta = quota_eta_text(_gstate.get("until"))
                                if _gstate.get("escalate") or retry >= RATE_LIMIT_RETRY_ROUNDS:
                                    # 持续限流升级：本限流域内provider确定性不可用——持久化
                                    # 硬阻塞并走公共路径切换**其他账户**provider（同账户的
                                    # flash必然同样被限，切换它毫无意义）或等待窗口恢复。
                                    is_rate_limited = False
                                    _marked = self._mark_rate_domain_blocked(
                                        _gstate.get("until", time.time()) + 15.0,
                                        f"速率限制持续{int(_gstate.get('throttled_total', 0))}s（同账户共享配额池）",
                                    )
                                    _rl_msg = (
                                        f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                                        f"]{ANSI_COLORS.get('bright_yellow')}"
                                        f"{icon} {self.llm.provider} 事务#{task_id}速率限制(429)持续"
                                        f"{int(_gstate.get('throttled_total', 0))}s（连续被拒"
                                        f"{_gstate.get('count', 0)}次），已持久化标记同账户限流域"
                                        f"（{', '.join(_marked)}）：暂不尝试这些provider，"
                                        f"恢复时刻{_rl_eta}，改用其他可用账户或等待。"
                                        f"详情: {err_msg[:150]}{ANSI_COLORS.get('reset')}\n"
                                    )
                                    logger.warning(
                                        f"{icon} {self.llm.provider} 事务#{task_id}速率限制(429)持续"
                                        f"{int(_gstate.get('throttled_total', 0))}s（连续{_gstate.get('count', 0)}次）"
                                        f"→升级硬阻塞限流域并走公共切换/等待路径。详情: {err_msg[:150]}\n"
                                    )
                                else:
                                    is_rate_limited = True
                                    _rl_msg = (
                                        f"⏳  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                                        f"]{ANSI_COLORS.get('bright_yellow')}"
                                        f"{icon} {self.llm.provider} 事务#{task_id}速率限制(429)"
                                        f"（连续被拒{_gstate.get('count', 0)}次，非额度耗尽）："
                                        f"同账户共享限流窗口，静默至{_rl_eta}后自动继续"
                                        f"（不再高频抢流量）。详情: {err_msg[:150]}{ANSI_COLORS.get('reset')}\n"
                                    )
                                    logger.warning(
                                        f"{icon} {self.llm.provider} 事务#{task_id}大模型API限流(429)。"
                                        f"闸门退避：连续被拒{_gstate.get('count', 0)}次，"
                                        f"窗口余{fmt_wait_duration(_gstate.get('wait', 0.0))}"
                                        f"(第{retry}/{RATE_LIMIT_RETRY_ROUNDS}轮) URL={url}\n"
                                    )
                                if self._should_report_system_error(_rl_msg):
                                    get_output_manager().write_output(
                                        task_id=task_id, content=_rl_msg, source="system"
                                    )
                    else:
                        is_rate_limited = False
                        # 🔧 事务#2002：检测400上下文长度超标：请求token数超过provider
                        # 模型最大上下文长度。上下文是provider无关的，换provider必然
                        # 同样失败（事务#1993：glm额度耗尽→切换s-qwen3.8→400上下文
                        # 长度超标→按普通4xx重试2次→跳出→全provider不可用→等待循环，
                        # 且误报"上下文增量异常"输出大段history diff）。正确做法：
                        # 不切换provider，compact压缩上下文后重试；compact无效则拒绝
                        # 处理（重启事务），绝不破坏上下文。
                        _matched_ctx_overflow = status_code == 400 and any(
                            kw.lower() in err_msg.lower() for kw in CONTEXT_LENGTH_KEYWORDS
                        )
                        # 🔧 事务#2084 Fix1：伪上下文超标识别——服务端声称的context值
                        # 荒谬（<1024，如Strata引擎未就绪时返回context(0)）时，说明
                        # 是服务端状态异常而非请求真实超标。此时走普通4xx路径
                        # （provider切换+冷却等待，事务保活不清历史不restart），
                        # 服务恢复后自动继续；绝不能进compact/restart分支（事务#2080
                        # 曾因context(0)误判陷入93次restart死循环）。
                        if _matched_ctx_overflow:
                            _srv_ctx_limit = extract_server_context_limit(err_msg)
                            if (
                                _srv_ctx_limit is not None
                                and _srv_ctx_limit < SERVER_CONTEXT_LIMIT_SANITY_FLOOR
                            ):
                                _matched_ctx_overflow = False
                                logger.warning(
                                    f"{icon} {self.llm.provider} 事务#{task_id}大模型API"
                                    f"400错误声称context={_srv_ctx_limit}（低于合理下限"
                                    f"{SERVER_CONTEXT_LIMIT_SANITY_FLOOR}），判定为服务端"
                                    f"引擎未就绪/状态异常而非真实上下文超标。按普通错误"
                                    f"处理（切换provider/冷却等待，不清历史）。"
                                    f"详情: {err_msg[:200]}\n"
                                )
                        if _matched_ctx_overflow:
                            is_context_overflow = True
                            is_content_filtered = False
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API"
                                f"上下文长度超标(400)。不冷却不切换，compact压缩上下文"
                                f"后重试。详情: {err_msg[:200]}\n"
                            )
                        else:
                            is_context_overflow = False
                        # 检测400内容类错误：特殊处理
                        # 这类错误不应冷却或切换provider，而是接入逐级清除策略
                        # （多模态附件→user消息→尾部轮次）后重试，见 is_content_filtered
                        # 🔧 事务#1959：关键词列表提取为模块级常量（单一事实源）
                        _matched_filter = status_code == 400 and any(
                            kw.lower() in err_msg.lower() for kw in CONTENT_FILTER_KEYWORDS
                        )
                        _matched_parse = status_code == 400 and any(
                            kw.lower() in err_msg.lower() for kw in CONTENT_PARSE_ERROR_KEYWORDS
                        )
                        # 🔧 事务#3152 Fix2：附件**内容/格式**类错误（图片字节损坏/
                        # 格式不被任何 provider 支持）——确定性失败，零重试直接自愈。
                        # 协议/能力类（content.type 等：该 provider 后端不支持多模态
                        # content 结构，正常附件也会被拒）不在此列：换 provider 可能
                        # 成功，必须保留重试让 disable_provider_vision 后的 provider
                        # 切换生效（事务#3154：z-glm5.3 对正常 PNG 报
                        # "messages.content.type 参数非法，取值范围 ['text']"，
                        # 零重试会直接清掉有效附件丢失视觉信息）。
                        _matched_attachment_format = status_code == 400 and any(
                            kw.lower() in err_msg.lower()
                            for kw in CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS
                        )
                        if _matched_filter or _matched_parse:
                            is_content_filtered = True
                            # 记录内容错误类型，用于外层清除重试时的系统消息文案
                            self._content_filter_kind = (
                                "内容审核拦截"
                                if _matched_filter
                                else "内容解析失败(疑似损坏附件/内容类型不支持)"
                            )
                            # 🔧 事务#1819：content.type参数非法 = provider后端实际
                            # 不支持多模态（如配置vision=true但vLLM/sglang未启用视觉，
                            # 事务#1818中的s-qwen3.8）。运行期禁用其vision能力，
                            # 防止后续再选中它发送附件（自适应配置错误）。
                            # 注意：图片解码失败类错误不代表provider能力问题，不禁用。
                            if "content.type" in err_msg.lower():
                                try:
                                    from peng.config.loader import disable_provider_vision

                                    disable_provider_vision(
                                        self.llm.provider or "", ttl_seconds=600
                                    )
                                    logger.warning(
                                        f"[ToolEngine] 已运行期禁用 {self.llm.provider} 的vision能力"
                                        f"(10分钟)：后端不支持多模态content"
                                    )
                                except Exception as _dv_err:
                                    logger.debug(
                                        f"[ToolEngine] 运行期禁用vision失败(忽略): {_dv_err}"
                                    )
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API"
                                f"{self._content_filter_kind}(400)。不冷却不切换，"
                                f"接入逐级清除策略后重试。详情: {err_msg[:200]}\n"
                            )
                        else:
                            is_content_filtered = False
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API调用失败。"
                                f"HTTP {status_code} URL={url} 响应={resp_text[:200]}\n"
                            )
                    # 不可恢复的客户端错误(4xx)不应无限重试，最多重试2次后跳出；
                    # 可恢复的服务端错误(5xx)最多重试5次。
                    # 🔧 事务#3152：重试上限统一由 compute_http_error_max_retry
                    # 决定（纯函数，单测锁死）——内容解析/格式类 400 是确定性失败，
                    # 上限=0，首次即跳出转"定向移除出错附件+错误反馈大模型"自愈。
                    _blocked_now = (
                        status_code == 429
                        and not is_rate_limited
                        and bool(
                            self.llm.config
                            and self.llm.config.blocked_remaining(self.llm.provider or "") > 0
                        )
                    )
                    _max_retry = compute_http_error_max_retry(
                        status_code=status_code,
                        is_rate_limited=is_rate_limited,
                        provider_blocked=_blocked_now,
                        is_context_overflow=is_context_overflow,
                        is_content_filtered=is_content_filtered,
                        # 审核拦截优先（kind 取内容审核），其重试语义保持不变；
                        # 协议/能力类（content.type 等）保留原有2次重试（事务#3154：
                        # 重试期 disable_provider_vision 生效后 get_provider 会切到
                        # 真正的vision provider，正常附件得以送达）；仅附件**内容/
                        # 格式**类错误零重试（确定性失败，直接自愈）
                        is_content_parse_error=bool(_matched_attachment_format),
                    )
                    if retry >= _max_retry:
                        if _matched_attachment_format:
                            # 🔧 事务#3152：附件格式/解析类错误是确定性失败，零重试
                            # 直接进入"定向移除出错附件+错误反馈大模型"自愈，不报失败
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API"
                                f"返回内容解析/格式类400，不重复重试，立即清除出错附件"
                                f"后重试。详情: {detail}"
                            )
                            _sys_err = (
                                f"🩹  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                                f"{ANSI_COLORS.get('bright_yellow')}"
                                f"附件格式不被provider支持({detail})，不重复重试："
                                f"将移除出错的附件并把该报错返回给大模型后继续。"
                                f"{ANSI_COLORS.get('reset')}\n"
                            )
                        elif is_context_overflow:
                            # 🔧 事务#3202：上下文超标必须给出**明确**的"上下文超标"
                            # 报错——旧实现落通用分支只报"大模型API调用失败(HTTP 400
                            # ...)"，风主看到一长串英文原始响应根本不知道发生了什么、
                            # 该怎么办。必须写明：什么问题（上下文超标）、为什么
                            # （prompt超provider窗口）、下一步（compact压缩后重试）。
                            logger.error(
                                f"{icon} {self.llm.provider} 事务#{task_id}上下文超标"
                                f"(HTTP 400)：prompt超出provider上下文窗口，无法容纳回答，"
                                f"跳出重试循环转compact压缩。详情: {detail}"
                            )
                            _sys_err = (
                                f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                                f"{ANSI_COLORS.get('bright_red')}"
                                f"上下文超标(HTTP 400)：本次请求prompt超出provider"
                                f"{self.llm.provider}的上下文窗口，装不下回答"
                                f"（详情: {detail}）。准备压缩上下文(compact)后重试。"
                                f"{ANSI_COLORS.get('reset')}\n"
                            )
                        else:
                            logger.error(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型API调用"
                                f"已重试{retry}次仍失败(HTTP {status_code})，跳出重试循环。"
                                f"最后错误: {detail}"
                            )
                            _sys_err = f"❌  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]{ANSI_COLORS.get('bright_red')}大模型API调用失败({detail})，已重试{retry}次，跳出重试循环。{ANSI_COLORS.get('reset')}\n"
                        if self._should_report_system_error(_sys_err):
                            get_output_manager().write_output(
                                task_id=task_id,
                                content=_sys_err,
                                source="system",
                            )
                        break
                    # 🔧 事务#2689：429限流重试前不再固定0.5秒抢流量——发送时刻由
                    # 跨进程限流闸门排队（chat_stream的gate.acquire）统一调度。
                    # 无闸门归组信息时（provider配置缺失）给1秒兜底间隔防零间隔空转。
                    if is_rate_limited:
                        await asyncio.sleep(0.2 if self._rate_domain() else 1.0)
                    self.exit_on_unexpected_status()
                    continue
                except httpx.TransportError as e:
                    # 网络传输错误分层处理（事务#2016/#2474/#2667）：
                    # - ConnectError/ConnectTimeout/RemoteProtocolError：无法建立
                    #   连接/连接超时/对端异常断开，可能是服务进程崩溃/重启（如本地
                    #   sglang段错误自动重启；WSL2 NAT下服务关闭SYN被丢弃表现为
                    #   ConnectTimeout，事务#2667），也可能只是瞬时网络闪断/对端
                    #   偶发断开。🔧 事务#2474：先同provider快速重试3次
                    #   （failed=False保持不切换，不mark_failed不冷却），连续3次
                    #   重试均失败才置_provider_switch_pending，
                    #   由外层"所有provider失败"分支按冷却等待后显式failed=True
                    #   切换provider（mark_failed自适应冷却+按优先级切换），
                    #   绝不无限死磕已崩溃的服务。
                    #   （#2474修复前：is_transient_error=False使重试调用
                    #   chat_stream(retry>0,failed=None)推导出failed=True，
                    #   第1次重试就mark_failed+切换provider，"同provider重试"
                    #   形同虚设，一次RemoteProtocolError即触发💠已切换）
                    #   （#2016原行为：无限重试同一provider直到服务自行恢复，导致
                    #   事务在服务重启期间长时间卡在prefill状态）
                    #   （#2667修复前：ConnectTimeout被漏分到下方"瞬时错误"分支，
                    #   本地provider意外关闭后65+次ConnectTimeout死循环30分钟
                    #   不切换，直到人工禁用provider）
                    # - 其他传输错误（ReadTimeout/ReadError/WriteError等）：多为网络
                    #   抖动，保持原策略：同provider重试5次，标记瞬时错误不切换provider。
                    retry += 1
                    is_rate_limited = False
                    is_content_filtered = False
                    icon = self.llm.config.get_icon(self.llm.provider)
                    err_str = str(e).strip()
                    if err_str:
                        self.llm.error = f"{type(e).__name__}: {err_str}"
                    else:
                        self.llm.error = f"{type(e).__name__}"
                    # 🔧 事务#2667：ConnectTimeout同样归入服务不可用——WSL2 NAT下
                    # 服务关闭时SYN被丢弃（不回RST），表现为连接超时而非连接拒绝，
                    # 语义等同"服务已死"。分类逻辑提取为is_service_unavailable_error
                    # 纯函数（上方定义，测试锁死语义）。
                    service_unavailable = is_service_unavailable_error(e)
                    # 🔧 事务#2474：重试期间保持同provider（chat_stream传failed=False，
                    # 不mark_failed不冷却），连续3次（max_retry=3）全失败才切换
                    is_service_unavailable = service_unavailable
                    max_retry = 3 if service_unavailable else 5
                    if service_unavailable:
                        # 关键：清除可能残留的瞬时错误标记（如前一轮ReadTimeout），
                        # 确保耗尽后走"所有provider失败"分支（而非熔断路径）切换provider
                        is_transient_error = False
                        logger.info(
                            f"{icon} {self.llm.provider} 事务#{task_id}大模型服务不可用"
                            f"({type(e).__name__})，0.5秒后同provider重试"
                            f"(第{retry}/{max_retry}次)，连续{max_retry}次重试失败"
                            f"才切换其他provider。"
                        )
                    else:
                        is_transient_error = True  # 标记瞬时错误，阻止provider切换
                        # 🔧 事务#2235：断流但已收到实质content——保留响应，不丢弃重烧！
                        # #2235事故：服务器每次都完整输出thinking+content（"上下文将满，
                        # 我把全部发现固化到checklist后重启事务"）后流尾ReadError，
                        # 原实现整个响应丢弃→重试→312K上下文重发+重复生成→无限烧钱
                        # 死循环（30分钟959次ReadError，tool_call永远没机会传输）。
                        # 保留判据极简：content非空。保留后视为本流有效结束
                        # （llm_finish=True跳出重试循环），走正常迭代收尾：
                        # thinking/content写入history（已烧的token不浪费），
                        # 模型下一轮可见自己已说过的内容，上下文演进不再原地打转。
                        if content.strip():
                            _rc_msg = (
                                f"⚠️  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                                f"{ANSI_COLORS.get('bright_yellow')}"
                                f"事务#{task_id}流被{type(e).__name__}中断，但已收到完整响应内容"
                                f"({len(content)}字符)，保留本次响应不再重试（避免丢弃重烧）。"
                                f"若响应被截断，模型下一轮会看到自己的部分输出并自然继续。"
                                f"{ANSI_COLORS.get('reset')}\n"
                            )
                            logger.warning(
                                f"⚠️ [ToolEngine] 事务#{task_id} {type(e).__name__}断流"
                                f"但content非空({len(content)}字符)，保留响应走正常收尾"
                            )
                            if self._should_report_system_error(_rc_msg):
                                get_output_manager().write_output(
                                    task_id=task_id,
                                    content=_rc_msg,
                                    source="system",
                                )
                            # 成功语义：重置熔断计数（与4706区成功重置一致）
                            self._transient_rounds = 0
                            # 🔧 事务#2289：断流保留响应轮数+1（流被中断、finish_reason
                            # 未收到，语义上并非完整成功，不得重置）。服务器持续性在
                            # tool_calls传输阶段断流时，保留的半截content（前导文本）
                            # 每轮都无tool_calls → 钩子block防结束 → 无限迭代烧钱
                            # （#2288实测5+轮空转65.76元）。连续达到阈值由迭代循环
                            # 开头的熔断检查转长冷却限频重试
                            self._stream_kept_rounds += 1
                            # 标记本轮流被中断保留：正常收尾时若无tool_calls，
                            # 注入补发提示（模型工具调用意图未送达，告知其直接补发）
                            stream_interrupted_kept = True
                            llm_finish = True
                            break
                        logger.info(
                            f"{icon} {self.llm.provider} 事务#{task_id}大模型网络瞬时错误"
                            f"({type(e).__name__})，不切换provider，0.5秒后同provider重试(第{retry}次)。\n"
                            f"堆栈: {traceback.format_exc()}"
                        )
                    if retry >= max_retry:
                        if service_unavailable:
                            # 🔧 事务#2474：重试期间failed=False未mark_failed，若仅靠
                            # retry>0推导，公共路径sleep后continue回外层时retry已重置
                            # 为0，get_provider(failed=False)会复用健康的原provider，
                            # 永不切换死循环。故显式置位，下一次chat_stream调用传
                            # failed=True触发mark_failed+切换provider后自动复位。
                            self._provider_switch_pending = True
                            logger.warning(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型服务不可用"
                                f"({type(e).__name__})已连续{retry}次重试失败，"
                                f"按冷却等待后切换其他provider。"
                                f"最后错误: {self.llm.error}"
                            )
                        else:
                            logger.error(
                                f"{icon} {self.llm.provider} 事务#{task_id}大模型网络瞬时错误"
                                f"已重试{retry}次仍失败，跳出重试循环。"
                                f"最后错误: {self.llm.error}"
                            )
                        break
                    await asyncio.sleep(0.5)  # 网络瞬时错误：短暂等待后重试
                    self.exit_on_unexpected_status()
                    continue
                except Exception as e:
                    retry += 1
                    is_rate_limited = False  # 非429错误，重置限流标志
                    is_content_filtered = False  # 非内容审核错误，重置标志
                    is_transient_error = False  # 非网络瞬时错误，重置标志
                    is_service_unavailable = False  # 非服务不可用错误，重置标志(事务#2474)
                    icon = self.llm.config.get_icon(self.llm.provider)
                    # 使用异常的完整字符串表示，包含具体错误信息
                    err_str = str(e).strip()
                    if err_str:
                        self.llm.error = f"{type(e).__name__}: {err_str}"
                    else:
                        self.llm.error = f"{type(e).__name__}"
                    logger.info(
                        f"{icon} {self.llm.provider} 事务#{task_id}大模型API调用失败。"
                        f"API报错: {self.llm.error}\n"
                        f"堆栈: {traceback.format_exc()}"
                    )
                    if retry >= 5:
                        logger.error(
                            f"{icon} {self.llm.provider} 事务#{task_id}大模型API调用"
                            f"已重试{retry}次仍失败，跳出重试循环。"
                            f"最后错误: {self.llm.error}"
                        )
                        break
                    self.exit_on_unexpected_status()
                    continue
                retry = 0
                self.llm.error = ""
                # LLM调用成功，重置内容审核删除计数
                self._content_filter_deletions = 0
                self._content_filter_kind = ""
                # LLM调用成功，重置全provider失败连续轮次计数
                self._all_failed_rounds = 0
                # 🔧 事务#2002：LLM调用成功，重置上下文长度超标compact轮次计数
                self._context_overflow_rounds = 0
                # 🔧 事务#2235：LLM调用成功，重置瞬时错误熔断计数
                self._transient_rounds = 0
                # 🔧 事务#2289：流完整正常结束（非断流保留路径，断流保留的break
                # 跳过本重置区），服务器已恢复，重置断流保留熔断计数
                self._stream_kept_rounds = 0
                # 🔧 事务#2695：流完整成功，重置停滞熔断计数；当前provider成功
                # 服务本事务一次即从禁止列表移除（服务恢复自愈，允许重新尝试）
                self._stall_breaker_rounds = 0
                # 🔧 事务#3616：流完整成功，复位同请求停滞容忍放宽
                self._stall_timeout_override = None
                if self.llm.provider in self._stall_banned_providers:
                    self._stall_banned_providers.discard(self.llm.provider)
                    logger.info(
                        f"🤖 事务#{task_id} provider={self.llm.provider}流完整成功，"
                        f"从事务级停滞禁止列表移除（自愈）。"
                    )

            # 如果重试循环因错误耗尽而break退出（llm_finish仍为False），
            # 说明所有provider都不可用（如全部被限流/冷却中）。
            # 此时不应继续处理空响应（会导致上下文被清空），而应等待provider恢复后重试。
            if not llm_finish:
                if is_rate_limited:
                    # 🔧 事务#2689：限流重试轮数耗尽后继续同一provider，由**跨进程
                    # 限流闸门**排队决定发送时刻（指数退避 + 同账户串行），不再
                    # 0.5秒高频抢流量；累计节流时长达阈值时 record_throttle 返回
                    # escalate → 上方已转持久化硬阻塞走公共切换/等待路径。
                    logger.info(
                        f"🔥 [ToolEngine] 事务#{task_id} 429限流重试轮数耗尽，"
                        f"转限流闸门排队继续同一provider={self.llm.provider}"
                    )
                    # 兜底限频：无闸门归组信息时（provider配置缺失）闸门不排队，
                    # 此处给1秒间隔防外层零间隔空转（正常路径由闸门槽位决定发送时刻）
                    if not self._rate_domain():
                        await asyncio.sleep(1.0)
                    continue  # 回到外层 while True 循环（chat_stream内按闸门槽位排队）
                if is_transient_error:
                    # 🔧 事务#2235：网络瞬时错误无限死磕兜底——原实现5次重试
                    # 耗尽后sleep(5)+continue回外层无限重来（retry清零）。content
                    # 非空的断流已在TransportError分支保留响应走正常收尾（不重试），
                    # 到达此处的均为content为空的断流（thinking阶段即断）。连续
                    # 3轮耗尽（15次流全失败）说明服务器持续性故障，放弃5秒高频
                    # 死磕，落入下方公共provider失败等待路径（30-300秒长冷却+
                    # _all_failed_rounds计数+==5醒目警告，事务保活，恢复后自动继续）
                    # 🔧 事务#2667：熔断还必须触发provider切换（_provider_switch_pending
                    # =True→下次chat_stream failed=True→mark_failed+切换）。修复前
                    # 熔断只改等待时长：transient路径从未mark_failed→无冷却记录→
                    # get_min_cooldown_remaining()=0→公共路径"立刻重试"→get_provider
                    # 复用current死provider→无限死循环（现场取证：#2642 65+次
                    # ConnectTimeout循环30分钟，直到人工禁用provider）。
                    self._transient_rounds += 1
                    if self._transient_rounds >= 3:
                        _te_msg = (
                            f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                            f"{ANSI_COLORS.get('bright_red')}"
                            f"事务#{task_id}网络瞬时错误持续断流（连续第{self._transient_rounds}轮耗尽，"
                            f"provider={self.llm.provider}，流均在收到内容前中断），停止5秒高频重试，"
                            f"标记该provider失败并切换其他provider。请检查该provider服务状态"
                            f"（部署日志/网络）。事务保持运行，切换后自动继续；无其他可用provider"
                            f"时按冷却等待后重试。"
                            f"{ANSI_COLORS.get('reset')}\n"
                        )
                        logger.error(
                            f"⛔ [ToolEngine] 事务#{task_id} 瞬时错误熔断"
                            f"(连续{self._transient_rounds}轮耗尽)，置_provider_switch_pending"
                            f"标记失败并切换provider，落入公共provider失败等待路径"
                        )
                        if self._should_report_system_error(_te_msg):
                            get_output_manager().write_output(
                                task_id=task_id,
                                content=_te_msg,
                                source="system",
                            )
                        # 🔧 事务#2667：熔断必触发切换——置位后公共路径"立刻重试"
                        # 中的下一次chat_stream会failed=True→mark_failed（30s冷却
                        # 起步）+切换到可用provider；服务恢复后冷却到期自动切回
                        self._provider_switch_pending = True
                        # 不continue：落入下方公共provider失败等待路径
                    else:
                        # 🔧 事务#3616：停滞熔断已把当前provider加入事务级禁止列表时，
                        # 下一次get_provider会**切换**而非重试同一provider——旧日志在此
                        # 仍写"继续重试同一provider"，与同一秒前的"强制切换其他provider"
                        # 自相矛盾（#3613现场日志）。
                        _banned_now = self.llm.provider in self._stall_banned_providers
                        logger.info(
                            f"🌐 [ToolEngine] 事务#{task_id} 网络瞬时错误重试耗尽"
                            f"(第{self._transient_rounds}轮)，"
                            + (
                                f"5秒后切换其他provider重试（{self.llm.provider}已入本事务禁止列表）"
                                if _banned_now
                                else f"5秒后继续重试同一provider={self.llm.provider}"
                            )
                        )
                        await asyncio.sleep(5)
                        continue  # 回到外层 while True 循环，重试同一provider（未被标记失败）
                if is_context_overflow:
                    # 🔧 事务#3202（风主指示）：上下文超标→切换provider，绝不压缩！
                    # failed=True已在重试时触发get_provider切换到上下文能力足够的
                    # provider；若所有provider都装不下，落入公共等待路径（冷却到期
                    # 后重试），不compact不restart。
                    _co_msg = (
                        f"⚠️  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                        f"{ANSI_COLORS.get('bright_yellow')}"
                        f"事务#{task_id}上下文超标：切换上下文能力更大的provider"
                        f"（无合适者则等待恢复后重试，不压缩上下文）。"
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    logger.warning(f"⚠️ [ToolEngine] 事务#{task_id} {_co_msg}")
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=_co_msg,
                        source="system",
                    )
                    # 置位切换标志：外层retry已重置为0，需显式failed=True触发
                    # get_provider切换到上下文能力足够的provider（事务#3202）
                    self._provider_switch_pending = True
                    continue  # 回到外层 while True 循环重试（get_provider已切换/等待）
                if is_content_filtered:
                    # 400内容类错误（内容审核拦截/内容解析失败）：上下文中存在
                    # 触发错误的内容，重试相同内容必然再次失败。采用逐级升级
                    # 清除策略（多模态附件→user消息→尾部轮次），每失败一轮
                    # 扩大清除范围，直至通过。
                    _cf_kind = getattr(self, "_content_filter_kind", "") or "内容类错误"
                    try:
                        _cf_action = self._content_filter_next_action(history)
                    except RuntimeError as _cf_err:
                        # 逐级清除已到下限仍被拦截：结束重试防死循环，
                        # 异常向上传播由executor置事务为failed并记录明确原因
                        logger.error(f"🛡️ [ToolEngine] 事务#{task_id} {_cf_err}")
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=(
                                f"{ANSI_COLORS.get('bright_red')}"
                                f"🛡️  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                                f"{_cf_kind}清除策略已用尽，停止重试。{_cf_err}"
                                f"{ANSI_COLORS.get('reset')}\n"
                            ),
                            source="system",
                        )
                        raise
                    # 清除操作改变了history（清附件/删消息），重置增量检测基线，
                    # 避免合法清除操作误报"上下文增量异常"
                    history_list.clear()
                    self._save_history(history)
                    logger.warning(
                        f"🛡️ [ToolEngine] 事务#{task_id} {_cf_kind}，"
                        f"{_cf_action}后继续重试(级别{self._content_filter_deletions})。"
                    )
                    _sys_err = (
                        f"{ANSI_COLORS.get('bright_yellow')}"
                        f"🛡️ {_cf_kind}，已{_cf_action}并重试"
                        f"(级别{self._content_filter_deletions})..."
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=_sys_err,
                        source="system",
                    )
                    continue  # 回到外层 while True 循环，重试（已执行清除动作）
                # 全provider连续失败轮次计数：达到阈值仅输出醒目警告，
                # 不暂停事务（事务继续等待重试直至provider恢复）
                self._all_failed_rounds += 1
                if self._all_failed_rounds == 5:
                    _breaker_msg = (
                        f"⛔  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]"
                        f"{ANSI_COLORS.get('bright_red')}"
                        f"警告：已连续{self._all_failed_rounds}轮所有大模型provider"
                        f"请求均失败（最后错误: {self.llm.error or 'unknown'}）。"
                        f"事务保持运行，将持续等待并重试，请检查上下文内容/"
                        f"网络/provider配置。"
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    logger.error(f"⛔ [ToolEngine] 事务#{task_id} {_breaker_msg}")
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=_breaker_msg,
                        source="system",
                    )
                # 🔧 事务#2666：等待时长按provider真实可用状态计算（启发式冷却与
                # 额度硬阻塞合并，取最早恢复者）。有provider立即可用时不再强等30秒
                # ——本轮失败可能只是内容/瞬时问题，立刻重试即可换到可用provider。
                _wait_base = self.llm.config.get_min_cooldown_remaining()
                if _wait_base <= 0:
                    wait_time = 0
                    logger.info(
                        f"🔁 [ToolEngine] 事务#{task_id}本轮失败但仍有provider立即可用，"
                        f"立刻重试（不等待）(连续第{self._all_failed_rounds}轮)"
                    )
                else:
                    # 最早恢复时刻+5秒余量，至少30秒，最多300秒
                    wait_time = max(30, min(int(_wait_base) + 5, 300))
                    logger.warning(
                        f"⚠️ [ToolEngine] 事务#{task_id} 所有provider重试均失败"
                        f"(连续第{self._all_failed_rounds}轮)，等待{fmt_wait_duration(wait_time)}后重试..."
                    )
                    _blocked_snap = self.llm.config.blocked_snapshot()
                    _blk_detail = (
                        "（额度硬阻塞："
                        + " | ".join(
                            f"{p}→{quota_eta_text(u)}"
                            for p, (u, _r) in sorted(_blocked_snap.items())
                        )
                        + "）"
                        if _blocked_snap
                        else ""
                    )
                    _sys_err = (
                        f"⏳  [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                        f"]{ANSI_COLORS.get('bright_yellow')}"
                        f"所有大模型provider均不可用，等待{fmt_wait_duration(wait_time)}后重试..."
                        f"(连续第{self._all_failed_rounds}轮){_blk_detail}"
                        f"{ANSI_COLORS.get('reset')}\n"
                    )
                    if self._should_report_system_error(_sys_err):
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=_sys_err,
                            source="system",
                        )
                # 使用绝对deadline避免误差积累（exit_on_unexpected_status执行时间不可忽略）
                deadline = time.monotonic() + wait_time
                _hb_last = time.monotonic()
                while time.monotonic() < deadline:
                    self.exit_on_unexpected_status()
                    # 🔧 事务#3021：本等待循环（最长300秒）此前不刷新心跳，心跳看门狗
                    # 把"额度等待"误判为真卡死并连续两次强制恢复（06:00、06:34），白白
                    # 重启runner。与额度分段等待同样每30秒保活。
                    if task_id and time.monotonic() - _hb_last >= 30:
                        try:
                            self.task_manager.update_heartbeat(task_id)
                        except Exception as _hb_err:
                            logger.debug(
                                f"[ToolEngine] provider重试等待心跳更新失败(忽略): {_hb_err}"
                            )
                        _hb_last = time.monotonic()
                    # 🔧 事务#2064：重试等待期间同样检测紧急中断/控制信号——
                    # 此前该等待循环（429限流最长300秒）是检测真空期，用户发的
                    # 感叹号紧急info/消息完全无法打断。检测到则立刻跳出等待，
                    # 经下方continue回到外层迭代边界消费处理（与思考流打断同语义）
                    _wait_interrupt = self._has_pending_interrupts()
                    _wait_urgent = None if _wait_interrupt else self._has_urgent_interrupts()
                    if _wait_interrupt or _wait_urgent:
                        if _wait_interrupt:
                            logger.info(
                                f"⚡ [ToolEngine] 事务#{task_id}provider重试等待期间"
                                f"检测到控制信号，立刻中断等待处理"
                            )
                        else:
                            logger.info(
                                f"⚡ [ToolEngine] 事务#{task_id}provider重试等待期间"
                                f"检测到紧急中断，立刻中断等待处理：{_wait_urgent}"
                            )
                        # 复位紧急检测节流缓存，确保迭代边界消费后重新检测
                        self._last_urgent_check_ts = 0.0
                        self._last_urgent_interrupt_reason = None
                        break
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        await asyncio.sleep(min(1, remaining))
                continue  # 回到外层 while True 循环重试

            # === 多模态只发送一次机制 ===
            # 本次LLM调用已成功完成，请求中实际携带的多模态附件（user消息注入的
            # @file=/[附件] 与 read等工具结果附件）立即从history清除，防止同一
            # 附件在后续每轮迭代重复发送（视觉token通常无缓存折扣，重复发送
            # 成倍浪费token/费用）。
            # 仅当实际使用的provider具备vision能力时清除（chat_stream已把
            # provider_config更新为本次实际provider的配置）；若请求中provider
            # 切换为非vision导致附件被降级未发送，则保留附件待下一轮发送。
            # 历史被重写，重置增量检测基线（与compact后的处理一致）。
            if self._is_multimodal_provider():
                _removed = history.strip_sent_attachments()
                if _removed:
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} 已从history清除{_removed}个"
                        f"已发送的多模态附件（只发送一次机制）"
                    )
                    history_list = []  # 跳过增量异常检测
                    self._save_history(history)

            # === 思考过载检测：累积thinking字节数，超阈值且无有效编辑时强制关闭思考模式 ===
            # 注意：此检测必须在 should_skip_iteration 检查之前执行，
            # 否则被跳过的迭代中的thinking字节数不会被统计。
            # 仅 auto 模式生效（固定模式尊重用户显式配置的思考级别）
            overload_threshold = self.llm.config.thinking_overload_threshold
            if overload_threshold > 0 and not self._force_thinking_disabled:
                if self.llm.thinking_mode != "auto":
                    # 固定模式：跳过思考字节数累积（不做强制禁用干预）
                    self._thinking_overload_bytes = 0
                else:
                    if thinking:
                        self._thinking_overload_bytes += len(thinking.encode("utf-8"))
                    if self._thinking_overload_bytes >= overload_threshold:
                        self._force_thinking_disabled = True
                        _overload_kb = overload_threshold // 1024
                        _overload_msg = (
                            f"\n🧠⚡ [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                            f"事务#{task_id}连续思考超过{_overload_kb}K字节"
                            f"但未进行有效编辑工作，已自动关闭思考模式以节省资源。"
                            f"调用write/edit/line_edit进行有效工作后将恢复思考模式。\n"
                        )
                        logger.info(f"[ToolEngine] {_overload_msg.strip()}")
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=f"{ANSI_COLORS.get('bright_yellow')}{_overload_msg}{ANSI_COLORS.get('reset')}",
                            source="system",
                        )

            # 如果检测到中断信号（新消息/info/控制信号），跳过本次迭代
            # 直接进入下一轮迭代，下一轮会重新获取新消息/info并注入到历史中
            if should_skip_iteration:
                logger.info(f"⚡ [ToolEngine] 事务#{task_id}因中断信号跳过本次迭代，重新开始新一轮")

                # 🔧 事务#3617：工具参数复读熔断（事务#3612：purpose复读175KB/122秒
                # 未被检测）。参数流被丢弃（tool_calls尚未产生，垃圾不会执行/进history），
                # 已输出的thinking/content是有效内容：截掉末尾不完整行后保存，注入干预
                # 提醒后继续下一轮。不走下方"丢弃最后2行"分支——被复读的是参数而非
                # thinking/content，且该分支的提示文案（最后2行已丢弃）不符合实际。
                if tool_args_loop_detected:
                    intervention = self._prompts.tool_args_loop_intervention
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_red')}{intervention}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                    thinking_to_save = thinking
                    if thinking_to_save and not thinking_to_save.endswith("\n"):
                        last_nl = thinking_to_save.rfind("\n")
                        if last_nl >= 0:
                            thinking_to_save = thinking_to_save[: last_nl + 1]
                    if thinking_to_save:
                        _is_deepseek = "deepseek" in (self.llm.provider or "")
                        history.add_thinking(thinking_to_save, is_deepseek=_is_deepseek)
                        if content:
                            history.add_assistant(content)
                    elif content:
                        history.add_assistant(content)
                    history.add_user(intervention)
                    self._save_history(history)
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}工具参数复读已熔断"
                        f"(thinking保留{len(thinking_to_save)}字符, content保留{len(content)}字符)，"
                        f"注入提醒继续迭代"
                    )
                    self._iteration += 1
                    continue

                # 纯符号/重复词语无效输出：丢弃最后2行，保留其余有效内容到history，
                # 注入提醒后继续下一轮迭代，避免垃圾流污染上下文但保留已消耗token的有效部分
                if symbol_output_detected or repeated_word_detected:
                    # 确定干预提示文本
                    if repeated_word_detected:
                        intervention = self._prompts.repeated_word_intervention
                        _detected_type = "重复词语"
                    else:
                        intervention = self._prompts.symbol_output_intervention
                        _detected_type = "纯符号"

                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_red')}{intervention}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )

                    # 丢弃最后2行：从thinking和content中各移除最后2行
                    def _drop_last_lines(text: str, n_lines: int = 2) -> str:
                        """移除文本最后n_lines行"""
                        if not text:
                            return text
                        lines = text.split("\n")
                        if len(lines) <= n_lines:
                            # 总行数不足n_lines：全部丢弃（避免残留不完整内容）
                            return ""
                        return "\n".join(lines[:-n_lines])

                    thinking_trimmed = _drop_last_lines(thinking)
                    content_trimmed = _drop_last_lines(content)

                    # 保存保留的有效部分到history（避免浪费已消耗token）
                    _is_deepseek = "deepseek" in (self.llm.provider or "")
                    if thinking_trimmed:
                        history.add_thinking(thinking_trimmed, is_deepseek=_is_deepseek)
                    if content_trimmed:
                        history.add_assistant(content_trimmed)

                    # 注入干预提醒（作为user消息，有指令权威）
                    history.add_user(intervention)
                    self._save_history(history)
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}{_detected_type}无效输出已丢弃最后2行"
                        f"(thinking保留{len(thinking_trimmed)}字符, content保留{len(content_trimmed)}字符)，"
                        f"注入提醒继续迭代"
                    )
                    self._iteration += 1
                    continue

                # 保存已接收的thinking内容到history，避免浪费已消耗的token
                # 截断最后不完整的行（无\n结尾的流式残留）
                thinking_to_save = thinking
                if thinking_to_save and not thinking_to_save.endswith("\n"):
                    last_nl = thinking_to_save.rfind("\n")
                    if last_nl >= 0:
                        thinking_to_save = thinking_to_save[: last_nl + 1]
                    else:
                        # 单行不完整：保留整行（比丢弃好）
                        pass

                # 确定干预提示（思考退化循环 / content死循环 / 精神分裂思考 / 思考瓶颈）
                # 注意：必须作为 user 消息注入，作为 assistant 消息会被模型当成自己的话忽略
                intervention = None
                if degenerate_loop_detected:
                    intervention = self._prompts.degenerate_loop_intervention
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_red')}{intervention}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                elif content_loop_detected:
                    # content死循环：截断重复内容，只保留第一个唯一行
                    # content可能已经是上千行重复文本，全部保存会撑爆上下文
                    if "\n" in content:
                        first_line = content.split("\n")[0]
                        content = first_line  # 只保留第一行有效内容
                    intervention = self._prompts.content_dead_loop_intervention
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_red')}{intervention}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                elif wait_hit_count >= self.llm.config.overthinking_threshold:
                    intervention = self._prompts.overthinking_warning
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_yellow')}{intervention}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                elif thinking_duplicate_count >= self.llm.config.thinking_dead_loop_threshold:
                    intervention = self._prompts.thinking_dead_loop_intervention

                if thinking_to_save:
                    _is_deepseek = "deepseek" in (self.llm.provider or "")
                    history.add_thinking(thinking_to_save, is_deepseek=_is_deepseek)
                    if content:
                        history.add_assistant(content)
                    self._save_history(history)
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}中断时保存了已接收的thinking内容({len(thinking_to_save)}字符)到history"
                    )
                elif content:
                    # 无thinking但有content（如content死循环场景）：保存截断后的content
                    history.add_assistant(content)
                    self._save_history(history)
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}中断时保存了content({len(content)}字符)到history"
                    )
                # 干预提示作为 user 消息注入（user 消息有指令权威，assistant 消息会被忽略）
                if intervention:
                    history.add_user(intervention)
                # 对于不支持thinking持久化的模型（如GLM），提醒模型按行号回顾输出文件中的思考内容
                if thinking_to_save and not getattr(self.llm, "provider_config", {}).get(
                    "thinking_persistence", True
                ):
                    self._remind_thinking_in_output(history)
                continue
            # 🔧 事务#2114：思考后无正式内容——注入user提醒（思考成果不会保留在
            # 后续上下文中）。必须注入在 add_assistant **之前**：本轮空 assistant
            # 随后会被空响应处理按 messages[-1]=="assistant" 移除，若提醒在其后
            # 会阻止该移除（连续空响应时空assistant+提醒对不断累积）；
            # 前置注入后空assistant被正常pop，提醒保留为history尾部
            self._remind_thinking_only(history, thinking, content, tool_calls)

            # 🔧 事务#3098：文本形态工具调用（provider 未解析，客户端从 content/thinking
            # 恢复，id 前缀 xml_）被采纳后，把原始 XML/JSON 块从 content/thinking 中剥离——
            # 否则下一轮上下文里"既有 XML 文本又有 tool_calls"，模型容易重复调用
            # （write/bash 等有副作用的工具尤其危险）。
            if tool_calls and any(
                str(getattr(tc, "id", "")).startswith("xml_") for tc in tool_calls
            ):
                _raw_len = (len(content or ""), len(thinking or ""))
                content = strip_text_tool_calls(content or "")
                thinking = strip_text_tool_calls(thinking or "")
                if _raw_len != (len(content), len(thinking)):
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} 已从content/thinking剥离文本形态"
                        f"工具调用原文（content {_raw_len[0]}→{len(content)}字符，"
                        f"thinking {_raw_len[1]}→{len(thinking)}字符）"
                    )

            # 6. 更新历史：添加助手消息
            # 当有 tool_calls 时，将 reasoning_content 合并到同一个 assistant 消息中
            # 避免产生两条连续 assistant 消息（DeepSeek 不支持）
            _is_deepseek = "deepseek" in (self.llm.provider or "")
            if thinking and tool_calls:
                # 合并模式：一条消息同时包含 reasoning_content + tool_calls
                # 不调用 add_thinking（避免产生两条连续 assistant 消息）
                history.add_thinking("", is_deepseek=_is_deepseek)
                history_list = []
                history.add_assistant(content, tool_calls, _reasoning=thinking)
            else:
                # 分离模式：thinking 和 assistant 分开存储
                history.add_thinking(thinking, is_deepseek=_is_deepseek)
                history_list = []
                history.add_assistant(content, tool_calls)

            self._save_history(history)
            # 🔧 事务#2289：断流保留响应且无tool_calls——向模型注入补发提示。
            # 流在工具调用传输前中断（#2235保留路径），模型的工具调用意图未送达
            # （content末尾常见"……更新："式前导文本），下一轮模型见不到工具结果
            # 会重新长篇思考再输出前导文本。明确告知直接补发，减少token浪费
            if stream_interrupted_kept and not tool_calls:
                _resend_hint = self._prompts.stream_interrupted_resend_hint
                history.add_user(_resend_hint)
                self._save_history(history)
                logger.info(
                    f"⚡ [ToolEngine] 事务#{task_id} 断流保留响应无tool_calls，"
                    f"已注入补发提示（连续第{self._stream_kept_rounds}轮保留）"
                )
                get_output_manager().write_output(
                    task_id=task_id,
                    content=(
                        f"{ANSI_COLORS.get('bright_yellow')}"
                        f"⚠️ 断流保留的响应无工具调用，已提示模型直接补发"
                        f"（连续第{self._stream_kept_rounds}轮保留，"
                        f"达到{_STREAM_KEPT_BREAKER_THRESHOLD}轮将限频等待）"
                        f"{ANSI_COLORS.get('reset')}\n"
                    ),
                    source="system",
                )
            # 7. 先发送所有工具调用事件（让用户看到并行调用的工具）
            keep_list = []
            for tc in tool_calls:
                # === 钩子系统 v3.0: Before 工具调用 (tools: before) ===
                skip = False
                if hook_manager:
                    from peng.hooks.types import ToolMetadata

                    tool_name = (
                        tc.name
                        if hasattr(tc, "name")
                        else tc.get("function", {}).get("name", "unknown")
                    )
                    tool_args = (
                        tc.arguments
                        if hasattr(tc, "arguments")
                        else json.loads(tc.get("function", {}).get("arguments", "{}"))
                    )

                    tool_metadata = ToolMetadata(name=tool_name, args=tool_args)

                    metadata = {
                        "history": history,
                        "tool": tool_metadata,
                        "task": self._task,
                    }

                    results = await hook_manager.execute_before_hooks(
                        message_id=message_id,
                        task_id=task_id,
                        category="tools",
                        name=tool_name,
                        metadata=metadata,
                    )

                    # 钩子可能修改了 history，tool name 和 args
                    history = metadata["history"]
                    final_tool_name = metadata["tool"].name
                    final_tool_args = metadata["tool"].args
                    for action, reason in results:
                        if action == "block":
                            # 阻止工具调用，reason 不为空则加入 history
                            if reason:
                                history.add_user(self._prompts.tool_call_blocked_prefix + reason)
                            logger.debug(
                                f"[ToolEngine] 钩子阻止工具调用: {tool_name}, 原因: {reason}"
                            )
                            # 跳过这个工具调用
                            skip = True

                    # 更新工具调用（如果钩子修改了）
                    if final_tool_name != tool_name or final_tool_args != tool_args:
                        if hasattr(tc, "name"):
                            tc.name = final_tool_name
                            tc.arguments = final_tool_args
                        else:
                            tc["function"]["name"] = final_tool_name
                            tc["function"]["arguments"] = json.dumps(final_tool_args)
                if not skip:
                    keep_list.append(tc)
                    yield ToolCallEvent(call=tc)
            # 去除被hooks阻止的工具
            tool_calls = keep_list

            # === 工具调用参数为空检测（🔧 事务#3280 重构） ===
            # 当模型因上下文过长/截断等原因未能正确生成工具参数时，arguments 为 {} 或 None，
            # 此时执行工具必然失败（缺少必填参数），浪费一轮迭代。
            # 🔧 事务#3280 合法性收紧：仅当"参数为空 **且至少一个被调工具存在必填参数**"
            # 才视为无效响应。required=[] 的工具（如 window：query 可选、不传=列出全部
            # 窗口）空参数是**合法**调用，必须放行正常执行——#3279 实测把合法空参数
            # 调用一律驳回（pop抹除assistant+与schema矛盾的泛泛提示），模型无从自纠、
            # 按原意图再调 window{}，且该重试路径绕过所有死循环检测，无限烧钱。
            if tool_calls:
                _all_empty_args = True
                for tc in tool_calls:
                    _args = (
                        tc.arguments
                        if hasattr(tc, "arguments")
                        else (
                            json.loads(tc.get("function", {}).get("arguments", "{}"))
                            if isinstance(tc.get("function", {}).get("arguments"), str)
                            else tc.get("function", {}).get("arguments") or {}
                        )
                    )
                    if isinstance(_args, dict) and len(_args) > 0:
                        _all_empty_args = False
                        break
                # 🔧 事务#3280：空参数合法性判定——收集空参数调用中存在必填
                # 参数的工具（语义锁死在 _empty_args_required_map，单测覆盖）
                _empty_required: dict[str, list[str]] = {}
                if _all_empty_args:
                    _empty_required = self._empty_args_required_map(tool_calls)
                    if not _empty_required:
                        # 所有被调工具均无必填参数：空参数是合法调用
                        # （如 window{} 列出全部窗口），放行正常执行
                        _all_empty_args = False
                if not _all_empty_args:
                    # 模型生成了有效参数（或合法空参数）：重置连续空参数重试计数
                    self._empty_args_rounds = 0
                elif self._empty_args_rounds >= _EMPTY_ARGS_RETRY_MAX:
                    # 🔧 事务#3280熔断：连续 pop+hint 重试达上限后参数仍为空。
                    # pop+hint 重试路径在工具执行前 continue，完全绕过
                    # _check_cross_iteration_loop（工具执行后才调用），流内容检测
                    # 也不命中（thinking是正常思考），max_iterations默认65536兜不住
                    # （#3279 实测5~6秒/轮无限烧钱）。放弃"抹除+泛泛提示"，放行
                    # 执行：保留 assistant 消息（模型能看到自己的调用），由工具
                    # 自身的参数校验报错作为**确切报错**返回大模型（错误反馈闭环，
                    # #2119 哲学），走正常迭代让跨迭代死循环检测自然接管。
                    logger.warning(
                        f"⚡ [ToolEngine] 事务#{task_id} 连续{self._empty_args_rounds}轮"
                        f"工具调用参数为空，熔断重试：放行执行，由工具参数校验报错反馈大模型"
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=(
                            f"{ANSI_COLORS.get('bright_yellow')}⚠️ 工具调用参数连续"
                            f"{self._empty_args_rounds}轮为空，熔断重试：保留调用，"
                            f"由工具校验报错反馈{ANSI_COLORS.get('reset')}\n"
                        ),
                        source="system",
                    )
                else:
                    self._empty_args_rounds += 1
                    # 移除刚添加的无效 assistant 消息（含空参数 tool_calls）
                    _msgs = getattr(history, "_messages", [])
                    if _msgs and _msgs[-1].get("role") == "assistant":
                        _msgs.pop()
                    # 🔧 事务#3280：注入**确切报错**（工具名+必填字段清单），替代与
                    # 工具 schema 矛盾的泛泛提示（原"确保包含所有必填字段的有效值"
                    # ——模型查 schema 发现无必填字段时无从自纠，只会按原意图重复
                    # 调用，#3279 死循环根因之一）
                    _empty_tools_desc = "；".join(
                        f"{_n}（必填字段：{'、'.join(_f)}）" for _n, _f in _empty_required.items()
                    )
                    _empty_args_hint = self._prompts.empty_tool_args_hint.format(
                        tools_desc=_empty_tools_desc
                    )
                    history.add_user(_empty_args_hint)
                    self._save_history(history)
                    logger.warning(
                        f"⚡ [ToolEngine] 事务#{task_id} 检测到所有工具调用参数为空"
                        f"({len(tool_calls)}个tool_call，必填工具：{list(_empty_required)}，"
                        f"第{self._empty_args_rounds}/{_EMPTY_ARGS_RETRY_MAX}轮重试)，跳过执行并重试。"
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_yellow')}⚠️ 工具调用参数为空，重试中...{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                    self._iteration += 1
                    continue

            # 8. 并行执行工具（执行前已创建快照）
            # 获取事务的 nest_name 和 workdir（用于远程备份）
            task_nest = self._task.get("nest") if self._task else None
            task_workdir = self._task.get("workdir") if self._task else None
            if not task_workdir:
                task_workdir = str(get_working_directory())

            # 创建工具调用前的备份快照（同步方法，通过 asyncio.to_thread 避免阻塞事件循环）
            # 工具执行前捕获当前 checklist（回滚时需要恢复到此版本，不能在工具执行后读取）
            pre_tool_checklist = ""
            try:
                from peng.task.manager import TaskManager as _TM_pre

                _tm_pre = _TM_pre()
                _task_pre = _tm_pre.db.get_task(task_id)
                pre_tool_checklist = _task_pre.get("checklist", "") or "" if _task_pre else ""
            except Exception:
                pass

            # 🔧 事务#2064：工具批次（备份快照+并行执行）全程紧急监控。
            # 真空期事故实锤：#2081在E:/aigc/Strata大仓库快照耗时156秒
            # （tool_call事件01:05:10 → bash监控01:07:46才启动），期间用户
            # 感叹号info无任何机制响应——bash内嵌监控在execute内才创建，
            # 管不到快照段。本监控与整个工具批次并行，检测到紧急中断/
            # 控制信号立刻cancel工具批次（to_thread的git快照线程自然跑完
            # 不受影响；工具内同步写段原子不受cancel劈裂），跳到迭代边界
            # 消费处理。
            # 🔧 事务#2087：快照总预算——远程大仓库快照链（git批量快照+外部
            # 文件备份串行堆叠）可达分钟级（#2081实锤152秒：tool_call 02:02:19
            # → bash监控02:05:11才启动），bash 的 timeout 从 execute() 才开始
            # 计时，被快照静默绕过。超预算跳过快照直接执行工具（0=禁用预算）
            from peng.config.loader import get_snapshot_budget_seconds

            _snap_budget = get_snapshot_budget_seconds()
            # 快照提示共享状态（watchdog 写"进行中"，batch 写"已完成"）：
            # 🔧 事务#2088四续：出现"进行中"必须有对应"已完成"收尾，且带
            # 耗时数字让用户能判断慢在哪（快照本身 vs 网络波动）
            _snap_flags: dict = {"notified": False, "t0": time.monotonic()}
            _snap_needed = any(
                ToolBackupManager.should_backup(
                    tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", "")
                )
                for tc in tool_calls
            )

            async def _run_tool_batch() -> tuple[list, list]:
                """快照+并行执行工具（返回 rollback_metas, tool_exec_results）

                🔧 事务#2087：快照段受 _snap_budget 总预算约束——超时放弃等待
                剩余快照（to_thread 的 git 线程后台自然完成，至多多一个无害
                备份点），未快照的工具 rollback meta 置 None（无回滚链接，
                降级安全：回滚可用本轮迭代开始快照）。
                """
                rollback_metas_inner: list[dict | None] = []

                # 🔧 事务#3903：迭代快照与本轮 LLM 生成并行，必须在首个工具执行
                # 前 join（工具会修改 workdir，否则快照可能混入本轮修改）。
                # 通常 LLM 生成数秒后快照早已完成（瞬时）；等待计入 _snap_elapsed。
                _iter_snap_t0 = time.monotonic()
                await self._join_iteration_backup(task_id)
                _iter_snap_wait = time.monotonic() - _iter_snap_t0
                if _iter_snap_wait > 1.0:
                    logger.info(
                        f"迭代快照join等待{_iter_snap_wait:.1f}s(task#{task_id})："
                        f"LLM 生成快于快照，已被串行化"
                    )

                async def _snapshots() -> None:
                    for tc in tool_calls:
                        tool_name_sn = (
                            tc.name
                            if hasattr(tc, "name")
                            else tc.get("function", {}).get("name", "")
                        )
                        tool_args_sn = (
                            tc.arguments
                            if hasattr(tc, "arguments")
                            else json.loads(tc.get("function", {}).get("arguments", "{}"))
                        )
                        if ToolBackupManager.should_backup(tool_name_sn):
                            try:
                                meta = await asyncio.to_thread(
                                    ToolBackupManager.create_snapshot,
                                    task_id=task_id,
                                    tool_name=tool_name_sn,
                                    tool_args=tool_args_sn,
                                    workdir=task_workdir,
                                    nest_name=task_nest,
                                )
                                rollback_metas_inner.append(meta)
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                logger.debug(f"创建快照失败({tool_name_sn}): {e}")
                                rollback_metas_inner.append(None)
                        else:
                            rollback_metas_inner.append(None)

                if _snap_budget > 0:
                    try:
                        await asyncio.wait_for(_snapshots(), timeout=_snap_budget)
                    except asyncio.TimeoutError:
                        _snap_flags["timeout"] = True
                        _skipped = len(tool_calls) - len(rollback_metas_inner)
                        rollback_metas_inner.extend([None] * _skipped)
                        _warn = (
                            f"⚠️ 备份快照超过 {_snap_budget}s 预算已跳过"
                            f"（{_skipped} 个工具无快照），直接执行工具。"
                            f"回滚请使用本轮迭代开始快照。\n"
                        )
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=f"{ANSI_COLORS.get('bright_yellow')}{_warn}{ANSI_COLORS.get('reset')}",
                            source="system",
                        )
                        logger.warning(
                            f"⚡ [ToolEngine] 事务#{task_id}快照超预算{_snap_budget}s，跳过剩余快照"
                        )
                else:
                    await _snapshots()

                # 🔧 事务#2088六续：快照段结束。竞态修复——watchdog 1s 节流
                # 可能在快照完成后才写"进行中"（#2104 快照10.x秒完成，
                # batch 检查时 notified=False 不写"已完成"，watchdog 11s 才
                # 写"进行中"→ 永远没有收尾）。此处快照结束时自主判断：
                # 已通知过 或 距批次开始>10s（watchdog 可能晚写）都算慢快照
                _snap_flags["snap_done"] = True
                _snap_elapsed = time.monotonic() - _snap_flags["t0"]
                if not _snap_flags.get("timeout") and (
                    _snap_flags["notified"] or _snap_elapsed > 10
                ):
                    _snap_flags["notified"] = True  # 阻止 watchdog 迟到补写"进行中"
                    _n_snaps = sum(1 for m in rollback_metas_inner if m)
                    _snap_done_msg = (
                        f"✅ 备份快照已完成"
                        f"（耗时 {_snap_elapsed:.1f}s，"
                        f"{_n_snaps}/{len(tool_calls)} 个快照），开始执行工具...\n"
                    )
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_green')}{_snap_done_msg}{ANSI_COLORS.get('reset')}",
                        source="system",
                    )

                results = await self._execute_tools_parallel(tool_calls)
                return rollback_metas_inner, results

            async def _urgent_watchdog() -> str | None:
                """工具批次期间的紧急中断看门狗（1秒节流，与思考流检测同源）

                🔧 事务#2087：兼任批次心跳保活（30s节流）+慢快照一次性提示——
                快照/工具执行期间 executor 无 chunk 流（_execute_llm 只在收到
                chunk 时更新心跳），长快照静默期心跳停摆有超时误杀风险；同时
                >10s 的快照向输出写提示，消除"工具已调用却毫无动静"的困惑。
                """
                _batch_start = _snap_flags["t0"]
                _last_hb = _batch_start
                while True:
                    await asyncio.sleep(1)
                    _now = time.monotonic()
                    # 心跳保活：覆盖快照+工具执行全程静默期
                    if _now - _last_hb >= 30:
                        try:
                            self.task_manager.update_heartbeat(task_id)
                        except Exception:
                            pass
                        _last_hb = _now
                    # 慢快照提示（一次性，>10s 且本批次确有快照需求；
                    # 快照段已结束时不再写"进行中"——收尾"已完成"由
                    # _run_tool_batch 在快照结束时自主判断写入（竞态修复））
                    if (
                        not _snap_flags["notified"]
                        and not _snap_flags.get("snap_done")
                        and _snap_needed
                        and _now - _batch_start > 10
                    ):
                        _snap_flags["notified"] = True
                        _slow_msg = (
                            f"⏳ 备份快照进行中（已 {int(_now - _batch_start)}s），"
                            f"快照完成后工具才会执行...\n"
                        )
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=f"{ANSI_COLORS.get('bright_yellow')}{_slow_msg}{ANSI_COLORS.get('reset')}",
                            source="system",
                        )
                    if self._has_pending_interrupts():
                        return "CONTROL"
                    reason = self._has_urgent_interrupts()
                    if reason:
                        return reason

            _batch_task = asyncio.ensure_future(_run_tool_batch())
            _watchdog_task = asyncio.ensure_future(_urgent_watchdog())
            _wd_done, _wd_pending = await asyncio.wait(
                [_batch_task, _watchdog_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            _wd_reason = None
            if _watchdog_task in _wd_done:
                try:
                    _wd_reason = _watchdog_task.result()
                except (asyncio.CancelledError, Exception):
                    pass
            if _wd_reason is not None:
                # 紧急中断/控制信号：cancel工具批次，注入提示，跳迭代消费
                for _t in (_batch_task, _watchdog_task):
                    _t.cancel()
                for _t in (_batch_task, _watchdog_task):
                    try:
                        await _t
                    except (asyncio.CancelledError, Exception):
                        pass
                if _wd_reason == "CONTROL":
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}工具批次期间检测到控制信号，"
                        f"终止快照/工具执行跳迭代处理"
                    )
                    _wd_msg = self._prompts.tool_watchdog_signal
                else:
                    logger.info(
                        f"⚡ [ToolEngine] 事务#{task_id}工具批次期间检测到紧急中断，"
                        f"终止快照/工具执行立刻处理：{_wd_reason}"
                    )
                    _wd_msg = self._prompts.tool_urgent_interrupt.format(
                        reason=_wd_reason
                    )
                get_output_manager().write_output(
                    task_id=task_id,
                    content=f"{ANSI_COLORS.get('bright_yellow')}{_wd_msg}{ANSI_COLORS.get('reset')}\n",
                    source="system",
                )
                history.add_user(_wd_msg)
                self._save_history(history)
                self._iteration += 1
                continue
            # 正常路径：看门狗cancel，取批次结果
            _watchdog_task.cancel()
            try:
                await _watchdog_task
            except (asyncio.CancelledError, Exception):
                pass
            try:
                rollback_metas, tool_exec_results = _batch_task.result()
            except (asyncio.CancelledError, Exception) as _batch_err:
                # 批次异常（非看门狗触发）：维持原异常语义
                raise _batch_err

            # === 🔧 事务#2064：工具调用死循环检测（保守：连续15轮完全同签名） ===
            # 实测#2077事故：模型对同一4行脚本连写31版（r17_go30.py→r17_go31.py…），
            # 每轮文件名递增参数不同但模式完全相同，打断4次仍继续——思考流/
            # content死循环检测管不到工具调用层。签名规范化：路径中数字序列
            # 归一（r17_go30→r17_go<N>）。⚠️阈值必须保守（15轮）：正常批量
            # 文件处理/等待外部结果的轮询也会产生同签名，只在极端重复时
            # 注入【提示性】干预（不跳迭代不打断，由模型自行判断）。
            def _tool_sig(tc_item) -> str:
                """工具调用签名：名称+参数规范化JSON（数字序列→#N，截断300字符）"""
                _name = (
                    tc_item.name
                    if hasattr(tc_item, "name")
                    else tc_item.get("function", {}).get("name", "")
                )
                _args = (
                    tc_item.arguments
                    if hasattr(tc_item, "arguments")
                    else tc_item.get("function", {}).get("arguments", "{}")
                )
                _sig = (
                    f"{_name}:{json.dumps(_args, ensure_ascii=False, default=str, sort_keys=True)}"
                )
                return re.sub(r"\d+", "#N", _sig)[:300]

            _batch_sig = "|".join(sorted(_tool_sig(_tc) for _tc in tool_calls))[:600]
            _loop_count = 0
            if self._tool_batch_sigs and self._tool_batch_sigs[-1] == _batch_sig:
                self._tool_batch_sig_repeat += 1
                _loop_count = self._tool_batch_sig_repeat
            else:
                self._tool_batch_sig_repeat = 0
            self._tool_batch_sigs.append(_batch_sig)
            if len(self._tool_batch_sigs) > 16:
                self._tool_batch_sigs = self._tool_batch_sigs[-16:]
            if _loop_count >= 14:
                self._tool_batch_sig_repeat = 0  # 提示后重置，避免每轮重复注入
                _tl_intervention = self._prompts.tool_loop_intervention.format(
                    loop_count=_loop_count + 1
                )
                logger.warning(
                    f"⚡ [ToolEngine] 事务#{task_id}工具调用高度重复"
                    f"(连续{_loop_count + 1}轮同签名)，注入提示"
                )
                get_output_manager().write_output(
                    task_id=task_id,
                    content=f"{ANSI_COLORS.get('bright_yellow')}{_tl_intervention}{ANSI_COLORS.get('reset')}\n",
                    source="system",
                )
                # 事务#3875：同签名复读往往伴随退化思考回传 priming（#3874 12:27:10 即触发本检测，
                # 3 次提示均无效），先清空回传的思考再注入提示
                self._break_reasoning_priming(
                    task_id, history, f"连续{_loop_count + 1}轮同签名工具调用"
                )
                history.add_user(_tl_intervention)
                self._save_history(history)

            # === 思考过载检测：有效编辑工具调用后重置计数器并恢复思考模式 ===
            _EDIT_TOOLS = frozenset({"write", "edit", "line_edit"})
            if any(
                (tc.name if hasattr(tc, "name") else tc.get("function", {}).get("name", ""))
                in _EDIT_TOOLS
                for tc in tool_calls
            ):
                if self._thinking_overload_bytes > 0 or self._force_thinking_disabled:
                    self._thinking_overload_bytes = 0
                    if self._force_thinking_disabled:
                        self._force_thinking_disabled = False
                        _restore_msg = (
                            f"\n🧠✅ [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
                            f"事务#{task_id}检测到有效编辑工作(write/edit/line_edit)，"
                            f"已恢复思考模式。\n"
                        )
                        logger.info(f"[ToolEngine] {_restore_msg.strip()}")
                        get_output_manager().write_output(
                            task_id=task_id,
                            content=f"{ANSI_COLORS.get('bright_green')}{_restore_msg}{ANSI_COLORS.get('reset')}",
                            source="system",
                        )

            # 工具执行后检查变更：无变化的工具不生成回退链接
            for idx, meta in enumerate(rollback_metas):
                if meta is None:
                    continue
                try:
                    rollback_metas[idx] = await asyncio.to_thread(
                        ToolBackupManager.check_post_tool_changes,
                        meta,
                        task_workdir,
                        task_nest,
                    )
                except Exception as e:
                    logger.debug(f"检查工具变更失败(idx={idx}): {e}")

                # 有变更时备份 history context 和 checklist（独立的本地操作，与文件备份无关）
                # 注意：checklist 必须使用工具执行前捕获的 pre_tool_checklist，
                # 不能从 DB 重新读取（因为同批次的 checklist 工具可能已更新 DB）
                if rollback_metas[idx] is not None:
                    try:
                        from peng.service.tool_backup import HistoryBackupManager

                        history_context = json.dumps(
                            history.to_context(
                                thinking_type=self.llm.thinking_type,
                                preserve_thinking=self._provider_preserve_thinking(),
                            ),
                            ensure_ascii=False,
                        )

                        history_commit = await asyncio.to_thread(
                            HistoryBackupManager.backup,
                            task_id,
                            history_context,
                            f"{rollback_metas[idx].get('tool_name', 'unknown')} @ {rollback_metas[idx].get('timestamp', '')}",
                            pre_tool_checklist,
                        )
                        if history_commit:
                            rollback_metas[idx]["history_commit"] = history_commit
                    except Exception as e:
                        logger.debug(f"History备份失败(idx={idx}): {e}")

            hook_block = False

            hook_block = False
            # 9. 处理工具结果并更新历史
            for idx, (tc, result) in enumerate(zip(tool_calls, tool_exec_results, strict=True)):
                # 提取工具名称和参数
                tool_name = (
                    tc.name
                    if hasattr(tc, "name")
                    else tc.get("function", {}).get("name", "unknown")
                )

                # 处理 DualOutput（分离 display 和 summary）
                display_content = None
                summary_content = result
                result_attachments = None
                if isinstance(result, DualOutput):
                    display_content = result.display
                    summary_content = result.summary
                    result_attachments = result.attachments

                # 获取对应的回退元数据
                rollback_meta = rollback_metas[idx] if idx < len(rollback_metas) else None

                yield ToolResultEvent(
                    call=tc,
                    result=summary_content,
                    display=display_content if display_content else summary_content,
                    injections=[],  # 注入现在在 LLM 调用前完成
                    rollback_meta=rollback_meta,
                )

                # 更新历史：添加工具结果
                # 多模态附件（read工具返回的图片/PDF等）：当前provider支持vision
                # 或存在可用的vision provider时，将附件作为 content part 列表注入
                # history（防止模型只看到"图片 读取成功"摘要而凭空编造图片内容）；
                # 后续chat_stream检测到请求携带附件part会自动切换到vision provider
                # 发送（发送成功后strip_sent_attachments清除，只发送一次）。
                # 完全没有vision provider时附件丢弃（保留纯文本摘要，避免history
                # 堆积大体积base64）
                tool_call_id = tc.id if hasattr(tc, "id") else str(id(tc))
                history_content: str | list = summary_content
                if result_attachments and (
                    self._is_multimodal_provider() or self._has_vision_provider_available()
                ):
                    # 🔧 事务#3152：只有**位图**图片才能作为 vision 附件（SVG 等
                    # 矢量/文本格式会被 provider 400 拒绝："image is not a
                    # supported PNG, JPEG, WebP, GIF or BMP file"）
                    from peng.common.media import is_raster_image_mime

                    parts: list[dict] = [{"type": "text", "text": str(summary_content)}]
                    for att in result_attachments:
                        if isinstance(att, dict) and att.get("url"):
                            att_type = att.get("type", "file")
                            mime = att.get("mime", "")
                            if mime.startswith("image/") and is_raster_image_mime(mime):
                                parts.append(
                                    {"type": "image_url", "image_url": {"url": att["url"]}}
                                )
                            elif mime.startswith("image/"):
                                logger.debug(f"[ToolEngine] 跳过多模态附件: 非位图格式 mime={mime}")
                            elif mime.startswith("video/"):
                                parts.append(
                                    {"type": "video_url", "video_url": {"url": att["url"]}}
                                )
                            elif mime.startswith("audio/"):
                                b64 = att["url"].split("base64,", 1)[-1]
                                fmt = (
                                    att["url"].split("data:audio/", 1)[-1].split(";", 1)[0]
                                    if "data:audio/" in att["url"]
                                    else "mp3"
                                )
                                parts.append(
                                    {
                                        "type": "input_audio",
                                        "input_audio": {"data": b64, "format": fmt},
                                    }
                                )
                            elif mime == "application/pdf":
                                parts.append({"type": "file", "file": {"url": att["url"]}})
                            else:
                                logger.debug(
                                    f"[ToolEngine] 跳过未知类型附件: type={att_type}, mime={mime}"
                                )
                    if len(parts) > 1:
                        history_content = parts
                        logger.info(
                            f"[ToolEngine] 工具 {tool_name} 结果含 {len(parts) - 1} 个多模态附件，已注入LLM上下文"
                        )
                # 🔧 事务#2114：超长工具结果（超过provider级compact_hint_threshold，
                # 默认1024字节）末尾追加带唯一4位数字id的compact清理提示，
                # 模型确认结果毫无用处时可用compact工具清理以节省上下文空间
                if "checklist" not in tool_name:
                    history_content = self._append_compact_hint(history_content)
                history.add_tool_result(tool_call_id, tool_name, history_content)

                tool_args = (
                    tc.arguments
                    if hasattr(tc, "arguments")
                    else json.loads(tc.get("function", {}).get("arguments", "{}"))
                )

                # === 钩子系统 v3.0: After 工具调用 (tools: after) ===
                if hook_manager:
                    from peng.hooks.types import ToolMetadata

                    tool_metadata = ToolMetadata(name=tool_name, args=tool_args, result=result)
                    metadata = {
                        "history": history,
                        "tool": tool_metadata,
                        "task": self._task,
                    }
                    results = await hook_manager.execute_after_hooks(
                        message_id=message_id,
                        task_id=task_id,
                        category="tools",
                        name=tool_name,
                        metadata=metadata,
                    )
                    history = metadata["history"]
                    for action, reason in results:
                        if action == "block":
                            msg_content = self._prompts.tool_hook_blocked.format(
                                tool_name=tool_name, reason=reason
                            )
                            logger.debug(msg_content)
                            history.add_user(msg_content)
                            hook_block = True
            # 对于不支持thinking持久化的模型（如GLM），提醒模型按行号回顾输出文件中的思考内容
            # 注意：必须在所有 tool 结果添加到 history 之后执行，否则 add_user 会插入到
            # assistant(tool_calls) 和 tool 结果之间，破坏 API 对话格式
            if thinking and not getattr(self.llm, "provider_config", {}).get(
                "thinking_persistence", True
            ):
                self._remind_thinking_in_output(history)
            # 跨迭代死循环检测：比较本轮与最近几轮的工具调用签名+返回结果指纹
            # 🔧 修复BUG：使用 tool_exec_results（工具执行结果），而非 results（可能被hook覆盖）
            self._check_cross_iteration_loop(
                tool_calls, content, thinking, history, task_id, tool_results=tool_exec_results
            )
            # 🔧 事务#3947：同一文件反复短读取检测（每轮参数不同的逐段爬读不会
            # 命中跨迭代死循环，但对同一大文件几十次短读取同样是低效循环）
            self._check_repeated_short_reads(tool_calls, history, task_id)
            self._iteration += 1
            # LLM发出了工具调用，说明在正常工作，重置连续block计数器
            if tool_calls:
                self._consecutive_blocks = 0
                # 🔧 事务#4482（refine1 §2.4-1）：模型发起工具调用=在执行，重置宣布续跑计数
                self._announced_continues = 0
                # 每 N 轮有tool_call的迭代注入PUA（防止长对话中模型"忘记"自身能力定位）
                self._tool_call_iter_count += 1
                pua_threshold = max(3, load_config().llm.pua_threshold)
                if (
                    self._tool_call_iter_count > 1
                    and self._tool_call_iter_count % pua_threshold == 0
                ):
                    history.add_user(self._prompts.pua_text)
                # 🔧 事务#4482（refine1 §3.2-2）：迭代预算自知——替代原 0.8× 一次性警告。
                # 每 10 轮注入 budget_note（{iteration}/{max_iterations}/{remaining}）；
                # 达 0.8×max 后升级为每 3 轮一次的收尾催促（iteration_budget_critical）。
                # 原 iteration_limit_warning 键保留兼容（dataclass/peng.json 未删），但不再使用。
                # 🔧 事务#4488 审查修正：置于 `if tool_calls:` 守卫内——模型给出最终回答
                # （无 tool_calls）的那一轮不再追加预算提示，避免最终回答后多余噪音持久化到
                # task.context（与 PUA 注入同守卫）。
                _remaining = max(0, self.max_iterations - self._iteration)
                if self._iteration >= self.max_iterations * 0.8:
                    if self._iteration % 3 == 0:
                        if history:
                            history.add_user(
                                self._prompts.iteration_budget_critical.format(
                                    iteration=self._iteration,
                                    max_iterations=self.max_iterations,
                                    remaining=_remaining,
                                )
                            )
                elif self._iteration % 10 == 0:
                    if history:
                        history.add_user(
                            self._prompts.iteration_budget_note.format(
                                iteration=self._iteration,
                                max_iterations=self.max_iterations,
                                remaining=_remaining,
                            )
                        )

            has_completion_signal = False
            # 5. 检查完成信号（即使有工具调用也检查）
            for signal in _COMPLETION_SIGNALS:
                if signal in content:
                    logger.debug(f"[ToolEngine] 检测到完成信号: {signal}")
                    has_completion_signal = True
                    break

            # 🔧 事务#4482（refine1 §3.2-2）：达上限走 pause 而非 kill——给模型一个宽限迭代
            # 落地 checklist/report（保证可恢复），第二次到达上限时插入 pause 控制并结束。
            exhausted = False
            if self._iteration >= self.max_iterations:
                if not getattr(self, "_exhaustion_grace", False):
                    # 第一次：注入收尾提示，给一个宽限迭代让模型落地 checklist/report
                    msg = self._prompts.iteration_exhausted.format(
                        max_iterations=self.max_iterations
                    )
                    logger.warning(msg)
                    if history:
                        history.add_user(msg)
                    self._exhaustion_grace = True
                    # 不设 exhausted，继续下一轮迭代（模型可执行 checklist/report）
                else:
                    # 第二次：插入 pause 控制（可恢复），结束循环。
                    # 🔧 事务#4488 审查修正：不再重复注入 iteration_exhausted——宽限轮已
                    # 给过同一文案，连续两轮重复只会污染 history；pause 本身即明确信号。
                    logger.warning(
                        f"[ToolEngine] 事务#{task_id} 迭代耗尽宽限后仍未收尾，插入 pause 控制"
                    )
                    try:
                        self.task_manager.db.insert_task_control(task_id, "pause")
                    except Exception as _ins_err:
                        logger.error(f"[ToolEngine] 迭代耗尽插入pause控制失败: {_ins_err}")
                    exit_control = "pause"
                    exhausted = True

            should_complete = (
                exhausted or has_completion_signal or hook_block or not tool_calls or should_quit
            )

            # 🔧 事务#4482（refine1 §2.4-1）：宣布下一步检测——finish 为无 tool_call 的最终文本时，
            # 若模型"宣布要做某事却未发起工具调用"（我这就/let me/冒号结尾…），注入 nudge 续跑。
            # 连续命中上限 MAX_ANNOUNCED_CONTINUES（可配置）防无限；用户发过新回复/控制信号时不续
            # （避免与 steering 冲突）。
            if (
                should_complete
                and not exhausted
                and not has_completion_signal
                and not hook_block
                and not should_quit
                and not tool_calls
                and content.strip()
            ):
                from peng.llm.announced_next_step import (
                    MAX_ANNOUNCED_CONTINUES,
                    _announced_next_step,
                )

                _max_ann = getattr(load_config().llm, "max_announced_continues", None)
                _max_ann = int(_max_ann) if _max_ann else MAX_ANNOUNCED_CONTINUES
                # 控制信号待处理时不续（pause/cancel 等 steering 优先）
                _no_steering = not self._has_pending_interrupts()
                if (
                    _no_steering
                    and _announced_next_step(content)
                    and getattr(self, "_announced_continues", 0) < _max_ann
                ):
                    history.add_user(self._prompts.announced_next_step_nudge)
                    self._announced_continues = getattr(self, "_announced_continues", 0) + 1
                    should_complete = False
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} 宣布下一步未执行，注入nudge续跑"
                        f"（{self._announced_continues}/{_max_ann}）"
                    )

            # 🔧 事务#4482（refine1 §2.4-2）：未完成判定续跑——finish_reason=length（输出被
            # max_tokens 截断）视为未完成，注入 continuation 提示后继续；同一回合最多续跑 3 次
            # （防 provider 持续截断死循环），超限走 pause 并写明原因。
            if (
                should_complete
                and not exhausted
                and not has_completion_signal
                and not hook_block
                and not should_quit
                and finish_reason == "length"
            ):
                if getattr(self, "_turn_unfinished_continues", 0) < 3:
                    history.add_user(self._prompts.turn_unfinished_continue)
                    self._turn_unfinished_continues = (
                        getattr(self, "_turn_unfinished_continues", 0) + 1
                    )
                    should_complete = False
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} finish_reason=length 未完成，"
                        f"注入续跑（{self._turn_unfinished_continues}/3）"
                    )
                else:
                    # 超限：pause 并写明原因（可恢复）
                    _uf_msg = (
                        f"⚠️ 事务#{task_id} 连续 3 次 finish_reason=length 截断，"
                        f"provider 持续截断无法完成，已暂停（可 resume 后调大 max_tokens 或换 provider）。"
                    )
                    logger.warning(_uf_msg)
                    if history:
                        history.add_user(_uf_msg)
                    try:
                        self.task_manager.db.insert_task_control(task_id, "pause")
                    except Exception as _ins_err:
                        logger.error(f"[ToolEngine] 未完成超限插入pause控制失败: {_ins_err}")
                    exit_control = "pause"
                    should_complete = True
            elif finish_reason and finish_reason != "length":
                # 正常完成（stop/end_turn 等）：重置续跑计数
                self._turn_unfinished_continues = 0
            # 空响应处理机制：当content为空且无tool_calls时，可能是上下文过长导致模型返回空响应
            # 🔧 事务#3105：真空响应=无content且无thinking且无tool_calls。若模型有thinking
            # 输出（thinking-only），说明它在工作，不算"连续空响应"（由下方 elif 分支重置计数）。
            if (
                should_complete
                and not exhausted
                and not has_completion_signal
                and not hook_block
                and not should_quit
                and not tool_calls
                and not content.strip()
                and not thinking.strip()
            ):
                est_tokens = history.get_token_count()

                # 移除本轮空assistant消息，避免空消息累积
                messages = getattr(history, "_messages", [])
                if (
                    messages
                    and messages[-1].get("role") == "assistant"
                    and not messages[-1].get("tool_calls")
                ):
                    messages.pop()

                self._consecutive_empty += 1

                # 从配置读取重试参数（provider级别优先，支持热更新）
                _max_retries, _retry_interval = self._get_empty_response_config()

                # 判断是否应该重试：max_retries=0表示无限重试
                _should_retry = (_max_retries == 0) or (self._consecutive_empty <= _max_retries)

                if _should_retry:
                    # 空响应重试阶段：等待间隔后重试（防止高频空转烧token）
                    if _retry_interval > 0:
                        time.sleep(_retry_interval)

                    # 上下文较大时执行compact压缩（tokens超过阈值50%时）
                    if est_tokens > effective_compact_threshold * 0.5:
                        ratio = max(0.36, 1 - self._consecutive_empty * 0.16)
                        orig, after_compact = history.compact(
                            effective_compact_threshold * ratio, 0.6
                        )
                        if orig > after_compact:
                            history_list = []  # 跳过增量异常检测
                            self._last_injected_nest = None
                            self._last_injected_workdir = None

                    # 构建重试提示消息（区分无限/有限重试）
                    if _max_retries == 0:
                        _retry_label = f"无限重试"
                    else:
                        _retry_label = f"{self._consecutive_empty}/{_max_retries}"
                    warn_msg = (
                        f"⚠️ [toolengine] 事务#{task_id} 空响应(tokens={est_tokens})，"
                        f"{_retry_label}，等待{_retry_interval:.0f}秒后继续。"
                    )
                    logger.warning(warn_msg)
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_yellow')}{warn_msg}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                    should_complete = False
                else:
                    # 超过最大重试次数：清空上下文重启事务处理
                    # （🔧 事务#2084 Fix3：经熔断器防死循环——反复空响应restart
                    # 无效时15分钟内第3次起改为pause，避免死循环烧钱）
                    warn_msg = (
                        f"⚠️ [toolengine] 事务#{task_id} 空响应(tokens={est_tokens})，"
                        f"已达最大重试次数({_max_retries})，"
                        f"清空上下文重启事务处理"
                    )
                    logger.warning(warn_msg)
                    get_output_manager().write_output(
                        task_id=task_id,
                        content=f"{ANSI_COLORS.get('bright_yellow')}{warn_msg}{ANSI_COLORS.get('reset')}\n",
                        source="system",
                    )
                    # 🔧 事务#3598：记录控制信号类型（True=restart，False=熔断pause），
                    # 供正常出口处向父事务发送准确的结束通知
                    exit_control = (
                        "restart"
                        if self._engine_restart_with_breaker(
                            task_id, detail=f"空响应重试耗尽(tokens={est_tokens})"
                        )
                        else "pause"
                    )
                    should_complete = True
            elif not content.strip() and not tool_calls and thinking.strip() and not should_quit:
                # 🔧 事务#3105：thinking-only（有思考输出但无正式内容/工具调用）。
                # 有思考输出说明模型在工作，不视为"连续空响应"——重置计数并继续迭代
                # （thinking_only_reminder 提醒已在本轮注入，促使模型输出正式内容）。
                # 移除本轮空assistant避免累积（与空响应处理同款清理）；防止模型持续
                # only-thinking 无限空转由 thinking_overload_threshold 强制关闭思考兜底。
                messages = getattr(history, "_messages", [])
                if (
                    messages
                    and messages[-1].get("role") == "assistant"
                    and not messages[-1].get("tool_calls")
                ):
                    messages.pop()
                self._consecutive_empty = 0
                should_complete = False
            elif content.strip() or tool_calls:
                # 有有效内容或工具调用，重置空响应计数
                self._consecutive_empty = 0

            # 完成信号的钩子判断（如果工具结果钩子没有提前结束）
            if should_complete and not should_quit:
                # === 钩子系统 v3.0: Before 完成 (flow: complete) ===
                from peng.hooks.types import FlowMetadata

                flow_metadata = FlowMetadata(name="complete", args={"response": content})
                metadata = {
                    "history": history,
                    "flow": flow_metadata,
                    "task": self._task,
                    # 🔧 事务#3946：传递本轮after-hook已block的状态。after-hook
                    # （如report成功）已做出终局裁决时，before钩子不得再推翻
                    # （事务#3995实例：report成功后flow:complete再次block→反复report）
                    "hook_block": hook_block,
                }

                results = await hook_manager.execute_before_hooks(
                    message_id=message_id,
                    task_id=task_id,
                    category="flow",
                    name="complete",
                    metadata=metadata,
                )

                history = metadata["history"]
                for action, reason in results:
                    if action == "block" and reason:
                        # 钩子阻止大模型调用结束
                        self._consecutive_blocks += 1
                        if self._consecutive_blocks >= self._max_consecutive_blocks:
                            # LLM连续多次不处理block信息，回滚history改变上下文环境并注入引导指令
                            # 每多block一次，多回滚3条（assistant+user），让LLM看到不同的历史末尾
                            rollback_rounds = (
                                self._consecutive_blocks - self._max_consecutive_blocks + 5
                            )
                            rollback_count = rollback_rounds * 3
                            messages = getattr(history, "_messages", [])
                            # 移除本轮空assistant
                            if not content.strip() and not tool_calls:
                                if messages and messages[-1].get("role") == "assistant":
                                    messages.pop()
                                    rollback_count -= 1
                            # 回滚更多history（之前的空assistant+hint对），改变LLM看到的上下文
                            # 文件写入/编辑的tool_call和tool消息停止回滚（有实际副作用），其他可回滚
                            rolled = 0
                            while rollback_count > 0 and len(messages) > 10:
                                messages.pop()
                                rollback_count -= 1
                                rolled += 1
                            logger.warning(
                                f"[ToolEngine] 事务#{task_id} 连续block {self._consecutive_blocks} 次"
                                f"，回滚了 {rolled} 条history并注入引导指令"
                            )
                            # 注入引导指令
                            history.add_assistant(self._prompts.confirmation_request.format(reason=reason))
                        else:
                            # 检查history末尾最近的user消息是否已有相同hint，避免重复追加导致死循环膨胀
                            messages = getattr(history, "_messages", [])
                            already_has_hint = False
                            for msg in reversed(messages[-3:]):
                                if msg.get("role") == "user":
                                    if reason.strip() in str(msg.get("content", "")):
                                        already_has_hint = True
                                    break
                            if not already_has_hint:
                                history.add_assistant(self._prompts.confirmation_request.format(reason=reason))
                            info = f"⚠️ [ToolEngine] 事务#{task_id} 钩子阻止大模型结束({self._consecutive_blocks}/{self._max_consecutive_blocks}): {reason}"
                            logger.info(info)
                        should_complete = False
                        break
            if should_complete:
                self._save_history(history)
                # 🔧 事务#3598：子事务处理正常结束，把report通过info发送给父事务（根事务/无父则忽略）。
                # 此时状态仍为running（completed由服务在进程退出后标记），因此不能靠状态检测，必须在此显式发送。
                self._notify_parent_finished(content, exit_control=exit_control)
                # 🔧 事务#3903：最后一轮若无工具调用则未经工具批次，收口后台快照
                # （保证末轮回滚链接写入 output 后再结束）
                await self._join_iteration_backup(task_id)
                # 无钩子提示，正常结束（使用钩子可能修改过的 response）
                yield CompleteEvent(content=content, iterations=self._iteration)
                return
            # 继续下一轮迭代

    async def _execute_tools_parallel(self, tool_calls: list[Any]) -> list[str | DualOutput]:
        """
        并行执行多个工具调用

        wait 工具（等待外部进度）与本批其他工具同批调用时，其他工具全部执行完毕后
        才串行执行 wait：wait 计时不能与启动/查询外部进度的工具同时开始，否则等待无意义。

        Args:
            tool_calls: 工具调用列表

        Returns:
            执行结果列表（与输入顺序一致，可能是字符串或 DualOutput）

        Raises:
            ToolError: 如果bash工具执行失败
        """
        if not tool_calls:
            return []

        # 🔧 事务#4482（refine1 §3.2-3）：同批重复工具调用去重——(tool_name, 规范化 args_json)
        # 完全相同的调用只执行一次，其余下标回填同一结果（DualOutput 拷贝避免共享可变状态），
        # 回显标注"[去重:与第 i 个调用相同]"。wait 工具不参与去重（等待语义不可合并）。
        groups: dict[str, list[int]] = {}
        deferred: list[int] = []
        for idx, tc in enumerate(tool_calls):
            name, args = self._get_tool_call_name_and_args(tc)
            if name == WAIT_TOOL_NAME:
                deferred.append(idx)
                continue
            key = name + "\x00" + json.dumps(args, sort_keys=True, ensure_ascii=False)
            groups.setdefault(key, []).append(idx)

        # 🔧 事务#4482（refine1 §2.5-2）：迭代边界粒度细化——每个工具完成后（而非整批后）
        # 调用一次 _has_pending_interrupts（仅控制信号路径，0.5s 节流复用缓存，不增加 DB
        # 查询频率超过节流窗口；不打断思考流，只在工具执行间隙生效）。检测到中断时本批剩余
        # 工具照常执行，结束后由迭代边界自然注入（下一轮迭代开始即处理）。
        async def _execute_tool_checked(tc: Any) -> str | DualOutput:
            result = await self._execute_tool(tc)
            self._has_pending_interrupts()  # 节流副作用：更新缓存，供迭代边界消费
            return result

        results: list[Any] = [None] * len(tool_calls)
        tasks: list[asyncio.Future[str | DualOutput]] = []
        group_order: list[list[int]] = []
        for idxs in groups.values():
            tasks.append(_execute_tool_checked(tool_calls[idxs[0]]))
            group_order.append(idxs)
        gathered: list[Any] = list(await asyncio.gather(*tasks, return_exceptions=True))

        for i, idxs in enumerate(group_order):
            result = gathered[i]
            results[idxs[0]] = result
            if len(idxs) > 1:
                first_no = idxs[0] + 1  # 标注用 1-based 序号
                for dup_idx in idxs[1:]:
                    results[dup_idx] = self._dedup_copy_result(result, first_no)

        # wait 调用延后到本批其他工具全部完成之后（按原顺序串行），结果按下标回填
        for idx in deferred:
            results[idx] = await _execute_tool_checked(tool_calls[idx])

        # 处理异常结果
        final_results: list[str | DualOutput] = []
        for tool_call, result in zip(tool_calls, results, strict=True):
            if isinstance(result, Exception):
                # 所有异常都返回错误消息给大模型
                result = json.dumps({"error": str(result)}, ensure_ascii=False)
            # 返回错误的调用：历史中的参数总量超过上限则截断为"超长已截断..."，避免占用上下文
            if is_error_result(result):
                self._shrink_error_tool_call_args(tool_call)
            final_results.append(result)

        # 参数被占位/截断后立即持久化：历史在 add_assistant 后已落库，不补存则进程中断重启后
        # 超长参数会重新回到上下文
        if getattr(self, "_tool_args_shrunk", False):
            self._tool_args_shrunk = False
            if self._history is not None:
                self._save_history(self._history)

        return final_results

    @staticmethod
    def _dedup_copy_result(result: Any, first_no: int) -> Any:
        """🔧 事务#4482（refine1 §3.2-3）：去重回填时拷贝结果并标注"[去重:与第 first_no 个调用相同]"。

        DualOutput 是可变 dataclass（attachments 为 list），必须拷贝避免共享可变状态；
        Exception 结果原样回填（由后续循环转为错误消息），不标注。
        """
        annotation = f"\n[去重:与第 {first_no} 个调用相同]"
        if isinstance(result, DualOutput):
            from dataclasses import replace

            return replace(
                result,
                summary=result.summary + annotation,
                display=(result.display + annotation) if result.display else None,
                attachments=(
                    list(result.attachments) if result.attachments is not None else None
                ),
            )
        if isinstance(result, str):
            return result + annotation
        return result

    def _check_line_edit_read_required(self, tool_args: dict) -> str | None:
        """检查 line_edit 操作前是否已 read 了同一文件的相关行号区域

        扫描对话历史中的 read 工具调用，找到对同一 filePath 的 read 操作，
        检查其读取的行号范围是否覆盖 line_edit 的操作行号范围。

        Args:
            tool_args: line_edit 工具的参数字典

        Returns:
            None: 检查通过（已 read 且覆盖）
            str: 错误提示信息（检查未通过时）
        """
        file_path = tool_args.get("filePath", "")
        operation = tool_args.get("operation", "")

        # 🔧 事务#2083：filePath 缺失时先给出根因明确的报错（区分"参数缺失"与
        # "未先read"），避免误报"未检测到read调用"误导大模型反复无效重试
        # （事务#2080事故：3次line_edit均漏传filePath，被误导为read范围/
        # 路径格式问题，浪费3轮重试后才改用edit工具脱困）
        if not file_path or not str(file_path).strip():
            return (
                "❌ line_edit 拒绝执行：缺少必填参数 filePath（要编辑文件的绝对路径）。"
                "请检查本次工具调用参数，补上 filePath 后重试；"
                "这不是 read 未覆盖问题，无需重复 read。"
            )

        # 计算 line_edit 操作影响的行号范围
        start_line = None
        end_line = None
        if operation in ("delete", "replace"):
            start_line = tool_args.get("startLine")
            end_line = tool_args.get("endLine")
        elif operation == "insert":
            line = tool_args.get("line")
            if line is not None:
                start_line = int(line)
                end_line = int(line)

        if start_line is not None:
            start_line = int(start_line)
        if end_line is not None:
            end_line = int(end_line)

        # 扫描历史消息，查找对同一文件的 read 工具调用
        messages = getattr(self._history, "_messages", [])
        read_ranges: list[tuple[int, int]] = []  # [(read_start, read_end), ...]

        for msg in messages:
            # assistant 消息中包含 tool_calls
            if msg.get("role") != "assistant":
                continue
            tool_calls = msg.get("tool_calls", [])
            for tc in tool_calls:
                func = tc.get("function", {})
                tc_name = func.get("name", "")
                if tc_name != "read":
                    continue
                # 解析 read 的参数
                args_str = func.get("arguments", "{}")
                try:
                    if isinstance(args_str, str):
                        args = json.loads(args_str)
                    else:
                        args = args_str
                except (json.JSONDecodeError, TypeError):
                    continue
                read_path = args.get("filePath", "")
                if read_path != file_path:
                    continue
                # read 的行号范围
                read_offset = int(args.get("offset", 1))
                read_limit = int(args.get("limit", 2000))
                read_start = read_offset
                read_end = read_offset + read_limit - 1
                read_ranges.append((read_start, read_end))

        if not read_ranges:
            return (
                f"❌ line_edit 拒绝执行：未检测到对文件 {file_path} 的 read 调用。"
                f"请先使用 read 工具读取该文件的相关行号区域，再使用 line_edit。"
            )

        # 检查 read 的行号范围是否覆盖 line_edit 的操作行号范围
        if start_line is not None and end_line is not None:
            covered = False
            for r_start, r_end in read_ranges:
                if r_start <= start_line and r_end >= end_line:
                    covered = True
                    break
            if not covered:
                return (
                    f"❌ line_edit 拒绝执行：read 读取的行号范围未覆盖 line_edit 操作区域"
                    f"(操作行号 {start_line}-{end_line})。"
                    f"请先使用 read 工具读取该文件的行号区域 "
                    f"(至少覆盖第 {start_line}-{end_line} 行)，再使用 line_edit。"
                )

        return None

    async def _execute_tool(self, tool_call: Any) -> str | DualOutput:
        """
        执行单个工具调用

        Args:
            tool_call: 工具调用对象

        Returns:
            执行结果（字符串或 DualOutput，保留 display 用于 diff 显示）
        """
        try:
            # 🔧 事务#3369：删除"阶段9暂停检测"死代码。
            # get_pause_signal 读的是子进程自身的模块级 paused_tasks（永远为空，
            # set_resume_signal 无调用点无法恢复），命中分支还反过来自己 add_paused_task
            # 再抛异常，逻辑不可能生效；而 import peng.webui.websocket 会拉起 fastapi +
            # lark_oapi 庞大依赖链（实测 5.97s），拖慢事务首次工具调用。事务暂停的真实
            # 机制是 DB status + interrupt_monitor/心跳检测。
            # 提取工具名称和参数
            name, arguments = self._get_tool_call_name_and_args(tool_call)

            # 🔧 事务#4372：引擎层工具名解析 + 参数确定性自修复。必须在下方按工具名
            # 分支（line_edit 前置检查 / compact 门控 / wait 延后）之前完成，否则弱模型
            # 写错的名字（functions.Read / filePath 别名）会让分支判断失配；修复后的
            # 参数回写历史，让模型看到的是修复后的输入而非自己的畸形输出。
            name, arguments, repair_notes = _resolve_and_heal_tool_call(self.tools, name, arguments)
            if repair_notes:
                self._replace_tool_call_args(tool_call, arguments)
                logger.info(f"🔧 工具参数自修复 [{name}]: {'; '.join(repair_notes)}")

            # 执行前统一拦截超长参数：拒绝执行，并把历史中的参数替换为
            # "参数超长被拒绝"/"目的超长被拒绝"（bash/daemon command ≤ 4096 字节，purpose ≤ 200 字符）
            rejected = check_args_too_long(self._lookup_tool(name), arguments)
            if rejected is not None:
                error, shrunk_args = rejected
                self._replace_tool_call_args(tool_call, shrunk_args)
                return DualOutput(summary=error, display=error)

            # line_edit 前置检查：必须先 read 同一文件的相关行号区域
            if name == "line_edit" and self._history:
                error_msg = self._check_line_edit_read_required(arguments)
                if error_msg:
                    return DualOutput(summary=error_msg, display=error_msg)

            # 🔧 事务#3729（风主#17348：强制顺序）：②（force 精简窗口外旧内容）未完成前拒绝执行③ clear_thinking
            if name == "compact" and self._is_truthy_arg(arguments.get("clear_thinking")):
                blocked = self._compact_clear_thinking_blocked()
                if blocked is not None:
                    return DualOutput(summary=blocked, display=blocked)

            result = await self.tools.execute(name, arguments)

            # 🔧 事务#3679：带 clear_thinking 的 compact 执行后，按精简后的上下文估算决定是否清除
            # "已提醒"标记（低于 low 比例 → 可再次触发提醒），并结束催促循环
            if (
                name == "compact"
                and self._history is not None
                and self._is_truthy_arg(arguments.get("clear_thinking"))
            ):
                result = self._after_compact_clear_thinking(arguments, result)
            # 🔧 事务#3729：force 精简成功后结束②催促待办（内部自检 force 与"已精简："前缀）
            elif name == "compact":
                result = self._after_compact_force(arguments, result)

            # 保留 DualOutput 对象，让上层处理 display
            if isinstance(result, DualOutput):
                return result
            if isinstance(result, str):
                return result
            return json.dumps(result, ensure_ascii=False, indent=2)

        except Exception as e:
            # 所有异常都返回错误消息给大模型，而不是抛出异常
            # 这样大模型可以知道工具执行失败并继续处理
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    @staticmethod
    def _get_tool_call_name_and_args(tool_call: Any) -> tuple[str, dict[str, Any]]:
        """从 ToolCall 对象或 api 字典格式中提取 (工具名, 参数dict)；参数非法时返回空dict"""
        if hasattr(tool_call, "name"):
            arguments = tool_call.arguments
            return tool_call.name, arguments if isinstance(arguments, dict) else {}
        if isinstance(tool_call, dict):
            func = tool_call.get("function") or {}
            raw = func.get("arguments", "{}")
            try:
                arguments = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                # 🔧 事务#4372：弱模型畸形 JSON（代码围栏/尾逗号/Python 字面量 True,None）
                # 先走 tool_repair 的确定性修复，修不好再回退空 dict（绝不猜测截断内容）
                arguments = _repair_json_arguments_safe(raw) if isinstance(raw, str) else None
                if not isinstance(arguments, dict):
                    arguments = {}
            return func.get("name", ""), arguments if isinstance(arguments, dict) else {}
        return "", {}

    def _lookup_tool(self, name: str) -> Tool | None:
        """按名称（含别名）查找工具对象，注册表不支持查找时返回 None"""
        getter = getattr(self.tools, "get", None)
        if getter is None:
            return None
        try:
            return getter(name)
        except Exception:
            return None

    def _refresh_tools_if_changed(self, tools: list[dict] | None) -> list[dict] | None:
        """🔧 事务#4035：注册表工具名称集合与快照不一致时，用注册表最新定义替换快照

        运行期动态注册（mcp 工具 connect 挂载 mcp_<server>_<tool>）后，下一轮 LLM 调用才能看到新工具。
        无变化时原样返回同一对象（不触发任何下游差异）。
        """
        getter = getattr(self.tools, "get_definitions", None)
        if getter is None:
            return tools
        try:
            latest = getter()
        except Exception:  # noqa: BLE001
            return tools
        if tools is None:
            return latest

        def _names(defs: list[dict]) -> set[str]:
            return {str((d.get("function") or {}).get("name") or "") for d in defs}

        if _names(latest) == _names(tools):
            return tools
        new_names = sorted(_names(latest) - _names(tools))
        logger.info(f"[ToolEngine] 工具定义已变化，刷新快照（新增: {new_names or '无'}，共 {len(latest)} 个）")
        return latest

    def _replace_tool_call_args(self, tool_call: Any, new_args: dict[str, Any]) -> None:
        """用 new_args 替换工具调用的参数（同时更新 ToolCall 对象与已写入历史的 assistant 消息）

        替换后置位 _tool_args_shrunk，由 _execute_tools_parallel 在批次结束后统一补存历史。
        """
        if hasattr(tool_call, "arguments"):
            tool_call.arguments = new_args
            call_id = getattr(tool_call, "id", None)
        elif isinstance(tool_call, dict):
            tool_call.setdefault("function", {})["arguments"] = json.dumps(
                new_args, ensure_ascii=False
            )
            call_id = tool_call.get("id")
        else:
            return
        self._tool_args_shrunk = True
        if call_id and self._history is not None:
            self._history.replace_tool_call_arguments(call_id, new_args)

    def _shrink_error_tool_call_args(self, tool_call: Any) -> None:
        """返回错误的工具调用：参数总量超过 ERROR_ARGS_MAX_BYTES 字节时截断为"超长已截断..." """
        shrunk = shrink_args_to_budget(self._get_tool_call_name_and_args(tool_call)[1])
        if shrunk is not None:
            self._replace_tool_call_args(tool_call, shrunk)

    # 工具类型映射常量（避免每次调用创建字典）
    _TOOL_TYPE_NAMES: dict[str, str] = {
        "read": "📃 读取文件",
        "write": "📝 写入文件",
        "edit": "✏️ 编辑文件",
        "line_edit": "✏️ 按行编辑",
        "glob": "🔍 文件搜索",
        "grep": "🔎 内容搜索",
        "bash": "🚩 执行命令",
        "cmd": "🚩 执行命令",
        "web_search": "🌐 网络搜索",
        "web_fetch": "📄 获取网页",
    }

    # 这些工具的参数太冗长，工具调用结果记录时只显示工具类型+文件路径
    # （line_edit 的结果 display 已含文件路径+diff，头部不再重复参数）
    _TOOL_RESULT_NO_ARGS: frozenset[str] = frozenset(
        {"write", "edit", "line_edit", "checklist", "report", "message"}
    )

    # 上述工具中包含文件路径参数的工具
    _TOOL_RESULT_HAS_PATH: frozenset[str] = frozenset({"write", "edit", "line_edit"})

    def _format_tool_call_info(self, tool_name: str, arguments: dict) -> str:
        """格式化工具调用信息（始终显示完整参数）

        write/edit/line_edit 工具的文件内容参数按扩展名做语法高亮、以
        人类易读的多行格式显示；report/checklist 的 markdown 内容参数
        同样做高亮易读显示（详见 peng.common.code_display）；其余工具
        保持单行 JSON 格式。
        """

        tool_type = self._TOOL_TYPE_NAMES.get(tool_name, f"🛠️ {tool_name}")

        if isinstance(arguments, dict):
            # write/edit/line_edit：文件内容人类易读+语法高亮显示
            if tool_name in ("write", "edit", "line_edit"):
                try:
                    # purpose 显示：📌 目的: xxx（缺失时容错不显示）
                    raw_purpose = arguments.get("purpose")
                    purpose_text = (
                        f"📌 目的: {raw_purpose.strip()} "
                        if isinstance(raw_purpose, str) and raw_purpose.strip()
                        else ""
                    )

                    from peng.common.code_display import (
                        format_edit_display,
                        format_line_edit_display,
                        format_write_display,
                    )

                    file_path = arguments.get("filePath", "") or ""
                    if tool_name == "write":
                        content = arguments.get("content", "")
                        if file_path and isinstance(content, str):
                            return f"{tool_type} {purpose_text}{format_write_display(file_path, content)}"
                    elif tool_name == "edit":
                        old_string = arguments.get("oldString", "")
                        new_string = arguments.get("newString", "")
                        if (
                            file_path
                            and isinstance(old_string, str)
                            and isinstance(new_string, str)
                        ):
                            return (
                                f"{tool_type} {purpose_text}"
                                f"{format_edit_display(file_path, old_string, new_string)}"
                            )
                    else:  # line_edit
                        if file_path:
                            return (
                                f"{tool_type} {purpose_text}"
                                f"{format_line_edit_display(file_path, arguments)}"
                            )
                except Exception as e:
                    # 格式化失败不影响主流程，回退到通用 JSON 显示
                    logger.debug(f"write/edit 参数易读格式化失败，回退JSON显示: {e}")

            # report/checklist：markdown 内容人类易读+高亮显示
            elif tool_name in ("report", "checklist"):
                try:
                    from peng.common.code_display import format_markdown_display

                    content = arguments.get("summary") or arguments.get("checklist_content") or ""
                    if isinstance(content, str) and content.strip():
                        return f"{tool_type} {format_markdown_display(content)}"
                except Exception as e:
                    logger.debug(f"report/checklist 参数易读格式化失败，回退JSON显示: {e}")

        # 显示完整参数
        try:
            args_json = json.dumps(arguments, ensure_ascii=False, indent=2)
            # 移除换行，保持在一行
            args_json = args_json.replace("\n", "\\n").replace("  ", " ")
            return f"{tool_type} {args_json}"
        except Exception:
            # JSON序列化失败，使用字符串表示
            return f"{tool_type} {str(arguments)}"

    def _format_tool_result_info(self, tool_name: str, arguments: dict) -> str:
        """格式化工具调用结果信息

        🔧 事务#1819：结果行只显示关键参数摘要，不再全量回显参数JSON ——
        调用参数已在 tool_call 行完整显示过（agent.py ToolCallEvent），
        tool_result 行再回显一遍造成每次调用参数出现两遍，是事务#1818
        输出冗余混乱的主要来源之一。此处仅提取定位性关键参数（路径/
        模式/查询词/命令摘要）帮助快速识别是哪次调用。
        """

        tool_type = self._TOOL_TYPE_NAMES.get(tool_name, f"🛠️ {tool_name}")

        # 参数冗长的工具：只显示工具类型（+文件路径）
        if tool_name in self._TOOL_RESULT_NO_ARGS:
            if tool_name in self._TOOL_RESULT_HAS_PATH:
                file_path = arguments.get("filePath", "")
                if file_path:
                    return f"{tool_type} {file_path}"
            return tool_type

        # 🔧 事务#1819：其余工具提取定位性关键参数摘要（截断防长内容）
        _KEY_PARAMS = ("filePath", "path", "pattern", "query", "url", "args")
        parts = []
        for key in _KEY_PARAMS:
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                v = val.strip().replace("\n", " ")
                if len(v) > 80:
                    v = v[:80] + "…"
                parts.append(v)
                break  # 只取第一个命中的关键参数，保持结果行简短
        if tool_name in ("bash", "cmd"):
            cmd = arguments.get("command", "")
            if isinstance(cmd, str) and cmd.strip():
                c = " ".join(cmd.split())
                parts.insert(0, c[:80] + ("…" if len(c) > 80 else ""))
        if parts:
            return f"{tool_type} {parts[0]}"
        return tool_type

    def task_stopped(self):
        task_id = self._task_id
        if task_id and self.task_manager:
            task = self.task_manager.db.get_task(task_id)
            if not task:
                return True
            status = task.get("status")
            return status not in ("running", "accepting")
        return True

    def duplicated_process(self):
        import os

        if not self._task_id:
            return True

        current = os.getpid()
        # 每次从数据库重新读取 process_id，不使用缓存的 self._task
        # 否则当新进程启动并覆盖了 process_id 后，旧进程的缓存不会更新，
        # 导致 current == pid 永远为 True，无法检测到重复进程
        task = self.task_manager.db.get_task(self._task_id)
        if not task:
            return True

        pid = task.get("process_id")
        if pid is None or pid == 0:
            # process_id 被清空（事务已完成/失败/被取消），当前进程应退出
            text = f"🚩 事务 #{self._task_id} 的 process_id 已被清空，当前进程#{current}应退出🟥\n"
            text = f"{ANSI_COLORS.get('bright_yellow')}{text}{ANSI_COLORS.get('reset')}"
            logger.info(text)
            return True
        if current != pid:
            text = f"🚩 事务 #{self._task_id} 的进程#{current}异常，数据记录进程为#{pid}，可能原因：事务被重启，立刻结束旧进程#{current}🟥\n"
            text = f"{ANSI_COLORS.get('bright_yellow')}{text}{ANSI_COLORS.get('reset')}"
            logger.info(text)
            return True
        return False

    async def _aclose_llm_stream(self, stream) -> None:
        """🔧 事务#2178：显式关闭chat_stream异步生成器（幂等清理）

        根因：紧急中断/无效输出检测break跳出async for时，Python不会自动关闭
        被消费的异步生成器——chat_stream的finally（关httpx连接、停prefill追踪、
        释放信号量）直到下一轮chat_stream重赋值触发GC才被执行。窗口期内被打断
        的请求在服务端继续生成往没人读的socket吐字，僵尸请求占着全局信号量槽位
        和GPU KV/批处理槽，多事务共享server时挤爆KV池→前缀缓存被驱逐→
        其他请求从头prefill；writer阻塞→SSE停滞240s→切换重试/心跳杀进程卡死。

        GeneratorExit/CancelledError路径同理：本生成器被外部关闭时，
        局部变量引用的嵌套生成器不会被自动关闭，需显式aclose。
        已自然耗尽的生成器aclose为no-op，可安全重复调用。
        """
        if stream is None:
            return
        try:
            await stream.aclose()
        except asyncio.CancelledError:
            # 清理路径尽力而为：取消期间aclose可能再次被取消，不掩盖原始流程
            logger.debug(f"[ToolEngine] 事务#{self._task_id}关闭LLM流生成器时被取消(忽略)")
        except Exception as e:
            logger.debug(f"[ToolEngine] 关闭LLM流生成器失败(忽略): {e}")

    def _stall_override_for(self, stall_timeout: float) -> float:
        """按请求放宽后的停滞容忍（事务#3616）：停滞阈值×倍增，上限cap"""
        return min(
            max(float(stall_timeout), 1.0) * _STALL_RETRY_TIMEOUT_MULTIPLIER,
            _STALL_RETRY_TIMEOUT_MAX,
        )

    def _plan_stall_retry(
        self, retry: int, stall_timeout: float, provider_name: str, stall_switched: bool
    ) -> tuple[bool, bool, bool]:
        """SSE停滞重试决策（事务#3616；#3613现场：同请求原样重试63次零进展）

        同一请求的停滞是**确定性**的（模型每次都在"一次write整文件"时停滞）：
        - 第1次（retry==1）：原样重试（偶发停滞可恢复，#3607两次即恢复）；
        - 第2次（retry==2）：放宽本次请求的停滞容忍（_stall_timeout_override，经
          chat_stream(stall_timeout_override=...)传入client，两层超时同口径放宽）；
        - 放宽后仍停滞（retry>=_STALL_OVERRIDE_BREAK_RETRY）：事务级熔断，切换provider。
        - 3分钟窗口累计占比过半（stall_switched）：同样事务级熔断切换。

        切换只写事务级禁止列表，不标记全局失败/冷却：停滞是本事务请求特异的，并发
        其他事务在同一provider上正常成功（#3613停滞期间#3616同provider调用全部成功，
        却被跨进程冷却拖累每次先等10秒）。

        Returns:
            (override_just_set, ban_now, should_break)
        """
        named = provider_name not in ("unknown", "")
        override_just_set = False
        ban_now = False
        if named and self._stall_timeout_override is None and retry >= 2:
            self._stall_timeout_override = self._stall_override_for(stall_timeout)
            override_just_set = True
        elif (
            named
            and self._stall_timeout_override is not None
            and retry >= _STALL_OVERRIDE_BREAK_RETRY
        ):
            ban_now = True
        if stall_switched and named:
            ban_now = True
        should_break = (
            ban_now
            and self._stall_timeout_override is not None
            and retry >= _STALL_OVERRIDE_BREAK_RETRY
        ) or retry >= 5
        return override_just_set, ban_now, should_break

    def _register_stall_event(
        self, stall_events: list[tuple[float, float]], timeout_seconds: float | None
    ) -> tuple[bool, float]:
        """🔧 事务#2277：登记一次SSE流停滞事件并判定是否应切换provider。

        3分钟滚动窗口（_STALL_WINDOW_SECONDS）内停滞累计时长占比过半
        （>= _STALL_SWITCH_THRESHOLD_SECONDS）判定该provider当前不可用：
        清空窗口重新计时并返回 (True, 窗口累计秒数) → 调用方允许切换provider；
        否则返回 (False, 窗口累计秒数) → 调用方同provider重新请求。
        每次停滞消耗时长=停滞检测阈值（timeout_read）。
        🔧 事务#3616（风主指示默认停滞容忍30→180s）：阈值与窗口按"连续3次停滞"等价
        缩放（threshold=max(90s, 3×timeout)，window=max(180s, threshold)），30s时与原
        设计完全一致；180s时单次停滞不再误触发切换，仍需累计3次。
        """
        now = time.monotonic()
        stall_events.append((now, float(timeout_seconds or 0.0)))
        _threshold = max(
            _STALL_SWITCH_THRESHOLD_SECONDS,
            _STALL_SWITCH_MIN_STALLS * float(timeout_seconds or 0.0),
        )
        _window = max(_STALL_WINDOW_SECONDS, _threshold)
        while stall_events and now - stall_events[0][0] > _window:
            stall_events.pop(0)
        window_stall_seconds = sum(d for _, d in stall_events)
        if window_stall_seconds >= _threshold:
            stall_events.clear()
            return True, window_stall_seconds
        return False, window_stall_seconds

    def exit_on_unexpected_status(self):
        # 监测父进程是否存在（如果父进程被杀死，子进程也应该退出）
        import os

        pid = os.getpid()

        if self.task_stopped():
            text = f"🚩 事务 #{self._task_id} 已被停止或被删除，立刻结束处理进程#{pid}🟥\n"
            text = f"{ANSI_COLORS.get('bright_yellow')}{text}{ANSI_COLORS.get('reset')}"
            logger.info(text)
            # 🔧 事务#3598：子事务状态已离开running/accepting（paused/cancelled/failed/completed/删除），
            # 退出前把状态变化（completed则补发report）通知父事务
            self._notify_parent_status_change()
            # 事务进入终态时清理nest端agent-browser浏览器进程
            self._cleanup_browser_if_terminal()
            sys.exit(1)

        if os.getppid() == 1:  # 父进程已结束
            text = f"🚩 事务 #{self._task_id} 的父进程已结束，立刻结束处理进程#{pid}🟥\n"
            text = f"{ANSI_COLORS.get('bright_yellow')}{text}{ANSI_COLORS.get('reset')}"
            logger.info(text)
            self._notify_parent_status_change()
            sys.exit(1)

        if self.duplicated_process():
            self._notify_parent_status_change()
            sys.exit(1)

    def _cleanup_browser_if_terminal(self):
        """事务进程退出前，检查事务是否处于终态（completed/cancelled/failed），如果是则清理浏览器

        paused 状态不清理（恢复后可能继续使用浏览器）。
        使用 fire-and-forget 后台线程异步清理，不阻塞进程退出。
        """
        try:
            task_id = self._task_id
            if not task_id:
                return
            task = self.task_manager.db.get_task(task_id)
            if not task:
                return
            status = task.get("status", "")
            # 只有终态才清理浏览器，paused不清理
            if status in ("completed", "cancelled", "failed"):
                nest_name = task.get("nest")
                if nest_name:
                    logger.info(
                        f"[ToolEngine] 事务#{task_id} 终态={status}，清理 nest '{nest_name}' 的 agent-browser"
                    )
                    import threading

                    def _do_cleanup(nest: str):
                        try:
                            import asyncio
                            from peng.nest.client import bash

                            async def _async():
                                try:
                                    await bash(
                                        "agent-browser close --all", timeout=10000, nest_name=nest
                                    )
                                except Exception:
                                    pass

                            asyncio.run(_async())
                        except Exception:
                            pass

                    # fire-and-forget 后台线程，不阻塞进程退出
                    thread = threading.Thread(target=_do_cleanup, args=(nest_name,), daemon=True)
                    thread.start()
        except Exception as e:
            logger.debug(f"检查事务终态清理浏览器失败: {e}")

    # 🔧 事务#3598：子事务→父事务info通知 ==============================================
    # 注入父事务的report/最终回复最大字符数（保护父事务上下文，超长时提示用report工具读全文）
    _PARENT_NOTICE_MAX_CHARS = 6000
    _STATUS_LABELS = {
        "paused": "已暂停",
        "cancelled": "已取消",
        "failed": "已失败",
        "deleted": "已被删除",
    }

    def _send_parent_info(self, content: str) -> bool:
        """向父事务注入一条info（根事务/无父事务直接忽略），返回是否成功送达。

        与_check_workdir_conflicts一致直接走db.add_task_info：sender标识"事务#N"，
        父事务侧_get_task_info会显示为"[来自 事务#N]"；dedup=True避免同内容重复堆积。
        非紧急（不以"!"开头），不会打断父事务当前工具执行，在其下一轮迭代注入。
        任何失败只记日志，绝不影响事务主流程与退出路径。
        """
        task_id = self._task_id
        parent_id = self._parent_task_id
        if not task_id or not parent_id or not self.task_manager:
            return False
        try:
            self.task_manager.db.add_task_info(
                task_id=parent_id,
                info_content=content,
                sender=f"事务#{task_id}",
                dedup=True,
            )
            logger.info(f"[ToolEngine] 事务#{task_id} 已向父事务#{parent_id} 发送info通知")
            return True
        except Exception as e:
            logger.warning(
                f"[ToolEngine] 事务#{task_id} 向父事务#{parent_id} 发送info失败(忽略): {e}"
            )
            return False

    @classmethod
    def _clip_for_parent(cls, text: str) -> str:
        """截断注入父事务的长文本，超限时提示用report工具读全文"""
        text = (text or "").strip()
        if len(text) <= cls._PARENT_NOTICE_MAX_CHARS:
            return text
        return (
            text[: cls._PARENT_NOTICE_MAX_CHARS]
            + f"\n…（已截断，原文共{len(text)}字符，完整内容请用 report 工具 action=read id=… 查看）"
        )

    def _notify_parent_finished(self, final_content: str, exit_control: str | None = None) -> None:
        """子事务处理正常结束（run_stream正常出口）时，把report通过info发送给父事务。

        report取自report工具写入的report字段；未提交report时附最终回复摘要。
        exit_control为结束前插入的控制信号："restart"（事务将清空上下文重启）/"pause"
        （空响应熔断，事务将被暂停），此时事务不会直接进入completed，通知中需如实说明。
        每个处理进程最多发送一次。
        """
        if self._parent_notified:
            return
        task_id = self._task_id
        if not task_id or not self._parent_task_id:
            self._parent_notified = True
            return
        try:
            task = self.task_manager.db.get_task(task_id) or {}
            report = str(task.get("report") or "").strip()
            if report:
                body = (
                    f"report（progress={task.get('progress')}）：\n{self._clip_for_parent(report)}"
                )
            else:
                body = f"未提交report，最终回复：\n{self._clip_for_parent(final_content) or '(空)'}"
            if exit_control == "pause":
                head = f"📋 子事务#{task_id} 因反复空响应触发熔断，处理进程已退出，事务将被自动暂停（pause），等待resume"
            elif exit_control == "restart":
                head = (
                    f"📋 子事务#{task_id} 处理已结束，但存在restart控制信号，事务将被清空上下文重启"
                )
            else:
                head = f"📋 子事务#{task_id} 已正常结束（即将completed）"
            self._parent_notified = True
            self._send_parent_info(f"{head}。{body}")
        except Exception as e:
            self._parent_notified = True
            logger.warning(f"[ToolEngine] 事务#{task_id} 向父事务发送结束报告失败(忽略): {e}")

    def _notify_parent_status_change(self) -> None:
        """子事务处理进程因自身状态变化退出前，把状态变化通过info报告给父事务。

        覆盖离开running/accepting的所有状态：paused/cancelled/failed/completed/被删除。
        状态仍为running/accepting（如服务关停导致的中止、被重启后的旧进程）不构成状态变化，不通知。
        状态已是completed（如心跳监控补标记后进程才退出）则转为补发report。
        每个处理进程最多发送一次。
        """
        if self._parent_notified:
            return
        task_id = self._task_id
        if not task_id or not self._parent_task_id:
            self._parent_notified = True
            return
        try:
            task = self.task_manager.db.get_task(task_id)
            status = str(task.get("status") or "") if task else "deleted"
            if status in ("", "running", "accepting"):
                return
            if status == "completed":
                self._notify_parent_finished("")
                return
            self._parent_notified = True
            label = self._STATUS_LABELS.get(status, status)
            self._send_parent_info(
                f"📋 子事务#{task_id} 状态变化：running → {status}（{label}），"
                f"处理进程#{os.getpid()}已退出，详情请用 task output/tree 查看"
            )
        except Exception as e:
            self._parent_notified = True
            logger.warning(f"[ToolEngine] 事务#{task_id} 向父事务发送状态变化通知失败(忽略): {e}")
