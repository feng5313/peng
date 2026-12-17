"""代理功能回归测试（事务#3493）

需求（消息#17009，风主）：
- config/peng.json 里定义多个命名代理 proxies，支持 http/https/socks5
- 每个 provider 配置里可选配置代理名称（如 proxy = "v2ray"），自动适应代理类型
- 默认配置本地 v2ray 代理 socks5://localhost:10808，支持 data/peng.json 覆盖

覆盖点：
1. ProxyConfig 校验：scheme 自动适配（http/https/socks5/socks5h）、裸host:port
   自动补 http://、非法 scheme 拒绝、字符串简写、内嵌认证URL
2. LLMConfig 默认 v2ray 代理
3. provider.proxy 引用解析：命名引用/直接URL/禁用代理/空引用
4. 未知代理名 fail-fast（ValueError，绝不静默直连）
5. get_provider 各返回路径均带 proxy/proxy_name 字段
6. clone 继承：子provider继承父的proxy引用
7. config+data 覆盖合并（deep merge）：URL覆盖、新增代理、provider级覆盖
8. httpx 客户端socks5代理构造（socksio依赖存在时）
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from peng.config.loader import (  # noqa: E402
    LLMConfig,
    PengConfig,
    ProviderConfig,
    ProxyConfig,
    _load_config_with_overlay,
    normalize_proxy_url,
)


# ==================== ProxyConfig 校验 ====================


class TestProxyConfig:
    def test_socks5_url(self):
        pc = ProxyConfig(url="socks5://localhost:10808")
        assert pc.effective_url() == "socks5://localhost:10808"
        assert pc.enable is True

    def test_all_supported_schemes(self):
        for scheme in ("http", "https", "socks5", "socks5h"):
            url = f"{scheme}://proxy.example.com:1080"
            assert normalize_proxy_url(url) == url

    def test_bare_host_defaults_to_http(self):
        """裸 host:port 写法自动补 http://（自动适应代理类型）"""
        assert normalize_proxy_url("127.0.0.1:7890") == "http://127.0.0.1:7890"
        assert normalize_proxy_url("localhost:10808") == "http://localhost:10808"

    def test_embedded_auth_url(self):
        url = "socks5://user:pass@localhost:10808"
        assert normalize_proxy_url(url) == url

    def test_invalid_scheme_rejected(self):
        with pytest.raises(ValueError, match="scheme不支持"):
            ProxyConfig(url="ftp://proxy.example.com:21")
        with pytest.raises(ValueError, match="scheme不支持"):
            normalize_proxy_url("ws://1.2.3.4:80")

    def test_empty_url_means_direct(self):
        assert normalize_proxy_url("") == ""
        assert normalize_proxy_url("   ") == ""
        assert ProxyConfig().effective_url() == ""

    def test_string_shorthand_coercion(self):
        """JSON 字符串简写："v2ray": "socks5://..." → {"url": ...}"""
        pc = ProxyConfig.model_validate("http://10.0.0.1:8080")
        assert pc.url == "http://10.0.0.1:8080"
        assert pc.enable is True

    def test_disable_flag(self):
        pc = ProxyConfig(url="socks5://localhost:10808", enable=False)
        assert pc.enable is False


# ==================== LLMConfig 默认值与代理解析 ====================


def _prov(proxy=None, priority=50, enable=True) -> ProviderConfig:
    return ProviderConfig(
        api_key="k", base_url="https://api.example.com", model="m",
        proxy=proxy, priority=priority, enable=enable,
    )


