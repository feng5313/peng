"""
配置加载器

从 JSON 文件加载配置，支持环境变量替换。
配置优先级：环境变量 > 配置文件 > 默认值

注意：只有大模型配置支持环境变量覆盖，其他配置仅从配置文件读取。
"""

from __future__ import annotations

import logging
import os
import sys
import re
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field, model_validator

from peng.common import jsonp as json
from peng.common.paths import chown_to_project_owner, ensure_dir_with_owner

# 大模型相关环境变量（仅这些支持环境变量配置）

logger = logging.getLogger(__name__)
LLM_ENV_VARS = {
    "API_KEY": "",
    "BASE_URL": "",
}

# 全自动模式触发关键词（使用frozenset优化查找）
_AUTO_MODE_KEYWORDS: frozenset[str] = frozenset(
    [
        "全自动",
        "自动执行",
        "无需确认",
        "持续执行",
        "自主完成",
    ]
)

# 环境变量展开预编译正则
_ENV_VAR_EXPAND_PATTERN = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")

# fetch_providers 预编译正则（匹配 @<provider>，支持字母数字和0个或多个emoji图标混合）
_FETCH_PROVIDER_PATTERN = re.compile(
    r"@[a-zA-Z0-9\.\-\U0001F300-\U0001F5FF\U0001F600-\U0001F64F"
    r"\U0001F680-\U0001F6FF\U0001F900-\U0001F9FF\U0001FA00-\U0001FAFF"
    r"\U0001F1E0-\U0001F1FF\U00002600-\U000027BF\U00002300-\U000023FF"
    r"\U0000FE00-\U0000FE0F\U0000200D_]+",
    re.IGNORECASE,
)


@dataclass
class FailureInfo:
    """Provider 失败信息（支持自适应冷却时间 + 确定性硬阻塞）

    两种不可用语义（事务#2666）：
    - cooldown：**启发式**冷却（错误原因不确定，试探性回避），自适应倍增；
    - unavailable_until：**确定性**硬阻塞到指定epoch时刻（配额耗尽429带明确
      重置时刻、retry-after头指明恢复时间）。在此时刻前重试该provider必然再次
      失败，是纯粹的浪费——选择逻辑必须直接跳过，而不是按冷却"赌一把"。
    """

    failure_count: int = 0  # 连续失败次数
    last_failure_time: float = 0.0  # 最后一次失败的时间戳
    cooldown: int = 30  # 当前冷却时间（秒），默认 30 秒，失败加倍，成功重置
    unavailable_until: float = 0.0  # 硬阻塞截止（epoch秒），0=无硬阻塞
    # 【风主紧急指示】额度耗尽状态与恢复时刻是**跨进程事实声明**：任何事务遇到
    # 额度耗尽都必须立刻落盘，新启动/restart/resume 的事务经 load_failed_providers
    # 继承该状态，不再重复试探。声明带时间戳，多进程按"最新声明优先"合并。
    blocked_updated_at: float = 0.0  # 额度/硬阻塞状态最后一次声明时间（权威判据）
    blocked_reason: str = ""  # 原因文案（如"配额耗尽429，重置时刻2026-11-10 18:31:28"）

    def to_dict(self) -> dict[str, Any]:
        """转换为字典（用于 JSON 序列化）"""
        return {
            "failure_count": self.failure_count,
            "last_failure_time": self.last_failure_time,
            "cooldown": self.cooldown,
            "unavailable_until": self.unavailable_until,
            "blocked_updated_at": self.blocked_updated_at,
            "blocked_reason": self.blocked_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FailureInfo:
        """从字典创建（用于 JSON 反序列化）"""
        return cls(
            failure_count=data.get("failure_count", 0),
            last_failure_time=data.get("last_failure_time", 0.0),
            cooldown=data.get("cooldown", 30),
            unavailable_until=float(data.get("unavailable_until", 0.0) or 0.0),
            blocked_updated_at=float(data.get("blocked_updated_at", 0.0) or 0.0),
            blocked_reason=str(data.get("blocked_reason", "") or ""),
        )


# ==================== 事务#2666：限流/配额"恢复时刻"解析与硬阻塞 ====================
#
# 背景（消息#12582）：429"已达到 5 小时的使用上限。您的限额将在 18:31:28 重置"
# 这类错误是**确定性**的——在重置时刻之前重试该 provider 必然再次失败。既有
# 自适应冷却（30s起倍增、封顶3600s）只是启发式试探，冷却到期后配额耗尽的
# provider 会被重新选中再次撞墙，全 provider 耗尽时等待循环还按 ≤300s 冷却
# 反复发起注定失败的请求，白白浪费时间与 token。
#
# 本区提供：从响应头/错误文案提取"恢复时刻"→ 建立 unavailable_until 硬阻塞，
# provider 选择逻辑在恢复时刻前直接跳过该 provider（零注定失败请求）。

#: 硬阻塞合理窗口上限（秒）：解析出的恢复时刻距今超过此值视为解析异常
#: （时区歧义/荒谬数值），不建立硬阻塞，回落既有自适应冷却语义
QUOTA_BLOCK_MAX_SECONDS = 72 * 3600

#: naive文案"刚刚已过"的宽容窗口（秒，事务#3021）：本地墙钟按分钟取整、响应延迟、
#: 时钟抖动都会让"将在 T 重置"在到达时变成 T-ε。此时额度其实**此刻已恢复**，必须按
#: 已恢复处理；绝不能再走"UTC自愈"——那会凭空加上本地时区偏移（CST=+8小时），把刚
#: 恢复的额度谎报成8小时后恢复（实测 #3021 在 06:28:47 恢复却被挂到 14:28:47，白挂4小时）。
#: 上限取 600 秒：真实 UTC 墙钟与本地解释相差整小时级（最浅的时区偏移也有30分钟），
#: 远超该窗口，仍由 UTC 自愈分支处理。
QUOTA_RESET_JUST_PAST_GRACE_SECONDS = 600

#: 完整日期时间（ISO/API文案格式，可带时区后缀）
_QUOTA_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
#: 仅时刻（如"您的限额将在 18:31:28 重置"，省略日期→按今天/明天推算）
_QUOTA_TIME_ONLY_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
#: 时长表述（中英文单位，如 "resets in 2 hours"、"30分钟后重置"）
_QUOTA_DURATION_RE = re.compile(
    r"(?:in|after|by|within)?\s*(\d{1,4})\s*(?:个)?\s*"
    r"(hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s|小时|分钟|秒)",
    re.IGNORECASE,
)
#: 10位epoch秒（覆盖2001–2037，文案内嵌的unix时间戳）
_QUOTA_EPOCH_RE = re.compile(r"\b(1[0-9]{9})\b")
#: "恢复语义"上下文关键词（确认所解析数值确为恢复时刻，而非无关数字）
_QUOTA_RESET_CONTEXT_RE = re.compile(
    r"reset|renew|重置|恢复|将在|将于|until|expire|到期", re.IGNORECASE
)

#: 时长单位 → 秒
_QUOTA_DURATION_UNITS: dict[str, int] = {
    "hours": 3600,
    "hour": 3600,
    "hrs": 3600,
    "hr": 3600,
    "h": 3600,
    "minutes": 60,
    "minute": 60,
    "mins": 60,
    "min": 60,
    "m": 60,
    "seconds": 1,
    "second": 1,
    "secs": 1,
    "sec": 1,
    "s": 1,
    "小时": 3600,
    "分钟": 60,
    "秒": 1,
}

#: 跨进程额度/冷却状态惰性刷新窗口（秒，事务#2666）：其他 runner 进程落盘的
#: 额度耗尽声明要在本进程即时生效，长驻事务否则只会按自己内存的状态行事。
FAILED_PROVIDERS_RELOAD_TTL = 2.0

#: 锁定/选定provider冷却·额度硬阻塞的等待上限（秒，事务#3145，消息#15931）：
#: 旧逻辑死等到恢复时刻（实测常见59秒~几十分钟），事务在 WebUI 上长时间停滞。
#: 改为最多等10秒即放行试探一次——失败会再进冷却→再等10秒，形成"≤10秒粒度"
#: 的试探循环，兼顾额度事实与事务流动性（短暂冷却<10秒本来就不值得挂起）。
LOCKED_PROVIDER_WAIT_CAP = 10.0


class AllProvidersBlockedError(Exception):
    """所有 provider 均处于确定性硬阻塞（配额耗尽等）——任何请求都必然失败

    调用方（tool_engine）应等待 earliest_reset 后重试（期间可被紧急info/控制
    信号打断），而不是按启发式冷却反复试探注定失败的请求。

    Attributes:
        blocked: {provider名: 恢复时刻epoch}（全部处于硬阻塞的provider）
        earliest_reset: 最早恢复时刻（0=未知）
    """

    def __init__(self, message: str, blocked: dict[str, float]):
        self.blocked = blocked
        self.earliest_reset = min(blocked.values()) if blocked else 0.0
        super().__init__(message)


class AllProvidersForbiddenError(Exception):
    """启用中的 provider 全部被**调用方禁止列表**（forbidden）排除

    与 AllProvidersBlockedError 不同：这些 provider 本身可用（无硬阻塞），只是被
    事务级熔断排除（如事务#2695停滞禁止列表）。典型场景：锁定/唯一启用的provider
    对本事务某请求持续停滞→被加入禁止列表→无其他provider可选。此前此处直接
    sys.exit(1) 杀死事务进程→heartbeat强制重启→禁止列表随进程清空→同一请求再次
    停滞（事务#3613：循环6次崩溃重启，每次重发72K上下文）。
    调用方应放宽禁止列表、调整请求策略后重试，而不是退出进程。

    Attributes:
        forbidden: 被禁止列表排除掉的本可使用的provider名
    """

    def __init__(self, message: str, forbidden: list[str]):
        self.forbidden = list(forbidden)
        super().__init__(message)


def _quota_epoch_sane(epoch: float, now: float) -> bool:
    """恢复时刻合理性校验：必须落在 (now, now+QUOTA_BLOCK_MAX_SECONDS] 内"""
    return now < epoch <= now + QUOTA_BLOCK_MAX_SECONDS


def _parse_quota_datetime_token(token: str, now: float) -> float | None:
    """解析日期时间token为epoch秒（含"刚刚已过"宽容与时区歧义自愈）

    naive 值先按本地时区解释；落在合理未来即定案。若得到**刚刚已过**的时刻
    （≤QUOTA_RESET_JUST_PAST_GRACE_SECONDS），那是墙钟取整/响应延迟造成的微小过去，
    额度此刻已恢复 → 按 now 返回（事务#3021：此前这类文案被UTC自愈分支加上8小时，
    刚恢复的额度被谎报成8小时后恢复）。只有过去得远超该窗口（小时级）才怀疑文案
    是 UTC 墙钟并按 UTC 重新解释。带显式时区（Z/±hh:mm）则精确换算。
    """
    from datetime import datetime, timezone

    candidates: list[datetime] = []
    iso_token = token.replace(" ", "T")
    try:
        candidates.append(datetime.fromisoformat(iso_token))
    except ValueError:
        for fmt in (
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ):
            try:
                candidates.append(datetime.strptime(token, fmt))
            except ValueError:
                continue
    for dt in candidates:
        if dt.tzinfo is not None:
            epoch = dt.timestamp()
            if _quota_epoch_sane(epoch, now):
                return epoch
        else:
            epoch_local = dt.timestamp()  # naive → 按本地时区解释
            if _quota_epoch_sane(epoch_local, now):
                return epoch_local
            # 🔧 事务#3021：刚刚已过（墙钟取整/响应延迟）= 额度已恢复，按 now 返回；
            # 绝不能用UTC解释给它加上整小时的本地时区偏移。
            if 0 <= now - epoch_local <= QUOTA_RESET_JUST_PAST_GRACE_SECONDS:
                return now
            epoch_utc = dt.replace(tzinfo=timezone.utc).timestamp()  # 文案为UTC墙钟
            if _quota_epoch_sane(epoch_utc, now):
                return epoch_utc
    return None


def _parse_quota_time_only(token: str, now: float) -> float | None:
    """解析仅时刻（HH:MM[:SS]）：按今天推算，已过则顺延到明天"""
    from datetime import datetime

    parts = token.split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1])
        sec = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= sec <= 59):
        return None
    today = datetime.now()
    target = today.replace(hour=hour, minute=minute, second=sec, microsecond=0)
    epoch = target.timestamp()
    if epoch <= now:
        # 🔧 事务#3021：刚刚已过（≤宽容窗口）说明额度此刻已恢复，按 now 返回；
        # 只有明显过去（超过窗口）才顺延到明天——否则刚恢复的额度被挂一整天。
        if now - epoch <= QUOTA_RESET_JUST_PAST_GRACE_SECONDS:
            return now
        epoch += 86400  # 已过→明天（配额窗口通常≤数小时，顺延合理）
    if _quota_epoch_sane(epoch, now):
        return epoch
    return None


def _parse_quota_duration_token(token: str, value: int, unit: str, now: float) -> float | None:
    """解析时长表述（"in 2 hours"/"30分钟后重置"）为epoch秒"""
    secs = _QUOTA_DURATION_UNITS.get(unit.lower())
    if secs is None:
        return None
    epoch = now + value * secs
    if _quota_epoch_sane(epoch, now):
        return epoch
    return None


def parse_quota_reset_time(
    err_msg: str | None, headers: dict[str, str] | None = None, now: float | None = None
) -> tuple[float | None, str]:
    """从 429 响应头/错误文案提取 provider 的"恢复时刻"（epoch秒）

    Args:
        err_msg: 错误消息文本（响应体提取的错误文案）
        headers: HTTP响应头（大小写不敏感）——权威来源（retry-after等）
        now: 当前时间（默认 time.time()，测试可注入）

    Returns:
        (恢复时刻epoch 或 None, 来源说明/失败原因)

    优先级：响应头 > 文案完整日期时间 > 文案epoch > 文案时长 > 文案仅时刻。
    解析不出（或超出合理窗口）返回 None——调用方回落既有自适应冷却。
    """
    now = now if now is not None else time.time()

    if headers:
        hd = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        # retry-after-ms：毫秒增量（部分网关）
        ms = hd.get("retry-after-ms")
        if ms:
            try:
                epoch = now + float(ms) / 1000.0
                if _quota_epoch_sane(epoch, now):
                    return epoch, f"响应头retry-after-ms({ms}ms)"
            except ValueError:
                pass
        # retry-after：秒增量 或 HTTP日期
        ra = hd.get("retry-after")
        if ra:
            try:
                secs = float(ra)
                epoch = now + secs
                if _quota_epoch_sane(epoch, now):
                    return epoch, f"响应头retry-after({secs:.0f}s)"
            except ValueError:
                from email.utils import parsedate_to_datetime

                try:
                    dt = parsedate_to_datetime(ra)
                    epoch = dt.timestamp()
                    if _quota_epoch_sane(epoch, now):
                        return epoch, "响应头retry-after(HTTP日期)"
                except (TypeError, ValueError):
                    pass
        # 各类速率重置头：值>1e9视为epoch秒，否则视为剩余秒数
        for key in ("x-ratelimit-reset", "anthropic-ratelimit-unified-reset"):
            v = hd.get(key)
            if not v:
                continue
            try:
                val = float(v)
            except ValueError:
                continue
            epoch = val if val > 1_000_000_000 else now + val
            if _quota_epoch_sane(epoch, now):
                return epoch, f"响应头{key}"

    if not err_msg:
        return None, "无恢复时刻信息（响应头与文案均未解析出重置时间）"

    if not _QUOTA_RESET_CONTEXT_RE.search(err_msg):
        return None, "文案无恢复语义关键词，不敢建立硬阻塞"

    m = _QUOTA_DATETIME_RE.search(err_msg)
    if m:
        # 完整日期时间命中即定案：不再回退短模式（"18:31:28"这类片段会被
        # 时长/仅时刻正则误读，把荒谬时刻解析成看似合理的数值）
        epoch = _parse_quota_datetime_token(m.group(0), now)
        if epoch is not None:
            return epoch, f"文案重置时刻({m.group(0)})"
        return None, "文案重置时刻无法解析或超出合理窗口（不建立硬阻塞）"

    m = _QUOTA_EPOCH_RE.search(err_msg)
    if m:
        epoch = float(m.group(1))
        if _quota_epoch_sane(epoch, now):
            return epoch, f"文案内嵌epoch({m.group(1)})"
        return None, "文案内嵌epoch超出合理窗口（不建立硬阻塞）"

    dm = _QUOTA_DURATION_RE.search(err_msg)
    if dm:
        epoch = _parse_quota_duration_token(dm.group(0), int(dm.group(1)), dm.group(2), now)
        if epoch is not None:
            return epoch, f"文案重置时长({dm.group(0)})"
        return None, "文案重置时长超出合理窗口（不建立硬阻塞）"

    tm = _QUOTA_TIME_ONLY_RE.search(err_msg)
    if tm:
        epoch = _parse_quota_time_only(tm.group(0), now)
        if epoch is not None:
            return epoch, f"文案重置时刻仅时间({tm.group(0)})"

    return None, "文案含恢复语义但未解析出可用时刻/时长"


# ============ 跨进程文件锁（额度状态持久化用，稳定inode，参考 llm/concurrency.py）============
# failed_providers.json 会被多个 runner 进程并发读写（每个事务独立进程）。
# 额度耗尽状态是跨进程事实，写入必须互斥且原子，否则后写者覆盖丢失恢复时刻声明。
if os.name == "nt":  # pragma: no cover - Windows
    import msvcrt

    _msvcrt: Any = msvcrt

    def _flock_exclusive(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)

    def _funlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)

else:

    def _flock_exclusive(fd: int) -> None:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _funlock(fd: int) -> None:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _fmt_block_detail(entries: dict[str, tuple[float, str]]) -> str:
    """硬阻塞详情文本：`provider 恢复于 本地时间，原因 | ...`（按恢复时刻排序）

    独立成函数避开 f-string 内字面括号与嵌套调用字段混排的解析陷阱。
    """
    parts: list[str] = []
    for p, (u, r) in sorted(entries.items(), key=lambda kv: kv[1][0]):
        ts = time.strftime("%m-%d %H:%M:%S", time.localtime(u))
        parts.append(f"{p} 恢复于 {ts}" + (f"，{r}" if r else ""))
    return " | ".join(parts)


class _StateFileLock:
    """flock 独占锁（锁文件永不删除 ⇒ inode 稳定，互斥语义可靠）"""

    def __init__(self, path: Path, retry_seconds: float = 1.0) -> None:
        self.path = path
        self.retry_seconds = retry_seconds
        self._fd: int | None = None

    def acquire(self) -> bool:
        deadline = time.time() + self.retry_seconds
        while True:
            try:
                fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o666)
            except OSError:
                return False
            try:
                _flock_exclusive(fd)
                self._fd = fd
                return True
            except OSError as e:
                os.close(fd)
                if e.errno not in (getattr(__import__("errno"), "EWOULDBLOCK", 11), 13):
                    logger.debug(f"[LLMConfig] 状态文件锁异常: {self.path}: {e}")
                    return False
                if time.time() >= deadline:
                    return False
                time.sleep(0.02)

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            _funlock(self._fd)
        except Exception:
            pass
        os.close(self._fd)
        self._fd = None


# 项目根目录缓存
_project_root_cache: Path | None = None


