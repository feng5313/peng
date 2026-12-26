"""事务#3414：工作目录历史列表 Windows 路径斜杠方向统一测试

根因：历史写入三入口斜杠方向不一致（save_only/远程nest分支存正斜杠，
本地 Windows 分支 Path.resolve() 存反斜杠），前端渲染直接显示存储值无规范化，
导致历史列表 Windows 路径正/反斜杠混杂。
"""

from __future__ import annotations

import json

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


# ==================== _sanitize_workdir_history：出口统一 + 自动去重 ====================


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

    @pytest.mark.parametrize(
        "history,expected",
        [
            # 斜杠方向不同实质同一路径：仅转方向会变成两条相同 → 必须去重
            (["D:/a", "D:\\a"], ["D:\\a"]),
            (["D:\\a", "D:/a"], ["D:\\a"]),
            (["D:/a/", "D:\\a"], ["D:\\a"]),
            # 尾斜杠差异同构
            (["D:\\a\\", "D:\\a"], ["D:\\a"]),
            # Windows 大小写不敏感：D:\A 与 D:\a 同一目录，保序保留首条样式
            (["D:\\A", "D:\\a"], ["D:\\A"]),
            (["d:/Work", "D:\\work"], ["d:\\Work"]),
            # POSIX 精确比较：大小写不同是不同目录，均保留
            (["/mnt/A", "/mnt/a"], ["/mnt/A", "/mnt/a"]),
            # POSIX 精确重复仍去重
            (["/mnt/a", "/mnt/a"], ["/mnt/a"]),
            # 多条混合：去重保序、无关项不受影响
            (["D:/x", "/mnt/b", "D:\\X", "D:\\x", "/mnt/c"], ["D:\\x", "/mnt/b", "/mnt/c"]),
        ],
    )
    def test_dedup(self, history: list, expected: list):
        assert _sanitize_workdir_history(history) == expected

    def test_dedup_idempotent(self):
        """对已去重列表再执行结果不变（幂等）"""
        once = _sanitize_workdir_history(["D:/a", "D:\\A", "/mnt/b"])
        assert _sanitize_workdir_history(once) == once == ["D:\\a", "/mnt/b"]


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

    @staticmethod
    def _g(paths, platform=None):
        """构造分组结构断言值（#3942 存储形态 {platform, paths}）"""
        return {"paths": paths, **({"platform": platform} if platform else {})}

    def test_new_write_windows_backslash(self):
        """新写入 Windows 路径（远程分支正斜杠入参）→ 存储统一反斜杠"""
        result = _update_workdir_history("D:/work/fcc/")
        assert result == ["D:\\work\\fcc"]
        assert self.store["webui"]["workdir_history_by_nest"] == {
            "local": self._g(["D:\\work\\fcc"], "windows")
        }

    def test_existing_forward_slash_dedup_with_new_backslash(self):
        """存量正斜杠 'D:/a' 与新写入 'D:\\a' 同构去重（不得出现两条）"""
        self.store["webui"] = {"workdir_history": ["D:/a", "D:/b"]}
        result = _update_workdir_history("D:\\a")
        assert result == ["D:\\a", "D:\\b"]

    def test_existing_all_normalized_on_write(self):
        """触发写盘时存量正斜杠 Windows 路径一并规范化"""
        self.store["webui"] = {"workdir_history": ["D:/old", "D:/keep", "E:\\x"]}
        result = _update_workdir_history("D:\\new")
        assert result == ["D:\\new", "D:\\old", "D:\\keep", "E:\\x"]
        assert self.store["webui"]["workdir_history_by_nest"] == {"local": self._g(result, "windows")}

    def test_mru_and_limit(self):
        """MRU 置顶 + 上限截断，跨风格统一后计数"""
        self.store["webui"] = {
            "workdir_history_by_nest": {
                "local": [f"D:\\dir{i}" for i in range(WORKDIR_HISTORY_LIMIT)]
            }
        }
        result = _update_workdir_history("D:\\fresh")
        assert result[0] == "D:\\fresh"
        assert len(result) == WORKDIR_HISTORY_LIMIT
        assert "D:\\dir0" in result and f"D:\\dir{WORKDIR_HISTORY_LIMIT - 1}" not in result

    def test_per_nest_isolation_and_mru(self):
        """#3942：各 nest 历史独立（MRU/上限互不影响）， nest 参数决定归属

        分组平台取自已持久化字段，其次 nest 平台，最后由组内首条路径风格推断——
        未连接的 nest 同样按首条路径风格确定平台并过滤（#3942 根本修复：
        不再因连接不可用而放过污染路径）
        """
        self.store["webui"] = {
            "workdir_history_by_nest": {"local": ["D:\\local"], "epyc": ["/p/epyc"]}
        }
        assert _update_workdir_history("D:\\local2") == ["D:\\local2", "D:\\local"]
        assert _update_workdir_history("/p/epyc2", "epyc") == ["/p/epyc2", "/p/epyc"]
        assert _update_workdir_history("/p/other", "other") == ["/p/other"]
        assert self.store["webui"]["workdir_history_by_nest"] == {
            "local": self._g(["D:\\local2", "D:\\local"], "windows"),
            "epyc": self._g(["/p/epyc2", "/p/epyc"], "posix"),
            "other": self._g(["/p/other"], "posix"),
        }

    def test_legacy_flat_field_migrated_to_local(self):
        """#3942：存量平铺 workdir_history 视为较旧历史并入 local 组，写盘时用空列表覆盖固化

        不能 pop：_save_webui_json 只写 data 覆盖层，基础层 config/webui.json 的平铺
        字段改不了；_deep_merge 对 list 整体覆盖，data 层写 [] 才能让合并结果为空。
        """
        self.store["webui"] = {"workdir_history": ["D:/a", "D:\\b"]}
        result = _update_workdir_history("D:\\c")
        assert result == ["D:\\c", "D:\\a", "D:\\b"]
        assert self.store["webui"]["workdir_history"] == []
        assert self.store["webui"]["workdir_history_by_nest"] == {"local": self._g(result, "windows")}

    def test_platform_filter_survives_disconnected_nest(self):
        """#3942 根本修复：连接不可用时平台过滤仍生效（上一版致命漏洞回归守护）

        平台随分组持久化：首次写入时由 nest 平台或路径自身风格确立并落盘，
        此后过滤依据持久化字段，与运行时连接无关。
        """
        import peng.webui.routes.workdir_config as mod

        orig = mod._get_selected_nest_conn
        try:
            # 阶段1：epyc 已连接(Windows) → 记录 Windows 路径，平台持久化
            mod._get_selected_nest_conn = lambda n: (
                type("C", (), {"name": "epyc", "info": {"platform": "Windows"}})() if n == "epyc" else None
            )
            self.store["webui"] = {}
            assert _update_workdir_history("D:\\work\\fcc", "epyc") == ["D:\\work\\fcc"]
            grp = self.store["webui"]["workdir_history_by_nest"]["epyc"]
            assert grp == {"platform": "windows", "paths": ["D:\\work\\fcc"]}, grp

            # 阶段2：连接断开 → 仍拒绝 Linux 路径（上一版此处放过 = 风主报告的 bug）
            mod._get_selected_nest_conn = lambda n: None
            assert _update_workdir_history("/mnt/p/leak", "epyc") == ["D:\\work\\fcc"]
            assert "/mnt/p/leak" not in json.dumps(self.store)

            # 阶段3：全新 nest 无连接无历史 → 由路径自身风格确立平台
            self.store["webui"] = {}
            assert _update_workdir_history("/home/feng/proj", "fresh") == ["/home/feng/proj"]
            assert self.store["webui"]["workdir_history_by_nest"]["fresh"] == {
                "platform": "posix",
                "paths": ["/home/feng/proj"],
            }
            # 同组再写异平台路径 → 拒绝
            assert _update_workdir_history("D:\\win", "fresh") == ["/home/feng/proj"]
        finally:
            mod._get_selected_nest_conn = orig

    def test_group_platform_uses_majority_not_first(self):
        """#3942：分组平台按多数路径风格推断，不被首位污染带偏

        存量旧纯列表可能污染路径恰在首位（{epyc: ["/mnt/..", "D:/..", "D:/.."]}），
        若按首条推断会误判整组为 posix，滤掉正确的 Windows 路径、保留污染。
        """
        import peng.webui.routes.workdir_config as mod

        orig = mod._get_selected_nest_conn
        try:
            mod._get_selected_nest_conn = lambda n: None  # 连接不可用，走路径风格推断
            # 污染在首位，但 Windows 占多数(2:1) → 判为 windows，保留 Windows 滤除 POSIX
            polluted = ["/mnt/leak", "D:\\a", "D:\\b"]
            assert mod._group_platform(polluted, "epyc") == "windows"
            got = mod._get_workdir_history_by_nest({"workdir_history_by_nest": {"epyc": polluted}})
            assert got == {"epyc": ["D:\\a", "D:\\b"]}, got
            # 反向：Windows 污染在首位，POSIX 占多数 → 判为 posix
            polluted2 = ["D:\\leak", "/mnt/a", "/mnt/b"]
            assert mod._group_platform(polluted2, "ub") == "posix"
            # 平票(1:1) → 回退首条
            tie = ["/mnt/x", "D:\\y"]
            assert mod._group_platform(tie, "z") == "posix"
        finally:
            mod._get_selected_nest_conn = orig

    def test_persisted_platform_filters_polluted_storage(self):
        """#3942：读出口按已持久化的分组平台滤除污染（不依赖连接）"""
        import peng.webui.routes.workdir_config as mod

        cfg = {
            "workdir_history_by_nest": {
                # 新结构：显式 platform
                "a": {"platform": "posix", "paths": ["/mnt/x", "D:\\y", "/mnt/z"]},
                # 旧纯列表结构：由组内首条路径风格推断
                "b": ["/mnt/a", "D:\\b", "/mnt/c"],
            }
        }
        got = mod._get_workdir_history_by_nest(cfg)
        assert got == {"a": ["/mnt/x", "/mnt/z"], "b": ["/mnt/a", "/mnt/c"]}, got

    def test_cross_platform_paths_rejected_and_filtered(self):
        """#3942：历史只收本 nest 平台的路径——异平台路径拒绝记录、读出口滤除存量污染"""
        import peng.webui.routes.workdir_config as mod

        # 本地平台（测试运行环境的 os.name），构造平台无关的本/异平台路径
        local_platform = mod._nest_platform("local")
        native = "D:\\native" if local_platform == "windows" else "/mnt/native"
        foreign = "/mnt/foreign" if local_platform == "windows" else "D:\\foreign"

        # 拒绝记录异平台路径（未触发写盘）
        self.store["webui"] = {}
        assert _update_workdir_history(foreign) == []
        assert self.store["webui"] == {}

        # 正常记录本平台路径
        self.store["webui"] = {}
        assert _update_workdir_history(native) == [native.replace("/", "\\")]

        # 读出口滤除已污染的异平台存量
        cfg = {"workdir_history_by_nest": {"local": [foreign, native]}}
        got = mod._get_workdir_history_by_nest(cfg)
        assert got == {"local": [native.replace("/", "\\")]}, got

    def test_nest_platform_resolution(self):
        """#3942：nest 平台解析——本地按 os.name，远程按连接注册 platform，未知返回 None"""
        import peng.webui.routes.workdir_config as mod

        expected_local = "windows" if mod.os.name == "nt" else "posix"
        assert mod._nest_platform(None) == expected_local
        assert mod._nest_platform("local") == expected_local

        class _Conn:
            def __init__(self, platform):
                self.name, self.info = "x", {"platform": platform}

        orig = mod._get_selected_nest_conn
        try:
            mod._get_selected_nest_conn = lambda n: {"w": _Conn("Windows"), "l": _Conn("Linux")}.get(n)
            assert mod._nest_platform("w") == "windows"
            assert mod._nest_platform("l") == "posix"
            assert mod._nest_platform("nope") is None  # 未连接/未知：不过滤
        finally:
            mod._get_selected_nest_conn = orig

    def test_path_platform_detection(self):
        """#3942：路径自身平台识别——盘符/UNC→windows，单/→posix，相对/空→None"""
        import peng.webui.routes.workdir_config as mod

        assert mod._path_platform("D:\\a") == "windows"
        assert mod._path_platform("D:/a") == "windows"
        assert mod._path_platform("\\\\srv\\share") == "windows"
        assert mod._path_platform("//srv/share") == "windows"
        assert mod._path_platform("/mnt/p") == "posix"
        assert mod._path_platform("~/x") is None
        assert mod._path_platform("relative") is None
        assert mod._path_platform("") is None

    def test_legacy_migration_persisted_even_when_idempotent(self):
        """#3942：目标已在首位（幂等）但平铺字段未固化时仍须写盘，否则迁移永不落盘"""
        self.store["webui"] = {"workdir_history": ["D:\\a", "D:\\b"]}
        result = _update_workdir_history("D:\\a")
        assert result == ["D:\\a", "D:\\b"]
        assert self.store["webui"]["workdir_history"] == []  # 空列表覆盖固化
        assert self.store["webui"]["workdir_history_by_nest"] == {
            "local": self._g(["D:\\a", "D:\\b"], "windows")
        }

    def test_legacy_read_does_not_mutate_config(self):
        """#3942：读出口纯读无副作用——平铺字段与分组合并且顺序稳定（分组在前、平铺在后）"""
        import peng.webui.routes.workdir_config as mod

        cfg = {"workdir_history": ["D:/old"], "workdir_history_by_nest": {"local": ["D:\\new"], "epyc": ["/p"]}}
        got = mod._get_workdir_history_by_nest(cfg)
        assert got == {"local": ["D:\\new", "D:\\old"], "epyc": ["/p"]}
        # 原字典未被修改（无写盘副作用，读出口幂等）
        assert cfg == {"workdir_history": ["D:/old"], "workdir_history_by_nest": {"local": ["D:\\new"], "epyc": ["/p"]}}

    def test_idempotent_skip_write(self):
        """目标已在最前且未超限（迁移已完成，无平铺字段）：跳过写盘（store 不变）"""
        self.store["webui"] = {"workdir_history_by_nest": {"local": ["D:\\same", "D:\\x"]}}
        before = dict(self.store)
        result = _update_workdir_history("D:/same")
        assert result == ["D:\\same", "D:\\x"]
        assert self.store == before

    def test_duplicate_existing_dedup_without_new_write(self):
        """存量含重复项（斜杠方向不同）+ 幂等命中：返回去重结果，磁盘重复下次写盘清理"""
        self.store["webui"] = {"workdir_history": ["D:/same", "D:\\same", "D:\\x"]}
        result = _update_workdir_history("D:/same")
        # 幂等跳过写盘（existing[0] 同构命中且未超限），但返回值已去重 → 前端立即干净
        assert result == ["D:\\same", "D:\\x"]

    def test_case_insensitive_windows_dedup_on_write(self):
        """Windows 大小写不同（D:\\Work vs d:\\work）：同构合并不重复"""
        self.store["webui"] = {"workdir_history": ["D:\\Work", "D:\\b"]}
        result = _update_workdir_history("d:\\work")
        assert result == ["D:\\Work", "D:\\b"]

    def test_case_variant_new_write_moves_to_front(self):
        """大小写变体非首条时：新写入置顶并同构移除旧变体（不重复）"""
        self.store["webui"] = {"workdir_history": ["D:\\b", "D:\\Work"]}
        result = _update_workdir_history("d:\\work")
        assert result == ["d:\\work", "D:\\b"]

    def test_foreign_platform_path_rejected(self):
        """#3942：异平台路径不记录（local 组只收本机平台路径），目标验证替代原 posix_untouched"""
        self.store["webui"] = {}
        import peng.webui.routes.workdir_config as mod

        foreign = "/mnt/p/feng/" if mod._nest_platform("local") == "windows" else "D:\\foreign"
        result = _update_workdir_history(foreign)
        assert result == []
        assert self.store["webui"] == {}  # 拒绝记录，未触发写盘
