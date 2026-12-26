#!/usr/bin/env python3
"""
config/nest.json 统一读写模块（peng.nest.config）单元测试 —— 事务#3767

事故背景：epyc 崩溃后 nest.json 变成 308 字节全 NUL，各处加载逻辑把它静默当成
"没有实例"，nest restart 误报且 return 0。本测试覆盖：
1. 文件缺失 → 默认空配置；正常文件 → 原样加载
2. 全 NUL / 空白 / 非法 JSON / 顶层非对象 → NestConfigError 含精确原因与修复指引
3. 主文件损坏 + 备份完好 → 自动恢复主文件、返回备份内容、产生恢复通知
4. 主文件损坏 + 备份缺失/损坏 → NestConfigError，主文件不被改动
5. save：原子落盘 + 备份镜像 + 内容未变时不重写备份 + 主文件损坏时也能重建
6. cli._load_nest_config 系列：损坏 → [ERROR]；损坏可恢复 → [WARN] + 返回备份内容
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from peng.nest import config as nest_config
from peng.nest.config import (
    BACKUP_FILENAME,
    CONFIG_FILENAME,
    TMP_SUFFIX,
    NestConfigError,
    load_nest_config,
    save_nest_config,
    take_recovery_notice,
)


@pytest.fixture
def cfg_dir(tmp_path):
    """隔离的 config 目录；每条用例前后清空模块级恢复通知"""
    (tmp_path / "config").mkdir()
    take_recovery_notice()
    yield tmp_path
    take_recovery_notice()


def _main(root: Path) -> Path:
    return root / "config" / CONFIG_FILENAME


def _bak(root: Path) -> Path:
    return root / "config" / BACKUP_FILENAME


SAMPLE = {
    "instances": {
        "epyc": {
            "name": "epyc",
            "workdir": "D:\\work\\peng",
            "host": "vnas",
            "port": 8899,
            "reconnect_interval": 5,
            "daemon": False,
            "ssh": None,
            "daemon_disconnect_timeout": 120,
        }
    },
    "self": "epyc",
    "default": "epyc",
}


class TestLoad:
    def test_missing_file_returns_default(self, cfg_dir):
        assert load_nest_config(cfg_dir) == {"instances": {}}

    def test_valid_file_roundtrip(self, cfg_dir):
        _main(cfg_dir).write_text(json.dumps(SAMPLE, ensure_ascii=False), encoding="utf-8")
        assert load_nest_config(cfg_dir) == SAMPLE
        assert take_recovery_notice() is None

    @pytest.mark.parametrize(
        "payload, fragment",
        [
            (b"\x00" * 308, "NUL(0x00)"),
            (b"\x00" * 308, "308"),
            (b"   \n\t", "空白"),
            (b'{"instances": ', "解析失败"),
            (b'[1, 2]', "顶层应为 JSON 对象"),
            (b"\x00\x00{\"a\"", "NUL 字节"),
        ],
    )
    def test_corrupt_without_backup_raises_precise_error(self, cfg_dir, payload, fragment):
        _main(cfg_dir).write_bytes(payload)
        with pytest.raises(NestConfigError) as ei:
            load_nest_config(cfg_dir)
        msg = str(ei.value)
        assert fragment in msg, msg
        assert "nest install" in msg  # 修复指引
        assert "备份" in msg and "不存在" in msg
        # 损坏文件必须原样保留，绝不被静默改写
        assert _main(cfg_dir).read_bytes() == payload
        assert take_recovery_notice() is None

    def test_corrupt_with_valid_backup_restores(self, cfg_dir):
        _bak(cfg_dir).write_text(json.dumps(SAMPLE, ensure_ascii=False), encoding="utf-8")
        _main(cfg_dir).write_bytes(b"\x00" * 308)

        assert load_nest_config(cfg_dir) == SAMPLE

        restored = json.loads(_main(cfg_dir).read_text(encoding="utf-8"))
        assert restored == SAMPLE
        notice = take_recovery_notice()
        assert notice and "nest.json.bak" in notice and "NUL(0x00)" in notice
        assert take_recovery_notice() is None  # 通知只取一次

    def test_corrupt_with_corrupt_backup_raises(self, cfg_dir):
        _bak(cfg_dir).write_bytes(b"\x00" * 10)
        _main(cfg_dir).write_bytes(b"\x00" * 308)
        with pytest.raises(NestConfigError) as ei:
            load_nest_config(cfg_dir)
        assert "备份同样不可用" in str(ei.value)
        assert _main(cfg_dir).read_bytes() == b"\x00" * 308


class TestSave:
    def test_save_writes_main_and_backup_mirror_atomically(self, cfg_dir):
        save_nest_config(SAMPLE, cfg_dir)
        main_bytes = _main(cfg_dir).read_bytes()
        assert json.loads(main_bytes) == SAMPLE
        assert main_bytes.endswith(b"\n")
        assert _bak(cfg_dir).read_bytes() == main_bytes
        assert not (_main(cfg_dir).with_name(CONFIG_FILENAME + TMP_SUFFIX)).exists()

    def test_save_does_not_read_corrupt_main(self, cfg_dir):
        """nest install 恢复路径：主文件损坏时 save 直接重建，不抛错、不依赖主文件内容"""
        _main(cfg_dir).write_bytes(b"\x00" * 308)
        save_nest_config(SAMPLE, cfg_dir)
        assert load_nest_config(cfg_dir) == SAMPLE
        assert take_recovery_notice() is None  # 主文件已完好，无需恢复

    def test_save_skips_backup_rewrite_when_unchanged(self, cfg_dir):
        save_nest_config(SAMPLE, cfg_dir)
        bak_mtime = _bak(cfg_dir).stat().st_mtime_ns
        save_nest_config(SAMPLE, cfg_dir)
        assert _bak(cfg_dir).stat().st_mtime_ns == bak_mtime

    def test_backup_holds_latest_full_content_after_crash_style_corruption(self, cfg_dir):
        """模拟主文件再次被崩溃打成全 NUL：备份里是最近一次完整内容，load 可据此恢复"""
        save_nest_config(SAMPLE, cfg_dir)
        updated = {"instances": dict(SAMPLE["instances"]), "self": "epyc"}
        updated["instances"] = {"epyc": dict(SAMPLE["instances"]["epyc"], workdir="E:\\aigc\\llm\\launcher")}
        save_nest_config(updated, cfg_dir)
        _main(cfg_dir).write_bytes(b"\x00" * 308)
        assert load_nest_config(cfg_dir) == updated
        assert take_recovery_notice() is not None

    def test_save_creates_config_dir(self, tmp_path):
        save_nest_config({"instances": {}}, tmp_path)
        assert json.loads((tmp_path / "config" / CONFIG_FILENAME).read_text(encoding="utf-8")) == {"instances": {}}

    def test_partial_nul_file_is_reported_as_corrupt_with_hint(self, cfg_dir):
        """半截 NUL + 残留 JSON 也必须识别为损坏，而不是被当成合法配置"""
        raw = json.dumps(SAMPLE).encode("utf-8")
        _main(cfg_dir).write_bytes(b"\x00" * 100 + raw[100:])
        with pytest.raises(NestConfigError) as ei:
            load_nest_config(cfg_dir)
        assert "NUL 字节" in str(ei.value)


class TestCliWrappers:
    @pytest.fixture
    def cli(self, cfg_dir):
        from peng.nest import cli

        with patch.object(cli, "_get_project_root", return_value=cfg_dir):
            yield cli

    def test_load_reports_error_and_returns_empty_when_unrecoverable(self, cli, capsys):
        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        assert cli._load_nest_config() == {"instances": {}}
        err = capsys.readouterr().err
        assert "[ERROR]" in err and "NUL(0x00)" in err and "nest install" in err

    def test_or_report_returns_none_when_unrecoverable(self, cli, capsys):
        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        assert cli._load_nest_config_or_report() is None
        assert "[ERROR]" in capsys.readouterr().err

    def test_load_warns_when_restored_from_backup(self, cli, capsys):
        save_nest_config(SAMPLE, cli._get_project_root())
        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        assert cli._load_nest_config() == SAMPLE
        err = capsys.readouterr().err
        assert "[WARN]" in err and "nest.json.bak" in err
        assert "[ERROR]" not in err

    def test_do_restart_returns_1_on_corrupt_config(self, cli, capsys):
        import peng.nest.cli as cli_mod

        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        with patch.object(cli_mod.sys, "platform", "win32"):
            rc = cli.do_restart()
        assert rc == 1
        out = capsys.readouterr()
        assert "没有配置任何实例" not in out.out + out.err
        assert "[ERROR]" in out.err

    def test_do_restart_empty_config_keeps_info_message(self, cli, capsys):
        import peng.nest.cli as cli_mod

        save_nest_config({"instances": {}}, cli._get_project_root())
        with patch.object(cli_mod.sys, "platform", "win32"):
            rc = cli.do_restart()
        assert rc == 0
        assert "没有配置任何实例" in capsys.readouterr().out

    def test_save_instance_config_rebuilds_corrupt_file_with_warning(self, cli, capsys):
        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        cli._save_instance_config("epyc", "vnas", 8899)
        cfg = json.loads(_main(cli._get_project_root()).read_text(encoding="utf-8"))
        assert cfg["instances"]["epyc"]["host"] == "vnas"
        assert cfg["self"] == "epyc"
        err = capsys.readouterr().err
        assert "[WARN]" in err and "全新配置" in err

    def test_remove_instance_config_on_corrupt_file_resets_cleanly(self, cli, capsys):
        _main(cli._get_project_root()).write_bytes(b"\x00" * 308)
        assert cli._remove_all_instance_configs() is True
        assert json.loads(_main(cli._get_project_root()).read_text(encoding="utf-8")) == {"instances": {}}
        assert "[WARN]" in capsys.readouterr().err


def test_module_paths():
    assert nest_config.nest_config_path(Path("/r")).as_posix() == "/r/config/nest.json"
    assert nest_config.nest_backup_path(Path("/r")).as_posix() == "/r/config/nest.json.bak"