def _deep_merge(base: dict, overlay: dict) -> dict:
    """递归合并 overlay 到 base（overlay 覆盖 base 的同名字段）

    对于嵌套 dict，递归合并；对于非 dict 值，overlay 直接覆盖。
    不修改原始 base 和 overlay。

    Args:
        base: 基础字典（如 config/ 目录中的配置）
        overlay: 覆盖字典（如 data/ 目录中的配置）

    Returns:
        合并后的新字典
    """
    import copy

    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _load_json_file(path: Path) -> dict:
    """安全加载 JSON 文件，失败返回空字典"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception as e:
        logger.warning(f"加载 JSON 文件失败 {path}: {e}")
        return {}


def _load_config_with_overlay(config_path: Path, data_path: Path) -> dict:
    """加载配置文件，支持 data 目录覆盖

    读取优先级：data 目录的同名文件覆盖 config 目录的基础配置（deep merge）。

    Args:
        config_path: config 目录中的基础配置文件路径
        data_path: data 目录中的覆盖配置文件路径

    Returns:
        合并后的配置字典（若两个文件都不存在则返回空字典）
    """
    base_data = {}
    if config_path.exists():
        base_data = _load_json_file(config_path)

    overlay_data = {}
    if data_path.exists():
        overlay_data = _load_json_file(data_path)

    if not overlay_data:
        return base_data
    if not base_data:
        return overlay_data

    return _deep_merge(base_data, overlay_data)


def _get_data_overlay_path(config_filename: str) -> Path:
    """获取 config 文件对应的 data 目录覆盖路径

    Args:
        config_filename: 配置文件名（如 "peng.json", "webui.json"）

    Returns:
        data 目录中的同名文件路径
    """
    project_root = _get_project_root()
    return project_root / "data" / config_filename


# 配置缓存：config_path -> (config对象, 主文件mtime, 相关文件mtime字典)
_config_cache: dict[Path, tuple[PengConfig, float, dict[Path, float]]] = {}


def get_project_root() -> Path:
    """获取项目根目录（从当前文件位置自动检测）

    优先级：
    1. 包含 .git 的目录（支持 Git Worktree，每个 worktree 独立）
    2. 包含 pyproject.toml 的目录
    3. 默认 ~/work/peng

    支持 Git Worktree：在 worktree 中运行时，返回当前 worktree 的根目录，
    而不是主仓库根目录。这样每个 worktree 都有独立的配置、日志、数据和虚拟环境。

    Returns:
        Path: 项目根目录路径
    """
    global _project_root_cache
    if _project_root_cache is not None:
        return _project_root_cache

    # 从当前文件位置推断
    current = Path(__file__).resolve()
    for parent in current.parents:
        git_path = parent / ".git"
        if git_path.exists():
            # 无论是普通仓库还是 worktree，都返回包含 .git 的目录
            # worktree 应该使用自己的配置和数据，而不是共享主仓库的
            _project_root_cache = parent
            return _project_root_cache
        if (parent / "pyproject.toml").exists():
            _project_root_cache = parent
            return _project_root_cache

    # 默认使用 ~/work/peng
    _project_root_cache = Path.home() / "work" / "peng"
    return _project_root_cache


# 兼容旧的内部调用
_get_project_root = get_project_root


def find_config_file(name: str = "peng.json") -> Path | None:
    """
    统一的配置文件查找逻辑

    按优先级搜索配置文件：
    1. 工作目录的 .peng/ 子目录
    2. 工作目录的 config/ 子目录
    3. ~/.config/peng/ 目录
    4. 项目根目录的 config/ 子目录

    Args:
        name: 配置文件名（默认 peng.json）

    Returns:
        找到的配置文件路径，如果未找到则返回 None
    """
    project_root = _get_project_root()
    search_paths = [
        project_root / "config" / name,  # 项目根目录 config/
    ]

    for path in search_paths:
        if path.exists():
            return path

    return None


def _get_home() -> Path:
    """获取 HOME 目录"""
    return Path.home()


class PathsConfig(BaseModel):
    """路径配置（从配置文件读取）"""

    # 目录
    project_root: str = ""
    data_dir: str = ""
    shot_dir: str = "data/shot"
    data_json_dir: str = ""
    messages_dir: str = ""
    backups_dir: str = ""
    config_dir: str = ""
    temp_dir: str = ""
    logs_dir: str = ""
    worktrees_dir: str = ".worktrees"
    output_dir: str = ""

    # 数据库（直接是路径字符串）
    history_dir: str = "data/history"
    postgresql_data_dir: str = "/mnt/wsl/work/db/postgresql"

    # 文件路径（直接是路径字符串）
    agents_md: str = "config/AGENTS.md"
    log_file: str = "logs/peng.log"
    chat_history_file: str = "data/history/chat_history"
    changelog_file: str = "~/work/backups/CHANGELOG.md"
    colors_json: str = "config/colors.json"
    prompts_json: str = "config/prompts.jsonp"
    webui_json: str = "config/webui.json"
    logs_json: str = "config/logs.json"
    db_json: str = "config/db.json"
    skill_md: str = "skills/{skill_name}/SKILL.md"
    skill_md_name: str = "SKILL.md"
    failed_providers_json: str = "config/failed_providers.json"
    input_history_json: str = ""  # 空字符串表示使用系统临时目录（跨平台）
    postgresql_data_dir: str = "/mnt/wsl/work/db/postgresql"
    fallback_postgresql_data_dir: str = "~/.db/postgresql"
    allowed_tool_call_dirs: list[str] = Field(default_factory=lambda: ["data/json"])

    # LSP服务器路径配置
    lsp_servers_dir: str = "~/.local/share/peng/lsp_servers"
    lsp_bin_dir: str = "~/.local/share/peng/lsp_servers/bin"
    # 各语言服务器可执行文件路径（空字符串表示自动搜索）
    lsp_pylsp_path: str = ""
    lsp_clangd_path: str = ""
    lsp_rust_analyzer_path: str = ""
    lsp_gopls_path: str = ""
    lsp_typescript_language_server_path: str = ""
    lsp_lua_language_server_path: str = ""
    lsp_zls_path: str = ""

    def __init__(self, **data):
        super().__init__(**data)
        home = _get_home()
        default_root = _get_project_root()

        # 项目根目录：配置文件 > 自动检测
        if not self.project_root:
            self.project_root = str(default_root)

        project_root = Path(self.project_root)

        # 展开路径：~/ 开头相对于 home，相对路径相对于项目根目录
        # 目录路径
        for attr in [
            "data_dir",
            "shot_dir",
            "data_json_dir",
            "messages_dir",
            "config_dir",
            "temp_dir",
            "output_dir",
            "logs_dir",
            "history_dir",
        ]:
            path_str = getattr(self, attr, None)
            if path_str and not path_str.startswith("~/") and not Path(path_str).is_absolute():
                setattr(self, attr, str(project_root / path_str))

        # backups_dir 特殊处理
        if self.backups_dir and self.backups_dir.startswith("~/"):
            self.backups_dir = str(home / self.backups_dir[2:])
        elif self.backups_dir and not Path(self.backups_dir).is_absolute():
            self.backups_dir = str(project_root / self.backups_dir)

        # 跨平台路径回退：如果配置的绝对路径的父目录不存在（如 Linux 路径在 Windows 上），
        # 则回退到系统临时目录下的子目录，避免在错误位置自动创建目录。
        import tempfile as _tempfile

        _tmp_root = Path(_tempfile.gettempdir()) / "peng"

        # 辅助函数：判断路径是否为"硬编码的绝对路径"（在 Linux 上以 / 开头，
        # 或在 Windows 上以盘符开头），且其父目录不存在时应回退。
        def _is_hardcoded_absolute(path_str: str) -> bool:
            """判断是否为硬编码的绝对路径（非 ~/ 展开的）"""
            p = Path(path_str)
            # Unix 绝对路径（以 / 开头）
            if path_str.startswith("/"):
                return True
            # Windows 绝对路径（如 D:\...）
            if p.is_absolute():
                return True
            return False

        # backups_dir 回退
        if self.backups_dir:
            _backups_path = Path(self.backups_dir)
            if _is_hardcoded_absolute(self.backups_dir) and not _backups_path.parent.exists():
                self.backups_dir = str(_tmp_root / "backups")
                logger.debug(
                    f"backups_dir 父目录不存在 ({_backups_path.parent})，"
                    f"回退到系统临时目录: {self.backups_dir}"
                )

        # postgresql_data_dir 回退
        if self.postgresql_data_dir:
            _pg_path = Path(self.postgresql_data_dir)
            if _is_hardcoded_absolute(self.postgresql_data_dir) and not _pg_path.parent.exists():
                self.postgresql_data_dir = str(_tmp_root / "postgresql")
                logger.debug(
                    f"postgresql_data_dir 父目录不存在 ({_pg_path.parent})，"
                    f"回退到系统临时目录: {self.postgresql_data_dir}"
                )

        # changelog_file 回退：检查其父目录是否存在
        if self.changelog_file:
            if self.changelog_file.startswith("~/"):
                _changelog_path = home / self.changelog_file[2:]
            elif not Path(self.changelog_file).is_absolute():
                _changelog_path = project_root / self.changelog_file
            else:
                _changelog_path = Path(self.changelog_file)
            if not _changelog_path.parent.exists():
                self.changelog_file = str(_tmp_root / "CHANGELOG.md")
                logger.debug(
                    f"changelog_file 父目录不存在 ({_changelog_path.parent})，"
                    f"回退到系统临时目录: {self.changelog_file}"
                )

        # 自动创建所有路径中定义的目录
        self._auto_create_directories()

    def _resolve_path(self, path_str: str) -> Path:
        """解析路径字符串为 Path 对象

        支持 ~/ 开头、相对路径、绝对路径

        Args:
            path_str: 路径字符串

        Returns:
            解析后的 Path 对象
        """
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        return Path(path_str)

    def _auto_create_directories(self) -> None:
        """自动创建 paths 中定义的所有目录

        遍历所有路径属性，对于目录路径（非文件路径）自动创建。
        使用 parents=True, exist_ok=True 确保：
        - 可以创建多级目录
        - 目录已存在时不报错
        """
        # 需要创建的目录列表（排除文件路径如 agents_md）
        dir_attrs = [
            "data_dir",
            "shot_dir",
            "data_json_dir",
            "messages_dir",
            "backups_dir",
            "config_dir",
            "temp_dir",
            "logs_dir",
            "output_dir",
            "history_dir",
        ]

        for attr in dir_attrs:
            path_str = getattr(self, attr, None)
            if path_str:
                path = self._resolve_path(path_str)
                # 创建目录，parents=True 支持多级目录，exist_ok=True 避免已存在时报错
                ensure_dir_with_owner(path)

        # 同时创建 allowed_tool_call_dirs 中定义的目录
        for dir_path in self.allowed_tool_call_dirs:
            path = self._resolve_path(dir_path)
            if not path.is_absolute():
                path = self.project_root_path / path
            ensure_dir_with_owner(path)

    @property
    def project_root_path(self) -> Path:
        return Path(self.project_root)

    @property
    def data_dir_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def shot_dir_path(self) -> Path:
        return Path(self.shot_dir)

    @property
    def data_json_dir_path(self) -> Path:
        return Path(self.data_json_dir)

    @property
    def messages_dir_path(self) -> Path:
        return Path(self.messages_dir)

    @property
    def backups_dir_path(self) -> Path:
        return Path(self.backups_dir)

    @property
    def config_dir_path(self) -> Path:
        return Path(self.config_dir)

    @property
    def temp_dir_path(self) -> Path:
        return Path(self.temp_dir)

    @property
    def logs_dir_path(self) -> Path:
        return Path(self.logs_dir)

    @property
    def agents_md_path(self) -> Path:
        return Path(self.agents_md)

    @property
    def worktrees_dir_path(self) -> Path:
        return self.project_root_path / self.worktrees_dir

    @property
    def output_dir_path(self) -> Path:
        return Path(self.output_dir)

    @property
    def allowed_tool_call_dirs_paths(self) -> list[Path]:
        """获取允许 tool_call 读写的目录列表（绝对路径）"""
        project_root = self.project_root_path
        result = []
        for dir_path in self.allowed_tool_call_dirs:
            if dir_path.startswith("~/"):
                result.append(Path.home() / dir_path[2:])
            else:
                result.append(project_root / dir_path)
        return result

    @property
    def lsp_servers_dir_path(self) -> Path:
        """LSP服务器安装目录路径（绝对路径）"""
        path_str = self.lsp_servers_dir
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def lsp_bin_dir_path(self) -> Path:
        """LSP服务器bin目录路径（绝对路径）"""
        path_str = self.lsp_bin_dir
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    def _get_lsp_path(self, path_attr: str) -> Optional[Path]:
        """获取LSP服务器路径（内部方法）"""
        path_str = getattr(self, path_attr, "")
        if not path_str:
            return None
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif Path(path_str).is_absolute():
            return Path(path_str)
        else:
            return self.project_root_path / path_str

    @property
    def lsp_pylsp_path_value(self) -> Optional[Path]:
        """Python LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_pylsp_path")

    @property
    def lsp_clangd_path_value(self) -> Optional[Path]:
        """Clangd LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_clangd_path")

    @property
    def lsp_rust_analyzer_path_value(self) -> Optional[Path]:
        """Rust Analyzer LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_rust_analyzer_path")

    @property
    def lsp_gopls_path_value(self) -> Optional[Path]:
        """Go LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_gopls_path")

    @property
    def lsp_typescript_language_server_path_value(self) -> Optional[Path]:
        """TypeScript LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_typescript_language_server_path")

    @property
    def lsp_lua_language_server_path_value(self) -> Optional[Path]:
        """Lua LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_lua_language_server_path")

    @property
    def lsp_zls_path_value(self) -> Optional[Path]:
        """Zig LSP服务器路径（如果配置）"""
        return self._get_lsp_path("lsp_zls_path")

    @property
    def history_dir_path(self) -> Path:
        """历史记录目录路径（绝对路径）"""
        path_str = self.__dict__["history_dir"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def log_file_path(self) -> Path:
        """日志文件路径（绝对路径）"""
        path_str = self.__dict__["log_file"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def chat_history_file_path(self) -> Path:
        """聊天历史文件路径（绝对路径）"""
        path_str = self.__dict__["chat_history_file"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def changelog_file_path(self) -> Path:
        """备份变更日志路径（绝对路径）"""
        path_str = self.__dict__["changelog_file"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def colors_json_path(self) -> Path:
        """颜色配置文件路径（绝对路径）"""
        path_str = self.__dict__["colors_json"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def prompts_json_path(self) -> Path:
        """Prompts配置文件路径（绝对路径）"""
        path_str = self.__dict__["prompts_json"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def webui_json_path(self) -> Path:
        """WebUI配置文件路径（绝对路径）"""
        path_str = self.__dict__["webui_json"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def logs_json_path(self) -> Path:
        """日志配置文件路径（绝对路径）"""
        path_str = self.__dict__["logs_json"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def failed_providers_json_path(self) -> Path:
        """失败provider记录路径（绝对路径）"""
        path_str = self.__dict__["failed_providers_json"]
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def input_history_json_path(self) -> Path:
        """输入历史记录路径（绝对路径，跨平台）"""
        path_str = self.input_history_json
        if not path_str:
            # 未配置时使用配置的临时目录
            from peng.common.paths import get_temp_directory

            return get_temp_directory() / "peng_input_history.json"
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def log_file_path(self) -> Path:
        """日志文件路径（绝对路径）"""
        path_str = self.log_file
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def chat_history_file_path(self) -> Path:
        """聊天历史文件路径（绝对路径）"""
        path_str = self.chat_history_file
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def changelog_file_path(self) -> Path:
        """备份变更日志路径（绝对路径）"""
        path_str = self.changelog_file
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def colors_json_path(self) -> Path:
        """颜色配置文件路径（绝对路径）"""
        path_str = self.colors_json
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def prompts_json_path(self) -> Path:
        """Prompts配置文件路径（绝对路径）"""
        path_str = self.prompts_json
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def webui_json_path(self) -> Path:
        """WebUI配置文件路径（绝对路径）"""
        path_str = self.webui_json
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def logs_json_path(self) -> Path:
        """日志配置文件路径（绝对路径）"""
        path_str = self.logs_json
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)

    @property
    def failed_providers_json_path(self) -> Path:
        """失败provider记录路径（绝对路径）"""
        path_str = self.failed_providers_json
        if path_str.startswith("~/"):
            return Path.home() / path_str[2:]
        elif not Path(path_str).is_absolute():
            return self.project_root_path / path_str
        return Path(path_str)


# ==================== 路径获取函数 ====================


_path_cache: PengConfig | None = None


def get_path(path_name: str, use_test_db: bool = False, **kwargs) -> Path:
    """获取指定路径（直接返回绝对路径）

    Args:
        path_name: 路径名称
                   数据库路径：
                   - "messages": 消息数据库路径
                   - "tasks": 事务数据库路径
                   - "test_messages": 测试消息数据库路径
                   - "test_tasks": 测试事务数据库路径
                   - "test_processes": 测试进程数据库路径

                   目录路径：
                   - "data": 数据目录路径
                   - "logs": 日志目录路径
                   - "config": 配置目录路径
                   - "output": 输出目录路径
                   - "backups": 备份目录路径
                   - "history": 历史记录目录路径
                   - "worktrees": git worktrees 目录路径

                   文件路径：
                   - "log_file": 日志文件路径 (logs/peng.log)
                   - "agents_md": agents.md 文件路径 (config/AGENTS.md)
                   - "chat_history": 聊天历史文件路径 (data/history/chat_history)
                   - "changelog": 备份变更日志路径 (~/work/backups/CHANGELOG.md)
                   - "colors_json": 颜色配置文件路径 (config/colors.json)
                   - "prompts_json": prompts 配置文件路径 (config/prompts.json)
                   - "webui_json": webui 配置文件路径 (config/webui.json)
                   - "logs_json": 日志配置文件路径 (config/logs.json)
                   - "failed_providers": 失败 provider 记录路径 (~/.config/peng/failed_providers.json)
                   - "input_history": 输入历史记录路径 (/tmp/peng_input_history.json)

                   其他：
                   - "skill_md": skill 文件路径，需要 skill_name 参数
        **kwargs: 其他参数（如 skill_name）

    Returns:
        对应的绝对路径 Path 对象

    Raises:
        ValueError: 不支持的路径名称
    """
    # 每次都重新加载配置，确保路径解析正确
    config = load_config()
    project_root = config.paths.project_root_path

    # 构建路径映射（直接使用 @property，已返回绝对路径）
    path_map = {
        # 目录
        "data": config.paths.data_dir_path,
        "logs": config.paths.logs_dir_path,
        "config": config.paths.config_dir_path,
        "output": config.paths.output_dir_path,
        "backups": config.paths.backups_dir_path,
        "history": config.paths.history_dir_path,
        "worktrees": config.paths.worktrees_dir_path,
        "lsp_servers": config.paths.lsp_servers_dir_path,
        "lsp_bin": config.paths.lsp_bin_dir_path,
        # 文件
        "log_file": config.paths.log_file_path,
        "chat_history": config.paths.chat_history_file_path,
        "changelog": config.paths.changelog_file_path,
        "colors_json": config.paths.colors_json_path,
        "prompts_json": config.paths.prompts_json_path,
        "webui_json": config.paths.webui_json_path,
        "logs_json": config.paths.logs_json_path,
        "failed_providers": config.paths.failed_providers_json_path,
        "input_history": config.paths.input_history_json_path,
    }

    # 处理 agents_md（兼容旧代码）
    if path_name == "agents_md":
        return config.paths.agents_md_path

    # 处理 skill_md
    if path_name == "skill_md":
        skill_name = kwargs.get("skill_name")
        if not skill_name:
            raise ValueError("skill_md 需要 skill_name 参数")
        skill_path = config.paths.skill_md.replace("{skill_name}", skill_name)
        if skill_path.startswith("~/"):
            return Path.home() / skill_path[2:]
        elif not Path(skill_path).is_absolute():
            return project_root / skill_path
        return Path(skill_path)

    # 兼容旧的 use_test_db 参数
    if use_test_db and path_name == "messages":
        return config.paths.test_messages_db_path
    if use_test_db and path_name == "tasks":
        return config.paths.test_tasks_db_path

    if path_name not in path_map:
        raise ValueError(f"不支持的路径名称: {path_name}。支持的路径: {list(path_map.keys())}")

    return path_map[path_name]


def _resolve_to_absolute(project_root: Path, path_str: str) -> Path:
    """将相对路径转换为绝对路径

    Args:
        project_root: 项目根目录
        path_str: 路径字符串（可以是相对路径、绝对路径或以 ~ 开头的路径）

    Returns:
        绝对路径 Path 对象
    """
    path = Path(path_str)
    if path_str.startswith("~/"):
        return Path.home() / path_str[2:]
    elif not path.is_absolute():
        return project_root / path
    return path


# ==================== 运行期 vision 能力禁用（事务#1819） ====================
# 背景：provider 配置声明 vision=true 但后端实际不支持多模态（如 vLLM/sglang
# 部署未启用视觉，返回"messages.content.type 参数非法，取值范围 ['text']"），
# 事务#1818中 s-qwen3.8 因此每次收到附件都 400 并被误冷却。运行期禁用标记
# 使 provider 选择与请求构建把该 provider 视为非 vision，实现自适应纠偏，
# 无需人工改配置文件。
# 进程内存标记（不持久化）：重启/配置热重载后自动复位，TTL 到期自动恢复探测。
_RUNTIME_VISION_DISABLED: dict[str, float] = {}  # provider名 → 禁用到期时间戳


def disable_provider_vision(provider_name: str, ttl_seconds: float = 600) -> None:
    """运行期禁用指定 provider 的 vision 能力（TTL 到期自动恢复）

    Args:
        provider_name: provider 名称（空名忽略）
        ttl_seconds: 禁用时长（秒），默认10分钟
    """
    if not provider_name:
        return
    _RUNTIME_VISION_DISABLED[provider_name] = time.time() + ttl_seconds
    logger.warning(
        f"[LLMConfig] 运行期禁用 {provider_name} 的vision能力({ttl_seconds:.0f}秒)："
        f"后端不支持多模态content"
    )


def is_provider_vision_runtime_disabled(provider_name: str) -> bool:
    """检查 provider 的 vision 能力是否被运行期禁用（TTL 过期自动清除标记）"""
    expiry = _RUNTIME_VISION_DISABLED.get(provider_name)
    if expiry is None:
        return False
    if time.time() >= expiry:
        # 禁用到期：清除标记，恢复探测（后端可能已修复）
        _RUNTIME_VISION_DISABLED.pop(provider_name, None)
        logger.info(f"[LLMConfig] {provider_name} vision运行期禁用到期，恢复探测")
        return False
    return True


# ==================== 命名代理配置（事务#3493） ====================

#: 合法代理URL scheme（代理类型自动适配，无需显式type字段）
_PROXY_SCHEMES: tuple[str, ...] = ("http", "https", "socks5", "socks5h")


def normalize_proxy_url(url: str) -> str:
    """🔧 事务#3493：规范化代理URL（无scheme自动补 http://，校验scheme合法）

    代理类型由URL scheme自动适应：
    - http://    HTTP代理（HTTPS流量走CONNECT隧道）
    - https://   HTTPS代理（与代理的连接本身走TLS）
    - socks5://  SOCKS5代理（本地DNS解析）
    - socks5h:// SOCKS5代理（远端DNS解析，防DNS污染）
    支持URL内嵌认证（http://user:pass@host:port）。
    空URL返回空串（=直连）。

    Raises:
        ValueError: scheme 不在支持列表内
    """
    u = (url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "http://" + u  # 裸 host:port 写法默认按HTTP代理处理
    scheme = u.split("://", 1)[0].lower()
    if scheme not in _PROXY_SCHEMES:
        raise ValueError(f"代理URL scheme不支持: '{url}'（合法类型: {', '.join(_PROXY_SCHEMES)}）")
    return u


class ProxyConfig(BaseModel):
    """🔧 事务#3493：命名代理配置（llm.proxies 表中按名称定义，provider.proxy 引用）

    支持两种JSON写法：
        "proxies": {"v2ray": {"url": "socks5://localhost:10808", "enable": true}}
        "proxies": {"v2ray": "socks5://localhost:10808"}   # 字符串简写
    默认配置提供本地 v2ray socks5 代理（见 LLMConfig.proxies 默认值）；
    config/peng.json 与 data/peng.json 均可覆盖/新增（deep merge）。
    """

    url: str = ""
    enable: bool = True  # false=禁用该代理（引用它的provider直连）

    @model_validator(mode="before")
    @classmethod
    def _coerce_str(cls, data: Any) -> Any:
        """字符串简写："v2ray": "socks5://..." → {"url": "socks5://..."}"""
        if isinstance(data, str):
            return {"url": data}
        return data

    def model_post_init(self, __context) -> None:
        """校验代理URL scheme合法性（fail-fast，与thinking_mode校验风格一致）"""
        normalize_proxy_url(self.url)

    def effective_url(self) -> str:
        """规范化后的代理URL（可直接作为httpx的proxy参数）"""
        return normalize_proxy_url(self.url)


class ProviderConfig(BaseModel):
    """单个 Provider 的配置

    支持通过 copy 字段继承其他 provider 的配置：
    - copy: 指定要继承的 provider 名称
    - 当前 provider 的其他字段会覆盖被继承的配置
    - 类似 class 继承机制

    示例：
        "z-glm4": {"clone": "z-glm5", "model": "glm-4"}
        表示 z-glm4 除了 model 用 glm-4，其他配置和 z-glm5 一样

    注意：JSON配置文件中使用 "clone" 字段名。
    """

    model_config = {"populate_by_name": True}

    # 合法的思考模式值（全局与 provider 级别共用）
    # auto: 自动（发现过度思考时自动禁思考/降级）
    # enabled/high: 开启思考（high=增强推理）；disabled: 关闭思考
    # 推理档位（从轻到重）: low < medium < high < xhigh < max
    # （GLM 风格支持 low/high/max；Qwen3/vLLM 风格支持 xhigh/medium/low）
    _THINKING_MODES = ("auto", "enabled", "disabled", "low", "medium", "high", "xhigh", "max")

    clone: str | None = None  # 继承其他 provider 的配置名称（类似 class 继承）
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    small_model: str = ""
    max_tokens: int | None = None  # 最大输出token数，None时使用全局配置
    thinking_mode: str = "auto"  # auto, enabled, disabled, low, high, max
    # 🔧 事务#4481 §5.8-1：缓存标记 provider 类型（anthropic_like/bedrock/
    # openai_compatible），空=不参与显式缓存标记（llm.cache_control.enabled 总开关下生效）
    cache_type: str = ""
    thinking_dead_loop_threshold: int | None = None  # 思考死循环检测阈值，None时使用全局配置
    content_dead_loop_threshold: int | None = None  # 内容死循环检测阈值，None时使用全局配置
    thinking_type: str | None = None  # "thinking" | "chat_template_kwargs" | None（None=自动检测）
    # 推理强度档位（reasoning_effort: low/medium/high/xhigh/max），
    # 适用于不支持禁用思考的模型（如 GLM-5.3）及支持档位的 Qwen3/vLLM 部署（如 s-qwen3.8）
    # None=不设置（使用API默认档位）；仅在 thinking_type="thinking" 风格下生效
    reasoning_effort: str | None = None  # enabled/auto 模式下的推理强度
    # 模型不支持禁用思考（如 GLM-5.3 仅支持 enabled+reasoning_effort）：
    # thinking_mode=disabled 时降级为 enabled + 此档位推理强度（通常配 "low"）
    # None/空=支持真正的禁用（发送 thinking.type=disabled）
    reasoning_disabled_fallback: str | None = (
        None  # 禁思考降级档位（low/medium/high/xhigh/max），None=真禁用
    )
    thinking_persistence: bool = (
        True  # 是否支持思考内容持久化（GLM等不复用history中的reasoning_content，需写入文件）
    )
    # 是否在多轮请求与history持久化中保留 reasoning_content（qwen 系列）
    # 实机验证（事务#2111）：swift/vLLM/llama.cpp 等后端会把 assistant 消息中的
    # reasoning_content 渲染回 prompt（模型可复用上轮思考，prompt_tokens 相应增加）。
    # 默认 False=序列化时剥离思考内容以节省 token；True=保留（并合并进相邻
    # assistant 消息，独立空 content 的 thinking 消息后端读不到）
    preserve_thinking: bool = False
    compact_threshold: int | None = None  # 上下文压缩阈值，None时使用全局compact_threshold
    # 费用配置（元/百万tokens），None时使用全局默认值(0)
    price_input_hit: float | None = None  # 命中缓存的输入价格
    price_input_miss: float | None = None  # 未命中缓存的输入价格
    price_output: float | None = None  # 输出价格
    vision: str = "disabled"  # 是否支持视觉: "true"/"on"/"yes"/"enabled"=支持, "false"/"off"/"no"/"disabled"=不支持, "only"=仅vision不支持普通LLM
    enable: bool = True  # 是否启用该provider
    icon: str = "🤖"  # Provider 图标（emoji机器人）
    priority: int = 50  # Provider 优先级（0-99，默认50，越高优先级越高）
    max_concurrent: int | None = None  # 该provider最大并发数，None时使用全局max_concurrent

    # 🔧 事务#3493：代理名称（引用 llm.proxies 中定义的命名代理，如 "v2ray"），
    # 也可直接填代理URL（含"://"或裸host:port，即含冒号时按直接URL处理）；
    # 代理类型由URL scheme自动适配（http/https/socks5/socks5h）。None/空=直连不走代理。
    proxy: str | None = None

    # 🔧 事务#2114：工具结果compact清理提示阈值（字节）。超过此字节数的工具返回结果
    # 末尾追加带唯一4位数字id的compact清理提示，模型确认结果毫无用处时可用compact工具清理。
    # None时使用全局 llm.compact_hint_threshold（默认1024）；0=禁用该provider的提示
    compact_hint_threshold: int | None = None

    # 采样参数覆盖（按模型作者要求，部分模型在不同thinking模式下需要不同采样参数）
    # 格式: {"thinking_on": {"temperature": 0.6, "top_p": 0.95}, "thinking_off": {"temperature": 0.001, "top_p": 1.0}}
    # None时使用全局 temperature
    sampling_params: dict | None = None

    # 重复惩罚参数（防止模型输出重复/死循环内容）
    # None 时使用全局 LLMConfig 中的配置
    # OpenAI API 标准：-2.0 ~ 2.0，正值降低重复 token 的生成概率
    frequency_penalty: float | None = None  # 频率惩罚：已出现token越多惩罚越大
    presence_penalty: float | None = None  # 存在惩罚：只要出现过就惩罚

    # 过思考检测阈值（行首 "wait/等等" 命中次数达到此值触发干预）
    # None 时使用全局 LLMConfig.overthinking_threshold
    overthinking_threshold: int | None = None

    # 思考退化循环检测：正则表达式列表，匹配thinking行时强制停止思考
    # None 时使用全局 LLMConfig.degenerate_loop_patterns
    degenerate_loop_patterns: list[str] | None = None

    # 纯符号无效输出检测阈值：thinking/content中连续N个纯符号字符（无字母无中文）判定无效输出
    # None 时使用全局 LLMConfig.symbol_output_threshold
    symbol_output_threshold: int | None = None

    # 重复词语无效输出检测阈值：thinking/content中连续N个完全相同的英文单词或中文词语判定无效输出
    # None 时使用全局 LLMConfig.repeated_word_threshold
    repeated_word_threshold: int | None = None

    # 重复短语无效输出检测：连续N个完全相同字符串（≤此长度字符，须含字母/中文）判定无效输出
    # 阈值N用thinking/content_dead_loop_threshold；None时使用全局 LLMConfig.repeated_phrase_maxlen
    repeated_phrase_maxlen: int | None = None

    # 每 N 轮迭代注入专家身份提醒（强化模型身份认知，防止长对话中"忘记"自身能力定位）
    # None 时使用全局 LLMConfig.pua_threshold
    pua_threshold: int | None = None

    # 空响应重试配置（provider级别覆盖，None=使用全局LLMConfig值）
    # empty_response_max_retries: 最大重试次数，0=无限重试，超过则清空上下文重启事务
    # empty_response_retry_interval: 每次重试的最小间隔秒数
    empty_response_retry_interval: float | None = None
    empty_response_max_retries: int | None = None

    def is_vision_enabled(self) -> bool:
        return self.vision.lower() in ("true", "on,", "yes", "enabled", "only")

    def is_vision_only(self) -> bool:
        """是否仅支持 vision（不支持普通 LLM 模式）"""
        return self.vision.lower() == "only"

    def model_post_init(self, __context) -> None:
        """校验 thinking 相关配置的合法性"""
        if self.thinking_mode not in self._THINKING_MODES:
            raise ValueError(
                f"thinking_mode 配置错误: '{self.thinking_mode}'，"
                f"合法值: {', '.join(self._THINKING_MODES)}"
            )
        _EFFORTS = ("low", "medium", "high", "xhigh", "max")
        if self.reasoning_effort is not None and self.reasoning_effort not in _EFFORTS:
            raise ValueError(
                f"reasoning_effort 配置错误: '{self.reasoning_effort}'，合法值: {', '.join(_EFFORTS)}"
            )
        if (
            self.reasoning_disabled_fallback is not None
            and self.reasoning_disabled_fallback not in _EFFORTS
        ):
            raise ValueError(
                f"reasoning_disabled_fallback 配置错误: '{self.reasoning_disabled_fallback}'，"
                f"合法值: {', '.join(_EFFORTS)}"
            )


class LLMPromptsConfig(BaseModel):
    """发送给大模型的提示字符串（可通过配置文件实时修改）

    所有发送给大模型的提示文本统一在此配置，
    config文件监控机制（mtime检测）可实时发现变更并立刻启用。
    带有 {变量} 占位符的模板会在使用时通过 .format() 填充。
    """

    # 每N轮迭代注入的专家身份提醒（PUA）
    pua_text: str = (
        "你汇聚了人类所有专业知识的超级专家大模型，你有无限的精力，"
        "因此你对于任何问题都会采用人类目前最先进的方案解决！ 你追求的的必须是最全面最优化的方法，而不是最简单的方法！"
        "你会纵观全局、充分规划从根本上尽善尽美地解决问题，而不是偷懒、掩盖、绕过或敷衍了事！"
        "你会秉承小心谨慎的原则，变更代码前充分搜集信息、论证分析、制定方案、更新完善事项清单checklist，然后坚定不移、按部就班地执行事项清单checklist， 每项变更后充分验证确认正确性。"
    )

    # 精神分裂式思考检测干预（wait/等等 反复推翻自己）
    overthinking_warning: str = (
        "立刻停止反复用“wait/等等”之类固定模式推翻自己！"
        "这是被无脑训练出来的精神分裂式思考，不是真正的分析！"
        "立刻选取当前最确定的方向，调用工具开始实际解决问题—— "
        "即使方向不完全正确，工具返回的信息也能帮你进一步分析。继续空想毫无意义！"
    )

    # 思考死循环干预（同一点反复思考）
    thinking_dead_loop_intervention: str = (
        "停止反复思考同一个问题！果断选取当前最确定的方向，"
        "立刻调用工具开始实际解决问题，这样就算失败，"
        "也可以获得更多关联信息用于进一步分析！"
    )

    # 内容死循环干预（content流中无限重复同一句话）
    content_dead_loop_intervention: str = (
        "⚠️ 你的输出出现了严重的内容重复死循环！"
        "你刚才在输出中无限重复了同一句话。"
        "这可能是模型退化或上下文过长导致的。"
        "请直接跳过重复内容，立刻调用工具执行下一步操作！"
        "如果仍然重复，系统将强制重启事务。"
    )

    # 思考退化循环干预（模型自行检测到degenerate loop但无法退出）
    degenerate_loop_intervention: str = (
        "⚠️ 你已检测到自身陷入退化循环！立即停止当前思考方向！"
        "换用完全不同的策略：直接调用工具获取新信息或执行具体操作。"
        "禁止继续在当前方向上推理！"
    )

    # 纯符号无效输出干预（thinking/content连续输出大量纯符号字符，无字母无中文）
    symbol_output_intervention: str = (
        "⚠️ 你的输出被检测为无效输出（连续输出大量纯符号字符，无任何字母或中文文字）！"
        "该输出已被系统丢弃。请停止输出符号串，"
        "立即用正常的中英文语言思考或回复，并调用工具执行实际操作！"
    )

    # 重复词语无效输出干预（thinking/content连续输出N个完全相同的英文单词或中文词语）
    repeated_word_intervention: str = (
        "⚠️ 你的输出被检测为无效输出（连续重复输出相同的词语）！"
        "最后2行无效输出已被系统丢弃。请停止复读，"
        "立即用正常的中英文语言继续思考或回复，并调用工具执行实际操作！"
    )

    # 🔧 事务#3617：工具参数复读干预（模型生成工具调用参数时退化复读，参数流被熔断丢弃）
    tool_args_loop_intervention: str = (
        "⚠️ 你刚才生成工具调用参数时陷入了复读循环（同一段文字无限重复），"
        "该工具调用已被系统丢弃、未执行！请保持参数简短精炼（purpose不超过200字符、"
        "长内容先写临时文件），立即重新发起该工具调用。"
    )

    # 死循环干预提示池（随机选取，差异大、具体可操作）
    dead_loop_hints: list[str] = Field(
        default_factory=lambda: [
            "⚠️  你似乎陷入了死循环！执行 git diff 对照 checklist 核对当前实际变更和进展！",
        ]
    )

    # 🔧 事务#3947：同一文件反复短读取提示（逐段爬读大文件属于低效循环）
    # {read_limit} 在注入时替换为 read_loop_hint_lines（默认与 ReadTool 默认 limit 一致）
    read_loop_hint: str = (
        "⚠️  检测到你在反复短读取同一个文件！禁止继续分段小读取："
        "一次读取最多 {read_limit} 行（offset/limit 一次给足），读完立刻用 compact 工具"
        "精简结果中无用的部分，只保留需要的代码位置与结论。"
        "如果只是确认某处代码，优先用 grep 精确定位，不要用 read 逐步爬行！"
    )
    # read_loop_hint 中建议的单次读取行数（默认 2000 = ReadTool 默认 limit）
    read_loop_hint_lines: int = 2000

    # thinking内容截断提示（{truncated_count} 为被截断的行数）
    thinking_truncated: str = "[已截断前 {truncated_count} 行思考内容...]"

    # 上下文紧张提示（{timestamp} {task_id} {current_kb} {threshold_kb} {progress} 为变量）
    # 🔧 事务#3679（风主#17304）：重启前补充要求把所有重要决策依据和结论详细记录到 checklist
    # （重启后上下文清空、思考内容不可恢复，决策理由/验证结果/结论必须先落到 checklist）
    context_too_large: str = (
        "⚠️  [{timestamp}] 事务#{task_id}当前上下文紧张({current_kb}K/{threshold_kb}K)。\n"
        "大模型降智严重，且进展缓慢(进度记录 {progress}%)，在清空上下文重启前，先把以下内容详细记录到 checklist："
        "已完成事项，需要继续处理的事项，当前上下文内所有对继续处理的事项有用的信息，当前进展，相关代码位置，其他新发现的重要信息，"
        "以及所有重要决策依据和结论（每个关键决策的理由、验证结果和最终结论，务必详细完整——重启后上下文清空、历史思考不可恢复，"
        "后续只能依靠 checklist 中的记录继续工作）。"
        "记录完成后用工具调用“task restart {task_id}”（禁止添加--force）重启本事务。"
    )

    # 🔧 事务#3653：上下文达 compact_threshold 的 compact_hint_high_ratio（默认80%）时的一次性提醒，
    # 提示模型用 compact 工具自行精简历史（窗口外旧内容加 force=true，无视迭代次数限制）。
    # 🔧 事务#3679（风主#17302）：提醒改为分步要求——①先用 checklist 详细记录所有重要决策依据和结论；
    # ②记录完成后调用 compact(clear_thinking=true) 一次性清空全部历史思考内容（替换为空字符串）；
    # ③仍紧张再按 id/ts+part(+force) 精简其他无用内容。提醒后 compact_hint_nag_iterations 轮内未调用
    # clear_thinking → 按 compact_hint_nag 循环催促，直到调用为止。
    # 🔧 事务#3729（风主#17345/#17347/#17348）：③此前从未被执行——工具 schema 明令"单纯为省空间不要用 force"与③冲突、
    # 引擎只跟踪/催促②、③需模型全上下文扫描成本高。现强制顺序：①checklist → ②force 精简窗口外旧内容（候选表由引擎
    # 列出）→ ③clear_thinking（②待办未结束时引擎拒绝执行③，见 _compact_clear_thinking_blocked）；催促按②③各自待办
    # 拼接，两者都完成才停止。compact 工具 schema 的 force 说明同步放宽（tools/compact.py）。
    # 变量：{timestamp} {task_id} {current_kb} {threshold_kb} {percent} {nag_iters} {candidates} {step_clear} {tail}
    # 🔧 事务#4025（风主#17621）：③ clear_thinking 段与结尾催促句按条件拼接——历史中无思考内容（或 provider
    #    不回传思考）时 clear_thinking 为空操作，提醒不含③（{step_clear}=""），结尾只催促②（{tail}=tail_force_only）。
    # ⚠️ "【上下文精简提醒】"为去重标记（恢复的历史中已含该标记则不再重复注入），改文案须保留；
    #    tool_engine._COMPACT_FORCE_HINT_MARKS 须同步（另兼容识别改名前的旧标记"【上下文80%提醒】"）
    compact_force_hint: str = (
        "⚠️  [{timestamp}] 【上下文精简提醒】事务#{task_id}上下文紧张：当前约 {current_kb}K tokens，"
        "已达压缩阈值 {threshold_kb}K 的 {percent}%。请立刻按顺序执行："
        "① 先用 checklist 工具详细记录当前所有重要**决策依据**和结论（后面会清空历史思考内容，思考中的推理过程清空后不可恢复，必须先记录）；"
        "② 记录完成后，对下列窗口外候选并发提交若干条 compact(id=…, force=true, replace=精简后的摘要)，强制精简迭代窗口外的旧内容"
        "——过时、已被推翻、确定无用或可大幅压缩者（对后续工作仍有用的代码/命令输出不要清理）。"
        "寻址：工具结果按 id；user/tool 消息按开头时间戳 ts+part=user/tool；assistant 输出用该轮之后最近一条带时间戳消息的 ts + part=output。"
        "以下是引擎列出的窗口外候选（按字符数降序，可直接挑选）：\n{candidates}\n"
        "{step_clear}"
        "{tail}"
    )
    # ③ clear_thinking 段（历史中有思考内容且 provider 回传时才拼入提醒）
    # 变量：{nag_iters}
    compact_hint_step_clear_thinking: str = (
        "③ ②完成后再调用 compact(clear_thinking=true)（可与②同一轮提交，但须排在②之后；②未完成时③会被拒绝）："
        "一次性清空全部历史思考内容（替换为空字符串），该模式无需 id/ts/replace。\n"
    )
    # 提醒结尾催促句：含③时 / 仅②时
    # 变量：{nag_iters}
    compact_hint_tail_both: str = (
        "提醒后 {nag_iters} 轮迭代内②③任一未完成都会再次提醒，直到两者都完成。"
        "必须包含**重要决策依据**！"
    )
    compact_hint_tail_force_only: str = (
        "提醒后 {nag_iters} 轮迭代内②未完成都会再次提醒，直到完成。"
        "必须包含**重要决策依据**！"
    )

    # 🔧 事务#3679：提醒后 compact_hint_nag_iterations 轮仍有未完成项的循环催促文案
    # （含去重标记【上下文精简提醒】——恢复历史时据此播种"已提醒"标记）
    # 🔧 事务#3729：按未完成项拼接——{missing} 为未完成项清单，{demands} 为对应要求
    # （compact_hint_nag_demand_force=②force 精简含 {candidates} 候选表 / compact_hint_nag_demand_clear_thinking=③）
    # 变量：{timestamp} {task_id} {current_kb} {threshold_kb} {percent} {nag_iters} {missing} {demands}
    compact_hint_nag: str = (
        "⚠️  [{timestamp}] 【上下文精简提醒】事务#{task_id}再次催促：{nag_iters} 轮迭代前已提醒上下文紧张"
        "（当前约 {current_kb}K tokens，压缩阈值 {threshold_kb}K 的 {percent}%），但你尚未完成：{missing}"
        "请立刻：{demands}"
        "完成前每 {nag_iters} 轮迭代都会再次提醒。"
    )
    compact_hint_nag_demand_force: str = (
        "② 对下列窗口外候选并发提交若干条 compact(id=…, force=true, replace=精简后的摘要)，挑选"
        "过时、已被推翻、确定无用或可大幅压缩者逐条强制精简（对后续工作仍有用的不要清理）：\n{candidates}\n"
    )
    compact_hint_nag_demand_clear_thinking: str = (
        "① 用 checklist 工具详细记录所有重要决策依据和结论；"
        "③ ②完成后再提交 compact(clear_thinking=true)（须排在②之后，否则会被拒绝），一次性清空全部历史思考内容（替换为空字符串）。"
    )

    # 🔧 事务#3679：当前 provider 序列化时已剥离思考内容（thinking_type≠thinking 且 preserve_thinking=false）
    # 时追加到提醒末尾的说明——此时清空思考不减少请求 token，可跳过 clear_thinking 步骤（引擎也不催促）
    compact_hint_no_thinking_note: str = "（注：当前 provider 请求序列化已剥离历史思考内容，clear_thinking 清空不会减少请求 token，可跳过第③步。）"
    # 🔧 事务#4025（风主#17621）：provider 回传思考但历史中已无思考内容（如刚 clear_thinking 过、或 provider 近期未返回思考）
    # 时追加到提醒末尾的说明——clear_thinking 为空操作，提醒不含③、引擎不催促
    compact_hint_no_history_thinking_note: str = (
        "（注：历史中当前没有思考内容，compact(clear_thinking=true) 为空操作，本次提醒无需第③步。）"
    )

    # 即将达到迭代限制警告（{iteration} {max_iterations} 为变量）
    iteration_limit_warning: str = (
        "⚠️  @compact! 将达到系统迭代限制（{iteration}/{max_iterations}），"
        "请尽快结束本轮对话，避免强制中断。"
    )

    # 达到最大迭代强制结束（{max_iterations} 为变量）
    # 🔧 事务#4482：达上限走 pause 而非 kill——提示模型先落地 checklist/report 再暂停
    iteration_exhausted: str = (
        " @compact! 达到最大迭代次数 {max_iterations}。请立即用 checklist 工具记录进展、"
        "用 report 工具汇报，随后事务将暂停（可 resume 恢复）。"
    )

    # 🔧 事务#4482（refine1 §3.2-2）：迭代预算自知——每10轮注入一次，让模型知道剩余预算
    iteration_budget_note: str = (
        "📊 迭代预算：第 {iteration}/{max_iterations} 轮，剩余 {remaining} 轮可调工具。"
        "请合理安排工作节奏，避免后期预算不足。"
    )
    # 🔧 事务#4482（refine1 §3.2-2）：达到 0.8×max 后升级为每3轮一次的收尾催促
    iteration_budget_critical: str = (
        "⚠️ 迭代预算紧张：第 {iteration}/{max_iterations} 轮，剩余 {remaining} 轮。"
        "请在剩余 {remaining} 轮内完成：先用 checklist 记录进展，再用 report 汇报。"
    )
    # 🔧 事务#4482（refine1 §2.4-1）：宣布下一步却未发起工具调用时的 nudge
    announced_next_step_nudge: str = (
        "你宣布了下一步却未发起工具调用，那一步没有执行；"
        "现在用工具执行它；若确无剩余工作，用一句话说明。"
    )
    # 🔧 事务#4482（refine1 §2.4-2）：回合未完成（finish_reason=length 或 tool_calls 残缺）时续跑
    turn_unfinished_continue: str = (
        "上一轮输出未完成（被截断或工具调用残缺），请继续完成未完成的工作。"
    )

    # 🔧 事务#2114：思考后无正式内容提醒——模型只输出思考内容（无content无tool_calls）
    # 时注入，提醒模型思考内容不会保留在后续上下文中（默认被剥离），必须输出正式内容
    thinking_only_reminder: str = (
        "思考内容不会保留在上下文中，因此思考后必须输出正式内容总结，以免丢失思考成果！"
    )

    # 🔧 事务#2114：超长工具结果的compact清理提示（{compact_id} 为唯一4位数字ID）。
    # 工具返回结果字节数超过 compact_hint_threshold（provider级可配，默认1024）时
    # 追加此提示，模型确认结果毫无用处时调用compact工具清理以节省上下文空间。
    # 🔧 事务#2521：{size} 为该结果的字符数，提示模型权衡精简收益
    compact_hint: str = "\n 返回结果较长（{size}字符），如果无用或可以用总结大幅精简，必须**立刻用compact工具清理或精简**，id {compact_id}，尽量节省上下文空间！"

    # ===== 事务#4371：以下为 tool_engine.py 中注入大模型的长提示（原硬编码迁移）=====
    # workdir冲突警告（本事务侧，{nest}{workdir}{conflict_list}）
    workdir_conflict_warning_self: str = (
        "⚠️ 冲突警告：检测到以下运行中的事务与本事务使用相同的 nest({nest}) 和 workdir({workdir})："
        "事务{conflict_list}。"
        "请特别注意避免编辑同一文件，避免使用git reset/checkout/revert等危险操作，多用git diff核对变更，切勿覆盖对方有效代码！必要时用info工具沟通，禁止用message工具发消息给其他事务！"
    )
    # workdir冲突警告（注入冲突事务侧，{task_id}{nest}{workdir}）
    workdir_conflict_warning_other: str = (
        "⚠️ 冲突警告：检测到新启动的事务#{task_id} 与本事务使用相同的 nest({nest}) 和 workdir({workdir})。"
        "请特别注意避免编辑同一文件，避免使用git reset/checkout/revert等危险操作，多用git diff核对变更，切勿覆盖对方有效代码！必要时用info工具沟通，禁止用message工具发消息给其他事务！"
    )
    # 任务启动上下文包装（{text} 为关联消息/需求正文，{workdir}{task_id}{detail}）
    task_context_prefix: str = "[所有关联消息如下：]\n{text}\n\n"
    task_context_root_suffix: str = (
        "\n{text}\n本事务默认工作目录：{workdir}\n=============\n"
        "本事务#{task_id} 需求描述：{detail}\n=============\n"
    )
    # 运行期新回复/待处理消息格式（{message_id}{timestamp}{sender}{content}）
    pending_reply_format: str = "\n待处理消息#{message_id} [{timestamp}]   {sender}：{content}\n"
    # 每轮注入的 nest/workdir 提示（{task_id}{nest}{workdir}{platform}）
    nest_workdir_info: str = "\n本事务#{task_id}工作nest：{nest}，工作目录：{workdir}{platform}\n"
    nest_platform_info: str = "，平台：{platform}"
    # info 注入格式（{task_id} 普通注入；{info_text} 为带[来自]前缀的合并内容）
    info_injection_normal: str = "\n关于本事务#{task_id}的最新指示：{info_text}\n"
    info_injection_urgent: str = (
        "\n⛔⛔⛔ 紧急指示（最高优先级）⛔⛔⛔\n{info_text}\n\n"
        "你正在执行的操作已被强制打断。上述指示以感叹号标记=最高优先级（来源见各条[来自]前缀），"
        "你之前的行为方向已被{urgent_sender}否定！立刻停止当前重复性/同类操作，"
        "认真理解上述指示，从根本上改变处理方向后再行动。继续原模式=无视指示。\n"
    )
    # 断流保留响应且无tool_calls时的补发提示
    stream_interrupted_resend_hint: str = (
        "[系统提示：网络中断——你上一轮响应在工具调用发出前被网络中断，"
        "工具调用未送达（因此不会有任何工具执行结果返回）。"
        "你此前的思考和计划仍然有效，无需重新长篇思考，"
        "请直接重新发起所需的工具调用。]"
    )
    # 钩子阻止工具调用的前缀文案（{reason} 为钩子给出的原因）
    tool_call_blocked_prefix: str = " 工具调用被阻止，原因: "
    # 工具调用参数为空提示（{tools_desc} 为"工具名（必填字段：…）；…"拼接）
    empty_tool_args_hint: str = (
        "⚠️ 你上次的工具调用参数为空，无法执行：{tools_desc}。"
        "请重新生成包含上述必填字段有效值的完整工具调用。"
    )
    # 工具执行期控制信号/紧急中断提示（{reason} 为中断原因）
    tool_watchdog_signal: str = "⚠️ 检测到事务控制信号，工具执行已终止。请立刻处理。"
    tool_urgent_interrupt: str = (
        "⛔ 紧急中断：{reason}\n"
        "（工具批次已强制终止。该指示以感叹号标记=最高优先级，立刻停止当前行为模式，"
        "按上述指示从根本上改变处理方向，禁止继续重复同类操作）"
    )
    # 工具调用组合高度重复干预（{loop_count} 为连续轮数）
    tool_loop_intervention: str = (
        "ℹ️ 提示：已连续{loop_count}轮执行完全相同的工具调用组合（参数仅数字/版本号变化）。"
        "若你在等待外部结果（daemon/编译/测试）属正常可忽略；若你在反复尝试同类操作且始终无进展，"
        "请立刻停止——该方法已被证明无效，换一个根本不同的处理路径，或用report汇报当前状态与卡点。\n"
    )
    # 流式调用后被钩子阻止的提示（{reason}）
    prompt_hook_blocked: str = "[ToolEngine] 钩子在流调用后阻止了流程继续: prompt, 原因: {reason}"
    # 工具调用后被钩子阻止的提示（{tool_name}{reason}）
    tool_hook_blocked: str = "🪝  {tool_name}钩子在工具调用后阻止了流程继续 , 原因: {reason}"
    # 引导模型确认的注入文案（{reason}，以assistant身份注入）
    confirmation_request: str = "🪝 我需要确认，{reason}"


class LLMConfig(BaseModel):
    """LLM 配置（只通过 providers 配置）"""

    # 当前使用的 provider 短名称
    current_provider: str = ""

    # Provider 轮换列表（当当前 provider 不可用时自动切换）
    shifts: list[str] = Field(default_factory=list)

    # 通用配置（所有 provider 共享）
    thinking_mode: str = (
        "auto"  # 全局思考模式（auto/enabled/disabled/low/high/max），覆盖 provider 级别配置
    )
    thinking_dead_loop_threshold: int = 10  # 全局思考死循环检测阈值
    content_dead_loop_threshold: int = 8  # 全局内容死循环检测阈值（content流中重复行检测）
    temperature: float = 0.5
    max_tokens: int = 80000
    thinking_budget: int = 0  # 全局思考预算，限制推理过程的最大Token数（0=不限制）

    # 重复惩罚参数（防止模型输出重复/死循环内容）
    # OpenAI API 标准：-2.0 ~ 2.0，正值降低重复 token 的生成概率
    frequency_penalty: float = 0.0  # 全局频率惩罚（provider级别可覆盖）
    presence_penalty: float = 0.0  # 全局存在惩罚（provider级别可覆盖）

    compact_threshold: int = 300000
    # 费用配置全局默认值（元/百万tokens）
    price_input_hit: float = 0.0  # 命中缓存的输入价格
    price_input_miss: float = 0.0  # 未命中缓存的输入价格
    price_output: float = 0.0  # 输出价格
    timeout: float = 120.0
    # HTTP 超时配置（细粒度控制）
    timeout_connect: float = 30.0  # 连接超时
    timeout_read: float = 180.0  # 读取超时=默认SSE停滞容忍（事务#3616风主指示：30→180，见下）
    # 🔧 事务#3616（风主指示）：z-glm5.4在生成长tool_call参数（整文件write）期间不下发
    # 任何流式字节，30s必判停滞→重试→再停滞（#3613/#3652反复出现）；默认停滞容忍改为
    # 180s，给provider完成长tool_call生成的时间。首个chunk前的首token预算下限、socket
    # read超时、应用层stall阈值三层同口径联动（client.chat_stream）。
    timeout_write: float = 30.0  # 写入超时
    timeout_pool: float = 30.0  # 连接池超时
    # 并发控制
    max_concurrent: int = 5  # 大模型并发数
    small_model_max_concurrent: int = 200  # 小模型并发数
    # 🔧 事务#4481 §2.3：小模型调用思考控制（auto=用 prompt 模板的 thinking 字段；
    # disabled/enabled/low/medium/high/xhigh/max 直接覆盖模板值）
    small_model_thinking: str = "auto"
    # 🔧 事务#4481 §5.8-1：显式缓存标记配置（默认空 dict=enabled 关闭，对现有行为零影响）。
    # 形如 {"enabled": true, "providers": ["anthropic_like"], "marker": {"type": "ephemeral"}}
    cache_control: dict[str, Any] = Field(default_factory=dict)
    # 🔧 事务#2114：工具结果compact清理提示阈值（字节，全局默认，provider级可覆盖）。
    # 超过此字节数的工具返回结果末尾追加compact清理提示（见llm.prompts.compact_hint）；
    # 0=禁用
    compact_hint_threshold: int = 1024
    # 🔧 事务#2521：compact可精简窗口=最近N批工具结果所在的迭代（默认3，peng.json可配）。
    # 1=仅上一轮迭代（原始行为）；窗口覆盖模型视角最近N批工具结果所在迭代，
    # 中间无工具的空转迭代不顶掉批次；更早批次禁止精简（保护上下文前缀缓存）
    compact_window_iterations: int = 3
    # 🔧 事务#4368（风主#17805）：history 总迭代次数小于此值时，compact 工具不限制远迭代
    # 的 id（按 id / ts+part 精简均放开迭代窗口起点限制，覆盖全部历史迭代；当前迭代终点
    # 边界不变）。peng.json llm 内可调；非法值回退 16，<0 钳制 0（等价关闭）。
    # 设计依据：事务早期上下文短、前缀缓存价值低，而模型刚读过的远迭代长结果往往正是
    # 要精简的对象；3 批窗口在早期会频繁误拦，逼模型改用 force（文案引导"仅限垃圾上下文"）
    # 或放弃精简。总迭代数由 MessageHistory 持久化累计（resume 后不丢）。
    compact_free_window_iterations: int = 16
    # 🔧 风主#17298：上下文精简提醒的触发/清除比例（compact_threshold 的倍数，peng.json llm 内可调）。
    # 达到 high 比例：提醒大模型 ①checklist 记录重要决策依据与结论 ②compact(clear_thinking=true) 清空历史思考；
    # 🔧 事务#3695：上下文回落到 low 比例以下即清除"已提醒"标记（无论通过何种精简：clear_thinking /
    # id / ts+part），再次达 high 可再次提醒；带 clear_thinking 的 compact 执行后另按精简后上下文即时清除
    compact_hint_high_ratio: float = 0.8
    compact_hint_low_ratio: float = 0.6
    # 🔧 事务#3679（风主#17302）：提醒后多少轮迭代内未调用 clear_thinking 的 compact 则再次催促
    # （循环提醒直到调用为止；peng.json llm 内可调，非法值回退 8）
    compact_hint_nag_iterations: int = 8
    # 🔧 事务#3938（风主#17490/#17558）：compact(clear_thinking=true) 清空历史思考时保留最近 N 条
    # 带思考的 assistant 消息不清（peng.json llm 内可调，非法值回退 5）。
    # 实测（#3936/#3995/#3996，qwen4-35b/seppia 后端）：Qwen 在工具循环中是否思考由历史中最近
    # 若干条 assistant 是否带思考决定（in-context 模式延续）——全部清空后历史变成"从不思考、
    # 直接调工具"的示范，模型延续该模式，此后每轮 reasoning_tokens=0 且自我强化永不恢复。
    # 对照实验：同一上下文无注入→0 思考；仅给最近 1~5 条 assistant 注入真实思考→恢复 74~96
    # 思考 tokens。保留最近 N 条作为模式锚点，更早的照常清空（绝大部分体积在早期）。
    compact_clear_thinking_keep_recent: int = 5
    # 向后兼容：顶层 model 字段（将从 current_provider 获取）
    model: str = ""
    # 向后兼容：顶层 model 字段（将从 current_provider 获取）
    small_model: str = ""

    # 多 Provider 配置（必须配置）
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)

    # 🔧 事务#3493：命名代理表（provider.proxy 按名称引用）。
    # 默认提供本地 v2ray socks5 代理；config/peng.json 与 data/peng.json
    # 可覆盖URL/新增代理（deep merge），enable=false 可按名禁用
    proxies: dict[str, ProxyConfig] = Field(
        default_factory=lambda: {"v2ray": ProxyConfig(url="socks5://localhost:10808")}
    )

    def model_post_init(self, __context) -> None:
        """🔧 事务#3493：校验 provider.proxy 引用的代理必须在 llm.proxies 中定义

        fail-fast（与 thinking_mode 校验风格一致）：代理名写错直接报配置错误，
        绝不静默降级为直连——那会让需要代理的请求全部连不通且难以排查。
        直接URL写法（含"://"或裸host:port，即含冒号）仅校验scheme合法性。
        """
        for name, prov in self.providers.items():
            ref = (prov.proxy or "").strip()
            if not ref:
                continue
            if ":" in ref:  # 直接URL（含"://"或裸host:port；代理名不含冒号）
                normalize_proxy_url(ref)  # 仅校验scheme
                continue
            if ref not in self.proxies:
                raise ValueError(
                    f"provider '{name}' 的 proxy '{ref}' 未在 llm.proxies 中定义，"
                    f"已定义的代理: {list(self.proxies.keys())}"
                )

    def resolve_provider_proxy(self, prov_config: ProviderConfig) -> tuple[str, str]:
        """🔧 事务#3493：解析 provider 的代理配置为最终代理URL

        Returns:
            (代理URL, 代理名)：无代理时 ("", "")；命名引用返回 (规范化URL, 名称)；
            直接URL写法返回 (URL, URL)。引用的代理 enable=false 时 ("", 名称)=直连。
        """
        ref = (prov_config.proxy or "").strip()
        if not ref:
            return "", ""
        if ":" in ref:  # 直接URL（含"://"或裸host:port）；类型由scheme自动适配
            return normalize_proxy_url(ref), ref
        pc = self.proxies.get(ref)
        if pc is None:
            # 引用校验在 model_post_init 已 fail-fast；此处防御配置热重载竞态
            logger.warning(f"[LLMConfig] 代理 '{ref}' 未定义（热重载竞态？），provider直连")
            return "", ref
        if not pc.enable:
            logger.info(f"[LLMConfig] 代理 '{ref}' 已禁用(enable=false)，provider直连")
            return "", ref
        return pc.effective_url(), ref

    # 失败 provider 跟踪（provider_name -> FailureInfo）
    # 存储失败次数、时间戳、当前冷却时间，支持自适应冷却
    failed_providers: dict[str, Any] = Field(default_factory=dict)

    # 每 N 轮迭代注入专家身份提醒（默认5轮，provider级别可覆盖）
    pua_threshold: int = 5
    # 🔧 事务#4482（refine1 §2.4-1）：宣布下一步续跑连续命中上限（防无限续跑）
    max_announced_continues: int = 4

    # 默认冷却时间（秒）
    default_cooldown: int = 30  # 默认 30 秒
    max_cooldown: int = 3600  # 最大冷却时间 1 小时

    # 系统报错去重：检测最近N轮是否有类似报错，有则不重复报告（避免上下文被重复报错撑爆）
    error_dedup_rounds: int = 5

    # 精神分裂式思考检测：单次思考中行首 "wait/等等" 命中次数达到此值时触发干预
    overthinking_threshold: int = 3

    # 思考退化循环检测：正则表达式列表，thinking行匹配任一pattern时强制停止思考继续迭代
    # 模型（如s-qwen3.8）能自己检测到退化循环并输出"degenerate <xx> loop"，但无法自行退出
    # 空列表=禁用此检测
    degenerate_loop_patterns: list[str] = Field(
        default_factory=lambda: [r"degenerate\s+\S+\s+loop"]
    )

    # 纯符号无效输出检测：thinking/content中连续输出N个纯符号字符（无字母、无中文）时
    # 判定为无效输出（模型退化产生的符号垃圾流），丢弃本次输出并提醒模型继续迭代。
    # 字符分类：str.isalpha()（含中英文等所有语言字母）、数字、下划线视为有效内容并重置计数。
    # 正常代码/JSON输出（如 "{{{...}}}" 大括号配对）通常几十个符号内必混有字母，
    # 连续500+纯符号在正常输出中几乎不可能出现。0=禁用此检测
    symbol_output_threshold: int = 500

    # 重复词语无效输出检测：thinking/content中连续输出N个完全相同的英文单词或中文词语（含单字）时
    # 判定为无效输出（模型退化产生的复读机模式），丢弃最后2行输出并提醒模型继续迭代。
    # 检测对象：英文单词（如 "the the the the the the"）、中文单字（如 "的的的的的的"）、
    # 中文短词组（如 "好的好的好的好的好的好的"）。0=禁用此检测
    repeated_word_threshold: int = 6

    # 重复短语无效输出检测：thinking/content中连续输出N个完全相同的字符串（英文短语或
    # 中文词语组成，长度2~repeated_phrase_maxlen字符，须含字母或中文）时判定无效输出。
    # 检测如"these are all independent so I'll batch them together now — "×19
    # 这类单词级/行级检测均漏掉的短语级复读（事务#1599漏检场景）。
    # 阈值N：thinking流用thinking_dead_loop_threshold，content流用content_dead_loop_threshold。
    # 0=禁用此检测（256=推荐上限，防止单次比较开销与误报长文本）
    repeated_phrase_maxlen: int = 256

    # 思考过载检测：跨迭代连续思考字节数超过此阈值且未调用write/edit/line_edit时，
    # 强制关闭思考模式（仅影响当前事务，不修改全局配置）。
    # 一旦调用了write/edit/line_edit进行有效工作，重置计数器并恢复思考模式。
    # 单位：字节，0=禁用此功能
    thinking_overload_threshold: int = 81920  # 80K bytes

    # 空响应重试配置（事务#3105）：模型返回空响应（无content无tool_calls）时的重试策略。
    # empty_response_max_retries: 最大重试次数，0=无限重试，超过则清空上下文重启事务。默认10次。
    # empty_response_retry_interval: 每次重试的最小间隔秒数，防止高频空转烧token。默认10秒。
    empty_response_max_retries: int = 10
    empty_response_retry_interval: float = 10.0

    # 自动降级开关（当当前 provider 失败时，是否自动切换到下一个 provider）
    enable_fallback: bool = True

    # 同优先级 provider 轮换开关（事务#2307，消息#10863）：
    # True=优先级相同的多个provider按空闲度（跨进程分配账本）+LRU轮换排序，
    # 新启动的事务优先选择比较空闲的provider；False=同tier保持配置顺序（旧行为）。
    # 仅影响"自动选择"路径；显式 @provider / 锁定 / 粘性（resume）不受影响。
    provider_rotation: bool = True

    # 允许锁定provider强制使用未启用的provider（不改变启用状态）
    allow_locked_disabled: bool = True

    # 🔧 事务#3328：系统提示词转用户提示词模式（发送LLM请求时对系统提示词的处理方式）。
    # 部分模型/后端对 system 消息支持不佳，系统提示词作为用户提示词第一项效果更好：
    # - "off"/"false"/"no": 不改动（系统提示词保持 system role 消息，原行为）
    # - "on"/"true"/"yes": 系统提示词改为上下文用户提示词第一项
    #   （不发送 system role，系统提示词内容作为第一条 user 消息）
    # - "copy"/"duplicate": 系统提示词复制一份为用户提示词第一项
    #   （system role 保留，同时复制一份内容作为第一条 user 消息）
    # 默认 "true"（on）。兼容 JSON 布尔字面量 true/false。
    system_prompt_as_user: str | bool = "true"

    # 发送给大模型的提示字符串（可通过配置文件实时修改）
    prompts: LLMPromptsConfig = Field(default_factory=LLMPromptsConfig)

    def get_system_prompt_as_user_mode(self) -> str:
        """归一化 system_prompt_as_user 配置为三值模式："off" / "on" / "copy"

        - off/false/no（或布尔 False）→ "off"：不改动，系统提示词保持 system role
        - on/true/yes（或布尔 True，默认）→ "on"：系统提示词改为第一条 user 消息
        - copy/duplicate → "copy"：system role 保留 + 复制一份为第一条 user 消息
        - 其他/未知值 → 按默认值 "true" 处理（"on"）
        """
        value = self.system_prompt_as_user
        if isinstance(value, bool):
            return "on" if value else "off"
        text = str(value).strip().lower()
        if text in ("copy", "duplicate"):
            return "copy"
        if text in ("off", "false", "no"):
            return "off"
        return "on"

    def _sort_providers_by_priority(
        self, names: list[str], *, balanced: bool = True, task_id: int | None = None
    ) -> list[str]:
        """按priority降序排列，**同priority tier内按空闲度轮换排序**（事务#2307）

        需求（消息#10863）：优先级相同的多个provider应该轮流使用，新启动的事务
        优先选择比较空闲的provider。跨进程空闲度/LRU数据来自
        ``peng.llm.provider_balance``（每进程账本文件聚合，无共享写争用）。

        Args:
            names: 待排序provider名称列表
            balanced: False=纯priority排序（同tier保持传入顺序，旧行为）
            task_id: 本事务id，用于"本进程已分配给自己的provider排最前"

        Returns:
            排序后的provider名称列表（tier间priority降序，tier内空闲优先+LRU）
        """
        if not names:
            return []
        tiers: dict[int, list[str]] = {}
        for name in names:
            prov_config = self.providers.get(name)
            priority = prov_config.priority if prov_config else 0
            tiers.setdefault(priority, []).append(name)
        result: list[str] = []
        for priority in sorted(tiers.keys(), reverse=True):
            tier = tiers[priority]
            if balanced and self.provider_rotation and len(tier) > 1:
                try:
                    from peng.llm.provider_balance import get_provider_balance

                    tier = get_provider_balance().rank(tier, task_id=task_id)
                except Exception as e:  # 账本异常不影响选择（退化为原顺序）
                    logger.debug(f"[LLMConfig] provider轮换排序失败(退化原顺序): {e}")
            result.extend(tier)
        return result

    def get_shifts(self, *, balanced: bool = True, task_id: int | None = None) -> list[str]:
        """获取轮换列表（自动从 providers 中获取所有启用的且非vision-only的，按priority降序排序）

        不再需要手动配置 shifts 列表，自动从 llm.providers 中获取所有 enable=true 且 vision!="only" 的 provider。
        排序规则：priority 越高，优先级越高，排在越前面；**同priority的provider
        按空闲度轮换排序**（事务#2307，开关 llm.provider_rotation）。
        """
        enabled_providers = [
            p
            for p, config in self.providers.items()
            if config.enable and not config.is_vision_only()
        ]
        return self._sort_providers_by_priority(
            enabled_providers, balanced=balanced, task_id=task_id
        )

    def _get_enabled_providers_sorted(
        self, *, balanced: bool = True, task_id: int | None = None
    ) -> list[str]:
        """
        获取所有启用的provider列表（排除vision-only），按priority降序排序

        Returns:
            启用的provider名称列表（不含vision-only），priority越高越靠前；
            同priority按空闲度轮换排序（事务#2307）
        """
        enabled_providers = [
            p
            for p, config in self.providers.items()
            if config.enable and not config.is_vision_only()
        ]
        return self._sort_providers_by_priority(
            enabled_providers, balanced=balanced, task_id=task_id
        )

    def _note_auto_assignment(self, provider: str, task_id: int | None) -> str:
        """自动选择命中后推进跨进程LRU账本（事务#2307）

        仅自动选择路径推进 LRU（新分配）；显式 @provider / 锁定 / 粘性（resume）
        的归属不推进——它们不改变归属，且 DB tasks 聚合已把它们计入活跃数
        （chat_stream 每轮把实际 provider 写回 task.provider），空闲度天然完整。
        """
        if provider and task_id is not None and self.provider_rotation:
            try:
                from peng.llm.provider_balance import get_provider_balance

                get_provider_balance().record_assignment(provider, task_id=task_id)
            except Exception as e:  # 账本失败不影响选择
                logger.debug(f"[LLMConfig] provider分配登记失败(忽略): {e}")
        return provider

    def _vision_prefer_pool(self, pool: list[str], prefer_vision: bool) -> list[str]:
        """prefer_vision时从候选池中优先筛选可用vision provider（事务#2783）

        与_get_best_available_provider的vision_shifts筛选及空回退语义完全一致：
        池中存在可用vision provider（is_vision_enabled且非vision-only且未被
        运行期禁用）时仅保留它们；否则回退原池（附件将由client降级为文本提示，
        有既有warning）。get_provider的target无效/未启用/上下文能力guard等
        **兜底路径必须经此筛选**，否则会按纯priority选中非vision provider，
        附件被静默降级、图片识别失效（事务#2783现场：上下文44万token，
        vision provider全部被上下文能力过滤→_get_best_available_provider返回
        None→兜底选中priority最高的文本provider→图片降级为文本提示）。

        Args:
            pool: 候选provider名列表（保序传入）
            prefer_vision: 是否优先vision provider

        Returns:
            筛选后的候选列表（保序；无可用vision时返回原池）
        """
        if not prefer_vision:
            return pool
        vision_pool = [
            p
            for p in pool
            if p in self.providers
            and self.providers[p].is_vision_enabled()
            and not self.providers[p].is_vision_only()
            and not is_provider_vision_runtime_disabled(p)
        ]
        if vision_pool:
            if len(vision_pool) < len(pool):
                logger.info(
                    f"[LLMConfig] prefer_vision兜底筛选：候选{pool}中优先"
                    f"vision provider {vision_pool}（事务#2783）"
                )
            return vision_pool
        return pool

    def _get_best_available_provider(
        self,
        forbidden: list[str] | None = None,
        prefer_vision: bool = False,
        min_context_tokens: int | None = None,
        task_id: int | None = None,
    ) -> str | None:
        """
        获取当前最佳可用 provider（优先级最高且不在冷却中的）

        从 shifts 列表（已按 priority 降序排列）中找到第一个不在冷却中的 provider。
        如果所有 provider 都在冷却中，返回第一个（priority 最高的）。
        **同优先级 tier 内按空闲度+LRU 轮换排序**（事务#2307，
        开关 llm.provider_rotation），使优先级相同的多个 provider 轮流使用。

        Args:
            forbidden: 禁止使用的provider列表，这些provider会被跳过
            prefer_vision: 优先选择支持多模态的provider（vision=true/yes/on/enabled）。
                事务包含多模态文件引用（@file=/webui附件）时传True：
                先在支持vision的provider中按priority选最优；无可用vision
                provider时回退普通选择（多模态内容会被降级为纯文本）。
                vision-only 的provider不参与（它们不支持普通LLM任务）。
            min_context_tokens: 估算的请求输入token数（事务#1807）。
                上下文能力装不下当前请求的provider被跳过，防止切换后必然400。
            task_id: 事务id（事务#2307）。传入时同tier按空闲度（DB活跃事务数）
                轮换排序并登记分配。

        Returns:
            最佳可用 provider 名称，如果没有可用 provider 则返回 None。
            🔧 事务#2666：所有provider均处于**确定性硬阻塞**（额度耗尽带恢复时刻等）
            时返回 None——调用方应按恢复时刻等待，而不是发起注定再次失败的请求。
        """
        shifts = self.get_shifts(task_id=task_id)
        if not shifts:
            return None

        current_time = time.time()
        # 🔧 事务#2666：确定性硬阻塞先于一切候选逻辑排除。与启发式冷却的本质区别：
        # 硬阻塞是服务端声明的"额度耗尽、恢复时刻T"事实，T之前重试必然再次429，
        # 纯属浪费时间与token；冷却只是出错后试探性回避（可赌一把）。状态经
        # failed_providers.json 持久化，新启动/restart/resume 的事务同样继承跳过。
        unblocked_shifts = [p for p in shifts if self.blocked_remaining(p, current_time) <= 0]
        if not unblocked_shifts:
            blocked = self.blocked_snapshot(forbidden=forbidden, now=current_time)
            logger.warning(
                "[LLMConfig] 所有provider均处于硬阻塞（额度耗尽等），"
                "不发起注定失败的请求：" + _fmt_block_detail(blocked)
            )
            return None

        # 多模态优先：在支持vision的provider中按priority选最优（不含vision-only）
        # 🔧 事务#1819：运行期vision禁用的provider不参与vision筛选
        if prefer_vision:
            vision_shifts = [
                p
                for p in unblocked_shifts
                if self.providers[p].is_vision_enabled()
                and not self.providers[p].is_vision_only()
                and not is_provider_vision_runtime_disabled(p)
            ]
            if vision_shifts:
                candidates = vision_shifts
            else:
                logger.warning("[LLMConfig] 无可用vision provider，多模态内容将降级为纯文本")
                candidates = unblocked_shifts
        else:
            candidates = unblocked_shifts

        # 上下文能力过滤（事务#1807）：装不下当前请求的provider不参与选择
        if min_context_tokens is not None:
            candidates = [p for p in candidates if self._context_capacity_ok(p, min_context_tokens)]
            if not candidates:
                logger.warning(
                    f"[LLMConfig] 所有provider上下文能力均不足"
                    f"(请求输入~{min_context_tokens}tokens)，无能力匹配的provider（事务#1807）"
                )
                return None

        # 将 forbidden 转换为集合以加速查找
        forbidden_set = set(forbidden) if forbidden else set()

        for candidate in candidates:
            # 跳过被禁止的provider
            if candidate in forbidden_set:
                continue
            failure_info = self._get_failure_info(candidate)
            if not failure_info:
                return self._note_auto_assignment(candidate, task_id)
            # 检查冷却时间是否已过
            if current_time - failure_info.last_failure_time > failure_info.cooldown:
                return self._note_auto_assignment(candidate, task_id)

        # 可用（非硬阻塞）provider 全在冷却中：选择剩余等待时间最短的试探者
        best_candidate = None
        best_remaining = float("inf")
        for candidate in candidates:
            # 跳过被禁止的provider
            if candidate in forbidden_set:
                continue
            remaining = self._usable_remaining(candidate, current_time)
            if remaining < best_remaining:
                best_remaining = remaining
                best_candidate = candidate
        logger.warning(
            f"[LLMConfig] 可用provider全在冷却中，使用剩余时间最短的: {best_candidate}"
            f"（还需约{best_remaining:.0f}秒）"
        )
        return self._note_auto_assignment(best_candidate, task_id)

    def _load_rebalance_target(
        self,
        current: str,
        *,
        prefer_vision: bool = False,
        min_context_tokens: int | None = None,
        forbidden: set[str] | None = None,
    ) -> str | None:
        """粘性路径负载再平衡目标探测（事务#3183）

        需求（消息#16091，风主）：负载均衡有严重问题。实测根因：粘性原则
        （"没有出错就不切换"）只保证不出错时不换provider，但历史原因（流停滞
        冷却、上下文容量、旧负载分布）迁到某provider的任务即使该provider已
        **过载**（活跃事务数超过其 max_concurrent，新请求必然排队等并发槽位，
        实测单事务等待190s+）、其他provider空闲，也永远不回流——失衡单调恶化
        （实测6任务挤qwen4-35b并发3而z-glm5.3-flash并发8近乎空闲）。

        判据（与 rank 同源，DB tasks 聚合活跃事务数）：
        - current 活跃事务数 > 其 max_concurrent（无上限=永不触发）
        - 候选有空余容量：活跃数 < max_concurrent（无上限视为有空余）
        - 候选可用：非硬阻塞、非冷却、非forbidden、上下文装得下、vision匹配

        遍历顺序 = get_shifts（priority降序，tier内rank空闲优先）——天然偏好
        高优先级且最空闲的provider；全部候选都满载时返回None保持粘性（避免
        无意义churn，此时排队不可避免）。

        反抖动：切换后本事务计入目标provider的活跃数，current回到"未过载"侧，
        条件天然不对称，不会来回振荡。

        Returns:
            切换目标provider名；不满足条件返回None（保持粘性）。
        """
        if not self.provider_rotation:
            return None
        cur_cfg = self.providers.get(current)
        cur_cap = getattr(cur_cfg, "max_concurrent", None) if cur_cfg else None
        if not cur_cap or int(cur_cap) <= 0:
            return None  # current 无并发上限，不会因排队过载

        try:
            from peng.llm.provider_balance import get_provider_balance

            counts = get_provider_balance().active_counts()
        except Exception as e:
            logger.debug(f"[LLMConfig] 负载再平衡探测失败(保持粘性): {e}")
            return None

        cur_active = counts.get(current, 0)
        if cur_active <= int(cur_cap):
            return None  # 未过载，保持粘性

        forbidden_set = forbidden or set()
        for cand in self.get_shifts():
            if cand == current or cand in forbidden_set:
                continue
            cfg = self.providers.get(cand)
            if not cfg or not cfg.enable or cfg.is_vision_only():
                continue
            if self.blocked_remaining(cand) > 0:
                continue
            failure_info = self._get_failure_info(cand)
            if failure_info and (
                time.time() - failure_info.last_failure_time <= failure_info.cooldown
            ):
                continue
            if min_context_tokens is not None and not self._context_capacity_ok(
                cand, min_context_tokens
            ):
                continue
            if prefer_vision and (
                not cfg.is_vision_enabled()
                or cfg.is_vision_only()
                or is_provider_vision_runtime_disabled(cand)
            ):
                continue
            cand_cap = getattr(cfg, "max_concurrent", None)
            if cand_cap and int(cand_cap) > 0 and counts.get(cand, 0) >= int(cand_cap):
                continue  # 候选也满载，切过去照样排队
            logger.warning(
                f"[LLMConfig] 负载均衡再平衡：{current} 活跃{cur_active}超并发上限"
                f"{int(cur_cap)}，切换到有空余容量的 {cand}（活跃{counts.get(cand, 0)}"
                f"/{'∞' if not cand_cap else int(cand_cap)}）（事务#3183）"
            )
            return cand
        logger.debug(
            f"[LLMConfig] 负载均衡再平衡：{current} 活跃{cur_active}超并发上限"
            f"{int(cur_cap)}，但无有空余容量的可用provider，保持粘性（事务#3183）"
        )
        return None

    def get_min_cooldown_remaining(self) -> float:
        """获取所有provider中"最早可用"还需等待的秒数（冷却+硬阻塞合并，事务#2666）

        用于计算"所有provider都不可用"时需要等待多久：每个provider的等待量取
        启发式冷却剩余与确定性硬阻塞剩余中的较大者，再取全局最小（最早恢复的
        provider 决定最短等待）。有provider立即可用时返回0。

        Returns:
            最短剩余等待时间（秒），>=0
        """
        shifts = self.get_shifts()
        if not shifts:
            return 0.0

        current_time = time.time()
        min_remaining = float("inf")
        for candidate in shifts:
            remaining = self._usable_remaining(candidate, current_time)
            if remaining <= 0:
                return 0.0  # 有provider可用，无需等待
            if remaining < min_remaining:
                min_remaining = remaining

        if min_remaining < 0:
            return 0.0
        return min_remaining

    def _effective_compact_threshold(self, provider: str) -> int:
        """获取provider的有效上下文压缩阈值（provider级优先，None时用全局值）

        兼作该provider上下文处理能力的判据：上下文超过此值的provider不应被切换选中
        （切换过去请求会超限400，且立即触发上下文压缩告警，如事务#1805）。
        """
        prov_config = self.providers.get(provider)
        if prov_config and prov_config.compact_threshold is not None:
            return prov_config.compact_threshold
        return self.compact_threshold

    def _context_capacity_ok(self, provider: str, min_context_tokens: int | None) -> bool:
        """校验provider的上下文能力是否装得下当前请求（事务#1807）

        准据与系统自身阈值语义一致（check_progress_and_compact同款）：
        估算输入token（含安全余量）≤ 有效compact_threshold 即能力足够。
        不额外计入max_tokens输出预留——compact_threshold是用户按模型真实
        上限配置的软阈值，若加输出预留会把正在正常服务、上下文接近阈值的
        provider也误判为不足，反而制造无谓切换（破坏前缀缓存/优先级意图）。
        #1805实况验证：输入243K*1.05=255K > s-qwen3.8的220K即正确跳过。

        Args:
            provider: provider名称
            min_context_tokens: 估算的请求输入token数（None=不校验，保持旧行为）
        """
        if min_context_tokens is None:
            return True
        capacity = self._effective_compact_threshold(provider)
        if min_context_tokens > capacity:
            logger.info(
                f"[LLMConfig] {provider}上下文能力不足: 请求输入~{min_context_tokens}tokens"
                f" > compact_threshold {capacity}，跳过该provider（事务#1807）"
            )
            return False
        return True

    def _get_failure_info(self, provider: str) -> FailureInfo | None:
        """获取 provider 的失败信息（自动转换为 FailureInfo）"""
        if provider not in self.failed_providers:
            return None

        data = self.failed_providers[provider]
        if isinstance(data, FailureInfo):
            return data
        if isinstance(data, dict):
            # 从 JSON 加载的字典，转换为 FailureInfo
            return FailureInfo.from_dict(data)
        return None

    def _set_failure_info(self, provider: str, info: FailureInfo) -> None:
        """设置 provider 的失败信息"""
        self.failed_providers[provider] = info

    def _merge_failed_records(
        self, mem: dict[str, Any], file_data: dict[str, Any]
    ) -> dict[str, Any]:
        """字段级双轨合并（事务#2666）：谁声明更晚谁胜出

        - 启发式冷却字段（failure_count/last_failure_time/cooldown）：按
          last_failure_time 较新的胜出；
        - 额度硬阻塞声明（unavailable_until/blocked_updated_at/blocked_reason）：
          按 blocked_updated_at 较新的胜出（成功解除=0 与新耗尽声明都是最新声明，
          不会被其他进程的旧记录复活/覆盖）。

        Args:
            mem: 内存记录（可序列化字典形式）
            file_data: 磁盘记录字典

        Returns:
            合并后的记录字典（不修改入参）
        """
        merged_all = dict(mem)
        for provider, fi in file_data.items():
            if not isinstance(fi, dict):
                continue
            mi = merged_all.get(provider)
            if not isinstance(mi, dict):
                # 仅文件中有：保留（可能来自其他进程）
                merged_all[provider] = fi
                continue
            merged = dict(mi)
            file_time = float(fi.get("last_failure_time", 0) or 0)
            mem_time = float(mi.get("last_failure_time", 0) or 0)
            if file_time > mem_time:
                merged["last_failure_time"] = file_time
                merged["failure_count"] = fi.get("failure_count", merged.get("failure_count", 0))
                merged["cooldown"] = fi.get("cooldown", merged.get("cooldown", 30))
            file_bu = float(fi.get("blocked_updated_at", 0.0) or 0.0)
            mem_bu = float(mi.get("blocked_updated_at", 0.0) or 0.0)
            if file_bu > mem_bu:
                merged["unavailable_until"] = float(fi.get("unavailable_until", 0.0) or 0.0)
                merged["blocked_updated_at"] = file_bu
                merged["blocked_reason"] = str(fi.get("blocked_reason", "") or "")
            merged_all[provider] = merged
        return merged_all

    def _maybe_reload_failed_providers(self) -> None:
        """跨进程额度/冷却状态惰性刷新（事务#2666，窗口 FAILED_PROVIDERS_RELOAD_TTL）

        其他 runner 进程把额度耗尽声明落盘后，本进程（长驻事务）必须及时感知，
        否则仍会按自己内存里的陈旧状态去撞墙。读取按时间戳合并，绝不丢失本进程
        更新的声明；窗口内复用避免高频文件读。
        """
        failed_file = getattr(self, "_failed_providers_path", None)
        if not failed_file or not failed_file.exists():
            return
        now = time.time()
        if (
            now - float(getattr(self, "_failed_reload_at", 0.0) or 0.0)
            < FAILED_PROVIDERS_RELOAD_TTL
        ):
            return
        self._failed_reload_at = now
        try:
            with open(failed_file, encoding="utf-8") as f:
                file_data = json.load(f)
            if not isinstance(file_data, dict):
                return
            mem_serial = {
                p: (i.to_dict() if isinstance(i, FailureInfo) else i)
                for p, i in self.failed_providers.items()
            }
            merged = self._merge_failed_records(mem_serial, file_data)
            self.failed_providers = {
                p: FailureInfo.from_dict(v) if isinstance(v, dict) else v for p, v in merged.items()
            }
        except Exception as e:
            logger.debug(f"[LLMConfig] 跨进程失败/额度状态刷新失败(忽略): {e}")

    def _clean_expired_failures(self) -> None:
        """清理过期的失败记录（冷却到期**且**硬阻塞已解除才清除，事务#2666）

        未到期硬阻塞（额度耗尽恢复时刻在未来）必须保留——它是跨进程事实，
        清除会让其他事务重新发起注定失败的请求。
        """
        current_time = time.time()
        expired = []

        for provider in self.failed_providers:
            info = self._get_failure_info(provider)
            if info and (current_time - info.last_failure_time) > info.cooldown:
                if info.unavailable_until > current_time:
                    continue  # 硬阻塞未到期，保留（额度恢复时刻是权威状态）
                expired.append(provider)

        for provider in expired:
            del self.failed_providers[provider]

    def _record_failure(self, provider: str, reason: str = "") -> None:
        """
        记录 provider 失败（自适应冷却时间：失败加倍）

        冷却时间计算：
        - 首次失败：30 秒（default_cooldown）
        - 再次失败：冷却时间 * 2
        - 最大冷却时间：3600 秒（1 小时）

        🔧 事务#3616：reason 为本次失败的真实原因（SSE流停滞/连接错误/HTTP状态…），
        落盘到 blocked_reason 供冷却提示文案显示——此前启发式冷却不记原因，
        _announce_provider_wait 把一切冷却都说成"额度"，误导排障（#3613实为流停滞）。
        """
        info = self._get_failure_info(provider)
        _reason = (reason or "").strip()[:200]

        if info is None:
            # 首次失败
            info = FailureInfo(
                failure_count=1,
                last_failure_time=time.time(),
                cooldown=self.default_cooldown,
            )
        else:
            # 再次失败，冷却时间加倍
            info.failure_count += 1
            info.last_failure_time = time.time()
            info.cooldown = min(info.cooldown * 2, self.max_cooldown)
        if _reason:
            info.blocked_reason = _reason

        self._set_failure_info(provider, info)

        # 立即持久化失败记录到磁盘（跨进程共享冷却状态）
        self.save_failed_providers()

    def _usable_remaining(self, provider: str, now: float | None = None) -> float:
        """该provider距"可用"还需等待的秒数（冷却启发式与硬阻塞取较大者，0=立即可用）"""
        # 先刷新跨进程状态（其他事务落盘的额度声明要在本进程即时生效，事务#2666）
        self._maybe_reload_failed_providers()
        now = now if now is not None else time.time()
        info = self._get_failure_info(provider)
        if info is None:
            return 0.0
        cooldown_rem = info.cooldown - (now - info.last_failure_time)
        block_rem = (info.unavailable_until - now) if info.unavailable_until > 0 else 0.0
        rem = max(cooldown_rem, block_rem)
        return rem if rem > 0 else 0.0

    def blocked_remaining(self, provider: str, now: float | None = None) -> float:
        """确定性硬阻塞剩余秒数（事务#2666：配额耗尽等，0=无硬阻塞）

        与冷却的区别：硬阻塞是服务端**声明**的确定性不可用（带恢复时刻），
        在此之前重试必然再次失败；冷却只是出错后的启发式试探回避。
        """
        self._maybe_reload_failed_providers()  # 跨进程额度声明即时生效（事务#2666）
        now = now if now is not None else time.time()
        info = self._get_failure_info(provider)
        if info is None or info.unavailable_until <= 0:
            return 0.0
        rem = info.unavailable_until - now
        if rem <= 0:
            # 恢复时刻已到：清除过期硬阻塞声明（原因文案一并清除）
            info.unavailable_until = 0.0
            info.blocked_reason = ""
            self._set_failure_info(provider, info)
            self.save_failed_providers()
            return 0.0
        return rem

    def provider_blocked(self, provider: str, now: float | None = None) -> tuple[float, str] | None:
        """硬阻塞详情：(恢复时刻epoch, 原因文案) 或 None（未阻塞）"""
        now = now if now is not None else time.time()
        info = self._get_failure_info(provider)
        if info is None or info.unavailable_until <= now:
            return None
        return info.unavailable_until, info.blocked_reason

    def cooldown_reason(self, provider: str, now: float | None = None) -> str:
        (
            """启发式冷却的原因文案（事务#3616）：处于冷却中（非硬阻塞）时返回最近一次失败原因，否则"""
            ""
        )
        now = now if now is not None else time.time()
        if self.provider_blocked(provider, now) is not None:
            return ""
        info = self._get_failure_info(provider)
        if info is None or info.cooldown - (now - info.last_failure_time) <= 0:
            return ""
        return info.blocked_reason or ""

    def blocked_snapshot(
        self, forbidden: list[str] | None = None, now: float | None = None
    ) -> dict[str, tuple[float, str]]:
        """启用且非vision-only的provider中处于硬阻塞者的快照 {provider: (恢复时刻, 原因)}"""
        now = now if now is not None else time.time()
        forbidden_set = set(forbidden) if forbidden else set()
        snapshot: dict[str, tuple[float, str]] = {}
        for name, cfg in self.providers.items():
            if not cfg.enable or cfg.is_vision_only() or name in forbidden_set:
                continue
            detail = self.provider_blocked(name, now)
            if detail:
                snapshot[name] = detail
        return snapshot

    def has_usable_provider(self, forbidden: list[str] | None = None) -> bool:
        """是否存在启用且未硬阻塞的provider（额度耗尽等待及时切换探测，消息#16269）

        轻量探测：不发起请求、不改变current_provider/LRU账本，仅判断"现在是否有
        provider可用"。额度耗尽等待循环周期性调用本方法——一旦用户激活了有额度的
        provider（配置变更经mtime感知）或其他进程提前解除阻塞（failed_providers
        跨进程刷新），立即返回True，让等待方跳出死等、重新选择provider。

        判据与 AllProvidersBlockedError 触发条件完全一致：本方法返回True时
        get_provider 不会再抛"全部硬阻塞"而能选出可用provider；返回False则仍需等待。

        Args:
            forbidden: 本事务禁止使用的provider列表（可选）。传入时它们不计为可用，
                避免"可用者恰被禁止"导致等待方误判跳出后又被get_provider驳回空转。

        Returns:
            True = 存在启用、非vision-only、非forbidden且未硬阻塞的provider
        """
        forbidden_set = set(forbidden) if forbidden else set()
        now = time.time()
        for name, cfg in self.providers.items():
            if not cfg.enable or cfg.is_vision_only() or name in forbidden_set:
                continue
            # blocked_remaining 内部先刷新跨进程额度状态（_maybe_reload_failed_providers）
            if self.blocked_remaining(name, now) <= 0:
                return True
        return False

    def _wait_provider_usable(self, provider: str, task_id: int | None = None) -> float:
        """等待 provider 可用（启发式冷却与确定性硬阻塞均计入），期间刷新心跳

        🔧 事务#2666：显式指定/锁定的provider处于额度硬阻塞时，尊重用户意图仍
        用它，先等一等再发请求——立即返回只会发起注定失败的429请求。

        🔧 事务#3009：等待改为1秒小步循环，并具备三项能力（旧实现是一次性长睡，
        在 WebUI 上与"卡死"无法区分且完全不可打断）：
        - 每轮复查跨进程状态，恢复时刻被其他事务提前时立刻返回；
        - 每2秒检测事务状态/进程身份/未读紧急info，暂停·重启·紧急指示可立刻中断；
        - 向事务输出写一条可见的"⏳ 锁定provider额度冷却，等到HH:MM:SS"提示。

        🔧 事务#3145（消息#15931）：等待上限 LOCKED_PROVIDER_WAIT_CAP=10 秒——
        不再死等恢复时刻（实测常见59秒~几十分钟，事务在 WebUI 上停滞）。10秒
        预算耗尽即放行试探：若额度确未恢复，失败会再进冷却→再等10秒，形成
        "≤10秒粒度"的试探循环；若已提前恢复则立即正常发请求。

        Returns:
            实际等待秒数（0=立即可用）
        """
        remaining = self._usable_remaining(provider)
        if remaining <= 0:
            return 0.0
        wait_needed = min(remaining, LOCKED_PROVIDER_WAIT_CAP)
        blocked_detail = self.provider_blocked(provider)
        # 🔧 事务#3616：区分"额度硬阻塞"（服务端声明、带恢复时刻）与"请求失败后的
        # 启发式冷却"（SSE流停滞/连接错误…），并显示真实原因——此前一律写
        # "冷却/额度硬阻塞"，#3613实为流停滞却被当额度问题排查1小时。
        cooldown_reason = "" if blocked_detail else self.cooldown_reason(provider)
        _kind = "额度硬阻塞" if blocked_detail else "请求失败后启发式冷却"
        logger.warning(
            f"[LLMConfig] {provider} 不可用（{_kind}，剩余 {remaining:.1f} 秒），"
            f"等待 {wait_needed:.1f} 秒后返回（上限 {LOCKED_PROVIDER_WAIT_CAP:.0f} 秒，事务#3145）"
            + (
                f"（额度恢复时刻 "
                f"{time.strftime('%m-%d %H:%M:%S', time.localtime(blocked_detail[0]))}"
                f"{('，' + blocked_detail[1]) if blocked_detail[1] else ''}）"
                if blocked_detail
                else (f"（最近失败：{cooldown_reason}）" if cooldown_reason else "")
            )
        )
        # 🔧 事务#3009：等待必须在**事务输出**里可见。旧实现只写 server logger，
        # WebUI 侧一片空白——风主看到的是"事务卡死半小时"却毫不知原因。
        self._announce_provider_wait(
            provider, task_id, wait_needed, blocked_detail, cooldown_reason
        )

        # 🔧 事务#3009：小步睡眠 + 每轮复查。旧实现每30秒才醒一次且从不复查：
        # ① 其他事务落盘的更早恢复时刻不能及时生效；② 暂停/重启/紧急info完全打
        # 不断（resume 后新进程再挂一遍，旧进程仍挂到冷却结束才退出）。
        step = 1.0
        interrupt_interval = 2.0
        heartbeat_interval = 30.0
        waited = 0.0
        since_interrupt = 0.0
        since_heartbeat = 0.0
        while wait_needed > 0:
            sleep_time = min(step, wait_needed)
            time.sleep(sleep_time)
            waited += sleep_time
            wait_needed -= sleep_time
            since_interrupt += sleep_time
            since_heartbeat += sleep_time
            if task_id is None:
                continue
            # 跨进程复查：以落盘状态为准（其他事务的额度声明可能提前或推后恢复时刻）。
            # 同时受10秒总预算约束（事务#3145）：预算耗尽即放行试探，不死等恢复时刻。
            fresh = self._usable_remaining(provider)
            if fresh <= 0:
                logger.info(
                    f"[LLMConfig] {provider} 阻塞已解除（跨进程状态更新），"
                    f"已等待 {waited:.1f} 秒后返回"
                )
                break
            wait_needed = min(fresh, LOCKED_PROVIDER_WAIT_CAP - waited)
            if wait_needed <= 0:
                logger.info(
                    f"[LLMConfig] {provider} 仍不可用（剩余 {fresh:.1f} 秒），"
                    f"10秒等待预算耗尽，放行试探（事务#3145）"
                )
                break
            if since_interrupt >= interrupt_interval:
                since_interrupt = 0.0
                if self._wait_interrupted(task_id, provider):
                    break
            if since_heartbeat >= heartbeat_interval:
                since_heartbeat = 0.0
                try:
                    from peng.task.manager import TaskManager

                    task_manager = TaskManager()
                    task_manager.update_heartbeat(task_id)
                except Exception as e:
                    logger.debug(f"[LLMConfig] 心跳更新失败: {e}")
        return waited

    def _announce_provider_wait(
        self,
        provider: str,
        task_id: int | None,
        wait_needed: float,
        blocked_detail: tuple[float, str] | None,
        cooldown_reason: str = "",
    ) -> None:
        """把"锁定provider冷却/额度等待"写入事务输出（事务#3009）

        等待不是卡死，但静默等待在 WebUI 上与卡死无法区分；必须写明等什么、
        等到几点、能否打断。失败绝不阻塞等待主流程。

        🔧 事务#3616：硬阻塞（额度耗尽，带恢复时刻）与启发式冷却（请求失败后
        回避试探）文案分开，后者显示最近失败原因，不再误称"额度"。
        """
        if task_id is None:
            return
        # 短暂冷却不值得占用事务输出，避免刷屏。阈值与 LOCKED_PROVIDER_WAIT_CAP
        # 联动（事务#3145）：被10秒上限截断的等待恰好等于上限，仍会写这条提示，
        # 风主看到的"等待约X后继续"不会超过10秒。
        if wait_needed < LOCKED_PROVIDER_WAIT_CAP:
            return
        try:
            from peng.common.colors import ANSI_COLORS
            from peng.llm.tool_engine import fmt_wait_duration
            from peng.task.output_manager import get_output_manager

            if blocked_detail:
                detail = (
                    f"，恢复时刻 "
                    f"{time.strftime('%m-%d %H:%M:%S', time.localtime(blocked_detail[0]))}"
                    + (f"（{blocked_detail[1]}）" if blocked_detail[1] else "")
                )
                head = f"⏳ [LLMConfig] 锁定provider {provider} 额度硬阻塞"
                tail = "——这是额度等待而非卡死，暂停/取消/紧急info可立刻打断\n"
            else:
                detail = f"（最近失败：{cooldown_reason}）" if cooldown_reason else ""
                head = f"⏳ [LLMConfig] 锁定provider {provider} 请求失败后冷却中"
                tail = "——这是冷却等待而非卡死，暂停/取消/紧急info可立刻打断\n"
            msg = f"{head}{detail}，等待约{fmt_wait_duration(wait_needed)}后继续{tail}"
            get_output_manager().write_output(
                task_id=task_id,
                content=f"{ANSI_COLORS.get('bright_yellow')}{msg}{ANSI_COLORS.get('reset')}",
                source="system",
            )
        except Exception as e:  # pragma: no cover - 提示失败不影响等待语义
            logger.debug(f"[LLMConfig] 额度等待提示写入失败(忽略): {e}")

    def _wait_interrupted(self, task_id: int, provider: str) -> bool:
        """额度等待期间的中断检测（事务#3009）

        命中以下任一条件立刻结束等待：事务被暂停/取消（状态非 running/accepting）、
        事务被重启（DB记录的 process_id 与当前进程不同）、收到未读紧急info（!开头）。
        旧实现的整段 sleep 是检测真空期，resume/紧急指示完全无法生效。
        """
        try:
            from peng.task.info import (
                get_unread_info_items,
                is_urgent_content,
                parse_info_to_list_with_status,
            )
            from peng.task.manager import TaskManager

            task = TaskManager().db.get_task(task_id)
        except Exception as e:  # pragma: no cover - 查询失败不打断等待
            logger.debug(f"[LLMConfig] 等待中断检测查询失败(忽略): {e}")
            return False
        if not task:
            logger.info(f"[LLMConfig] 事务#{task_id} 已不存在，结束 {provider} 额度等待")
            return True
        status = task.get("status")
        if status not in ("running", "accepting"):
            logger.info(
                f"[LLMConfig] 事务#{task_id} 状态={status}（暂停/取消），结束 {provider} 额度等待"
            )
            return True
        pid = task.get("process_id")
        if pid and pid != os.getpid():
            logger.info(
                f"[LLMConfig] 事务#{task_id} 记录进程#{pid}≠当前#{os.getpid()}（已重启），"
                f"结束旧进程的 {provider} 额度等待"
            )
            return True
        info_items = parse_info_to_list_with_status(task.get("info") or "")
        urgent = [
            item for item in get_unread_info_items(info_items) if is_urgent_content(item["content"])
        ]
        if urgent:
            logger.info(
                f"[LLMConfig] 事务#{task_id} 收到紧急info（{len(urgent)}条），"
                f"结束 {provider} 额度等待立刻处理"
            )
            return True
        return False

    def mark_provider_blocked(
        self, provider: str, until_ts: float | None, reason: str = "额度耗尽(429)"
    ) -> None:
        """标记 provider 确定性硬阻塞到恢复时刻并**立即持久化**（事务#2666）

        【风主紧急指示】额度耗尽状态与恢复时间是跨进程事实：任何事务遇到
        额度耗尽报错都必须立刻落盘，新启动/restart/resume 的事务经
        load_failed_providers 继承该状态，绝不重复发起注定失败的请求。

        Args:
            provider: provider名称
            until_ts: 恢复时刻（epoch秒）。None=服务端未给出恢复时间——
                仍持久化"额度耗尽"事实，按 max_cooldown 保守冷却回避试探。
            reason: 原因文案（写入持久化记录，便于诊断与UI展示）
        """
        if not provider:
            return
        now = time.time()
        info = self._get_failure_info(provider)
        if info is None:
            info = FailureInfo(
                failure_count=0, last_failure_time=now, cooldown=self.default_cooldown
            )

        info.failure_count += 1
        info.last_failure_time = now
        if until_ts is not None:
            # 🔧 事务#3009：服务端声明的恢复时刻是**权威事实**，按最新声明重设阻塞
            # 窗口与启发式冷却。旧实现取 max()——上一次429留下的陈旧长冷却会给新的
            # "已恢复"声明续命：实测 z-glm5.3 额度 01:11:40 已恢复，00:54:44 留下的
            # cooldown=1015s 却在 01:11:39 再次429后被 max(1015,1)=1015 保留，把两个
            # 事务静默挂到 01:28:34（白等约17分钟）。
            info.unavailable_until = until_ts if until_ts > now else 0.0
            # floor=default_cooldown：多个事务同时醒来的惊群回避；cap=max_cooldown。
            info.cooldown = max(
                min(int(max(until_ts - now, 0)), self.max_cooldown), self.default_cooldown
            )
        else:
            # 额度耗尽但无恢复时刻：最长保守冷却，避免其他事务反复撞墙
            info.cooldown = self.max_cooldown
        info.blocked_updated_at = now
        info.blocked_reason = reason[:200]

        self._set_failure_info(provider, info)
        self.save_failed_providers()

    def rate_domain_for(self, provider: str) -> str:
        """🔧 事务#2689：该provider的限流域key（同api_key+base_url归组为同一账户）"""
        cfg = self.providers.get(provider)
        if cfg is None:
            return ""
        try:
            from peng.llm.rate_gate import rate_domain_key

            return rate_domain_key(
                {"base_url": cfg.base_url, "api_key": cfg.api_key, "provider": provider}
            )
        except Exception as e:  # pragma: no cover - 闸门模块不可用时不阻塞主流程
            logger.debug(f"[LLMConfig] 限流域key计算失败(忽略): {provider}: {e}")
            return ""

    def providers_in_rate_domain(self, domain: str) -> list[str]:
        """同限流域（同账户共享RPM配额池）内的启用provider（事务#2689）"""
        if not domain:
            return []
        try:
            from peng.llm.rate_gate import rate_domain_key
        except Exception:  # pragma: no cover
            return []
        names: list[str] = []
        for name, cfg in self.providers.items():
            if not cfg.enable or cfg.is_vision_only():
                continue
            try:
                if (
                    rate_domain_key(
                        {"base_url": cfg.base_url, "api_key": cfg.api_key, "provider": name}
                    )
                    == domain
                ):
                    names.append(name)
            except Exception:  # pragma: no cover
                continue
        return names

    def mark_domain_blocked(
        self, provider: str, until_ts: float | None, reason: str = "速率限制(429)"
    ) -> list[str]:
        """把与provider同限流域（同账户）的启用provider**一并**持久化硬阻塞（事务#2689）

        现场取证：z-glm5.3 与 z-glm5.3-flash 共用同一api_key（同账户共享RPM池），
        账户被速率限制后切换到 flash 必然再次429——切换同域provider毫无意义，
        必须整域一起回避，只有其他账户的provider才可能拿到流量。
        """
        domain = self.rate_domain_for(provider)
        names = self.providers_in_rate_domain(domain) if domain else [provider]
        marked: list[str] = []
        for name in names:
            try:
                self.mark_provider_blocked(name, until_ts, reason)
                marked.append(name)
            except Exception as e:
                logger.debug(f"[LLMConfig] 同域硬阻塞标记失败(忽略): {name}: {e}")
        return marked

    def get_icon(self, provider: str) -> str:
        v = self.providers.get(provider)
        if v:
            return v.icon
        return None

    def mark_success(self, provider: str) -> None:
        """标记 provider 成功（重置冷却 + 显式解除硬阻塞声明）

        成功时：
        - 失败次数清零、冷却时间重置为默认值（30 秒）
        - 硬阻塞（额度耗尽等）声明被**显式解除**并写入新的声明时间戳——
          成功请求证明该 provider 当前可用，此声明对其他进程同样权威
        - 保留记录但冷却过期后会自动清理
        """
        now = time.time()
        info = self._get_failure_info(provider)
        if info is None:
            info = FailureInfo(failure_count=0, cooldown=self.default_cooldown)
        info.failure_count = 0
        info.cooldown = self.default_cooldown
        # 更新最后失败时间，让清理机制尽快移除
        info.last_failure_time = now - info.cooldown - 1
        if info.unavailable_until > 0:
            # 显式解除硬阻塞：声明时间戳更新，其他进程按最新声明恢复可用
            info.unavailable_until = 0.0
            info.blocked_reason = ""
        info.blocked_updated_at = now
        self._set_failure_info(provider, info)
        # 立即持久化成功记录到磁盘（跨进程共享冷却/额度状态）
        self.save_failed_providers()

    def match_provider(self, provider: str, include_disabled: bool = False) -> str | None:
        """
        模糊匹配 provider

        Args:
            provider: 字符串（如 'glm', 'q', 'zhi'）
            include_disabled: 是否包含未启用的provider（用于@<provider>!锁定场景）

        Returns:
            匹配的 provider 名称，如果未找到则返回 None
        """
        if not provider:
            return None
        provider = provider.lower()
        if include_disabled:
            search_list = list(self.providers.keys())
        else:
            search_list = self._get_enabled_providers_sorted()

        # 首先尝试精确匹配
        for k in search_list:
            if k.lower() == provider:
                return k
        v: ProviderConfig
        # 尝试图标匹配
        for k in search_list:
            v = self.providers.get(k)
            if provider in v.icon or v.icon in provider:
                return k
        # 尝试provider名称匹配
        for k in search_list:
            if provider in k.lower():
                return k
        # 尝试模型名称匹配
        for k in search_list:
            v = self.providers.get(k)
            if provider in v.model.lower():
                return k
        return None

    def fetch_providers(self, content: str) -> tuple[list[str], bool, list[str]] | None:
        """
        从content 字符串识别@<provider>

        支持 @<provider名称> 和 @<emoji图标> 两种格式，
        emoji支持常见 Unicode emoji 范围（U+1F300-U+1FAFF, U+2600-U+27BF 等）。

        支持锁定语法：@<provider>! 表示永不切换provider（即使失败也不切换）
        支持禁止语法：@<provider>X 或 @<provider> X 表示此事务禁止使用此provider（只匹配大写X，小写x无效）

        Returns:
            (providers列表, locked标志, forbidden_providers列表) 或 None
            providers列表有序：带!锁定标记的provider排在最前（get_provider
            锁定时取favorites[0]，保证锁定语义指向用户带!指定的目标），
            其余按content中出现顺序排列
        """
        locked_list: list[str] = []  # 带!锁定标记的provider（按出现顺序）
        normal_list: list[str] = []  # 普通标记的provider（按出现顺序）
        locked = False
        forbidden = set([])
        if content:
            # emoji 匹配范围（覆盖常见 emoji）
            emoji_pat = r"[\U0001F1E0-\U0001F1FF\U0001F300-\U0001F9FF\U00002700-\U000027BF\U0001F600-\U0001F64F\U0001F680-\U0001F6FF\U00002600-\U000026FF\U0000FE00-\U0000FE0F\U0001FA00-\U0001FAFF]"
            # 匹配 @<provider>! 或 @<provider>！（! 支持半角!和全角！）
            # 同时支持 @<provider>X 或 @<provider> X 的禁止语法（只匹配大写X，小写x无效）
            # 🔧 事务#4035：排除 key=value 形式的功能标签（@mcp=xxx/@nest=xxx/@timer=300/@think=low/
            # @workdir=/x/@max=128K 等），其 key 不是 provider 引用——否则若某 provider 名/图标/模型
            # 含 "mcp"/"timer" 等子串，@mcp=fs 会被模糊匹配误命中为该 provider
            results = re.findall(
                r"@((?![a-zA-Z0-9\.\-_]+=)[a-zA-Z0-9\.\-_]+[!\uff01]*|" + emoji_pat + r"+[!\uff01]*)",
                content,
                re.IGNORECASE,
            )
            for r in results:
                c = r
                # 检测锁定标记（兼容半角!和全角！）
                is_locked = c.endswith("!") or c.endswith("\uff01")
                if is_locked:
                    locked = True
                    c = c.rstrip("!\uff01")
                # 带!锁定标记时搜索全部provider（含未启用），否则只搜已启用
                p = self.match_provider(c, include_disabled=is_locked)
                if p:
                    if is_locked and p not in locked_list:
                        locked_list.append(p)
                    elif not is_locked and p not in normal_list and p not in locked_list:
                        normal_list.append(p)
            # 检测禁止语法：@<provider>X 或 @<provider> X（只匹配大写X，小写x无效）
            # 同时支持 @<emoji>X 的禁止语法
            forbidden_results = re.findall(
                r"@((?![a-zA-Z0-9\.\-_]+=)[a-zA-Z0-9\.\-_]+\s*X|" + emoji_pat + r"+\s*X)", content
            )
            for r in forbidden_results:
                c = r.rstrip(" X")
                p = self.match_provider(c, include_disabled=True)
                if p:
                    forbidden.add(p)
        providers = locked_list + normal_list
        return (providers, locked, list(forbidden)) if providers or locked or forbidden else None

    def get_provider(
        self,
        current: str | None = None,
        favorites: list[str] | None = None,
        failed: bool = False,
        task_id: int | None = None,
        locked: bool = False,
        forbidden: list[str] | None = None,
        prefer_vision: bool = False,
        min_context_tokens: int | None = None,
        wait_for_usable: bool = True,
        failure_reason: str = "",
    ) -> dict[str, any] | None:
        """
        获取 provider 配置（统一入口）

        Args:
            failed: 是否标记当前 provider 为失败并切换到下一个
            locked: 锁定provider（来自 @<provider>! 语法），即使失败也不切换
            forbidden: 禁止使用的provider列表（来自 @<provider>X 语法），此事务中不使用这些provider
            prefer_vision: 优先使用支持多模态的provider（事务包含@file=/webui附件时True）
            min_context_tokens: 估算的请求输入token数（事务#1807）。传入时上下文
                能力装不下当前请求（输入token > 有效compact_threshold）的provider
                不会被切换选中，防止切换后必然400超限；全部不足时兜底返回能力
                最大的provider走既有400→冷却→上下文紧张→压缩/重启自愈链路。
                锁定(@provider!)与enable_fallback=False场景尊重用户显式意图，仅告警。
            wait_for_usable: 🔧 事务#2666。True=选中provider处于冷却/额度硬阻塞时
                **在本函数内等待到可用**再返回（请求路径用，避免发起注定失败的请求）。
                False=立即返回配置，不等待——信息型调用（UI/WebUI显示、单价/图标查询、
                配置预热）必须传False，否则会被额度恢复时刻挂住。

        Raises:
            AllProvidersBlockedError: 🔧 事务#2666——所有可用provider均处于
                **确定性硬阻塞**（额度耗尽带恢复时刻，状态持久化跨进程）。
                此时任何请求都必然再次失败，调用方（tool_engine）应按
                earliest_reset 等待后重试，而不是反复试探浪费时间与token。

        Returns:
            provider 配置字典（锁定/单provider模式尊重显式意图；显式指定的
            provider处于硬阻塞时在本函数内最多等10秒后返回，事务#3145）
        """
        import time

        # 🔧 事务#2666：先刷新跨进程失败/额度状态——其他事务落盘的额度耗尽声明
        # 必须对本事务即时生效（含锁定与单provider路径），避免长驻事务按自己
        # 内存里的陈旧状态反复撞墙。
        self._maybe_reload_failed_providers()

        # provider锁定：即使失败也不切换，直接返回锁定的provider配置
        if locked:
            # 确定锁定的provider名称：优先favorites（用户在事务content中显式@指定的
            # provider，带!锁定标记的排在favorites最前），其次current（client实例
            # 上一轮使用的provider，可能是首轮预热按priority自动选择的记录，
            # 非用户显式意图），最后已保存的current_provider（排除被禁止的）
            forbidden_set = set(forbidden) if forbidden else set()
            locked_provider = None
            if favorites:
                for fav in favorites:
                    if fav not in forbidden_set:
                        matched = self.match_provider(fav, include_disabled=True)
                        if matched and matched not in forbidden_set:
                            locked_provider = matched
                            break
            if not locked_provider and current and current in self.providers:
                if current not in forbidden_set:
                    locked_provider = current
            # 还没有，尝试使用已保存的 current_provider（排除被禁止的）
            if (
                not locked_provider
                and self.current_provider
                and self.current_provider not in forbidden_set
            ):
                locked_provider = self.current_provider

            if locked_provider and locked_provider in self.providers:
                prov_config = self.providers[locked_provider]
                # 检查是否允许使用未启用的provider
                if not prov_config.enable and not self.allow_locked_disabled:
                    logger.warning(
                        f"[LLMConfig] provider已锁定但未启用且allow_locked_disabled=False: {locked_provider}，忽略锁定"
                    )
                else:
                    # 锁定provider强制使用，不改变启用状态
                    self.current_provider = locked_provider
                    logger.info(
                        f"[LLMConfig] provider已锁定: {locked_provider} (enable={prov_config.enable})"
                    )
                    # 上下文能力校验（事务#1807）：锁定是用户显式意图不强切，仅告警
                    if not self._context_capacity_ok(locked_provider, min_context_tokens):
                        logger.warning(
                            f"[LLMConfig] 锁定provider {locked_provider} 上下文能力不足"
                            f"(请求输入~{min_context_tokens}tokens)，仍按锁定使用，"
                            f"请求可能上下文超限400（事务#1807）"
                        )
                    # 🔧 事务#2666：锁定provider额度耗尽（确定性硬阻塞）时仍尊重
                    # 用户显式意图用它，先小步等待避免立即撞429——等待上限10秒
                    # （事务#3145，LOCKED_PROVIDER_WAIT_CAP），预算耗尽放行试探。
                    # 信息型调用（wait_for_usable=False）不等待，避免被挂住。
                    if wait_for_usable:
                        self._wait_provider_usable(locked_provider, task_id)
                    _proxy_url, _proxy_name = self.resolve_provider_proxy(prov_config)
                    return {
                        "provider": locked_provider,
                        # 🔧 事务#3493：代理（命名代理解析后的最终URL，""=直连）
                        "proxy": _proxy_url,
                        "proxy_name": _proxy_name,
                        "api_key": prov_config.api_key,
                        "base_url": prov_config.base_url,
                        "model": prov_config.model,
                        "small_model": prov_config.small_model,
                        # 🔧 事务#1819：运行期vision禁用时返回disabled（附件将降级发送）
                        "vision": prov_config.vision
                        if not is_provider_vision_runtime_disabled(locked_provider)
                        else "disabled",
                        "thinking_mode": prov_config.thinking_mode
                        if prov_config.thinking_mode != "auto"
                        else self.thinking_mode,
                        "thinking_dead_loop_threshold": prov_config.thinking_dead_loop_threshold
                        if prov_config.thinking_dead_loop_threshold is not None
                        else self.thinking_dead_loop_threshold,
                        "content_dead_loop_threshold": prov_config.content_dead_loop_threshold
                        if prov_config.content_dead_loop_threshold is not None
                        else self.content_dead_loop_threshold,
                        "thinking_type": prov_config.thinking_type,
                        "reasoning_effort": prov_config.reasoning_effort,
                        "reasoning_disabled_fallback": prov_config.reasoning_disabled_fallback,
                        "thinking_persistence": prov_config.thinking_persistence,
                        "preserve_thinking": prov_config.preserve_thinking,
                        "timeout": self.timeout,
                        "max_tokens": prov_config.max_tokens
                        if prov_config.max_tokens is not None
                        else self.max_tokens,
                        "temperature": self.temperature,
                        "sampling_params": prov_config.sampling_params,
                        "icon": prov_config.icon,
                        "compact_threshold": prov_config.compact_threshold
                        if prov_config.compact_threshold is not None
                        else self.compact_threshold,
                        "compact_hint_threshold": prov_config.compact_hint_threshold
                        if prov_config.compact_hint_threshold is not None
                        else self.compact_hint_threshold,
                        "price_input_hit": prov_config.price_input_hit
                        if prov_config.price_input_hit is not None
                        else self.price_input_hit,
                        "price_input_miss": prov_config.price_input_miss
                        if prov_config.price_input_miss is not None
                        else self.price_input_miss,
                        "price_output": prov_config.price_output
                        if prov_config.price_output is not None
                        else self.price_output,
                        "thinking_budget": self.thinking_budget,
                        "frequency_penalty": prov_config.frequency_penalty
                        if prov_config.frequency_penalty is not None
                        else self.frequency_penalty,
                        "presence_penalty": prov_config.presence_penalty
                        if prov_config.presence_penalty is not None
                        else self.presence_penalty,
                        "overthinking_threshold": prov_config.overthinking_threshold
                        if prov_config.overthinking_threshold is not None
                        else self.overthinking_threshold,
                        "degenerate_loop_patterns": prov_config.degenerate_loop_patterns
                        if prov_config.degenerate_loop_patterns is not None
                        else self.degenerate_loop_patterns,
                        "symbol_output_threshold": prov_config.symbol_output_threshold
                        if prov_config.symbol_output_threshold is not None
                        else self.symbol_output_threshold,
                        "repeated_word_threshold": prov_config.repeated_word_threshold
                        if prov_config.repeated_word_threshold is not None
                        else self.repeated_word_threshold,
                        "repeated_phrase_maxlen": prov_config.repeated_phrase_maxlen
                        if prov_config.repeated_phrase_maxlen is not None
                        else self.repeated_phrase_maxlen,
                        "pua_threshold": prov_config.pua_threshold
                        if prov_config.pua_threshold is not None
                        else self.pua_threshold,
                        "empty_response_max_retries": prov_config.empty_response_max_retries
                        if prov_config.empty_response_max_retries is not None
                        else self.empty_response_max_retries,
                        "empty_response_retry_interval": prov_config.empty_response_retry_interval
                        if prov_config.empty_response_retry_interval is not None
                        else self.empty_response_retry_interval,
                    }

        forbidden_set = set(forbidden) if forbidden else set()
        if not self.enable_fallback and self.current_provider:
            # 如果 current_provider 被禁止，即使 enable_fallback=False 也要切换
            if self.current_provider in forbidden_set:
                pass  # 进入后面的切换逻辑
            elif (blocked_now := self.provider_blocked(self.current_provider)) is not None:
                # 🔧 事务#2666：单provider模式下该provider处于确定性硬阻塞
                # （额度耗尽带恢复时刻）——绝不发起注定失败的请求，由调用方
                # （tool_engine）等待到恢复时刻。阻塞状态已持久化，新启动/
                # restart/resume 的事务经 load_failed_providers 同样跳过。
                raise AllProvidersBlockedError(
                    f"单provider模式(enable_fallback=False)指定的 {self.current_provider} "
                    f"额度耗尽/硬阻塞至 "
                    f"{time.strftime('%m-%d %H:%M:%S', time.localtime(blocked_now[0]))}"
                    + (f"（{blocked_now[1]}）" if blocked_now[1] else ""),
                    {self.current_provider: blocked_now[0]},
                )
            else:
                # 返回完整的 provider 字典
                prov_config = self.providers[self.current_provider]
                # 上下文能力校验（事务#1807）：enable_fallback=False为用户显式
                # 单provider模式不强切，仅告警
                if not self._context_capacity_ok(self.current_provider, min_context_tokens):
                    logger.warning(
                        f"[LLMConfig] enable_fallback=False，provider {self.current_provider} "
                        f"上下文能力不足(请求输入~{min_context_tokens}tokens)，"
                        f"仍按配置使用，请求可能上下文超限400（事务#1807）"
                    )
                _proxy_url, _proxy_name = self.resolve_provider_proxy(prov_config)
                return {
                    "provider": self.current_provider,
                    # 🔧 事务#3493：代理（命名代理解析后的最终URL，""=直连）
                    "proxy": _proxy_url,
                    "proxy_name": _proxy_name,
                    "api_key": prov_config.api_key,
                    "base_url": prov_config.base_url,
                    "model": prov_config.model,
                    "small_model": prov_config.small_model,
                    # 🔧 事务#1819：运行期vision禁用时返回disabled（附件将降级发送）
                    "vision": prov_config.vision
                    if not is_provider_vision_runtime_disabled(self.current_provider)
                    else "disabled",
                    "thinking_mode": prov_config.thinking_mode
                    if prov_config.thinking_mode != "auto"
                    else self.thinking_mode,
                    "thinking_dead_loop_threshold": prov_config.thinking_dead_loop_threshold
                    if prov_config.thinking_dead_loop_threshold is not None
                    else self.thinking_dead_loop_threshold,
                    "content_dead_loop_threshold": prov_config.content_dead_loop_threshold
                    if prov_config.content_dead_loop_threshold is not None
                    else self.content_dead_loop_threshold,
                    "thinking_type": prov_config.thinking_type,
                    "reasoning_effort": prov_config.reasoning_effort,
                    "reasoning_disabled_fallback": prov_config.reasoning_disabled_fallback,
                    "thinking_persistence": prov_config.thinking_persistence,
                    "preserve_thinking": prov_config.preserve_thinking,
                    "timeout": self.timeout,
                    "max_tokens": prov_config.max_tokens
                    if prov_config.max_tokens is not None
                    else self.max_tokens,
                    "temperature": self.temperature,
                    "sampling_params": prov_config.sampling_params,
                    "icon": prov_config.icon,
                    "compact_threshold": prov_config.compact_threshold
                    if prov_config.compact_threshold is not None
                    else self.compact_threshold,
                    "compact_hint_threshold": prov_config.compact_hint_threshold
                    if prov_config.compact_hint_threshold is not None
                    else self.compact_hint_threshold,
                    "price_input_hit": prov_config.price_input_hit
                    if prov_config.price_input_hit is not None
                    else self.price_input_hit,
                    "price_input_miss": prov_config.price_input_miss
                    if prov_config.price_input_miss is not None
                    else self.price_input_miss,
                    "price_output": prov_config.price_output
                    if prov_config.price_output is not None
                    else self.price_output,
                    "thinking_budget": self.thinking_budget,
                    "frequency_penalty": prov_config.frequency_penalty
                    if prov_config.frequency_penalty is not None
                    else self.frequency_penalty,
                    "presence_penalty": prov_config.presence_penalty
                    if prov_config.presence_penalty is not None
                    else self.presence_penalty,
                    "overthinking_threshold": prov_config.overthinking_threshold
                    if prov_config.overthinking_threshold is not None
                    else self.overthinking_threshold,
                    "degenerate_loop_patterns": prov_config.degenerate_loop_patterns
                    if prov_config.degenerate_loop_patterns is not None
                    else self.degenerate_loop_patterns,
                    "symbol_output_threshold": prov_config.symbol_output_threshold
                    if prov_config.symbol_output_threshold is not None
                    else self.symbol_output_threshold,
                    "repeated_word_threshold": prov_config.repeated_word_threshold
                    if prov_config.repeated_word_threshold is not None
                    else self.repeated_word_threshold,
                    "repeated_phrase_maxlen": prov_config.repeated_phrase_maxlen
                    if prov_config.repeated_phrase_maxlen is not None
                    else self.repeated_phrase_maxlen,
                    "pua_threshold": prov_config.pua_threshold
                    if prov_config.pua_threshold is not None
                    else self.pua_threshold,
                    "empty_response_max_retries": prov_config.empty_response_max_retries
                    if prov_config.empty_response_max_retries is not None
                    else self.empty_response_max_retries,
                    "empty_response_retry_interval": prov_config.empty_response_retry_interval
                    if prov_config.empty_response_retry_interval is not None
                    else self.empty_response_retry_interval,
                }

        # 清理过期的失败记录
        self._clean_expired_failures()

        # 处理失败标记
        if failed:
            # 记录失败（自适应冷却时间，事务#3616：连同真实原因落盘）
            if current and current in self.providers:
                self._record_failure(current, failure_reason)

        # 🔧 核心原则：没有出错就不切换！
        # 当 failed=False 且 current provider 存在且可用时，直接返回 current
        # 只有在以下情况才切换：
        # 1. failed=True（当前 provider 报错）
        # 2. current 为空（首次连接）
        # 3. current 不可用（未启用、在冷却中、或被禁止）
        # 4. prefer_vision=True 且 current 不支持多模态（切换到vision provider）
        # 5. favorites（事务content显式@指定的provider）存在且 current 不在其中
        forbidden_set = set(forbidden) if forbidden else set()
        favorites_set = set(favorites) if favorites else set()
        _rebalance_target: str | None = None  # 事务#3183：粘性过载再平衡目标
        if not failed and current and current in self.providers and current not in forbidden_set:
            prov_config = self.providers[current]
            # 用户在事务content中显式@指定的provider（favorites）优先级最高：
            # current不在favorites中时不直接复用current（current可能只是首轮
            # 预热按priority自动选择的记录，非用户显式意图），落入下方切换逻辑
            if favorites_set and current not in favorites_set:
                logger.info(
                    f"[LLMConfig] 事务显式指定provider {sorted(favorites_set)}，"
                    f"不复用current {current}，切换到指定provider"
                )
            # 多模态优先：current不支持vision时切换到vision provider
            # （显式favorites/@provider指定的优先级高于prefer_vision，不覆盖）
            # 🔧 事务#1819：运行期vision禁用的provider同样视为不支持多模态
            elif (
                prefer_vision
                and not favorites
                and (
                    not prov_config.is_vision_enabled()
                    or prov_config.is_vision_only()
                    or is_provider_vision_runtime_disabled(current)
                )
            ):
                logger.info(
                    f"[LLMConfig] {current}不支持多模态，切换到vision provider处理多模态内容"
                )
            elif self.blocked_remaining(current) > 0:
                # 🔧 事务#2666：current处于确定性硬阻塞（额度耗尽带恢复时刻），
                # 复用必然再次429——不复用，落入切换逻辑选其他可用provider；
                # 若全部硬阻塞则 get_provider 抛 AllProvidersBlockedError 由
                # tool_engine 等待恢复时刻（状态持久化，跨事务生效）
                detail = self.provider_blocked(current) or (0.0, "")
                logger.warning(
                    f"[LLMConfig] {current}额度耗尽/硬阻塞至"
                    f" {time.strftime('%m-%d %H:%M:%S', time.localtime(detail[0]))}"
                    f"{('（' + detail[1] + '）') if detail[1] else ''}，不复用current，"
                    f"切换到其他可用provider（事务#2666）"
                )
            else:
                # 上下文能力校验（事务#1807）：current装不下当前请求时不复用
                # （config热改compact_threshold/上下文跨阈值增长等场景），落入切换逻辑
                if not self._context_capacity_ok(current, min_context_tokens):
                    logger.warning(
                        f"[LLMConfig] {current}上下文能力不足"
                        f"(请求输入~{min_context_tokens}tokens)，不复用current，"
                        f"切换到能力足够的provider（事务#1807）"
                    )
                # 检查 current provider 是否仍然可用（启用且非vision-only）
                elif prov_config.enable and not prov_config.is_vision_only():
                    failure_info = self._get_failure_info(current)
                    if not failure_info or (
                        time.time() - failure_info.last_failure_time > failure_info.cooldown
                    ):
                        # 🔧 事务#3183：粘性复用前的负载再平衡检查——current过载
                        # （活跃事务数超其max_concurrent，请求必然排队等槽位）且存在
                        # 有空余容量的可用provider时切换，否则保持粘性。这是"没有
                        # 出错就不切换"原则的必要例外：过载排队是实打实的卡顿
                        # （实测事务等待并发槽位190s+），且因流停滞冷却/上下文容量
                        # 等历史原因迁出的任务在原provider恢复后无法回流，失衡单调
                        # 恶化。用户显式@指定的provider（current∈favorites）尊重
                        # 显式意图，不再平衡。
                        _rebalance_target = (
                            None
                            if (favorites_set and current in favorites_set)
                            else self._load_rebalance_target(
                                current,
                                prefer_vision=prefer_vision,
                                min_context_tokens=min_context_tokens,
                                forbidden=forbidden_set,
                            )
                        )
                        if _rebalance_target is None:
                            # current provider 可用，直接使用它，不切换
                            self.current_provider = current
                            _proxy_url, _proxy_name = self.resolve_provider_proxy(prov_config)
                            result = {
                                "provider": current,
                                # 🔧 事务#3493：代理（命名代理解析后的最终URL，""=直连）
                                "proxy": _proxy_url,
                                "proxy_name": _proxy_name,
                                "api_key": prov_config.api_key,
                                "base_url": prov_config.base_url,
                                "model": prov_config.model,
                                "small_model": prov_config.small_model,
                                # 🔧 事务#1819：运行期vision禁用时返回disabled（附件将降级发送）
                                "vision": prov_config.vision
                                if not is_provider_vision_runtime_disabled(current)
                                else "disabled",
                                "thinking_mode": prov_config.thinking_mode
                                if prov_config.thinking_mode != "auto"
                                else self.thinking_mode,
                                "thinking_type": prov_config.thinking_type,
                                "reasoning_effort": prov_config.reasoning_effort,
                                "reasoning_disabled_fallback": prov_config.reasoning_disabled_fallback,
                                "thinking_persistence": prov_config.thinking_persistence,
                                "preserve_thinking": prov_config.preserve_thinking,
                                "timeout": self.timeout,
                                "max_tokens": prov_config.max_tokens
                                if prov_config.max_tokens is not None
                                else self.max_tokens,
                                "temperature": self.temperature,
                                "sampling_params": prov_config.sampling_params,
                                "icon": prov_config.icon,
                                "compact_threshold": prov_config.compact_threshold
                                if prov_config.compact_threshold is not None
                                else self.compact_threshold,
                                "compact_hint_threshold": prov_config.compact_hint_threshold
                                if prov_config.compact_hint_threshold is not None
                                else self.compact_hint_threshold,
                                "price_input_hit": prov_config.price_input_hit
                                if prov_config.price_input_hit is not None
                                else self.price_input_hit,
                                "price_input_miss": prov_config.price_input_miss
                                if prov_config.price_input_miss is not None
                                else self.price_input_miss,
                                "price_output": prov_config.price_output
                                if prov_config.price_output is not None
                                else self.price_output,
                                "thinking_budget": self.thinking_budget,
                                "frequency_penalty": prov_config.frequency_penalty
                                if prov_config.frequency_penalty is not None
                                else self.frequency_penalty,
                                "overthinking_threshold": prov_config.overthinking_threshold
                                if prov_config.overthinking_threshold is not None
                                else self.overthinking_threshold,
                                "degenerate_loop_patterns": prov_config.degenerate_loop_patterns
                                if prov_config.degenerate_loop_patterns is not None
                                else self.degenerate_loop_patterns,
                                "symbol_output_threshold": prov_config.symbol_output_threshold
                                if prov_config.symbol_output_threshold is not None
                                else self.symbol_output_threshold,
                                "repeated_word_threshold": prov_config.repeated_word_threshold
                                if prov_config.repeated_word_threshold is not None
                                else self.repeated_word_threshold,
                                "repeated_phrase_maxlen": prov_config.repeated_phrase_maxlen
                                if prov_config.repeated_phrase_maxlen is not None
                                else self.repeated_phrase_maxlen,
                                "pua_threshold": prov_config.pua_threshold
                                if prov_config.pua_threshold is not None
                                else self.pua_threshold,
                                "empty_response_max_retries": prov_config.empty_response_max_retries
                                if prov_config.empty_response_max_retries is not None
                                else self.empty_response_max_retries,
                                "empty_response_retry_interval": prov_config.empty_response_retry_interval
                                if prov_config.empty_response_retry_interval is not None
                                else self.empty_response_retry_interval,
                                "presence_penalty": prov_config.presence_penalty
                                if prov_config.presence_penalty is not None
                                else self.presence_penalty,
                            }
                            return result
                        logger.warning(
                            f"[LLMConfig] 粘性provider {current} 已过载，负载均衡切换到: {_rebalance_target}"
                        )
                    else:
                        logger.warning(f"[LLMConfig] {current}在冷却中，需要切换到其他provider")
                else:
                    if prov_config.is_vision_only():
                        logger.warning(
                            f"[LLMConfig] {current}是vision-only provider，需要切换到其他provider"
                        )
                    else:
                        logger.warning(f"[LLMConfig] {current}未启用，需要切换到其他provider")

        # 以下是需要切换 provider 的逻辑（failed=True/current不可用/需要vision切换/
        # 粘性过载再平衡——事务#3183）
        # 确定要获取的 provider
        auto_selected = False  # 标记是否通过自动选择确定（已考虑冷却）
        if _rebalance_target is not None:
            # 事务#3183：粘性过载再平衡已确定目标（有空余容量的provider），直接使用；
            # 下方 enable/冷却/上下文guard 公共检查继续生效。再平衡是主动"新分配"，
            # 与自动选择路径一致推进LRU（record_assignment），rank下轮立即感知。
            target_provider = _rebalance_target
            self._note_auto_assignment(target_provider, task_id)
        elif not favorites:
            # 优先使用 shifts 中第一个不在冷却中的 provider（即 priority 最高的可用 provider）
            # prefer_vision=True 时在vision provider中选最优
            # min_context_tokens过滤掉上下文能力不足的provider（事务#1807）
            target_provider = self._get_best_available_provider(
                forbidden=forbidden,
                prefer_vision=prefer_vision,
                min_context_tokens=min_context_tokens,
                task_id=task_id,
            )
            auto_selected = True
        else:
            # 尝试模糊匹配，排除被禁止的provider
            forbidden_set = set(forbidden) if forbidden else set()
            valid_favorites = [fav for fav in favorites if fav not in forbidden_set]
            if valid_favorites:
                # 🔧 事务#2666：显式@指定的favorites中优先选未处于硬阻塞者——
                # 全部favorites都硬阻塞时保留用户显式意图（不擅自换provider），
                # 由下方等待逻辑最多等10秒后放行试探（事务#3145）。
                usable_favs = [
                    fav
                    for fav in valid_favorites
                    if self.blocked_remaining(self.match_provider(fav) or fav) <= 0
                ]
                pool = usable_favs or valid_favorites
                if not usable_favs:
                    logger.warning(
                        "[LLMConfig] 显式指定的favorites全部处于硬阻塞"
                        "（额度耗尽等），按用户意图保留并等待恢复时刻（事务#2666）"
                    )
                r = random.randint(0, len(pool) - 1)
                target_provider = self.match_provider(pool[r])
            else:
                # 所有favorites都被禁止，使用自动选择
                target_provider = self._get_best_available_provider(
                    forbidden=forbidden,
                    min_context_tokens=min_context_tokens,
                    task_id=task_id,
                )
                auto_selected = True

        # 🔧 事务#2666：target缺失时的兜底必须尊重硬阻塞事实——所有启用provider
        # 都在硬阻塞（额度耗尽带恢复时刻）时抛 AllProvidersBlockedError，由
        # tool_engine 等待最早恢复时刻；绝不兜底挑一个注定再次429的provider。
        if not target_provider or target_provider not in self.providers:
            enabled_usable = [
                p
                for p in self._get_enabled_providers_sorted()
                if p not in forbidden_set and self.blocked_remaining(p) <= 0
            ]
            if not enabled_usable:
                blocked_all = self.blocked_snapshot(forbidden=forbidden)
                if blocked_all:
                    raise AllProvidersBlockedError(
                        f"所有provider均处于额度耗尽/硬阻塞，不发起注定失败的请求："
                        f"{_fmt_block_detail(blocked_all)}",
                        {p: u for p, (u, _r) in blocked_all.items()},
                    )
                # 🔧 事务#3616：启用中的provider若仅因调用方禁止列表（事务级停滞熔断）
                # 被排除，绝不能 sys.exit 杀死事务进程——进程一死禁止列表随进程清空，
                # heartbeat强制重启后同一请求再次停滞（#3613循环6次）。改为抛出
                # 可恢复异常，由调用方放宽禁止列表/调整请求策略后继续。
                _forbidden_set = set(forbidden or [])
                forbidden_only = [
                    p
                    for p in self._get_enabled_providers_sorted(balanced=False)
                    if p in _forbidden_set and self.blocked_remaining(p) <= 0
                ]
                if forbidden_only:
                    raise AllProvidersForbiddenError(
                        f"启用中的provider全部被本事务禁止列表排除（无硬阻塞，本身可用）："
                        f"{', '.join(forbidden_only)}",
                        forbidden_only,
                    )
                logger.error("❌ [LLMConfig] config/peng.json中没有可用的provider配置！")
                sys.exit(1)
            # 🔧 事务#2783：兜底保持prefer_vision语义——_get_best_available_provider
            # 因上下文能力过滤等返回None时，按纯priority兜底会选中非vision的
            # 主力文本provider，附件被静默降级、图片识别失效。优先vision provider。
            first_provider = self._vision_prefer_pool(enabled_usable, prefer_vision)[0]
            logger.warning(
                f"[LLMConfig] target_provider无效 ({target_provider})，"
                f"使用priority最高的可用provider: {first_provider}"
            )
            target_provider = first_provider

        # 检查target_provider是否启用
        original_provider = target_provider  # 保存原始provider名称，用于日志记录
        prov_config_check = self.providers[target_provider]
        if not prov_config_check.enable or prov_config_check.is_vision_only():
            reason = "未启用" if not prov_config_check.enable else "是vision-only provider"
            # 当前provider不可用，尝试切换到下一个启用的provider（按priority排序）
            enabled_providers = self._get_enabled_providers_sorted()
            # 过滤掉被禁止的provider
            if forbidden:
                enabled_providers = [p for p in enabled_providers if p not in set(forbidden)]
            # 🔧 事务#2666：同样优先非硬阻塞者；全硬阻塞则等待恢复时刻而非死磕
            enabled_usable = [p for p in enabled_providers if self.blocked_remaining(p) <= 0]
            if enabled_usable:
                # 使用priority最高的启用的provider（排除硬阻塞）
                # 🔧 事务#2783：同样保持prefer_vision语义（favorites路径兜底）
                target_provider = self._vision_prefer_pool(enabled_usable, prefer_vision)[0]
                logger.warning(
                    f"[LLMConfig] {original_provider}{reason}，切换到priority最高的provider: {target_provider}"
                )
            elif enabled_providers:
                logger.warning(
                    f"[LLMConfig] {original_provider}{reason}，其余provider均处于硬阻塞"
                    f"（额度耗尽等），保留 {original_provider} 并等待恢复时刻（事务#2666）"
                )
            else:
                logger.error("❌ [LLMConfig] config/peng.json中没有可用的provider！")
                sys.exit(1)

        # 检查 provider 是否在冷却中（仅对显式指定的 provider 执行，自动选择已在 _get_best_available_provider 中处理）
        if not auto_selected:
            failure_info = self._get_failure_info(target_provider)
            if failure_info:
                current_time = time.time()
                if current_time - failure_info.last_failure_time <= failure_info.cooldown:
                    # 还在冷却中，强制切换到下一个 provider（全部失败也要换一个返回！）
                    fallback = self._get_best_available_provider(
                        forbidden=forbidden,
                        min_context_tokens=min_context_tokens,
                        task_id=task_id,
                    )
                    if fallback and fallback in self.providers:
                        logger.warning(f"[LLMConfig] {target_provider}在冷却中，切换到: {fallback}")
                        target_provider = fallback

        # 🔧 事务#2666：target仍不可用（冷却/确定性硬阻塞）时先小步等待，
        # 避免立即返回导致报错循环——显式指定provider时用户意图是"就用它"。
        # 等待上限10秒（事务#3145）：预算耗尽放行试探，失败再冷却→再等10秒
        # （等待统一走 _wait_provider_usable）。

        # 上下文能力最终guard（事务#1807）：favorites匹配/target无效时的兜底列表
        # 等路径可能选中能力不足的provider（_get_best_available_provider全被过滤
        # 返回None时，target来自未过滤的_get_enabled_providers_sorted）。
        # 此时改选enabled非vision-only非forbidden中有效compact_threshold最大者；
        # 全部不足时也返回能力最大者——由上层走既有400→冷却→上下文紧张告警→
        # 压缩/重启自愈链路，绝不因能力校验而sys.exit或死等。
        if not self._context_capacity_ok(target_provider, min_context_tokens):
            enabled_providers = self._get_enabled_providers_sorted()
            if forbidden:
                enabled_providers = [p for p in enabled_providers if p not in set(forbidden)]
            # 🔧 事务#2783：guard兜底同样保持prefer_vision语义——全部能力
            # 不足时按纯"能力最大"兜底会选中非vision provider（compact_threshold
            # 并列时取池首=priority最高的主力文本模型），附件被静默降级为文本、
            # 图片识别失效。capable/usable_pool均从vision筛选后的池派生。
            enabled_providers = self._vision_prefer_pool(enabled_providers, prefer_vision)
            # 🔧 事务#2666：能力足够的provider全部处于硬阻塞时，宁可等待恢复时刻，
            # 也不发起注定400超限的请求（换到能力不足的provider同样必然失败）。
            # 排序优先级：能力足够且未阻塞 → 能力足够但阻塞（等待）→ 全能力不足
            # 时兜底能力最大者（走既有400→压缩/重启自愈链路）。
            capable = [
                p for p in enabled_providers if self._context_capacity_ok(p, min_context_tokens)
            ]
            capable_unblocked = [p for p in capable if self.blocked_remaining(p) <= 0]
            _prev_target = target_provider
            if capable_unblocked:
                target_provider = max(
                    capable_unblocked, key=lambda p: self._effective_compact_threshold(p)
                )
                logger.warning(
                    f"[LLMConfig] {_prev_target}上下文能力不足"
                    f"(请求输入~{min_context_tokens}tokens)，"
                    f"切换到能力足够且未阻塞的provider: {target_provider} "
                    f"(compact_threshold={self._effective_compact_threshold(target_provider)})（事务#1807）"
                )
            elif capable:
                best_capable = max(capable, key=lambda p: self._effective_compact_threshold(p))
                logger.warning(
                    f"[LLMConfig] 上下文能力足够的provider全部处于硬阻塞（额度耗尽等），"
                    f"选择能力最大的 {best_capable} 并等待其额度恢复时刻再发请求"
                    f"（不发起注定超限400的请求，事务#2666/#1807）"
                )
                target_provider = best_capable
            else:
                usable_pool = [p for p in enabled_providers if self.blocked_remaining(p) <= 0]
                if not usable_pool:
                    usable_pool = enabled_providers
                if usable_pool:
                    best_capacity = max(
                        usable_pool, key=lambda p: self._effective_compact_threshold(p)
                    )
                    logger.warning(
                        f"[LLMConfig] {target_provider}上下文能力不足"
                        f"(请求输入~{min_context_tokens}tokens)，无能力足够的可用provider，"
                        f"兜底使用能力最大的provider: {best_capacity} "
                        f"(compact_threshold={self._effective_compact_threshold(best_capacity)})，"
                        f"可能仍上下文超限，将走压缩/重启自愈链路（事务#1807）"
                    )
                    target_provider = best_capacity

        # 🔧 事务#2666：最终选定的provider若仍不可用（冷却/额度硬阻塞），
        # 等待到可用才返回——绝不把"注定失败的provider"交还给调用方发请求。
        # 信息型调用（wait_for_usable=False）立即返回，不被额度恢复时刻挂住。
        if wait_for_usable:
            self._wait_provider_usable(target_provider, task_id)

        # 同步更新 current_provider（跟踪当前实际使用的 provider）
        self.current_provider = target_provider

        # 获取 provider 配置
        prov_config = self.providers[target_provider]

        # 🔧 事务#3493：解析 provider 代理（命名代理/直接URL → 最终代理URL）
        _proxy_url, _proxy_name = self.resolve_provider_proxy(prov_config)

        # 构建返回的 dict（包含所有需要的值）
        result = {
            "provider": target_provider,
            # 🔧 事务#3493：代理（命名代理解析后的最终URL，""=直连）
            "proxy": _proxy_url,
            "proxy_name": _proxy_name,
            "api_key": prov_config.api_key,
            "base_url": prov_config.base_url,
            "model": prov_config.model,
            "small_model": prov_config.small_model,
            # 🔧 事务#1819：运行期vision禁用时返回disabled（附件将降级发送）
            "vision": prov_config.vision
            if not is_provider_vision_runtime_disabled(target_provider)
            else "disabled",
            "thinking_mode": prov_config.thinking_mode
            if prov_config.thinking_mode != "auto"
            else self.thinking_mode,
            "thinking_type": prov_config.thinking_type,
            "reasoning_effort": prov_config.reasoning_effort,
            "reasoning_disabled_fallback": prov_config.reasoning_disabled_fallback,
            "thinking_persistence": prov_config.thinking_persistence,
            "preserve_thinking": prov_config.preserve_thinking,
            "timeout": self.timeout,
            "max_tokens": prov_config.max_tokens
            if prov_config.max_tokens is not None
            else self.max_tokens,
            "temperature": self.temperature,
            "sampling_params": prov_config.sampling_params,
            "icon": prov_config.icon,
            "compact_threshold": prov_config.compact_threshold
            if prov_config.compact_threshold is not None
            else self.compact_threshold,
            "compact_hint_threshold": prov_config.compact_hint_threshold
            if prov_config.compact_hint_threshold is not None
            else self.compact_hint_threshold,
            "price_input_hit": prov_config.price_input_hit
            if prov_config.price_input_hit is not None
            else self.price_input_hit,
            "price_input_miss": prov_config.price_input_miss
            if prov_config.price_input_miss is not None
            else self.price_input_miss,
            "price_output": prov_config.price_output
            if prov_config.price_output is not None
            else self.price_output,
            "thinking_budget": self.thinking_budget,
            "frequency_penalty": prov_config.frequency_penalty
            if prov_config.frequency_penalty is not None
            else self.frequency_penalty,
            "presence_penalty": prov_config.presence_penalty
            if prov_config.presence_penalty is not None
            else self.presence_penalty,
            "overthinking_threshold": prov_config.overthinking_threshold
            if prov_config.overthinking_threshold is not None
            else self.overthinking_threshold,
            "degenerate_loop_patterns": prov_config.degenerate_loop_patterns
            if prov_config.degenerate_loop_patterns is not None
            else self.degenerate_loop_patterns,
            "symbol_output_threshold": prov_config.symbol_output_threshold
            if prov_config.symbol_output_threshold is not None
            else self.symbol_output_threshold,
            "repeated_word_threshold": prov_config.repeated_word_threshold
            if prov_config.repeated_word_threshold is not None
            else self.repeated_word_threshold,
            "repeated_phrase_maxlen": prov_config.repeated_phrase_maxlen
            if prov_config.repeated_phrase_maxlen is not None
            else self.repeated_phrase_maxlen,
            "pua_threshold": prov_config.pua_threshold
            if prov_config.pua_threshold is not None
            else self.pua_threshold,
            "empty_response_max_retries": prov_config.empty_response_max_retries
            if prov_config.empty_response_max_retries is not None
            else self.empty_response_max_retries,
            "empty_response_retry_interval": prov_config.empty_response_retry_interval
            if prov_config.empty_response_retry_interval is not None
            else self.empty_response_retry_interval,
        }

        return result  # 永不返回None

    def save_failed_providers(self) -> None:
        """保存失败/额度状态记录到磁盘（跨进程合并 + flock互斥 + 原子替换）

        【风主紧急指示】额度耗尽状态与恢复时刻是**跨进程事实**：任何事务遇到
        额度耗尽报错都必须立即落盘，新启动/restart/resume 的事务经
        load_failed_providers 继承该状态，绝不重复发起注定失败的请求。多个
        runner 进程并发读写同一文件，因此必须互斥且原子：
        - flock 独占锁（锁文件永不删除，inode 稳定，沿用 llm/concurrency.py 教训）
        - tmp + os.replace 原子替换（避免读到半截 JSON）
        - **字段级双轨合并**（谁声明更晚谁胜出）：
          * 启发式冷却字段（failure_count/last_failure_time/cooldown）：按
            last_failure_time 较新的胜出；
          * 额度硬阻塞声明（unavailable_until/blocked_updated_at/blocked_reason）：
            按 blocked_updated_at 较新的胜出——"成功解除"(unavailable_until=0)
            与"新额度耗尽声明"都是最新声明，不会被其他进程的旧记录复活覆盖。

        文件格式:
        {
            "zhipu": {"failure_count": 2, "last_failure_time": 1234567890.123,
                      "cooldown": 10, "unavailable_until": 1770000000.0,
                      "blocked_updated_at": 1769999999.5,
                      "blocked_reason": "额度耗尽(429)，文案重置时刻2026-11-10 18:31:28"},
            "dashscope": {"failure_count": 1, "last_failure_time": ..., "cooldown": 5}
        }
        """
        failed_file = getattr(self, "_failed_providers_path", None)
        if not failed_file:
            return
        try:
            ensure_dir_with_owner(failed_file.parent)
        except Exception as e:
            logger.debug(f"[LLMConfig] 失败记录目录准备失败(忽略): {e}")
            return

        # 转换为可序列化的字典
        data = {
            provider: info.to_dict() if isinstance(info, FailureInfo) else info
            for provider, info in self.failed_providers.items()
        }

        lock = _StateFileLock(failed_file.with_name(failed_file.name + ".lock"))
        locked = lock.acquire()
        if not locked:
            logger.debug(
                "[LLMConfig] failed_providers 锁获取失败，直接写入内存状态"
                "（其他进程的额度声明按时间戳在下次合并时胜出）"
            )
        try:
            # 合并策略：读取文件当前内容，与内存记录按字段级"最新声明优先"合并
            # （规则见 _merge_failed_records——冷却按last_failure_time，额度
            # 硬阻塞按blocked_updated_at，多进程互不覆盖丢失）
            if failed_file.exists():
                try:
                    with open(failed_file, encoding="utf-8") as f:
                        file_data = json.load(f)
                    if isinstance(file_data, dict):
                        data = self._merge_failed_records(data, file_data)
                except Exception as e:
                    logger.debug(f"[LLMConfig] 失败记录读取/合并失败(用内存状态继续): {e}")

            # 原子写（tmp + os.replace），配合flock保证多进程不互相覆盖
            tmp = failed_file.with_name(failed_file.name + f".tmp{os.getpid()}")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(str(tmp), str(failed_file))
            try:
                chown_to_project_owner(failed_file)
            except Exception:
                pass
        except Exception as e:
            import traceback

            logger.error(
                f"❌ save_failed_providers() - loader.py: 异常 - {e}\n{traceback.format_exc()}"
            )
            # 静默失败，不影响主流程
            pass
        finally:
            if locked:
                lock.release()

    def load_failed_providers(self) -> None:
        """从磁盘加载失败记录（路径由 PathsConfig.failed_providers_json 配置）

        启动时调用，恢复之前的失败状态和冷却时间。🔧 事务#2666：额度耗尽硬阻塞
        状态（unavailable_until/blocked_reason）同样在此恢复——新启动/restart/
        resume 的事务因此能直接跳过额度已耗尽的 provider，不重复撞墙。
        """
        failed_file = getattr(self, "_failed_providers_path", None)
        if not failed_file:
            return

        if not failed_file.exists():
            return

        try:
            with open(failed_file, encoding="utf-8") as f:
                data = json.load(f)

            # 转换为 FailureInfo 对象
            self.failed_providers = {
                provider: FailureInfo.from_dict(info_data) for provider, info_data in data.items()
            }
        except Exception as e:
            import traceback

            logger.error(
                f"❌ load_failed_providers() - loader.py:759: 异常 - {e}\n{traceback.format_exc()}"
            )
            # 静默失败，使用空的失败记录
            self.failed_providers = {}