class TestLLMConfigProxies:
    def test_default_v2ray_proxy(self):
        """默认配置本地 v2ray socks5 代理（socks5://localhost:10808）"""
        cfg = LLMConfig()
        assert "v2ray" in cfg.proxies
        assert cfg.proxies["v2ray"].url == "socks5://localhost:10808"
        assert cfg.proxies["v2ray"].enable is True

    def test_proxies_coerced_from_dict(self):
        cfg = LLMConfig(
            proxies={
                "v2ray": {"url": "socks5://localhost:10808"},
                "office": "http://proxy.corp:8080",  # 字符串简写
            }
        )
        assert cfg.proxies["v2ray"].url == "socks5://localhost:10808"
        assert cfg.proxies["office"].url == "http://proxy.corp:8080"

    def test_resolve_named_reference(self):
        cfg = LLMConfig(
            proxies={"v2ray": {"url": "socks5://localhost:10808"}},
            providers={"p1": _prov(proxy="v2ray")},
        )
        url, name = cfg.resolve_provider_proxy(cfg.providers["p1"])
        assert url == "socks5://localhost:10808"
        assert name == "v2ray"

    def test_resolve_direct_url(self):
        """provider.proxy 直接填URL（含"://"），类型由scheme自动适配"""
        cfg = LLMConfig(providers={"p1": _prov(proxy="socks5h://127.0.0.1:1080")})
        url, name = cfg.resolve_provider_proxy(cfg.providers["p1"])
        assert url == "socks5h://127.0.0.1:1080"
        assert name == "socks5h://127.0.0.1:1080"

    def test_resolve_bare_host_becomes_http(self):
        cfg = LLMConfig(providers={"p1": _prov(proxy="127.0.0.1:7890")})
        url, name = cfg.resolve_provider_proxy(cfg.providers["p1"])
        assert url == "http://127.0.0.1:7890"

    def test_resolve_disabled_proxy_direct(self):
        """引用的代理 enable=false → 直连（返回空URL）"""
        cfg = LLMConfig(
            proxies={"v2ray": {"url": "socks5://localhost:10808", "enable": False}},
            providers={"p1": _prov(proxy="v2ray")},
        )
        url, name = cfg.resolve_provider_proxy(cfg.providers["p1"])
        assert url == ""
        assert name == "v2ray"

    def test_resolve_no_proxy(self):
        cfg = LLMConfig(providers={"p1": _prov()})
        assert cfg.resolve_provider_proxy(cfg.providers["p1"]) == ("", "")

    def test_unknown_proxy_name_fail_fast(self):
        """未知代理名 → ValueError（fail-fast，绝不静默降级直连）"""
        with pytest.raises(ValueError, match="未在 llm.proxies 中定义"):
            LLMConfig(providers={"p1": _prov(proxy="nonexistent")})

    def test_direct_url_bad_scheme_fail_fast(self):
        with pytest.raises(ValueError, match="scheme不支持"):
            LLMConfig(providers={"p1": _prov(proxy="ftp://1.2.3.4:21")})

    def test_clone_inherits_proxy(self):
        """clone 继承：子provider未显式设置proxy时继承父配置

        注意：clone解析发生在 _parse_llm_config（from_dict路径），
        必须经 PengConfig.from_dict 构造才会展开继承关系。
        """
        data = {
            "llm": {
                "current_provider": "child",
                "proxies": {"v2ray": "socks5://localhost:10808"},
                "providers": {
                    "parent": {
                        "api_key": "k", "base_url": "https://a.example.com",
                        "model": "m", "proxy": "v2ray", "enable": True,
                    },
                    "child": {"clone": "parent", "model": "m2"},
                },
            }
        }
        cfg = PengConfig.from_dict(data).llm
        assert cfg.providers["child"].model == "m2"
        url, name = cfg.resolve_provider_proxy(cfg.providers["child"])
        assert url == "socks5://localhost:10808"
        assert name == "v2ray"

    def test_clone_override_proxy(self):
        """clone 子provider显式设置proxy覆盖父配置"""
        data = {
            "llm": {
                "current_provider": "child",
                "proxies": {
                    "v2ray": "socks5://localhost:10808",
                    "office": "http://10.0.0.1:8080",
                },
                "providers": {
                    "parent": {
                        "api_key": "k", "base_url": "https://a.example.com",
                        "model": "m", "proxy": "v2ray", "enable": True,
                    },
                    "child": {"clone": "parent", "proxy": "office"},
                },
            }
        }
        cfg = PengConfig.from_dict(data).llm
        url, name = cfg.resolve_provider_proxy(cfg.providers["child"])
        assert url == "http://10.0.0.1:8080"
        assert name == "office"


