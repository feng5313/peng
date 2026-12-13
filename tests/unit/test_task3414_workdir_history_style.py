"""事务#3414：工作目录历史列表 Windows 路径斜杠方向统一测试

根因：历史写入三入口斜杠方向不一致（save_only/远程nest分支存正斜杠，
本地 Windows 分支 Path.resolve() 存反斜杠），前端渲染直接显示存储值无规范化，
导致历史列表 Windows 路径正/反斜杠混杂。
"""

from __future__ import annotations

import pytest

from peng.webui.routes.workdir_config import (
    WORKDIR_HISTORY_LIMIT,
    _normalize_workdir_path,
    _sanitize_workdir_history,
    _to_windows_style,
    _update_workdir_history,
)


# ==================== _to_windows_style：按路径自身风格统一 ====================


class TestToWindowsStyle:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            # 正斜杠 Windows 路径 → 反斜杠
            ("D:/work/fcc", "D:\\work\\fcc"),
            ("e:/", "e:\\"),
            # 反斜杠幂等
            ("D:\\work\\fcc", "D:\\work\\fcc"),
            # 混合斜杠统一
            ("D:\\work/feng", "D:\\work\\feng"),
            ("C:/a\\b/c", "C:\\a\\b\\c"),
            # 盘符根无斜杠不变
            ("D:", "D:"),
            # UNC 路径
            ("//server/share", "\\\\server\\share"),
            ("\\\\server\\share", "\\\\server\\share"),
            ("//server/share/dir", "\\\\server\\share\\dir"),
            # POSIX 路径保持正斜杠（Linux 本地路径不能被误转）
            ("/mnt/p/feng/work/peng", "/mnt/p/feng/work/peng"),
            ("/", "/"),
            ("/home/user", "/home/user"),
            # 非路径特殊值原样
            ("~", "~"),
            ("", ""),
        ],
    )
    def test_style_conversion(self, raw: str, expected: str):
        assert _to_windows_style(raw) == expected

    def test_chinese_drive_letter_not_matched(self):
        """非 ASCII 盘符前缀（如中文+冒号）不误判为 Windows 路径"""
        assert _to_windows_style("中文:开头") == "中文:开头"


# ==================== _normalize_workdir_path：写入统一 ====================


class TestNormalizeWorkdirPath:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            # Windows 正斜杠 + 尾斜杠 + 引号 → 统一反斜杠
            ('"D:/work/fcc/"', "D:\\work\\fcc"),
            ("  D:\\work\\fcc\\  ", "D:\\work\\fcc"),
            # 盘符根 'D:/' 剥离为 'D:'
            ("D:/", "D:"),
            ("D:\\", "D:"),
            # POSIX 不受影响
            ("/mnt/p/", "/mnt/p"),
            ("'/home/user'", "/home/user"),
        ],
    )
    def test_normalize(self, raw: str, expected: str):
        assert _normalize_workdir_path(raw) == expected


# ==================== _sanitize_workdir_history：出口统一 ====================


class TestSanitizeWorkdirHistory:
    def test_mixed_history_output(self):
        """存量混合斜杠历史 → 出口统一 Windows 反斜杠，POSIX 保持"""
        history = ["D:/work/fcc", "D:\\work\\peng", "/mnt/p/feng", "//srv/share", 123, None, ""]
        assert _sanitize_workdir_history(history) == [
            "D:\\work\\fcc",
            "D:\\work\\peng",
            "/mnt/p/feng",
            "\\\\srv\\share",
        ]

    def test_empty(self):
        assert _sanitize_workdir_history([]) == []


# ==================== _update_workdir_history：写入/去重/MRU ====================


class TestUpdateWorkdirHistory:
    @pytest.fixture(autouse=True)
    def _patch_config_io(self, monkeypatch):
        """隔离配置文件 IO：内存字典模拟 data/webui.json 覆盖层"""
        self.store: dict = {}

        def fake_load() -> dict:
            import json

            return json.loads(json.dumps(self.store)) if self.store else {}

        def fake_save(config: dict) -> None:
            self.store.clear()
            self.store.update(config)

        import peng.webui.routes.workdir_config as mod

        monkeypatch.setattr(mod, "_load_webui_json", fake_load)
        monkeypatch.setattr(mod, "_save_webui_json", fake_save)
        yield

    def test_new_write_windows_backslash(self):
        """新写入 Windows 路径（远程分支正斜杠入参）→ 存储统一反斜杠"""
        result = _update_workdir_history("D:/work/fcc/")
        assert result == ["D:\\work\\fcc"]
        assert self.store["webui"]["workdir_history"] == ["D:\\work\\fcc"]

    def test_existing_forward_slash_dedup_with_new_backslash(self):
        """存量正斜杠 'D:/a' 与新写入 'D:\\a' 同构去重（不得出现两条）"""
        self.store["webui"] = {"workdir_history": ["D:/a", "/mnt/b"]}
        result = _update_workdir_history("D:\\a")
        assert result == ["D:\\a", "/mnt/b"]

    def test_existing_all_normalized_on_write(self):
        """触发写盘时存量正斜杠 Windows 路径一并规范化"""
        self.store["webui"] = {"workdir_history": ["D:/old", "/mnt/keep", "E:\\x"]}
        result = _update_workdir_history("D:\\new")
        assert result == ["D:\\new", "D:\\old", "/mnt/keep", "E:\\x"]
        assert self.store["webui"]["workdir_history"] == result

    def test_mru_and_limit(self):
        """MRU 置顶 + 上限截断，跨风格统一后计数"""
        self.store["webui"] = {
            "workdir_history": [f"D:\\dir{i}" for i in range(WORKDIR_HISTORY_LIMIT)]
        }
        result = _update_workdir_history("D:\\fresh")
        assert result[0] == "D:\\fresh"
        assert len(result) == WORKDIR_HISTORY_LIMIT
        assert "D:\\dir0" in result and f"D:\\dir{WORKDIR_HISTORY_LIMIT - 1}" not in result

    def test_idempotent_skip_write(self):
        """目标已在最前且未超限：跳过写盘（store 不变），返回统一格式"""
        self.store["webui"] = {"workdir_history": ["D:\\same", "/mnt/x"]}
        before = dict(self.store)
        result = _update_workdir_history("D:/same")
        assert result == ["D:\\same", "/mnt/x"]
        assert self.store == before

    def test_posix_untouched(self):
        result = _update_workdir_history("/mnt/p/feng/")
        assert result == ["/mnt/p/feng"]