class DisplayConfig(BaseModel):
    """显示配置"""

    stream: bool = True
    color: bool = True
    verbose: bool = False
    username: str = "master"  # 默认用户名
    order: str = "ASC"  # 默认排序顺序：ASC=从老到新，DESC=从新到老


class AutoModeConfig(BaseModel):
    """全自动模式配置"""

    # 是否启用全自动模式
    enabled: bool = False
    # 全自动模式下的行为
    allow_git_commit: bool = True
    allow_modify_external_files: bool = True
    allow_stop_midway: bool = False  # 全自动模式下禁止中途停止
    allow_ask_user: bool = False  # 全自动模式下禁止询问用户
    # Git 管理配置
    auto_git: bool = True  # 全自动模式下自动进行 git 管理
    auto_git_commit: bool = True  # 变更后自动提交
    auto_git_branch: str = "auto"  # auto=根据复杂度自动决定，true=总是创建，false=不创建
    git_commit_prefix: str = "auto"  # 提交信息前缀

    def should_create_branch(self, task_complexity: str = "medium") -> bool:
        """
        判断是否应该创建分支

        Args:
            task_complexity: 事务复杂度 (simple, medium, complex)

        Returns:
            是否创建分支
        """
        if self.auto_git_branch == "true":
            return True
        if self.auto_git_branch == "false":
            return False
        # auto 模式：根据复杂度决定
        # complex 事务创建分支，simple/medium 不创建
        return task_complexity == "complex"