# ==================== get_provider 返回 proxy 字段 ====================


class TestGetProviderProxyFields:
    def _cfg_with_proxy(self, **kw) -> LLMConfig:
        cfg = LLMConfig(
            proxies={"v2ray": {"url": "socks5://localhost:10808"}},
            providers={
                "proxied": _prov(proxy="v2ray", priority=90),
                "plain": _prov(priority=50),
            },
            **kw,
        )
        return cfg

    def test_current_provider_path(self):
        """粘性路径（显式current参数）：proxy字段正确返回"""
        cfg = self._cfg_with_proxy()
        pd = cfg.get_provider(current="proxied")
        assert pd["provider"] == "proxied"
        assert pd["proxy"] == "socks5://localhost:10808"
        assert pd["proxy_name"] == "v2ray"

    def test_no_fallback_path(self):
        cfg = self._cfg_with_proxy(current_provider="proxied", enable_fallback=False)
        pd = cfg.get_provider()
        assert pd["provider"] == "proxied"
        assert pd["proxy"] == "socks5://localhost:10808"
        assert pd["proxy_name"] == "v2ray"

    def test_locked_path(self):
        cfg = self._cfg_with_proxy()
        pd = cfg.get_provider(current="proxied", favorites=["proxied"], locked=True)
        assert pd is not None
        assert pd["provider"] == "proxied"
        assert pd["proxy"] == "socks5://localhost:10808"
        assert pd["proxy_name"] == "v2ray"

    def test_plain_provider_no_proxy(self):
        """未配置代理的provider：proxy/proxy_name为空串（直连）"""
        cfg = self._cfg_with_proxy()
        pd = cfg.get_provider(current="plain")
        assert pd["provider"] == "plain"
        assert pd["proxy"] == ""
        assert pd["proxy_name"] == ""


# ==================== config + data 覆盖合并 ====================


