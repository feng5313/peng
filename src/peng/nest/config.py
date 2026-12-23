"""config/nest.json 统一读写入口（事务#3767 根因修复）

事故复盘（epyc，2026-12-22）：机器在 50 分钟内连续三次意外断电/崩溃（事件 41/6008）。
最后一次崩溃前 02:51:11，set_workdir 正以 open(path, "w") + json.dump 直接改写
config/nest.json；NTFS 只落盘了文件大小元数据、数据仍停留在写缓存中，文件变成
308 字节全 NUL。此后两天的后果链：

* ``_ensure_self_in_config`` 只记一条 WARNING，损坏文件无人修复；
* 各处 ``_load_nest_config()`` 用 ``except Exception: pass`` 把损坏当成"没有实例"，
  ``nest restart`` 误报"没有配置任何实例"且 return 0；
* ``nest install`` 先静默读空再覆盖写——单实例侥幸重建，多实例则配置全部丢失。

本模块是 nest.json 唯一的读写入口：

* :func:`load_nest_config`：损坏时给出精确诊断（全 NUL → 明确指出崩溃/断电导致）；
  有完好备份则原子恢复并告警；否则抛 :class:`NestConfigError`（含修复指引）。
  绝不把损坏伪装成空配置。
* :func:`save_nest_config`：临时文件 + flush + fsync + os.replace 原子落盘，并把同一
  内容镜像到 nest.json.bak 作为崩溃后的恢复源。save 从不读取主文件，损坏状态下也能
  直接重建（``nest install`` 的恢复路径）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "nest.json"
BACKUP_FILENAME = "nest.json.bak"
TMP_SUFFIX = ".tmp"

# 崩溃/断电后 NTFS 常见形态：元数据（大小）已落盘、数据未刷盘 → 整个文件都是 NUL
_NUL_MESSAGE = (
    "{path} 大小 {size} 字节，内容全部为 NUL(0x00)——典型的系统崩溃/意外断电时"
    "写入中断导致的文件损坏（文件系统只落盘了大小元数据，数据未刷盘）"
)
_REBUILD_HINT = "请重新运行 nest install --host <host> --name <name> 重建实例配置"

_last_recovery_notice: str | None = None


class NestConfigError(Exception):
    """config/nest.json 损坏且无法自动恢复（消息中含精确原因与修复指引）"""


def _default_project_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent.parent


def nest_config_path(project_root: Path | None = None) -> Path:
    return (project_root or _default_project_root()) / "config" / CONFIG_FILENAME


def nest_backup_path(project_root: Path | None = None) -> Path:
    return (project_root or _default_project_root()) / "config" / BACKUP_FILENAME


def take_recovery_notice() -> str | None:
    """取出并清除最近一次 load 的"已从备份恢复"通知（供 CLI 打印 [WARN]）"""
    global _last_recovery_notice
    notice, _last_recovery_notice = _last_recovery_notice, None
    return notice


def _dumps(config: dict) -> bytes:
    return (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _parse_config(raw: bytes, path: Path) -> dict:
    """解析配置字节；任何损坏都抛 NestConfigError 并给出精确原因"""
    if raw and raw.count(b"\x00") == len(raw):
        raise NestConfigError(_NUL_MESSAGE.format(path=path, size=len(raw)))
    if not raw.strip():
        raise NestConfigError(f"{path} 大小 {len(raw)} 字节，内容为空白")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        nul = raw.count(b"\x00")
        hint = f"（含 {nul} 个 NUL 字节，疑似崩溃/断电时写入中断）" if nul else ""
        raise NestConfigError(f"{path} 解析失败{hint}: {e}") from e
    if not isinstance(data, dict):
        raise NestConfigError(f"{path} 顶层应为 JSON 对象，实际为 {type(data).__name__}")
    return data


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5, delay: float = 0.02) -> None:
    """os.replace；Windows 下并发读句柄（无 FILE_SHARE_DELETE）会短暂拒绝替换，重试即可"""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """临时文件 + flush + fsync + os.replace

    崩溃/断电后 path 要么是旧内容、要么是完整新内容，绝不出现半截/全 NUL 文件。
    """
    tmp = path.with_name(path.name + TMP_SUFFIX)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    _replace_with_retry(tmp, path)


def load_nest_config(project_root: Path | None = None) -> dict:
    """加载 config/nest.json

    * 文件不存在 → ``{"instances": {}}``（首次运行，正常）
    * 主文件损坏且 nest.json.bak 完好 → 原子恢复主文件，记录通知
      （logger.warning + :func:`take_recovery_notice`），返回备份内容
    * 主文件损坏且备份不存在/同样损坏 → 抛 :class:`NestConfigError`
    """
    global _last_recovery_notice
    path = nest_config_path(project_root)
    if not path.exists():
        return {"instances": {}}
    try:
        return _parse_config(path.read_bytes(), path)
    except NestConfigError as main_err:
        bak = nest_backup_path(project_root)
        if not bak.exists():
            raise NestConfigError(
                f"config/nest.json 已损坏：{main_err}；且备份 {bak.name} 不存在，无法自动恢复。{_REBUILD_HINT}"
            ) from main_err
        try:
            cfg = _parse_config(bak.read_bytes(), bak)
        except NestConfigError as bak_err:
            raise NestConfigError(
                f"config/nest.json 已损坏：{main_err}；备份同样不可用：{bak_err}。无法自动恢复。{_REBUILD_HINT}"
            ) from main_err
        _atomic_write_bytes(path, _dumps(cfg))
        notice = f"config/nest.json 已损坏（{main_err}），已从 {bak.name} 恢复"
        _last_recovery_notice = notice
        logger.warning(notice)
        return cfg


def save_nest_config(config: dict, project_root: Path | None = None) -> None:
    """原子保存 config/nest.json，并把同一内容镜像到 nest.json.bak

    从不读取主文件：即使主文件已损坏也能直接重建。
    先写备份再写主文件：两次 replace 之间崩溃时备份领先于主文件，load 仍以可解析的主文件为准；
    主文件损坏时备份里始终是最近一次完整的目标内容。
    """
    data = _dumps(config)
    bak = nest_backup_path(project_root)
    try:
        unchanged = bak.exists() and bak.read_bytes() == data
    except OSError:
        unchanged = False
    if not unchanged:
        _atomic_write_bytes(bak, data)
    _atomic_write_bytes(nest_config_path(project_root), data)