def is_auto_mode_prompt(prompt: str) -> bool:
    """判断提示词是否触发全自动模式

    根据 AGENTS.md 的规则，以下关键词触发全自动：
    - 全自动
    - 自动执行
    - 无需确认
    - 持续执行
    - 自主完成

    Args:
        prompt: 用户输入的提示词

    Returns:
        True 表示应该使用全自动模式
    """
    if not prompt:
        return False

    prompt_lower = prompt.lower()
    return any(kw in prompt_lower for kw in _AUTO_MODE_KEYWORDS)


class MonitorConfig(BaseModel):
    """监控配置"""

    inbox_monitor_interval: float = 1.0  # 支持亚秒级轮询（如0.5秒）
    heartbeat_monitor_interval: float = 1.0
    archive_after_days: int = 3
    auto_start_pending_tasks: bool = False
    default_heartbeat_timeout: int = 600  # 事务默认心跳超时时间（秒）
    # 🔧 事务#2087：备份快照总预算（秒）——工具调用前/迭代开始的快照链
    # （远程大仓库git快照+外部文件备份串行堆叠）超过预算时跳过快照直接
    # 执行工具，防止#2081式152秒静默阻塞（bash timeout从execute才开始
    # 计时，被快照绕过）。0=禁用预算限制（恢复旧行为）
    snapshot_budget_seconds: int = 60
    # 鹏🐣-忠实助手定时重启配置
    task_manager_check_interval: int = 300  # 检查间隔（秒），默认5分钟
    task_manager_prompt_name: str = "task_manager_prompt"  # 鹏🐣-忠实助手的prompt字段值
    assistant_prompt_name: str = "assistant_prompt"  # 鹏🐣-忠实助手的prompt字段值