class TestDataOverlay:
    def _write(self, path, data):
        import json

        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_overlay_overrides_and_merges_proxies(self, tmp_path):
        """data/peng.json 覆盖：URL覆盖+新增代理+provider级proxy引用（deep merge）"""
        base = {
            "llm": {
                "current_provider": "p1",
                "proxies": {
                    "v2ray": {"url": "socks5://localhost:10808", "enable": True}
                },
                "providers": {
                    "p1": {
                        "api_key": "k", "base_url": "https://a.example.com",
                        "model": "m", "enable": True,
                    }
                },
            }
        }
        overlay = {
            "llm": {
                "proxies": {
                    # 覆盖默认v2ray端口
                    "v2ray": {"url": "socks5://localhost:10809"},
                    # 新增HTTP代理（字符串简写）
                    "office": "http://proxy.corp:8080",
                },
                "providers": {"p1": {"proxy": "office"}},
            }
        }
        cfg_file = tmp_path / "config.json"
        data_file = tmp_path / "data.json"
        self._write(cfg_file, base)
        self._write(data_file, overlay)

        merged = _load_config_with_overlay(cfg_file, data_file)
        cfg = PengConfig.from_dict(merged).llm

        # 覆盖后的v2ray + 新增office
        assert cfg.proxies["v2ray"].url == "socks5://localhost:10809"
        assert cfg.proxies["v2ray"].enable is True
        assert cfg.proxies["office"].url == "http://proxy.corp:8080"
        # provider引用data覆盖里指定的office代理
        url, name = cfg.resolve_provider_proxy(cfg.providers["p1"])
        assert url == "http://proxy.corp:8080"
        assert name == "office"
        # get_provider完整链路
        pd = cfg.get_provider()
        assert pd["proxy"] == "http://proxy.corp:8080"

    def test_overlay_disable_proxy(self, tmp_path):
        """data覆盖禁用代理：enable=false → provider直连"""
        base = {
            "llm": {
                "current_provider": "p1",
                "proxies": {"v2ray": {"url": "socks5://localhost:10808"}},
                "providers": {
                    "p1": {
                        "api_key": "k", "base_url": "https://a.example.com",
                        "model": "m", "proxy": "v2ray", "enable": True,
                    }
                },
            }
        }
        overlay = {"llm": {"proxies": {"v2ray": {"enable": False}}}}
        cfg_file = tmp_path / "config.json"
        data_file = tmp_path / "data.json"
        self._write(cfg_file, base)
        self._write(data_file, overlay)

        cfg = PengConfig.from_dict(_load_config_with_overlay(cfg_file, data_file)).llm
        pd = cfg.get_provider()
        assert pd["proxy"] == ""  # 禁用后直连
        assert pd["proxy_name"] == "v2ray"

    def test_no_overlay_keeps_base(self, tmp_path):
        """data覆盖文件不存在：使用基础配置的代理"""
        base = {
            "llm": {
                "current_provider": "p1",
                "proxies": {"v2ray": "socks5://localhost:10808"},
                "providers": {
                    "p1": {
                        "api_key": "k", "base_url": "https://a.example.com",
                        "model": "m", "proxy": "v2ray", "enable": True,
                    }
                },
            }
        }
        cfg_file = tmp_path / "config.json"
        self._write(cfg_file, cfg_file and base)

        cfg = PengConfig.from_dict(_load_config_with_overlay(cfg_file, tmp_path / "nope.json")).llm
        pd = cfg.get_provider()
        assert pd["proxy"] == "socks5://localhost:10808"


# ==================== httpx 客户端代理适配 ====================


class TestHttpxProxyIntegration:
    """验证httpx按scheme自动适应代理类型（需socksio依赖）"""

    def test_socks5_client_construction(self):
        import httpx

        client = httpx.Client(proxy="socks5://localhost:10808", trust_env=False)
        try:
            # httpx把代理挂载为HTTPTransport，其_pool为httpcore.SOCKSProxy
            pools = [getattr(t, "_pool", None) for t in client._mounts.values()]
            socks = [p for p in pools if p is not None and "SOCKS" in type(p).__name__]
            assert socks, (
                f"socks代理未挂载: {[type(p).__name__ if p else None for p in pools]}"
            )
            assert b"socks5" == socks[0]._proxy_url.scheme
        finally:
            client.close()

    def test_socks5h_client_construction(self):
        import httpx

        client = httpx.Client(proxy="socks5h://localhost:10808", trust_env=False)
        client.close()

    def test_http_proxy_client_construction(self):
        import httpx

        client = httpx.Client(proxy="http://127.0.0.1:7890", trust_env=False)
        client.close()

    def test_none_proxy_no_mount(self):
        import httpx

        client = httpx.Client(proxy=None, trust_env=False)
        try:
            pools = [getattr(t, "_pool", None) for t in client._mounts.values()]
            for p in pools:
                if p is None:
                    continue
                assert "SOCKS" not in type(p).__name__, "无代理时不应挂载socks代理"
        finally:
            client.close()

    def test_provider_proxy_to_client(self):
        """provider_data['proxy']（get_provider产物）可直接喂给httpx.Client"""
        import httpx

        cfg = LLMConfig(
            proxies={"v2ray": {"url": "socks5://localhost:10808"}},
            providers={"p1": _prov(proxy="v2ray")},
        )
        pd = cfg.get_provider(current="p1")
        client = httpx.Client(proxy=pd["proxy"] or None, trust_env=False)
        client.close()
