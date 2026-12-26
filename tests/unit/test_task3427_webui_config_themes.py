"""事务#3427：/api/config 主题配置完整性防回归测试

根因：事务#3420（提交23aded4）误删模块级常量 WORKDIR_HISTORY_LIMIT 的定义，
但 workdir_config.py 内仍有4处引用（_update_workdir_history 出口截断、
get_config 的 workdir_history 截断等）。模块 import 阶段不触发 NameError，
首次调用 get_config() 即抛错进入 except 兜底分支，/api/config 返回
"themes": {} 空主题：
- 前端 applyMonacoTheme 因 themeConfig 缺失提前 return，peng-dark 主题
  从未被 monaco.editor.defineTheme 定义；
- Monaco 编辑器以未注册主题名创建，回落默认 vs 白色主题——编辑器
  永远白色不受主题控制；
- 同时 CSS 变量覆盖、主题图标、字体、workdir_history 等全部退化为兜底值。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from peng.webui.routes.workdir_config import WORKDIR_HISTORY_LIMIT


class TestWorkdirHistoryLimitConstant:
    def test_constant_defined_with_3942_value(self):
        """常量必须存在且保持#3942语义（每个nest独立 MRU上限20条）。

        模块级引用多处（_update_workdir_history/by_nest读取/get_config），
        删除定义即 NameError，此断言+import 即可拦截误删。
        """
        assert WORKDIR_HISTORY_LIMIT == 20


class TestApiConfigThemesIntegrity:
    """get_config() 不得因任何 NameError 进入 except 兜底（themes 空）。"""

    @pytest.fixture(scope="class")
    def client(self) -> TestClient:
        from peng.webui.server import app

        return TestClient(app)

    def test_api_config_returns_nonempty_themes(self, client: TestClient):
        resp = client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        themes = data.get("themes")
        # 误删常量时此处为 {}（兜底分支），正常必须含 dark/light 完整主题
        assert isinstance(themes, dict)
        assert "dark" in themes, f"themes 缺少 dark（走了except兜底？）: {themes}"
        assert "light" in themes, f"themes 缺少 light（走了except兜底？）: {themes}"

    def test_dark_theme_ui_colors_present(self, client: TestClient):
        """Monaco 编辑器主题（peng-dark）依赖 dark.ui 颜色字段。"""
        data = client.get("/api/config").json()
        dark_ui = data["themes"]["dark"].get("ui", {})
        # applyMonacoTheme 直接读取的字段（tasks.js:216-239）
        for field in ("bg_primary", "text_primary"):
            value = dark_ui.get(field)
            assert isinstance(value, str) and value.startswith("#") and len(value) == 7, (
                f"dark.ui.{field} 非法（Monaco主题将无法定义）: {value!r}"
            )

    def test_api_config_real_values_not_fallback(self, client: TestClient):
        """兜底分支特征值检测：workdir 必须是绝对路径而非 os.getcwd() 兜底歧义值。

        except 兜底返回的 dict 缺少 font/agent_name 等 20+ 字段，
        用字段完整性锁定真实路径而非兜底。
        """
        data = client.get("/api/config").json()
        for key in ("font", "agent_name", "platform", "workdir"):
            assert key in data, f"/api/config 缺少 {key}（走了except兜底分支）"
        assert data["workdir"].startswith(("/", "D:", "C:", "E:")) or "\\" in data["workdir"]