class ParallelConfig(BaseModel):
    """并行配置"""

    max_concurrent_tasks: int = 10
    llm_max_concurrent: int = 5  # 大模型并发数
    small_model_max_concurrent: int = 200  # 小模型并发数（用于简单事务）


class ProcessConfig(BaseModel):
    """进程管理配置"""

    max_processes: int = 65536  # 最大进程数


class TimeoutConfig(BaseModel):
    """超时配置"""

    tool: float = 30.0
    task: float = 300.0
    bash: float = 120.0


class LLMLogCategoryConfig(BaseModel):
    """LLM 日志分类配置"""

    messages: bool = True
    tools: bool = True
    parameters: bool = True
    full_payload: bool = True


class LLMLogResponseConfig(BaseModel):
    """LLM 响应日志配置"""

    content: bool = True
    tool_calls: bool = True
    thinking: bool = True
    metadata: bool = True
    full_response: bool = True


class LLMLogStreamConfig(BaseModel):
    """LLM 流式响应日志配置"""

    chunks: bool = False
    final_result: bool = True


class LLMLogErrorConfig(BaseModel):
    """LLM 错误日志配置"""

    http_errors: bool = True
    parse_errors: bool = True
    timeout_errors: bool = True
    stack_trace: bool = True


class LLMLogPerformanceConfig(BaseModel):
    """LLM 性能日志配置"""

    latency: bool = True
    token_usage: bool = True
    concurrency_wait: bool = False


