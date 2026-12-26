"""
工作目录和配置路由模块

提供工作目录验证/设置、WebUI配置获取/保存、项目结构等功能。

路由前缀: /api (由 server.py 注册)
- /validate-workdir, /set-workdir, /get-workdir
- /config, /config/ui-settings, /output-source-filters
- /project-structure
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import traceback
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from peng.common.paths import set_working_directory, get_project_root
from peng.config import clear_config_cache, get_project_root as _get_project_root
from peng.webui.routes._common import (
    AGENT_NAME,
    DEFAULT_OUTPUT_HISTORY_LIMIT,
    _PROJECT_STRUCTURE_CACHE_TTL,
    _get_selected_nest_conn,
    _get_nest_project_root,
    _project_structure_cache,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# 全局存储当前工作目录状态（被 server.py 通过 api._current_workdir 引用）
_current_workdir: str | None = None


# ==================== Pydantic 模型 ====================


class ValidateWorkdirResponse(BaseModel):
    valid: bool
    path: str | None = None
    error: str | None = None


class SetWorkdirResponse(BaseModel):
    success: bool
    path: str | None = None
    error: str | None = None
    # 🔧 事务#3360：更新后的历史工作目录（MRU排序，最多10条），供前端下拉框刷新
    history: list[str] = []


# ==================== 配置保存辅助函数 ====================


def _get_webui_json_path() -> Path:
    """获取 webui.json 的写入路径（data 目录覆盖文件）

    写入时优先写入 data/webui.json（运行时覆盖层），不存在时自动创建。
    """
    project_root = get_project_root()
    return project_root / "data" / "webui.json"


def _load_webui_json() -> dict:
    """读取 webui.json（合并 config 基础配置和 data 覆盖配置）"""
    from peng.config.loader import _load_config_with_overlay

    project_root = get_project_root()
    return _load_config_with_overlay(
        project_root / "config" / "webui.json",
        project_root / "data" / "webui.json",
    )


def _save_webui_json(config: dict) -> None:
    """写入 webui.json 到 data 目录（仅覆盖层）"""
    from peng.common.paths import ensure_dir_with_owner

    data_path = _get_webui_json_path()
    ensure_dir_with_owner(data_path.parent)
    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    clear_config_cache(data_path)


def _save_workdir_to_config(workdir: str, config_path: Path | None = None) -> bool:
    """保存工作目录到配置文件（写入 data 目录覆盖层）"""
    from peng.config import clear_config_cache, get_project_root

    try:
        # 🔧 事务#2435：写入前清理首尾空白（该值作为消息/事务workdir的兜底默认值，
        # 带尾部空格会污染后续所有未显式指定workdir的消息和事务，导致daemon等工具失败）
        workdir = workdir.strip()
        # 🔧 事务#3420：写入侧平台验证——拒绝跨平台路径写入本地兜底默认值。
        # 场景：前端 save_only（blur/nest 切换确认）会把远程 nest 路径（如 epyc 的
        # D:/work/fcc）传入，若无此验证会写入 webui.workdir；fly 重启时
        # _init_workdir 在 Linux 上把 D:/work/fcc 当相对路径拼接到项目根并 chdir
        # 到错误目录。远程 nest 路径的记录应只进 workdir_history_by_nest
        # （事务#3414 设计，#3942 起按 nest 分组）。
        if not _is_local_platform_path(workdir):
            logger.warning(
                f"拒绝保存非本地平台路径到 webui.workdir: {workdir}"
                f"（远程 nest 路径不应作为本地工作目录兜底默认值）"
            )
            return False
        config = _load_webui_json()
        if "webui" not in config:
            config["webui"] = {}
        config["webui"]["workdir"] = workdir
        _save_webui_json(config)

        logger.info(f"工作目录已保存到配置: {workdir}")
        return True
    except Exception as e:
        logger.error(f"保存工作目录到配置失败: {e}\n{traceback.format_exc()}")
        return False


# 🔧 事务#3414：工作目录下拉框历史记录上限（按最近使用排序）
# 🔧 事务#3427：此定义曾被事务#3420误删——模块级仍有4处引用
# （_update_workdir_history/_sanitize_workdir_history出口/get_config等），
# 缺失导致 get_config() NameError 进入except兜底，/api/config 返回
# themes:{} 空主题，前端 applyMonacoTheme 提前return，peng-dark 主题
# 未定义，Monaco编辑器回落默认白色主题。模块级常量定义严禁随上下文删除。
WORKDIR_HISTORY_LIMIT = 20


# 🔧 事务#3414：Windows 盘符路径前缀（如 D:、C:\、e:/）
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _is_local_platform_path(p: str) -> bool:
    """判断路径是否当前服务器平台的合法本地绝对路径

    🔧 事务#3420：webui.workdir 是本地 WebUI 启动工作目录（_init_workdir 会
    chdir）+ 消息/事务 workdir 兜底默认值，必须是本平台可解析的绝对路径。
    跨平台路径（POSIX 服务器上的 Windows 盘符/UNC 路径，Windows 服务器上的
    POSIX 路径）一旦写入：
    - fly 重启时 Path.resolve() 会把它当相对路径拼接到进程 cwd（项目根），
      生成 "/项目根/D:/work/fcc" 这类垃圾目录且 is_dir() 通过后 chdir 成功；
    - 运行时作为兜底默认值污染后续未显式指定 workdir 的消息/事务。
    判定规则（按路径自身风格而非调用方）：
    - Windows 风格（盘符/UNC 双反斜杠/双正斜杠开头）：仅 Windows 服务器合法；
    - POSIX 风格（单 / 开头）：仅 POSIX 服务器合法；
    - 相对路径：一律不合法（兜底默认值必须绝对路径）。
    """
    p = p.strip()
    if not p:
        return False
    if _WIN_DRIVE_RE.match(p) or p.startswith("\\\\") or p.startswith("//"):
        return os.name == "nt"
    if p.startswith("/"):
        return os.name == "posix"
    return False


def _path_platform(p: str) -> str | None:
    """按路径自身风格识别其所属平台：'windows' / 'posix'，无法判定返回 None

    Windows 风格：盘符（D:、C:\）或 UNC（\\\\server、//server）开头；
    POSIX 风格：单 / 开头；相对路径与其他一律 None。
    """
    p = p.strip()
    if not p:
        return None
    if _WIN_DRIVE_RE.match(p) or p.startswith("\\\\") or p.startswith("//"):
        return "windows"
    if p.startswith("/"):
        return "posix"
    return None


def _nest_platform(nest: str | None) -> str | None:
    """nest 所属平台：'windows' / 'posix'，未知返回 None

    本地（nest 空/None/'local'）取服务器 os.name；远程 nest 取连接注册信息
    的 platform 字段（nest 注册时上报，与文件操作路由同源）。
    连接不可用时返回 None——**不可据此跳过过滤**，须由路径自身风格兜底
    （见 _group_platform / _path_platform）。
    """
    if not nest or nest == _LOCAL_NEST_KEY:
        return "windows" if os.name == "nt" else "posix"
    conn = _get_selected_nest_conn(nest)
    info_platform = (getattr(conn, "info", None) or {}).get("platform", "") if conn else ""
    if isinstance(info_platform, str):
        low = info_platform.strip().lower()
        if low.startswith("win"):
            return "windows"
        if low in ("posix", "linux", "darwin", "mac", "macos"):
            return "posix"
    return None


def _group_platform(group: object, nest: str | None) -> str | None:
    """历史分组的平台：优先已持久化的 platform 字段，其次 nest 平台，最后由组内
    **多数**路径的风格推断（连接不可用时的兜底，确保过滤永不失效）

    用多数而非首条：存量污染可能恰在首位（如旧纯列表 {epyc: ["/mnt/..","D:/.."]}），
    以首条推断会把整组误判为 posix，反而滤掉正确的 Windows 路径、保留污染路径。
    正确路径必然占多数，故按计数取多数；平票回退首条。
    """
    if isinstance(group, dict):
        p = group.get("platform")
        if p in ("windows", "posix"):
            return p
    np = _nest_platform(nest)
    if np:
        return np
    counts: dict[str, int] = {}
    first: str | None = None
    for h in _group_paths(group):
        pp = _path_platform(h)
        if not pp:
            continue
        if first is None:
            first = pp
        counts[pp] = counts.get(pp, 0) + 1
    if not counts:
        return None
    # 多数平台；平票回退首条（正确路径占多数，污染为少数）
    max_count = max(counts.values())
    winners = [p for p, n in counts.items() if n == max_count]
    return winners[0] if len(winners) == 1 else (first or winners[0])


def _group_paths(group: object) -> list[str]:
    """取分组内的路径列表（兼容旧纯列表形态）"""
    if isinstance(group, dict):
        paths = group.get("paths", [])
        return [h for h in paths if isinstance(h, str)] if isinstance(paths, list) else []
    if isinstance(group, list):
        return [h for h in group if isinstance(h, str)]
    return []


def _make_group(platform: str | None, paths: list[str]) -> dict:
    g: dict = {"paths": paths}
    if platform in ("windows", "posix"):
        g["platform"] = platform
    return g


def _to_windows_style(p: str) -> str:
    """Windows 风格路径（盘符/UNC 开头）统一为反斜杠分隔，其余路径原样返回

    🔧 事务#3414：历史列表跨 nest 共享（本地 Linux POSIX 路径与远程 Windows
    盘符/UNC 路径混合存储），必须按"路径自身风格"而非服务器平台判断，
    避免把 /mnt/... 等 POSIX 路径误转为 \\mnt\\...。
    幂等：无正斜杠时 replace 无操作；混合斜杠（D:\\work/feng）一并统一。
    """
    if _WIN_DRIVE_RE.match(p) or p.startswith("\\\\") or p.startswith("//"):
        return p.replace("/", "\\")
    return p


def _workdir_history_key(p: str) -> str:
    """历史去重同构键：统一斜杠方向+剥尾分隔符；Windows 风格路径再大小写折叠

    仅用于比较（不修改显示值）：Windows 文件系统大小写不敏感故 casefold；
    POSIX 路径大小写敏感，精确比较（'/mnt/A' 与 '/mnt/a' 是不同目录）。
    """
    p = _to_windows_style(p)
    while len(p) > 1 and p[-1] in ('/', '\\'):
        p = p[:-1].rstrip()
    if _WIN_DRIVE_RE.match(p) or p.startswith("\\\\"):
        return p.casefold()
    return p


def _sanitize_workdir_history(history: list) -> list[str]:
    """历史工作目录出口统一：Windows 风格路径反斜杠化 + 同构去重（保序保留首条）

    🔧 事务#3414（风主追加）：自动去重——
    - 存量 ['D:/a', 'D:\\a'] 斜杠方向不同实质同一路径，仅转方向会变成两条相同
      'D:\\a' 重复显示，必须在出口去重；
    - Windows 文件系统大小写不敏感，'D:\\A' 与 'D:\\a' 同一目录也算重复；
    - 保序保留首次出现（MRU 列表首条即最近使用的样式）。
    幂等：对已去重列表再执行结果不变。
    """
    seen: set[str] = set()
    result: list[str] = []
    for h in history:
        if not isinstance(h, str) or not h:
            continue
        # 显示值走完整规范化（与写入一致：剥空白/引号/尾斜杠+斜杠方向统一）
        p = _normalize_workdir_path(h)
        key = _workdir_history_key(p)
        if key in seen:
            continue
        seen.add(key)
        result.append(p)
    return result


def _normalize_workdir_path(p: str) -> str:
    """规范化工作目录路径用于历史记录存储

    去除首尾空白与引号（用户输入/文件浏览器拼接可能带入引号污染），
    去除尾部斜杠（与后端 Path.resolve() 无尾分隔符结果保持一致；
    Windows 盘符根 'D:/' 剥离为 'D:'，与前端 _stripTrailingPathSep 行为一致）。
    🔧 事务#3414：Windows 风格路径统一反斜杠——历史写入三入口斜杠方向不一致
    （save_only/远程nest分支存正斜杠，本地Windows分支 resolve() 存反斜杠），
    导致历史列表混杂，此处为写入统一根治点。
    """
    p = p.strip().strip('"\'').strip()
    while len(p) > 1 and p[-1] in ('/', '\\'):
        p = p[:-1].strip()
    return _to_windows_style(p)


_LOCAL_NEST_KEY = "local"  # by_nest 字典中本地（非远程）历史的键


def _nest_history_key(nest: str | None) -> str:
    """历史归属键：空/None/'local' 均为本地，否则为远程 nest 名"""
    return nest if nest and nest != _LOCAL_NEST_KEY else _LOCAL_NEST_KEY


def _get_workdir_history_by_nest(config_webui: dict) -> dict[str, list[str]]:
    """读取按 nest 分组的历史（webui.workdir_history_by_nest），纯读无副作用

    每个 nest 的历史只保留**该 nest 平台**的路径：一个 nest 的文件系统只存在一种
    平台路径，异平台路径必然是污染（切 nest 瞬间输入框残留、#3414 时期跨 nest
    混合存量等），读出口统一滤除。分组平台取自已持久化的 platform 字段
    （_group_platform：持久化 > nest 平台 > 组内首条路径风格推断），**绝不因
    连接不可用而放过过滤**——这是上一版修复的致命漏洞。

    存量平铺字段 workdir_history（#3360/#3414 时期不区分 nest、跨 nest 淨合）读取时
    按本地平台过滤后并入 local 组（视为较旧历史，排在已有 local 条目之后）。
    平铺字段的固化由写出口负责（空列表覆盖），读出口保持幂等无副作用。
    """
    raw = config_webui.get("workdir_history_by_nest")
    raw = dict(raw) if isinstance(raw, dict) else {}
    by_nest: dict[str, list[str]] = {}
    for k, group in raw.items():
        platform = _group_platform(group, k)
        paths = [
            h
            for h in _sanitize_workdir_history(_group_paths(group))
            if platform is None or _path_platform(h) in (None, platform)
        ][:WORKDIR_HISTORY_LIMIT]
        by_nest[k] = paths
    legacy = config_webui.get("workdir_history")
    if isinstance(legacy, list) and legacy:
        local_platform = _nest_platform(_LOCAL_NEST_KEY)
        # 已有 local 条目（较新）在前，平铺存量（较旧，按本地平台滤除异平台）在后
        by_nest[_LOCAL_NEST_KEY] = by_nest.get(_LOCAL_NEST_KEY, []) + [
            h
            for h in _sanitize_workdir_history(legacy)
            if local_platform is None or _path_platform(h) in (None, local_platform)
        ]
        by_nest[_LOCAL_NEST_KEY] = by_nest[_LOCAL_NEST_KEY][:WORKDIR_HISTORY_LIMIT]
    return by_nest


def _set_workdir_history_by_nest(
    config_webui: dict, by_nest: dict[str, list[str]], platforms: dict[str, str] | None = None
) -> None:
    """写回分组历史；platforms 为各分组已确定的平台（持久化后过滤不再依赖运行时连接）"""
    stored: dict[str, dict] = {}
    for k, paths in by_nest.items():
        platform = (platforms or {}).get(k) or _group_platform(paths, k)
        stored[k] = _make_group(platform, paths)
    config_webui["workdir_history_by_nest"] = stored
    # 平铺字段已废弃：写盘时用空列表覆盖固化迁移结果。
    # 不能 pop——_save_webui_json 只写 data 覆盖层，基础层 config/webui.json 的平铺
    # 字段改不了；_deep_merge 对 list 是整体覆盖，data 层写 [] 才能让合并结果为空，
    # 否则基础层存量会被读出口反复合并进 local 组（迁移永不生效）
    config_webui["workdir_history"] = []


def _update_workdir_history(workdir: str, nest: str | None = None) -> list[str]:
    """更新指定 nest 的历史工作目录列表（MRU：最近使用排在最前，去重）

    每个 nest 独立维护，写入 data 目录覆盖层 webui.json 的
    webui.workdir_history_by_nest[nest]（本地为 "local"；分组结构 {platform, paths}），
    各上限 WORKDIR_HISTORY_LIMIT 条。
    幂等优化：目标目录已在最前且未超限时跳过写盘（仅存量平铺字段迁移待固化时写盘固化）。
    """
    try:
        workdir = _normalize_workdir_path(workdir)
        config = _load_webui_json()
        if "webui" not in config:
            config["webui"] = {}
        # 🔧 事务#3414：存量历史先统一 Windows 风格+同构去重（斜杠方向/大小写重复项
        # 自动合并，保序保留首条），与新写入（反斜杠）同构比较
        by_nest = _get_workdir_history_by_nest(config["webui"])
        nest_key = _nest_history_key(nest)
        # 🔧 事务#3942：历史只收本 nest 平台的路径——异平台路径（切 nest 瞬间输入框
        # 残留、注册信息异常等）必然是污染，拒绝记录并返回该 nest 当前历史。
        # 平台取自分组持久化字段/nest 平台/组内首条路径风格，连接不可用也不会放过
        group_platform = _group_platform(config["webui"].get("workdir_history_by_nest", {}).get(nest_key), nest_key)
        if workdir and group_platform and _path_platform(workdir) not in (None, group_platform):
            return by_nest.get(nest_key, [])
        # 新路径的风格若与分组平台冲突已被上方拒绝；分组平台未定时由本路径风格确立
        new_platform = group_platform or _path_platform(workdir)
        # 存量平铺字段迁移后首次访问，或分组损坏时，可能带超限/重复项，先归整
        existing = _sanitize_workdir_history(by_nest.get(nest_key, []))[:WORKDIR_HISTORY_LIMIT]
        workdir_key = _workdir_history_key(workdir)
        # 幂等：目标已在首位且未超限 → 历史内容定稿为 existing（保留存量首条大小写，
        # 不因大小写变体重复访问而改写），仅当存在待固化的平铺字段迁移时写盘固化
        # （平铺字段只在写盘时物理清除，否则迁移结果永远停留在读出口的内存合并中）
        is_head = (
            workdir
            and existing
            and _workdir_history_key(existing[0]) == workdir_key
            and len(existing) <= WORKDIR_HISTORY_LIMIT
        )
        has_legacy = isinstance(config["webui"].get("workdir_history"), list) and bool(
            config["webui"]["workdir_history"]
        )
        if is_head:
            if not has_legacy:
                return existing
            by_nest[nest_key] = existing
            _set_workdir_history_by_nest(
                config["webui"], by_nest, {nest_key: new_platform} if new_platform else None
            )
            _save_webui_json(config)
            return existing
        # 同构键过滤：大小写/斜杠方向不同的实质同一路径一并移除，防止重复
        history = [h for h in existing if _workdir_history_key(h) != workdir_key]
        if workdir:
            history.insert(0, workdir)
        history = history[:WORKDIR_HISTORY_LIMIT]
        by_nest[nest_key] = history
        _set_workdir_history_by_nest(
            config["webui"], by_nest, {nest_key: new_platform} if new_platform else None
        )
        _save_webui_json(config)
        return history
    except Exception as e:
        logger.error(f"更新历史工作目录失败: {e}\n{traceback.format_exc()}")
        return []


def _save_nest_to_config(nest: str, config_path: Path | None = None) -> bool:
    """保存nest选择到配置文件（写入 data 目录覆盖层）"""
    from peng.config import clear_config_cache, get_project_root

    try:
        config = _load_webui_json()
        if "webui" not in config:
            config["webui"] = {}
        config["webui"]["nest"] = nest
        _save_webui_json(config)

        logger.info(f"nest已保存到配置: {nest}")
        return True
    except Exception as e:
        logger.error(f"保存nest到配置失败: {e}\n{traceback.format_exc()}")
        return False
def _save_output_source_filters(filters: dict, config_path: Path | None = None) -> bool:
    """保存输出来源过滤器状态到配置文件（写入 data 目录覆盖层）"""
    from peng.config import clear_config_cache, get_project_root

    try:
        config = _load_webui_json()

        if "webui" not in config:
            config["webui"] = {}

        existing_filters = config["webui"].get("output_source_filters", {})
        for source, enabled in filters.items():
            if source in existing_filters:
                existing_filters[source]["enabled"] = bool(enabled)
            else:
                existing_filters[source] = {"name": source, "enabled": bool(enabled)}

        config["webui"]["output_source_filters"] = existing_filters
        _save_webui_json(config)

        logger.info(f"输出来源过滤器状态已保存到配置: {filters}")
        return True
    except Exception as e:
        logger.error(f"保存过滤器状态到配置失败: {e}\n{traceback.format_exc()}")
        return False
def _save_ui_settings(settings: dict, config_path: Path | None = None) -> bool:
    """保存UI设置到配置文件（写入 data 目录覆盖层）"""
    from peng.config import clear_config_cache, get_project_root

    try:
        config = _load_webui_json()

        if "webui" not in config:
            config["webui"] = {}

        if "font" in settings:
            font = settings["font"]
            if not isinstance(config["webui"].get("font"), dict):
                config["webui"]["font"] = {}
            for key in ("family", "size", "size_xterm", "size_editor"):
                if key in font:
                    config["webui"]["font"][key] = font[key]

        for key in ("sidebar_left_width", "sidebar_right_width"):
            if key in settings:
                config["webui"][key] = int(settings[key])

        for key in ("selected_message_id", "selected_task_id", "selected_branch_message_id"):
            if key in settings:
                val = settings[key]
                config["webui"][key] = val if val is not None else None

        # 🔧 Task#228：顶置列表
        for key in ("topped_message_ids", "topped_task_ids"):
            if key in settings:
                config["webui"][key] = settings[key]

        # xterm 配置（行号显示开关等）
        if "xterm" in settings:
            xterm = settings["xterm"]
            if not isinstance(config["webui"].get("xterm"), dict):
                config["webui"]["xterm"] = {}
            if "show_line_numbers" in xterm:
                config["webui"]["xterm"]["show_line_numbers"] = bool(xterm["show_line_numbers"])

        _save_webui_json(config)

        logger.info(f"UI设置已保存到配置: {settings}")
        return True
    except Exception as e:
        logger.error(f"保存UI设置到配置失败: {e}\n{traceback.format_exc()}")
        return False


async def _get_remote_workdir(nest_conn) -> str | None:
    """从远程nest的配置中读取workdir"""
    import json as json_module
    from peng.nest.protocol import NestRequest

    project_root = _get_nest_project_root(nest_conn)
    if not project_root:
        logger.warning("远程nest未提供project_root，无法读取workdir配置")
        return None

    config_path = f"{project_root}/config/webui.json"
    request = NestRequest(type="read", params={"path": config_path, "_skip_security": True})
    try:
        response = await nest_conn.send_request(request, timeout=10.0)
        if response.error:
            return None

        data = response.data
        if isinstance(data, dict) and data.get("type") == "file":
            lines = data.get("lines", [])
            content_lines = []
            for line in lines:
                if ": " in line:
                    content_lines.append(line.split(": ", 1)[1])
                else:
                    content_lines.append(line)
            content = "\n".join(content_lines)
            config_data = json_module.loads(content)
            return config_data.get("webui", {}).get("workdir", "~")
    except Exception as e:
        logger.warning(f"读取远程nest workdir异常: {e}")
    return None


def _remove_topped_message(msg_id: int) -> None:
    """从顶置列表中移除指定消息ID"""
    _remove_topped_id("topped_message_ids", msg_id)


def _remove_topped_task(task_id: int) -> None:
    """从顶置列表中移除指定事务ID"""
    _remove_topped_id("topped_task_ids", task_id)


def _remove_topped_id(key: str, item_id: int) -> None:
    """从webui配置的指定顶置列表中移除一个ID（写入 data 目录覆盖层）"""
    try:
        config = _load_webui_json()

        topped_ids: list = config.get("webui", {}).get(key, [])
        if item_id in topped_ids:
            topped_ids.remove(item_id)
            if "webui" not in config:
                config["webui"] = {}
            config["webui"][key] = topped_ids
            _save_webui_json(config)
    except Exception as e:
        logger.warning(f"移除顶置ID失败: {e}")


@router.get("/validate-workdir", response_model=ValidateWorkdirResponse)
async def validate_workdir(path: str) -> ValidateWorkdirResponse:
    """验证工作目录是否有效"""
    try:
        # 🔧 事务#2435：路径首尾空白清理（与 set_workdir 保持一致，
        # 避免 Windows lenient 规范化下带尾部空格的路径通过验证）
        path = path.strip()
        if not path:
            return ValidateWorkdirResponse(valid=False, error="路径为空")
        expanded_path = Path(path).expanduser()
        resolved_path = expanded_path.resolve()
        if resolved_path.is_dir():
            return ValidateWorkdirResponse(valid=True, path=str(resolved_path))
        else:
            return ValidateWorkdirResponse(valid=False, error="路径不存在或不是目录")
    except Exception as e:
        return ValidateWorkdirResponse(valid=False, error=str(e))


@router.post("/set-workdir", response_model=SetWorkdirResponse)
async def set_workdir(
    path: str, nest: str | None = None, save_only: bool = False, record_history: bool = False
) -> SetWorkdirResponse:
    """设置工作目录"""
    global _current_workdir

    # 🔧 事务#2435：路径首尾空白清理（尾部空格会导致下游 bat cd 失败/日志路径无效，
    # 且 Windows lenient 规范化会在 is_dir/chdir 验证时掩盖该问题，必须入口根治）
    path = path.strip()
    if not path:
        return SetWorkdirResponse(success=False, error="工作目录不能为空")

    if save_only:
        # 🔧 事务#3420：_save_workdir_to_config 已加平台验证（远程 nest 路径拒绝
        # 写入）；此处运行时兜底默认值 _current_workdir 同样只在保存成功时更新，
        # 防止远程路径（如 epyc 的 D:/work/fcc）污染本会话消息/事务的 workdir 兜底
        saved = _save_workdir_to_config(path)
        if saved:
            _current_workdir = path
        # 🔧 事务#3360：save_only 无路径校验，仅确认时机（blur/历史选择/nest切换，
        # 前端显式 record_history=true）记录历史，防止输入防抖中间态文本污染历史；
        # 未记录时仍返回当前历史供前端刷新显示
        # 🔧 事务#3942：历史按 nest 分组，nest 参数指定归属（远程路径此前端传 nest 名）
        if record_history:
            return SetWorkdirResponse(
                success=True, path=path, history=_update_workdir_history(path, nest)
            )
        config = _load_webui_json()
        # 🔧 事务#3414：出口统一 Windows 风格（存量正斜杠数据兼容），与记录分支返回值同构
        current_history = _get_workdir_history_by_nest(config.get("webui", {})).get(
            _nest_history_key(nest), []
        )
        return SetWorkdirResponse(success=True, path=path, history=current_history)

    nest_conn = _get_selected_nest_conn(nest)
    if nest_conn:
        safe_path = path.replace("\\", "/")
        from peng.nest.protocol import NestRequest
        original_name = getattr(nest_conn, 'name', nest or '')
        set_request = NestRequest(
            type="set_workdir",
            params={"workdir": safe_path, "nest_name": original_name},
        )
        try:
            response = await nest_conn.send_request(set_request, timeout=10.0)
            if response.error:
                return SetWorkdirResponse(success=False, error=f"远程设置失败: {response.error}")
        except Exception as e:
            return SetWorkdirResponse(success=False, error=f"远程设置异常: {e}")

        if isinstance(nest_conn.info, dict):
            nest_conn.info["workdir"] = safe_path

        # 🔧 事务#3360：记录历史工作目录（#3942：归属该远程 nest）
        return SetWorkdirResponse(
            success=True, path=safe_path, history=_update_workdir_history(safe_path, nest_conn.name)
        )

    try:
        expanded_path = Path(path).expanduser()
        resolved_path = expanded_path.resolve()
        success = set_working_directory(str(resolved_path))
        if not success:
            return SetWorkdirResponse(success=False, error="路径无效或设置失败")
        _current_workdir = str(resolved_path)
        # 🔧 事务#3360：记录历史工作目录（本地分支，含 /cd 命令持久化路径；#3942 归属 local）
        return SetWorkdirResponse(
            success=True,
            path=str(resolved_path),
            history=_update_workdir_history(str(resolved_path), _LOCAL_NEST_KEY),
        )
    except Exception as e:
        logger.error(f"切换工作目录失败: {path}, 错误: {e}\n{traceback.format_exc()}")
        return SetWorkdirResponse(success=False, error=str(e))


@router.get("/get-workdir")
async def get_workdir(nest: str | None = None) -> dict[str, str | None]:
    """获取当前工作目录"""
    nest_conn = _get_selected_nest_conn(nest)
    if nest_conn:
        remote_workdir = await _get_remote_workdir(nest_conn)
        return {"path": remote_workdir or "/"}
    return {"path": _current_workdir or os.getcwd()}


@router.post("/config/ui-settings")
async def save_ui_settings(request: Request) -> dict[str, bool | str]:
    """保存UI设置到 config/webui.json"""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return {"success": False, "error": "请求体必须是JSON对象"}
        success = _save_ui_settings(body)
        return {"success": True} if success else {"success": False, "error": "保存失败"}
    except Exception as e:
        logger.error(f"保存UI设置API失败: {e}\n{traceback.format_exc()}")
        return {"success": False, "error": str(e)}


@router.post("/output-source-filters")
async def save_output_source_filters(request: Request) -> dict[str, bool | str]:
    """保存输出来源过滤器状态"""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return {"success": False, "error": "请求体必须是JSON对象"}
        success = _save_output_source_filters(body)
        return {"success": True} if success else {"success": False, "error": "保存失败"}
    except Exception as e:
        logger.error(f"保存输出过滤器状态API失败: {e}\n{traceback.format_exc()}")
        return {"success": False, "error": str(e)}


@router.get("/config")
async def get_config() -> dict[str, Any]:
    """获取 Web UI 配置"""
    try:
        from peng.config.loader import load_config as load_peng_config
        from peng.config import get_agent_name, get_master_name

        config = load_peng_config()
        config_dict = config.model_dump()
        webui_config = config_dict.get("webui", {})
        webui_themes = config_dict.get("webui_themes", {})

        # 🔧 事务#3360修复：workdir/workdir_history 必须从 data/webui.json 覆盖层读取。
        # load_peng_config() 只合并 data/peng.json，读不到 data/webui.json 的运行时覆盖值
        # （set-workdir 持久化写入的是 data/webui.json），导致历史永远为空。
        overlay_webui = _load_webui_json().get("webui", {})

        current_workdir = (
            overlay_webui.get("workdir")
            or webui_config.get("workdir")
            or _current_workdir
            or os.getcwd()
        )

        return {
            "enabled": webui_config.get("enabled", True),
            "host": webui_config.get("host", "0.0.0.0"),
            "port": webui_config.get("port", 6688),
            "theme": webui_config.get("theme", "dark"),
            "messages_refresh_interval": webui_themes.get("messages_refresh_interval", webui_config.get("messages_refresh_interval", 10000)),
            "tasks_refresh_interval": webui_themes.get("tasks_refresh_interval", webui_config.get("tasks_refresh_interval", 10000)),
            "output_source_filters": webui_config.get("output_source_filters", {}),
            "themes": webui_themes,
            "workdir": current_workdir,
            # 🔧 事务#3360：历史工作目录（MRU排序），从 data/webui.json 覆盖层读取
            # 🔧 事务#3414：出口统一 Windows 风格（存量正斜杠数据兼容，Windows路径显示反斜杠）
            # 🔧 事务#3942：按 nest 分组（{nest名: [路径...]}，本地键 "local"），
            # 每个 nest 独立 MRU、上限 WORKDIR_HISTORY_LIMIT 条，前端按当前 nest 选取显示
            "workdir_history_by_nest": _get_workdir_history_by_nest(overlay_webui),
            "xterm": webui_config.get("xterm", {"scrollback": DEFAULT_OUTPUT_HISTORY_LIMIT}),
            "content_trunc_lines": webui_config.get("content_trunc_lines", 10),
            "content_trunc_chars": webui_config.get("content_trunc_chars", 300),
            "font": webui_config.get("font", {"family": "JetBrains Mono, Fira Code, Consolas, Monaco, monospace", "size": 14, "size_xterm": 14, "size_editor": 14}),
            "sidebar_left_width": webui_config.get("sidebar_left_width", 320),
            "sidebar_right_width": webui_config.get("sidebar_right_width", 220),
            "agent_name": config_dict.get("agent_name", "鹏🐣"),
            "master_name": config_dict.get("master_name", "master"),
            "thinking_mode": config_dict.get("llm", {}).get("thinking_mode", "auto"),
            "thinking_budget": config_dict.get("llm", {}).get("thinking_budget", 0),
            "platform": "windows" if os.name == "nt" else "linux",
            "project_root": str(get_project_root()),
            "nest": config_dict.get("nest", {}),
            "selected_message_id": webui_config.get("selected_message_id"),
            "selected_task_id": webui_config.get("selected_task_id"),
            "selected_branch_message_id": webui_config.get("selected_branch_message_id"),
            "topped_message_ids": webui_config.get("topped_message_ids", []),
            "topped_task_ids": webui_config.get("topped_task_ids", []),
            # 🔧 Task#262：大文件加载配置
            "large_file_threshold": webui_config.get("large_file_threshold", 3 * 1024 * 1024),
            "large_file_parallel_threshold": webui_config.get("large_file_parallel_threshold", 6 * 1024 * 1024),
            "large_file_parallel_concurrency": webui_config.get("large_file_parallel_concurrency", 4),
            "large_file_chunk_size": webui_config.get("large_file_chunk_size", 1024 * 1024),
            # 🔧 输入历史记录最大条数
            "input_history_limit": webui_config.get("input_history_limit", 500),
            # 🔧 Task#418：编辑器配置（emoji文字模式、自动创建空文档等）
            "editor": webui_config.get("editor", {"emoji_text_mode": False, "auto_create_empty_doc": False}),
        }
    except Exception as e:
        tb = traceback.format_exc()
        logger.warning(f"获取配置失败: {e}\n{tb}")
        return {
            "enabled": True, "host": "0.0.0.0", "port": 6688, "theme": "dark",
            "messages_refresh_interval": 10000, "tasks_refresh_interval": 10000,
            "themes": {}, "workdir": os.getcwd(),
            "workdir_history_by_nest": {},
            "xterm": {"scrollback": DEFAULT_OUTPUT_HISTORY_LIMIT},
        }


def _is_gitignored(name: str, is_dir: bool) -> bool:
    """简单判断目录/文件是否被 .gitignore 忽略"""
    ignored_dirs = {
        "__pycache__", ".git", ".venv", "venv", "node_modules", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", ".eggs", ".idea", ".vscode", "dist",
        "build", ".worktrees", ".hive", "htmlcov", ".coverage", ".claude", ".opencode",
    }
    ignored_file_patterns = {".pyc", ".pyo", ".bak", ".bak2", ".log", ".egg-info"}

    if is_dir:
        return name in ignored_dirs
    else:
        for ext in ignored_file_patterns:
            if name.endswith(ext):
                return True
        return False


@router.get("/project-structure")
async def get_project_structure() -> dict[str, Any]:
    """获取项目目录结构"""
    try:
        project_root = get_project_root()
        current_workdir = str(project_root)

        cache = _project_structure_cache
        now = time.time()
        if cache["workdir"] == current_workdir and cache["dirs"] and now - cache["scan_time"] < _PROJECT_STRUCTURE_CACHE_TTL:
            return {"projectDirs": cache["dirs"], "projectFiles": cache["files"]}

        project_dirs = []
        project_files = []

        for item in project_root.iterdir():
            name = item.name
            if name.startswith("."):
                continue
            if item.is_dir():
                if not _is_gitignored(name, is_dir=True):
                    project_dirs.append(name)
            elif item.is_file():
                if not _is_gitignored(name, is_dir=False):
                    project_files.append(name)

        max_total_dirs = 500
        dirs_to_scan = list(project_dirs)

        while dirs_to_scan and len(project_dirs) < max_total_dirs:
            dir_name = dirs_to_scan.pop(0)
            dir_path = project_root / dir_name
            if not dir_path.is_dir():
                continue
            try:
                for item in dir_path.iterdir():
                    if len(project_dirs) >= max_total_dirs:
                        break
                    name = item.name
                    if name.startswith("."):
                        continue
                    if item.is_dir():
                        if not _is_gitignored(name, is_dir=True):
                            relative_path = f"{dir_name}/{name}"
                            project_dirs.append(relative_path)
                            dirs_to_scan.append(relative_path)
            except (PermissionError, OSError):
                continue

        sorted_dirs = sorted(project_dirs)
        sorted_files = sorted(project_files)
        cache["workdir"] = current_workdir
        cache["dirs"] = sorted_dirs
        cache["files"] = sorted_files
        cache["scan_time"] = now

        return {"projectDirs": sorted_dirs, "projectFiles": sorted_files}
    except Exception as e:
        logger.error(f"获取项目结构失败: {e}")
        return {"projectDirs": [], "projectFiles": []}