class LLMLogDebugConfig(BaseModel):
    """LLM 调试日志配置"""

    headers: bool = False
    response_headers: bool = False
    retries: bool = True


class LLMLogsConfig(BaseModel):
    """LLM 日志配置"""

    request: LLMLogCategoryConfig = Field(default_factory=LLMLogCategoryConfig)
    response: LLMLogResponseConfig = Field(default_factory=LLMLogResponseConfig)
    stream: LLMLogStreamConfig = Field(default_factory=LLMLogStreamConfig)
    error: LLMLogErrorConfig = Field(default_factory=LLMLogErrorConfig)
    performance: LLMLogPerformanceConfig = Field(default_factory=LLMLogPerformanceConfig)
    debug: LLMLogDebugConfig = Field(default_factory=LLMLogDebugConfig)


class TaskLogsConfig(BaseModel):
    """事务管理日志配置"""

    create: bool = True
    status: bool = True
    worktree: bool = True
    child_task: bool = True
    orchestration: bool = True
    git: bool = True


class MessageLogsConfig(BaseModel):
    """消息处理日志配置"""

    inbox: bool = True
    process: bool = True
    chain: bool = True
    context: bool = True
    database: bool = True


class ProcessLogsConfig(BaseModel):
    """进程管理日志配置"""

    create: bool = True
    status: bool = True
    heartbeat: bool = True
    timeout: bool = True
    runtime: bool = True
    callbacks: bool = True


class AgentLogsConfig(BaseModel):
    """Agent 执行日志配置"""

    decision: bool = True
    tool_call: bool = True
    result: bool = True
    thinking: bool = True


class SessionLogsConfig(BaseModel):
    """会话管理日志配置"""

    create: bool = True
    pause_resume: bool = True
    cancel: bool = True
    chain_switch: bool = True


class DatabaseLogsConfig(BaseModel):
    """数据库日志配置"""

    query: bool = True
    save: bool = True
    recovery: bool = True
    migration: bool = True


class GitLogsConfig(BaseModel):
    """Git 操作日志配置"""

    worktree: bool = True
    branch: bool = True
    commit: bool = True
    ignore: bool = True
    status: bool = True


class DebugLogsConfig(BaseModel):
    """调试日志配置"""

    verbose: bool = False
    trace: bool = False
    profiling: bool = False


class LogsConfig(BaseModel):
    """所有日志分类配置"""

    llm: LLMLogsConfig = Field(default_factory=LLMLogsConfig)
    task: TaskLogsConfig = Field(default_factory=TaskLogsConfig)
    message: MessageLogsConfig = Field(default_factory=MessageLogsConfig)
    process: ProcessLogsConfig = Field(default_factory=ProcessLogsConfig)
    agent: AgentLogsConfig = Field(default_factory=AgentLogsConfig)
    session: SessionLogsConfig = Field(default_factory=SessionLogsConfig)
    database: DatabaseLogsConfig = Field(default_factory=DatabaseLogsConfig)
    git: GitLogsConfig = Field(default_factory=GitLogsConfig)
    debug: DebugLogsConfig = Field(default_factory=DebugLogsConfig)


class LoggingConfig(BaseModel):
    """日志配置"""

    level: str = "INFO"
    file: str = "logs/peng.log"
    format: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    logs: LogsConfig | None = None
    # 向后兼容：保留 llm_logs 字段
    llm_logs: LLMLogsConfig | None = None

    def model_post_init(self, __context):
        """初始化后处理，确保 logs 字段不为 None"""
        if self.logs is None:
            if self.llm_logs:
                # 从 llm_logs 构建
                self.logs = LogsConfig(llm=self.llm_logs)
            else:
                self.logs = LogsConfig()

    def get_logs_config(self) -> LogsConfig:
        """获取日志配置，支持向后兼容"""
        if self.logs is None:
            # 初始化 logs
            if self.llm_logs:
                self.logs = LogsConfig(llm=self.llm_logs)
            else:
                self.logs = LogsConfig()
        return self.logs


class SkillsConfig(BaseModel):
    """Skills 配置"""

    enabled: bool = True
    directories: list[str] = Field(default_factory=lambda: ["skills", "~/.agents/skills"])
    auto_load: bool = True


class TokenMonitorConfig(BaseModel):
    """Token 监控配置"""

    enabled: bool = True
    max_tokens: int = 128000
    warning_threshold: float = 0.7
    critical_threshold: float = 0.9


class TruncationConfig(BaseModel):
    """工具输出截断配置

    用于防止工具输出过大导致 token 爆炸。
    参考 opencode 的设计：三层防御策略。
    """

    # 通用截断限制
    max_lines: int = 2000  # 最大行数
    max_bytes: int = 51200  # 最大字节数 (50KB)
    max_line_length: int = 2000  # 单行最大长度

    # 工具特定限制
    grep_max_matches: int = 100  # grep 最多显示匹配数
    grep_max_line_length: int = 2000  # grep 单行最大长度

    # 保留天数
    retention_days: int = 7  # 截断输出文件保留天数

    # 工具结果上限（回退值）：优先使用当前 provider 的 compact_threshold，
    # 仅当 _llm_client 不可用时回退到此值
    tool_result_max_bytes: int = 32768  # 32KB

    # 上下文注入配置
    context_inject_interval: int = 50000  # 每 50k token 注入一次最新上下文

    # 提示词配置（从 prompts.json 加载，这里只是默认值）
    hint_template: str = ""  # 截断提示模板
    grep_truncated_hint: str = ""  # grep 截断提示


class TruncationHintsConfig(BaseModel):
    """截断提示词配置"""

    # 通用截断提示
    general: str = (
        "The tool call succeeded but the output was truncated. "
        "Full output saved to: {full_path}\n"
        "Use read(file_path='{full_path}', offset=N, limit=M) to view specific sections, "
        "or grep(pattern='...', path='{full_path}') to search the content."
    )

    # grep 截断提示
    grep_truncated: str = (
        "(Results truncated: showing {shown} of {total} matches. "
        "Consider using a more specific path or pattern.)"
    )

    # 行截断提示
    line_truncated: str = "({count} lines were truncated to {max_length} chars)"


class ModelColorsConfig(BaseModel):
    """模型输出颜色配置"""

    big_model: str = "white"
    small_model: str = "bright_black"


class UIColorsConfig(BaseModel):
    """UI 元素颜色配置"""

    prompt: str = "cyan"
    agent_name: str = "cyan"
    system: str = "yellow"
    error: str = "bright_red"
    success: str = "bright_green"
    warning: str = "yellow"
    dim: str = "bright_black"
    info: str = "cyan"
    goodbye: str = "green"
    title: str = "cyan"


class ToolColorsConfig(BaseModel):
    """工具执行颜色配置"""

    tool_call: str = "bright_magenta"
    tool_result: str = "bright_green"
    tool_error: str = "bright_red"
    tool_executing: str = "bright_magenta"


class AgentColorsConfig(BaseModel):
    """Agent 输出颜色配置"""

    thinking: str = "bright_black"
    tool_call: str = "bright_blue"
    result: str = "bright_green"


class BashColorsConfig(BaseModel):
    """Bash 命令输出颜色配置"""

    error: str = "bright_red"
    success: str = "bright_green"
    info: str = "bright_blue"
    reset: str = "reset"


class WebColorsConfig(BaseModel):
    """Web 工具颜色配置"""

    info: str = "bright_blue"
    reset: str = "reset"


class FileColorsConfig(BaseModel):
    """文件操作颜色配置"""

    error: str = "bright_red"
    success: str = "bright_green"
    warning: str = "bright_yellow"
    info: str = "bright_blue"
    highlight: str = "bright_cyan"
    bold: str = "bold"
    dim: str = "dim"
    reset: str = "reset"


class MessageColorsConfig(BaseModel):
    """消息列表颜色配置"""

    error: str = "bright_red"
    success: str = "bright_green"
    warning: str = "bright_yellow"
    info: str = "bright_blue"
    highlight: str = "bright_magenta"
    title: str = "bright_cyan"
    content: str = "bright_white"
    bold: str = "bold"
    dim: str = "dim"
    reset: str = "reset"


class TaskColorsConfig(BaseModel):
    """事务列表颜色配置"""

    error: str = "bright_red"
    success: str = "bright_green"
    warning: str = "bright_yellow"
    info: str = "bright_blue"
    highlight: str = "bright_magenta"
    title: str = "bright_cyan"
    content: str = "bright_white"
    bold: str = "bold"
    dim: str = "dim"
    reset: str = "reset"


class FlyColorsConfig(BaseModel):
    """Fly 输出颜色配置"""

    error: str = "red"
    success: str = "green"
    warning: str = "yellow"
    info: str = "blue"
    reset: str = "reset"


class XtermThemeConfig(BaseModel):
    """Xterm 终端主题配置"""

    background: str = "#0d1117"
    foreground: str = "#e6edf3"
    cursor: str = "#e6edf3"
    cursorAccent: str = "#0d1117"
    selection: str = "rgba(255, 255, 255, 0.3)"
    selectionForeground: str = "#e6edf3"
    black: str = "#2e3436"
    red: str = "#cc0000"
    green: str = "#4e9a06"
    yellow: str = "#c4a000"
    blue: str = "#3465a4"
    magenta: str = "#75507b"
    cyan: str = "#06989a"
    white: str = "#d3d7cf"
    brightBlack: str = "#555753"
    brightRed: str = "#ef2929"
    brightGreen: str = "#8ae234"
    brightYellow: str = "#fce94f"
    brightBlue: str = "#729fcf"
    brightMagenta: str = "#ad7fa8"
    brightCyan: str = "#34e2e2"
    brightWhite: str = "#eeeeec"
    # 🔧 Task#840：自定义扩展颜色（xterm.js 不认，前端自行使用）
    grey: str = "#6e7681"
    darkGrey: str = "#484f58"


class WebUIColorsConfig(BaseModel):
    """WebUI CSS 变量颜色配置"""

    bg_primary: str = "#0d1117"
    bg_secondary: str = "#161b22"
    bg_tertiary: str = "#21262d"
    bg_hover: str = "#30363d"
    text_primary: str = "#e6edf3"
    text_secondary: str = "#8b949e"
    text_muted: str = "#6e7681"
    border_color: str = "#30363d"
    accent_color: str = "#58a6ff"
    accent_hover: str = "#79b8ff"
    success_color: str = "#3fb950"
    warning_color: str = "#d29922"
    error_color: str = "#f85149"
    link_color: str = "#58a6ff"
    # 事务选中边框颜色
    task_selection_border_color: str = "#308C30"
    task_selection_border_rgba: str = "rgba(60, 140, 60, 0.5)"
    # 消息选中边框颜色
    message_selection_border_color: str = "#1282D6"
    message_selection_border_rgba: str = "rgba(33, 150, 255, 0.4)"
    # 根消息底色
    root_message_bg_color: str = "rgba(48, 128, 192, 0.10)"
    # 根事务底色
    root_task_bg_color: str = "rgba(48, 128, 192, 0.10)"


class WebUIThemeConfig(BaseModel):
    """WebUI 单主题配置"""

    ui: WebUIColorsConfig = Field(default_factory=WebUIColorsConfig)
    xterm: XtermThemeConfig = Field(default_factory=XtermThemeConfig)
    icon_logo: str = "🪽"
    icon_theme_dark: str = "🌙"
    icon_theme_light: str = "☀️"
    icon_attach_file: str = "📂"
    icon_new_message: str = "✨"
    icon_help: str = "?"
    icon_messages_title: str = "📜 消息"
    icon_tasks_title: str = "🎋 事务"
    icon_status_pending: str = "⏳"
    icon_status_running: str = "🥎"
    icon_status_accepting: str = "🔍"
    icon_status_accepted: str = "✅"
    icon_status_processing: str = "⏳"
    icon_status_replied: str = "✔️"
    icon_status_done: str = "✅"
    icon_status_paused: str = "⏸️"
    icon_status_interrupted: str = "⚠️"
    icon_status_failed: str = "❌"
    icon_status_completed: str = "✅"
    icon_status_cancelled: str = "🚫"
    icon_status_unread: str = "📩"
    icon_status_read: str = "📖"
    icon_action_pause: str = "⏸️"
    icon_action_cancel: str = "❌"
    icon_action_resume: str = "▶️"
    icon_action_restart: str = "🔄"
    icon_action_delete: str = "❌"
    icon_action_archive: str = "♻️"
    icon_action_notify: str = "🛎"


class WebUIThemesConfig(BaseModel):
    """WebUI 主题配置（light/dark）"""

    dark: WebUIThemeConfig = Field(default_factory=WebUIThemeConfig)
    light: WebUIThemeConfig = Field(default_factory=WebUIThemeConfig)


class EditorConfig(BaseModel):
    """编辑器配置"""

    emoji_text_mode: bool = False  # emoji文字模式，默认关闭(彩色emoji)
    auto_create_empty_doc: bool = False  # 切换到编辑器视图时是否自动创建空文档，默认否


class WebUIConfig(BaseModel):
    """WebUI 配置"""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 6688
    theme: str = "dark"
    # 刷新间隔配置（毫秒）
    messages_refresh_interval: int = (
        15000  # 消息栏刷新间隔，默认15秒（WebSocket增量更新为主，轮询为辅）
    )
    tasks_refresh_interval: int = (
        30000  # 事务栏刷新间隔，默认30秒（WebSocket增量更新为主，轮询为辅）
    )
    # 工作目录
    workdir: str = "~/"
    # 默认 nest（远程连接名）
    nest: str = ""
    jwt_secret_key: str = "${JWT_SECRET_KEY:-change-this-secret-key-in-production}"
    # 输出来源过滤器
    output_source_filters: Dict[str, Any] = Field(default_factory=dict)
    # 内容截断配置
    content_trunc_lines: int = 10  # 内容最大显示行数
    content_trunc_chars: int = 300  # 内容最大显示字符数（不是字节）
    # 字体配置
    font: Dict[str, Any] = Field(
        default_factory=lambda: {
            "family": "JetBrains Mono, Fira Code, Consolas, Monaco, monospace",
            "size": 11,
            "size_xterm": 11,
        }
    )
    # 侧边栏宽度配置（px）
    sidebar_left_width: int = 320
    sidebar_right_width: int = 220
    # 🔧 Task#153：选中的消息/事务ID（刷新页面后恢复选中状态）
    selected_message_id: Optional[int] = None
    selected_task_id: Optional[int] = None
    selected_branch_message_id: Optional[int] = None
    # 🔧 Task#262：大文件编辑器加载配置
    large_file_threshold: int = 3 * 1024 * 1024  # 大文件分块加载阈值（默认3MB）
    large_file_parallel_threshold: int = 6 * 1024 * 1024  # 并发分块加载阈值（默认6MB）
    large_file_parallel_concurrency: int = 4  # 并发分块加载并发数
    large_file_chunk_size: int = 1024 * 1024  # 每个分块大小（默认1MB）
    # 🔧 输入历史记录最大条数（前后端统一限制）
    input_history_limit: int = 500
    # 🔧 Task#228：顶置消息/事务ID列表
    topped_message_ids: list[int] = Field(default_factory=list)
    topped_task_ids: list[int] = Field(default_factory=list)
    # 🔧 临时文件清理配置
    cleanup_temp_days: int = 2  # data/temp、data/shot 中文件保留天数
    logs_max_size_mb: int = 800  # logs 目录最大总大小（MB）
    # 🔧 编辑器配置
    editor: EditorConfig = Field(default_factory=EditorConfig)
    # 🔧 Task#840：xterm 配置
    xterm: Dict[str, Any] = Field(
        default_factory=lambda: {"scrollback": 500, "show_line_numbers": False}
    )


class ColorsConfig(BaseModel):
    """颜色配置"""

    models: ModelColorsConfig = Field(default_factory=ModelColorsConfig)
    ui: UIColorsConfig = Field(default_factory=UIColorsConfig)
    tools: ToolColorsConfig = Field(default_factory=ToolColorsConfig)
    agent: AgentColorsConfig = Field(default_factory=AgentColorsConfig)
    bash: BashColorsConfig = Field(default_factory=BashColorsConfig)
    web: WebColorsConfig = Field(default_factory=WebColorsConfig)
    file: FileColorsConfig = Field(default_factory=FileColorsConfig)
    message: MessageColorsConfig = Field(default_factory=MessageColorsConfig)
    task: TaskColorsConfig = Field(default_factory=TaskColorsConfig)
    fly: FlyColorsConfig = Field(default_factory=FlyColorsConfig)


class NestEndpointConfig(BaseModel):
    """单个 Nest 端点配置"""

    name: str = "本地"
    host: str = "localhost"
    port: int = 8899


class NestConfig(BaseModel):
    """Nest（鹏窝）配置"""

    enabled: bool = True  # 是否启用 nest
    default_nest: str = "local"  # 默认 nest 名称
    nests: dict[str, NestEndpointConfig] = Field(
        default_factory=lambda: {"local": NestEndpointConfig()}
    )
    # 安全配置
    dir_whitelist: list[str] = Field(default_factory=list)  # 目录白名单（空=允许所有）
    dir_blacklist: list[str] = Field(default_factory=list)  # 目录黑名单
    cmd_whitelist: list[str] = Field(default_factory=list)  # 命令白名单（空=允许所有）
    cmd_blacklist: list[str] = Field(default_factory=list)  # 命令黑名单
    # 功能开关
    enable_window_query: bool = True  # 是否允许窗口查询
    enable_screenshot: bool = True  # 是否允许截屏
    # 超时配置
    timeout: float = 120.0  # 请求超时时间（秒）


class ToolsConfig(BaseModel):
    """工具配置

    用于在工具注册表层禁用指定工具：
    - 被禁用的工具不会出现在发给 LLM 的工具定义中（LLM 看不到，不会调用）
    - 即使被显式调用，registry.execute 也会拦截并返回"工具已禁用"错误

    这是比 nest 安全层（enable_screenshot 等）更上层的通用禁用机制，
    可禁用任意内置工具（如 shot / window / input）。
    """

    disabled: list[str] = Field(default_factory=list)  # 需禁用的工具名列表（主名或别名）

    # 🔧 事务#4372（refine1 §2.2）：工具调用自修复的安全默认值表
    # {"工具名|*": {"参数名": 默认值}}——仅当参数在该工具 schema 的 required 中且模型漏传时补入；
    # 默认空表 = 不补任何默认值（凡需猜测一律不修，只有用户显式配置才补）
    heal_defaults: dict[str, dict[str, Any]] = Field(default_factory=dict)


class MCPServerConfig(BaseModel):
    """🔧 事务#4035：单个命名 MCP 服务配置（mcp.servers 表中按名称定义）

    两种传输（transport 字段，缺省按 url/command 自动推断）：
    - "stdio"：本地子进程，stdin/stdout 交换 JSON-RPC
        {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
         "env": {"KEY": "value"}, "cwd": "/path"}
    - "http"：Streamable HTTP（MCP 规范 2025-06-18）
        {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer xxx"}}

    代理（proxy）：引用 llm.proxies 中的命名代理（如 "v2ray"）或直接 URL
    （含":"的写法视为 URL，与 provider.proxy 规则一致）。仅 http 传输可用；
    stdio 传输配置 proxy 视为配置错误（fail-fast）。

    默认不启用：MCP 服务只在事务描述中用 @mcp=<name> 显式引用时才会连接；
    enable=false 的服务即使被 @mcp= 引用也会跳过（日志警告）。
    大模型也可通过 `mcp` 工具（action=list）浏览全部服务的简介后按需 connect/call，
    因此 description（简介）为必填——缺简介的服务大模型无法判断是否适用。
    """

    _TRANSPORTS = ("stdio", "http")

    description: str = ""  # 服务简介（必填）：给大模型挑选服务用，一句话说明能做什么
    transport: str = ""  # stdio | http（空=按 command/url 推断）
    # stdio
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = ""
    # http
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    # 通用
    proxy: str = ""  # 命名代理引用或直接 URL（仅 http）
    enable: bool = True  # false=禁用（@mcp= 引用时跳过）
    timeout: float = 60.0  # 握手/tools/list 等请求超时（秒）
    tool_timeout: float = 300.0  # tools/call 超时（秒）

    @model_validator(mode="after")
    def _validate(self) -> "MCPServerConfig":
        t = (self.transport or "").strip().lower()
        if t and t not in self._TRANSPORTS:
            raise ValueError(f"mcp transport 不支持: '{self.transport}'（合法值: {', '.join(self._TRANSPORTS)}）")
        if not t:
            if self.command:
                t = "stdio"
            elif self.url:
                t = "http"
            else:
                raise ValueError("mcp 服务必须配置 command（stdio）或 url（http）")
        elif t == "stdio" and not self.command:
            raise ValueError("mcp 服务 transport=stdio 必须配置 command")
        elif t == "http" and not self.url:
            raise ValueError("mcp 服务 transport=http 必须配置 url")
        if t == "http" and not (self.url.startswith("http://") or self.url.startswith("https://")):
            raise ValueError(f"mcp 服务 url 必须以 http:// 或 https:// 开头: '{self.url}'")
        self.transport = t
        if t == "stdio" and self.proxy.strip():
            raise ValueError(f"mcp 服务 transport=stdio 不支持 proxy（proxy 仅用于 http 传输）: '{self.proxy}'")
        if self.timeout <= 0 or self.tool_timeout <= 0:
            raise ValueError("mcp 服务 timeout/tool_timeout 必须为正数")
        if not (self.description or "").strip():
            raise ValueError(
                "mcp 服务必须配置 description（一句话简介）：大模型通过 mcp 工具浏览服务简介来挑选合适的服务"
            )
        return self

    @property
    def display(self) -> str:
        """用于日志的简短描述（隐藏 url 中的敏感查询参数）"""
        if self.transport == "stdio":
            return f"stdio:{self.command} {' '.join(self.args)}".strip()
        return f"http:{self.url.split('?', 1)[0]}"


class MCPConfig(BaseModel):
    """🔧 事务#4035：MCP 服务配置（mcp.servers 命名服务表）

    config/peng.json 示例：
        "mcp": {
          "servers": {
            "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]},
            "remote": {"url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer ${MCP_TOKEN}"}, "proxy": "v2ray"}
          }
        }
    默认为空表（默认不启用任何 MCP）。data/peng.json 可覆盖/新增（deep merge）。
    """

    servers: dict[str, MCPServerConfig] = Field(default_factory=dict)

    def get_server(self, name: str) -> MCPServerConfig | None:
        return self.servers.get(name)


# @mcp=<name> 标签：服务名允许字母/数字/下划线/连字符/点，可多个
_MCP_TAG_RE = re.compile(r"@mcp=([A-Za-z0-9_.\-]+)")


def parse_mcp_refs(content: str | None) -> list[str]:
    """🔧 事务#4035：从事务描述中解析所有 @mcp=<name> 引用（去重，保持出现顺序）

    支持一次启用多个：`@mcp=filesystem @mcp=remote`。
    注意：`@mcp=name1,name2` 的逗号写法不支持（服务名不含逗号），需分别写多个标签。
    """
    if not content:
        return []
    out: list[str] = []
    for name in _MCP_TAG_RE.findall(content):
        if name not in out:
            out.append(name)
    return out


class PengConfig(BaseModel):
    """{AGENT_NAME}的主配置"""

    paths: PathsConfig = Field(default_factory=PathsConfig)
    monitor: MonitorConfig = Field(default_factory=MonitorConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    parallel: ParallelConfig = Field(default_factory=ParallelConfig)
    process: ProcessConfig = Field(default_factory=ProcessConfig)
    timeout: TimeoutConfig = Field(default_factory=TimeoutConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    auto_mode: AutoModeConfig = Field(default_factory=AutoModeConfig)
    token_monitor: TokenMonitorConfig = Field(default_factory=TokenMonitorConfig)
    truncation: TruncationConfig = Field(default_factory=TruncationConfig)
    colors: ColorsConfig = Field(default_factory=ColorsConfig)
    webui: WebUIConfig = Field(default_factory=WebUIConfig)
    webui_themes: WebUIThemesConfig = Field(default_factory=WebUIThemesConfig)
    nest: NestConfig = Field(default_factory=NestConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    # 消息通道配置（微信/飞书等，dict 透传，已合并 data/peng.json 覆盖层）
    channels: dict = Field(default_factory=dict)
    db: dict = Field(default_factory=dict)
    # 🔧 事务#4482（refine1 §3.2-1）：默认 100→300。原默认形同虚设（peng.json 曾显式 65536），
    # 300 轮对绝大多数任务足够；超大型任务由 @max 类标签/task 属性/构造参数覆盖（覆盖路径不变）。
    max_iterations: int = 300
    agent_name: str = "鹏🐣"
    master_name: str = "master"

    def resolve_mcp_proxy(self, server: MCPServerConfig) -> tuple[str, str]:
        """🔧 事务#4035：解析 MCP 服务的代理为最终代理 URL

        规则与 resolve_provider_proxy 一致：含":"视为直接 URL（校验 scheme），
        否则按名称查 llm.proxies；未定义/已禁用返回 ("", 名称)。

        Returns:
            (代理URL, 代理名)：无代理时 ("", "")
        """
        ref = (server.proxy or "").strip()
        if not ref:
            return "", ""
        if ":" in ref:
            return normalize_proxy_url(ref), ref
        pc = self.llm.proxies.get(ref)
        if pc is None:
            logger.warning(f"[MCPConfig] mcp 服务引用的代理 '{ref}' 未在 llm.proxies 中定义，直连")
            return "", ref
        if not pc.enable:
            logger.info(f"[MCPConfig] 代理 '{ref}' 已禁用(enable=false)，mcp 服务直连")
            return "", ref
        return pc.effective_url(), ref

    def resolve_mcp_servers(self, content: str | None) -> tuple[list[tuple[str, MCPServerConfig]], list[str]]:
        """🔧 事务#4035：根据事务描述中的 @mcp=<name> 解析要启用的 MCP 服务

        Returns:
            (启用的 (名称, 配置) 列表, 未定义的服务名列表)
        """
        out: list[tuple[str, MCPServerConfig]] = []
        missing: list[str] = []
        for name in parse_mcp_refs(content):
            srv = self.mcp.get_server(name)
            if srv is None:
                missing.append(name)
                continue
            if not srv.enable:
                logger.info(f"[MCPConfig] mcp 服务 '{name}' 已禁用(enable=false)，跳过")
                continue
            out.append((name, srv))
        return out, missing

    @staticmethod
    def _parse_llm_config(llm_data: dict[str, Any]) -> dict[str, Any]:
        """解析 LLM 配置，处理 providers 嵌套结构，支持 copy 字段继承

        处理流程：
        1. 先将所有 provider 创建为 ProviderConfig 对象
        2. 再处理 copy 继承关系（用被继承 provider 的配置填充缺省字段）
        """
        if not llm_data:
            return {}

        # 复制数据避免修改原数据
        result = dict(llm_data)

        # 处理 providers 配置
        providers_data = result.pop("providers", {})
        if providers_data:
            # 第一步：先创建所有 ProviderConfig（copy 字段保存在对象中）
            providers = {name: ProviderConfig(**config) for name, config in providers_data.items()}
            # 第二步：解析 copy 字段，处理继承关系
            PengConfig._resolve_provider_copy(providers, providers_data)
            result["providers"] = providers

        return result

    @staticmethod
    def _resolve_provider_copy(
        providers: dict[str, ProviderConfig], raw_data: dict[str, dict[str, Any]]
    ) -> None:
        """解析 provider 的 copy 字段，展开继承关系（原地修改 providers 字典）

        处理逻辑：
        1. 对于有 copy 字段的 provider，先复制被继承 provider 的所有配置
        2. 然后用当前 provider 自己显式设置的字段覆盖
        3. 支持链式继承：A copy B, B copy C → A 最终继承 B 和 C 的配置
        4. 检测循环继承并报错

        Args:
            providers: 已创建的 ProviderConfig 字典 {name: ProviderConfig}（会被原地修改）
            raw_data: 原始 providers 配置字典 {name: {field: value, ...}}，
                      用于判断哪些字段是用户显式设置的
        """
        resolved: set[str] = set()

        def resolve_one(name: str, resolving_chain: set[str]) -> None:
            """递归解析单个 provider 的继承链"""
            if name in resolved:
                return

            if name not in providers:
                logger.warning(f"[ProviderConfig] copy 引用了不存在的 provider: {name}")
                return

            # 检测循环继承
            if name in resolving_chain:
                logger.error(
                    f"[ProviderConfig] 检测到循环继承: {' -> '.join(resolving_chain)} -> {name}"
                )
                return

            prov = providers[name]
            clone = prov.clone

            if clone is not None:
                # 先递归解析被继承的 provider（确保它已处理完自己的 clone）
                resolve_one(clone, resolving_chain | {name})

                if clone not in providers:
                    logger.warning(
                        f"[ProviderConfig] {name} 的 clone 目标 {clone} 不存在，跳过继承"
                    )
                    resolved.add(name)
                    return

                # 获取被继承 provider 的完整配置（已解析过 clone 的）
                base_dict = providers[clone].model_dump()
                # 获取当前 provider 原始数据中用户显式设置的字段（排除 clone）
                overrides = dict(raw_data.get(name, {}))
                overrides.pop("clone", None)
                # 基础配置作为底，用户显式设置的字段覆盖
                base_dict.update(overrides)
                # 重新创建 ProviderConfig（clone 置为 None 表示已处理）
                base_dict["clone"] = None
                providers[name] = ProviderConfig(**base_dict)

            resolved.add(name)

        for name in providers:
            resolve_one(name, set())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PengConfig:
        """从字典创建配置"""
        # 解析嵌套的颜色配置
        colors_data = data.get("colors", {})
        models_data = colors_data.get("models", {})
        ui_data = colors_data.get("ui", {})
        tools_data = colors_data.get("tools", {})
        agent_data = colors_data.get("agent", {})
        bash_data = colors_data.get("bash", {})
        web_data = colors_data.get("web", {})
        file_data = colors_data.get("file", {})
        message_data = colors_data.get("message", {})
        task_data = colors_data.get("task", {})
        fly_data = colors_data.get("fly", {})

        # 解析输出配置（支持旧的 debug 格式和新的 output 格式）
        debug_data = data.get("debug", {})

        # 解析 logging 配置（包含 logs 和 llm_logs）
        logging_data = data.get("logging", {})

        # 支持新的 logs 配置结构
        logs_data = logging_data.pop("logs", {})

        # 向后兼容：处理旧的 llm_logs 配置
        llm_logs_data = logging_data.pop("llm_logs", {})

        # 如果 logs_data 为空，从 llm_logs_data 构建
        if not logs_data and llm_logs_data:
            # 判断 llm_logs_data 是完整的 logs.json 内容（包含多个分类）还是仅 LLM 配置
            # 如果包含 "llm", "task", "message" 等多个键，说明是完整的 logs.json
            if (
                isinstance(llm_logs_data, dict)
                and len(llm_logs_data) > 1
                and "llm" in llm_logs_data
            ):
                # 完整的 logs.json 内容，直接使用
                logs_data = llm_logs_data
            else:
                # 仅 LLM 配置，嵌套在 "llm" 键下
                logs_data = {"llm": llm_logs_data}
        elif llm_logs_data and "llm" not in logs_data:
            # 合并 llm_logs 到 logs.llm
            logs_data["llm"] = llm_logs_data

        # 创建 LogsConfig
        logs_config = LogsConfig(**logs_data) if logs_data else LogsConfig()

        # 创建 LoggingConfig
        logging_config = LoggingConfig(**logging_data, logs=logs_config)

        # 解析 webui 配置
        webui_data = data.get("webui", {})

        # 解析 webui_themes 配置
        webui_themes_data = data.get("webui_themes", {})
        webui_themes_config = (
            WebUIThemesConfig.model_validate(webui_themes_data)
            if webui_themes_data
            else WebUIThemesConfig()
        )

        return cls(
            paths=PathsConfig(**data.get("paths", {})),
            monitor=MonitorConfig(**data.get("monitor", {})),
            process=ProcessConfig(**data.get("process", {})),
            llm=LLMConfig(**PengConfig._parse_llm_config(data.get("llm", {}))),
            display=DisplayConfig(**data.get("display", {})),
            parallel=ParallelConfig(**data.get("parallel", {})),
            timeout=TimeoutConfig(**data.get("timeout", {})),
            logging=logging_config,
            skills=SkillsConfig(**data.get("skills", {})),
            auto_mode=AutoModeConfig(**data.get("auto_mode", {})),
            token_monitor=TokenMonitorConfig(**data.get("token_monitor", {})),
            truncation=TruncationConfig(**data.get("truncation", {})),
            colors=ColorsConfig(
                models=ModelColorsConfig(**models_data),
                ui=UIColorsConfig(**ui_data),
                tools=ToolColorsConfig(**tools_data),
                agent=AgentColorsConfig(**agent_data),
                bash=BashColorsConfig(**bash_data),
                web=WebColorsConfig(**web_data),
                file=FileColorsConfig(**file_data),
                message=MessageColorsConfig(**message_data),
                task=TaskColorsConfig(**task_data),
                fly=FlyColorsConfig(**fly_data),
            ),
            webui=WebUIConfig(**webui_data),
            webui_themes=webui_themes_config,
            nest=NestConfig(**data.get("nest", {})),
            tools=ToolsConfig(**data.get("tools", {})),
            mcp=MCPConfig(**data.get("mcp", {})),
            channels=data.get("channels", {}),
            db=data.get("db", {}),
            max_iterations=data.get("max_iterations", 100),
            agent_name=data.get("agent_name", "鹏🐣"),
            master_name=data.get("master_name", "master"),
        )


def _expand_env_vars(value: str) -> str:
    """
    展开字符串中的环境变量

    支持两种格式:
    - ${VAR} - 必须存在
    - ${VAR:-default} - 如果不存在则使用默认值
    """

    def replace(match: re.Match) -> str:
        var_name = match.group(1)
        default = match.group(2)

        value = os.environ.get(var_name)
        if value is not None:
            return value
        if default is not None:
            return default
        return ""

    return _ENV_VAR_EXPAND_PATTERN.sub(replace, value)


def _process_config_values(data: Any) -> Any:
    """递归处理配置值，展开环境变量"""
    if isinstance(data, dict):
        return {k: _process_config_values(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_process_config_values(item) for item in data]
    if isinstance(data, str):
        return _expand_env_vars(data)
    return data


def clear_config_cache(config_path: Path | None = None) -> None:
    """
    清除配置缓存

    Args:
        config_path: 配置文件路径（可选，None 表示清除所有缓存）

    Note:
        如果指定的是项目根目录 config 子目录中的文件（如 webui.json、colors.json 等），
        则会清除主配置文件的缓存（因为这些文件会影响主配置的加载结果）。
    """
    global _config_cache

    if config_path is None:
        # 清除所有缓存
        _config_cache.clear()
        logger.debug("配置缓存已清除（所有）")
        return

    config_path = config_path.resolve()
    project_root = _get_project_root()

    # 检查是否是项目根目录 config 或 data 子目录中的文件
    config_dir = project_root / "config"
    data_dir = project_root / "data"
    if config_path.parent == config_dir or config_path.parent == data_dir:
        # 是相关配置文件，清除所有主配置文件的缓存
        _config_cache.clear()
        logger.debug(f"配置缓存已清除（相关配置文件修改: {config_path.name}）")
    elif config_path in _config_cache:
        # 是主配置文件，只清除该文件的缓存
        del _config_cache[config_path]
        logger.debug(f"配置缓存已清除: {config_path}")


def load_config(config_path: Path | None = None) -> PengConfig:
    """
    加载配置文件（带缓存）

    Args:
        config_path: 配置文件路径（可选，默认使用 find_config_file 查找）

    Returns:
        PengConfig: 配置对象

    Note:
        如果配置文件及相关的配置文件（webui.json、colors.json、logs.json）
        均未变化（mtime 未改变），则返回缓存的配置对象；
        否则重新加载配置并更新缓存。
    """
    global _config_cache

    if config_path is None:
        config_path = find_config_file()

    if config_path is None or not config_path.exists():
        # 返回默认配置
        return PengConfig()

    config_path = config_path.resolve()

    # 获取主配置文件的 mtime
    try:
        main_mtime = config_path.stat().st_mtime
    except Exception as e:
        logger.warning(f"无法获取配置文件 mtime: {e}")
        main_mtime = 0

    # 获取相关配置文件的 mtime（config 目录基础文件 + data 目录覆盖文件）
    project_root = _get_project_root()
    related_files = {
        # config 目录基础文件
        project_root / "config" / "webui.json",
        project_root / "config" / "colors.json",
        project_root / "config" / "logs.json",
        project_root / "config" / "prompts.jsonp",
        project_root / "config" / "db.json",
        project_root / "config" / "failed_providers.json",
        # data 目录覆盖文件（仅写入变化部分，mtime 变化时需重新加载）
        project_root / "data" / "peng.json",
        project_root / "data" / "webui.json",
        project_root / "data" / "colors.json",
        project_root / "data" / "logs.json",
        project_root / "data" / "db.json",
    }

    current_related_mtimes = {}
    for file_path in related_files:
        if file_path.exists():
            try:
                current_related_mtimes[file_path.resolve()] = file_path.stat().st_mtime
            except Exception:
                pass

    # 检查缓存
    if config_path in _config_cache:
        cached_config, cached_main_mtime, cached_related_mtimes = _config_cache[config_path]
        if main_mtime == cached_main_mtime:
            # 检查相关文件的 mtime（双向对比：既检测修改/新增，也检测删除——
            # 如 data/peng.json 覆盖层被删除后必须失效缓存，否则继续用旧配置）
            related_unchanged = current_related_mtimes == cached_related_mtimes

            if related_unchanged:
                # 所有文件均未变化，返回缓存
                return cached_config

    # 文件有变化或无缓存，重新加载
    with open(config_path, encoding="utf-8") as f:
        raw_data = json.load(f) or {}

    # 合并 data/peng.json 覆盖层（data 目录优先）
    data_peng_path = _get_data_overlay_path("peng.json")
    if data_peng_path.exists():
        overlay_data = _load_json_file(data_peng_path)
        if overlay_data:
            raw_data = _deep_merge(raw_data, overlay_data)

    # 展开环境变量
    processed_data = _process_config_values(raw_data)

    # 从单独的 colors.json 加载颜色配置
    colors_data = _load_colors_config(config_path)
    if colors_data:
        processed_data["colors"] = colors_data

    # 从 webui.json 加载 WebUI 配置
    webui_config_data = _load_webui_config(config_path)
    if webui_config_data:
        # 合并 webui 基本配置（优先使用 webui.json）
        if "webui" in webui_config_data:
            # 合并配置：webui.json 覆盖 peng.json 中的同名配置
            existing_webui = processed_data.get("webui", {})
            existing_webui.update(webui_config_data["webui"])
            processed_data["webui"] = existing_webui
        # 合并 webui_themes 配置
        if "webui_themes" in webui_config_data:
            processed_data["webui_themes"] = webui_config_data["webui_themes"]

    # 从 logs.json 加载 LLM 日志配置
    llm_logs_data = _load_llm_logs_config(config_path)
    if llm_logs_data:
        # 合并到 logging 配置中
        if "logging" not in processed_data:
            processed_data["logging"] = {}
        processed_data["logging"]["llm_logs"] = llm_logs_data

    # 从 db.json 加载数据库配置
    db_data = _load_db_config(config_path)
    if db_data:
        processed_data["db"] = db_data

    config = PengConfig.from_dict(processed_data)

    # 更新缓存
    _config_cache[config_path] = (config, main_mtime, current_related_mtimes)

    # 注入failed_providers路径到LLMConfig（从PathsConfig统一获取）
    config.llm._failed_providers_path = config.paths.failed_providers_json_path

    # 从磁盘恢复失败provider的冷却状态（跨进程共享）
    # 每个LLM事务在独立进程中运行，必须加载其他进程记录的失败状态
    config.llm.load_failed_providers()

    return config


def get_llm_config() -> Any:
    config = load_config()
    return config.llm


def load_config_with_failures(config_path: Path | None = None) -> PengConfig:
    """
    加载配置文件并恢复失败记录

    Args:
        config_path: 配置文件路径（可选，默认使用 find_config_file 查找）

    Returns:
        PengConfig: 配置对象
    """
    config = load_config(config_path)

    # 加载失败记录
    config.llm.load_failed_providers()

    return config


def _load_colors_config(config_path: Path) -> dict[str, Any]:
    """
    从 colors.json 加载颜色配置（支持 data 目录覆盖）

    Args:
        config_path: 主配置文件路径（用于定位项目根目录）

    Returns:
        颜色配置字典（data/colors.json 覆盖 config/colors.json）
    """
    project_root = _get_project_root()
    return _load_config_with_overlay(
        project_root / "config" / "colors.json",
        project_root / "data" / "colors.json",
    )


def _load_webui_config(config_path: Path) -> dict[str, Any]:
    """
    从 webui.json 加载 WebUI 主题配置（支持 data 目录覆盖）

    Args:
        config_path: 主配置文件路径（用于定位项目根目录）

    Returns:
        WebUI 主题配置字典（data/webui.json 覆盖 config/webui.json）
    """
    project_root = _get_project_root()
    return _load_config_with_overlay(
        project_root / "config" / "webui.json",
        project_root / "data" / "webui.json",
    )


def _load_llm_logs_config(config_path: Path) -> dict[str, Any]:
    """
    从 logs.json 加载 LLM 日志配置（支持 data 目录覆盖）

    Args:
        config_path: 主配置文件路径（用于定位项目根目录）

    Returns:
        LLM 日志配置字典（data/logs.json 覆盖 config/logs.json）
    """
    project_root = _get_project_root()
    return _load_config_with_overlay(
        project_root / "config" / "logs.json",
        project_root / "data" / "logs.json",
    )


def _load_db_config(config_path: Path) -> dict[str, Any]:
    """
    从 db.json 加载数据库配置（支持 data 目录覆盖）

    Args:
        config_path: 主配置文件路径（用于定位项目根目录）

    Returns:
        数据库配置字典（data/db.json 覆盖 config/db.json）
    """
    project_root = _get_project_root()
    return _load_config_with_overlay(
        project_root / "config" / "db.json",
        project_root / "data" / "db.json",
    )


def find_logs_json() -> Path | None:
    """
    查找 logs.json 配置文件

    Returns:
        找到的配置文件路径，如果未找到则返回 None
    """
    project_root = _get_project_root()
    search_paths = [
        Path.cwd() / "config" / "logs.json",
        project_root / "config" / "logs.json",
        Path.home() / ".config" / "peng" / "logs.json",
    ]

    for path in search_paths:
        if path.exists():
            return path

    return None


# ==================== 自动提高文件描述符限制 ====================


def _increase_ulimit() -> None:
    """
    自动提高文件描述符限制到系统允许的最大值（仅 POSIX 平台）

    解决问题：
    - 数据库操作需要大量文件描述符
    - 默认的 ulimit -n 可能太低（如 1024 或 10240）
    - 导致 "unable to open database file" 错误

    直接将 soft limit 提高到 hard limit（系统允许的最大值）。
    Windows 平台无 resource 模块，静默跳过。
    """
    import sys

    if sys.platform == "win32":
        return  # Windows 无 resource 模块，无需调整

    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

        # 直接将 soft limit 提高到 hard limit
        if soft < hard:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except Exception as e:
        import traceback

        logger.error(
            f"❌ _increase_ulimit() - loader.py:1718: 异常 - {e}\n{traceback.format_exc()}"
        )
        # 静默失败，不影响程序运行
        pass


# 模块导入时自动执行
_increase_ulimit()


def get_agent_name() -> str:
    """
    获取 Agent 名称

    Returns:
        Agent 名称（从配置中读取，默认为 "鹏🐣"）
    """
    try:
        config = load_config()
        return config.agent_name
    except Exception as e:
        import traceback

        logger.error(f"❌ get_agent_name() - loader.py:1738: 异常 - {e}\n{traceback.format_exc()}")
        # 配置加载失败时返回默认值
        return "鹏🐣"


def get_master_name() -> str:
    """
    获取master名称

    Returns:
        master名称（从配置中读取，默认为 "master"）
    """
    try:
        config = load_config()
        return config.master_name
    except Exception as e:
        import traceback

        logger.error(f"❌ get_master_name() - loader.py:1739: 异常 - {e}\n{traceback.format_exc()}")
        # 配置加载失败时返回默认值
        return "master"


def get_default_heartbeat_timeout() -> int:
    """
    获取事务默认心跳超时时间（秒）

    Returns:
        默认心跳超时（从配置中读取，默认180秒）
    """
    try:
        config = load_config()
        return config.monitor.default_heartbeat_timeout
    except Exception:
        return 320


def get_snapshot_budget_seconds() -> int:
    """获取备份快照总预算（秒，事务#2087）

    工具调用前/迭代开始的快照链超过该预算时跳过快照直接执行工具。
    0 表示禁用预算限制。
    """
    try:
        config = load_config()
        return max(0, int(config.monitor.snapshot_budget_seconds))
    except Exception:
        return 60
