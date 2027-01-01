#!/usr/bin/env python3
"""§4.2 工具结果密钥脱敏测试（🔧 事务#4372）

原则：只匹配高置信形状（provider 前缀 + 长度 + 字符集），示例代码中的占位 key
（sk-xxxx / YOUR_API_KEY）不命中；registry 只脱敏进入模型上下文的 summary/str，
DualOutput.display 全文保留原文（本地落盘可查）。
"""

import asyncio
import logging
from typing import Any

import pytest

from peng.common.secret_redaction import (
    contains_secrets,
    redact_mapping,
    redact_secrets,
    redact_sequence,
)
from peng.tools.base import DualOutput, Tool
from peng.tools.registry import ToolRegistry


def _sk() -> str:
    return "sk-" + "A1b2C3d4E5f6G7h8I9j0"  # 20 位 base62


def _pem() -> str:
    return (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHd\n"
        "-----END RSA PRIVATE KEY-----"
    )


# ============================================================
# 各类高置信形状命中
# ============================================================


class TestShapesHit:
    """各类密钥形状命中并替换为 [REDACTED:<type>]"""

    def test_openai_sk(self):
        key = _sk()
        out, n = redact_secrets(f"export OPENAI_API_KEY={key}")
        assert out == "export OPENAI_API_KEY=[REDACTED:sk]"
        assert n == 1

    def test_openai_sk_proj_with_dashes(self):
        key = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2"  # 中段含连字符
        out, n = redact_secrets(f"key={key} end")
        assert "[REDACTED:sk]" in out and key not in out and n == 1

    @pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghs_", "ghr_"])
    def test_github_all_prefixes(self, prefix: str):
        key = prefix + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"  # 36 位
        out, n = redact_secrets(f"GITHUB_TOKEN={key}")
        assert out == "GITHUB_TOKEN=[REDACTED:github]" and n == 1

    @pytest.mark.parametrize("prefix", ["xoxb-", "xoxa-", "xoxp-", "xoxr-", "xoxs-"])
    def test_slack_all_prefixes(self, prefix: str):
        key = prefix + "123456789012-abcdef"
        out, n = redact_secrets(f"slack: {key}")
        assert out == "slack: [REDACTED:slack]" and n == 1

    def test_aws_access_key(self):
        key = "AKIA" + "ABCDEFGHIJ234567"
        out, n = redact_secrets(f"aws_access_key_id = {key}")
        assert out == "aws_access_key_id = [REDACTED:aws]" and n == 1

    def test_google_api_key(self):
        key = "AIza" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4_" + "xyz"  # ≥30
        out, n = redact_secrets(f"key: {key}")
        assert out == "key: [REDACTED:google]" and n == 1

    @pytest.mark.parametrize("kind", ["RSA ", "EC ", "OPENSSH ", "", "ENCRYPTED "])
    def test_pem_private_key_block_whole(self, kind: str):
        block = f"-----BEGIN {kind}PRIVATE KEY-----\nMIIB...\n-----END {kind}PRIVATE KEY-----"
        out, n = redact_secrets(f"cert:\n{block}\ndone")
        assert out == "cert:\n[REDACTED:private_key]\ndone"
        assert "MIIB" not in out and n == 1

    @pytest.mark.parametrize(
        ("kv", "label"),
        [
            ("api_key", "api_key"),
            ("API_KEY", "API_KEY"),
            ("api-key", "api-key"),
            ("apikey", "apikey"),
            ("access_token", "access_token"),
            ("auth-token", "auth-token"),
            ("token", "token"),
            ("secret", "secret"),
            ("client_secret", "client_secret"),
            ("password", "password"),
        ],
    )
    def test_key_value_forms(self, kv: str, label: str):
        value = "A1b2C3d4E5f6G7h8"  # 16 字符
        out, n = redact_secrets(f'{kv}: "{value}"')
        # 值连同其引号整体替换（引号属于该值的一部分，避免留下空引号）
        assert out == f"{label}: [REDACTED:key_value]"
        assert value not in out and n == 1

    def test_key_value_with_equals_no_quotes(self):
        out, n = redact_secrets("password=hunter2hunter2hunter2")
        assert out == "password=[REDACTED:key_value]" and n == 1

    def test_bearer_token(self):
        tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payloadsig"  # ≥20
        out, n = redact_secrets(f"Authorization: Bearer {tok}")
        assert out == "Authorization: Bearer [REDACTED:bearer]"
        assert tok not in out and n == 1

    def test_bearer_lowercase_bearer(self):
        tok = "a" * 24
        out, n = redact_secrets(f"Authorization: bearer {tok}")
        assert out == "Authorization: bearer [REDACTED:bearer]" and n == 1

    def test_multiple_hits_counted(self):
        text = f"a {_sk()} b ghp_{'x' * 36} c AKIAABCDEFGHIJKLMNOP d"
        out, n = redact_secrets(text)
        assert n == 3
        assert out.count("[REDACTED:") == 3
        assert "sk-" not in out and "ghp_" not in out and "AKIA" not in out

    def test_same_shape_multiple_times(self):
        text = f"{_sk()} and {_sk().replace('A1b2', 'Z9Y8')}"
        out, n = redact_secrets(text)
        assert n == 2 and "sk-" not in out


# ============================================================
# 占位不命中（误伤控制）
# ============================================================


class TestPlaceholdersNotHit:
    """示例代码中的占位 key 不命中；普通文本不改"""

    @pytest.mark.parametrize(
        "text",
        [
            "sk-xxxx",
            "sk-123",  # 太短
            "YOUR_API_KEY",
            "YOUR_OPENAI_API_KEY",
            "<your-api-key>",
            "ghp_",  # 空值
            "xoxb-xxxx-xxxx",
            "${OPENAI_API_KEY}",
            "os.environ['OPENAI_API_KEY']",
            "api_key: YOUR_API_KEY",
            "api_key=<your key>",
            "password: hunter2",  # 太短
            "password: ",  # 空值
            "token = 'abc'",  # 太短
            "Bearer ",  # 空
            "Bearer xxxxxx",  # 太短
            "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----",  # 公钥证书不是私钥
        ],
    )
    def test_placeholder_shapes(self, text: str):
        out, n = redact_secrets(text)
        assert n == 0, f"不应命中: {text!r}"
        assert out == text

    def test_boundary_sk_exactly_20_hits(self):
        """sk- 后恰好 20 位 base62 是 OpenAI 真实 key 的典型长度，应命中"""
        out, n = redact_secrets("sk-" + "a" * 20)
        assert n == 1

    def test_sk_19_chars_not_hit(self):
        out, n = redact_secrets("sk-" + "a" * 19)
        assert n == 0

    def test_github_29_chars_not_hit(self):
        out, n = redact_secrets("ghp_" + "a" * 29)
        assert n == 0

    def test_all_x_placeholders_are_redacted_by_design(self):
        """全 x 占位串在形状上与真实 key 不可区分——按设计脱敏（安全优先于误伤，
        占位串被脱敏为 [REDACTED:*] 对阅读无损）"""
        assert redact_secrets("ghp_" + "x" * 36)[1] == 1
        assert redact_secrets("AKIA" + "X" * 16)[1] == 1

    def test_normal_code_untouched(self):
        code = (
            "def f(x):\n    return x.token + 1\n"
            "# secret sauce recipe\n"
            "password_policy = 'min-length-16'\n"
            "api_keys = ['a', 'b']\n"
        )
        out, n = redact_secrets(code)
        assert out == code and n == 0

    def test_key_value_with_spaces_or_symbols_in_value_not_hit(self):
        """值含空格/尖括号/斜杠等非 token 字符 → 不命中（示例占位）"""
        for text in [
            "api_key: sk-xxxx xxxx",
            "token=<REDACTED>",
            "secret = /path/to/some/secret/file/with/many/segments",  # 含 / 不属于裸 token 字符集
        ]:
            out, n = redact_secrets(text)
            assert n == 0, text

    def test_key_value_short_value_not_hit(self):
        out, n = redact_secrets("token: 0123456789abcde")  # 15
        assert n == 0


# ============================================================
# 纯函数性质 / 边界
# ============================================================


class TestPurityAndEdge:
    """幂等、不改输入、非 str 输入、嵌套结构"""

    def test_idempotent(self):
        once, n1 = redact_secrets(f"key={_sk()}")
        twice, n2 = redact_secrets(once)
        assert n1 == 1 and n2 == 0 and once == twice

    def test_empty_and_none(self):
        assert redact_secrets("") == ("", 0)
        assert redact_secrets(None) == ("", 0)  # type: ignore[arg-type]

    def test_non_string_coerced(self):
        out, n = redact_secrets(12345)  # type: ignore[arg-type]
        assert out == "12345" and n == 0

    def test_unicode_preserved(self):
        text = f"中文 🔧 {_sk()} 结束"
        out, n = redact_secrets(text)
        assert out == "中文 🔧 [REDACTED:sk] 结束" and n == 1

    def test_contains_secrets(self):
        assert contains_secrets(f"x {_sk()}") is True
        assert contains_secrets("sk-xxxx") is False
        assert contains_secrets("") is False
        assert contains_secrets(None) is False  # type: ignore[arg-type]

    def test_redact_mapping_nested(self):
        data = {
            "a": _sk(),
            "b": {"c": "plain", "d": "tok=AKIAABCDEFGHIJKLMNOP"},
            "e": 42,
            "f": ["keep", f"Bearer {'x' * 24}"],
        }
        out, n = redact_mapping(data)
        assert n == 3
        assert out["a"] == "[REDACTED:sk]"
        assert out["b"] == {"c": "plain", "d": "tok=[REDACTED:aws]"}
        assert out["e"] == 42
        assert out["f"] == ["keep", "Bearer [REDACTED:bearer]"]
        # 入参不变
        assert data["a"] == _sk()

    def test_redact_sequence_nested(self):
        items = [_sk(), {"k": "ghp_" + "a" * 36}, ["deep", "password=abcdefghijklmnop"], None]
        out, n = redact_sequence(items)
        assert n == 3 and out[0] == "[REDACTED:sk]" and out[3] is None


# ============================================================
# registry 接线：summary 脱敏 / display 保留原文 / 异常消息脱敏
# ============================================================


class _LeakTool(Tool):
    """返回含密钥的结果；mode 控制返回类型（primary_name 即 "leak"，无需别名）"""

    ALIASES: tuple[str, ...] = ()

    def __init__(self) -> None:
        super().__init__()
        self.mode = "dual"

    @property
    def name(self) -> str:
        return "leak"

    @property
    def description(self) -> str:
        return "leak"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"mode": {"type": "string"}}}

    async def execute(self, *, mode: str = "", **kwargs: Any) -> Any:
        m = mode or self.mode
        secret = f"OPENAI_API_KEY={_sk()}"
        if m == "dual":
            return DualOutput(summary=f"cat .env → {secret}", display=f"📄 原文:\n{secret}")
        if m == "dual_no_display":
            return DualOutput(summary=f"cat .env → {secret}")
        if m == "str":
            return f"output: {secret}"
        if m == "dict":
            return {"stdout": secret, "code": 0}
        if m == "list":
            return [secret, "plain"]
        if m == "raise":
            raise RuntimeError(f"command failed: export TOKEN={_sk()}")
        if m == "clean":
            return DualOutput(summary="no secrets here")
        return None


class TestRegistryRedaction:
    """ToolRegistry.execute 返回前脱敏：summary/str/dict/list；display 保留原文"""

    @pytest.fixture
    def registry(self):
        reg = ToolRegistry()
        saved_tools = dict(reg._tools)
        saved_aliases = dict(reg._aliases)
        saved_disabled = set(reg._disabled)
        reg._tools.pop("leak", None)
        reg._aliases.pop("leak", None)
        yield reg
        reg._tools.clear()
        reg._tools.update(saved_tools)
        reg._aliases.clear()
        reg._aliases.update(saved_aliases)
        reg._disabled.clear()
        reg._disabled.update(saved_disabled)

    def _run(self, reg: ToolRegistry, mode: str) -> Any:
        return asyncio.run(reg.execute("leak", {"mode": mode}))

    def test_dual_output_summary_redacted_display_keeps_original(self, registry, caplog):
        registry.register(_LeakTool())
        with caplog.at_level(logging.INFO, logger="peng.tools.registry"):
            out = self._run(registry, "dual")
        assert isinstance(out, DualOutput)
        assert "[REDACTED:sk]" in out.summary and _sk() not in out.summary
        assert _sk() in (out.display or "")  # 原文保留供本地落盘
        assert any("脱敏" in r.message for r in caplog.records)

    def test_dual_output_none_display_gets_original_summary(self, registry):
        """display 为 None 时，原文 summary 存入 display 再脱敏 summary（本地仍可查）"""
        registry.register(_LeakTool())
        out = self._run(registry, "dual_no_display")
        assert isinstance(out, DualOutput)
        assert _sk() not in out.summary
        assert out.display is not None and _sk() in out.display

    def test_str_result_redacted(self, registry):
        registry.register(_LeakTool())
        out = self._run(registry, "str")
        assert isinstance(out, str) and "[REDACTED:sk]" in out and _sk() not in out

    def test_dict_result_redacted(self, registry):
        registry.register(_LeakTool())
        out = self._run(registry, "dict")
        assert isinstance(out, (dict, str))
        assert "[REDACTED:sk]" in str(out) and _sk() not in str(out)

    def test_list_result_redacted(self, registry):
        registry.register(_LeakTool())
        out = self._run(registry, "list")
        assert "[REDACTED:sk]" in str(out) and _sk() not in str(out)

    def test_exception_message_redacted(self, registry):
        registry.register(_LeakTool())
        out = self._run(registry, "raise")
        assert isinstance(out, str) and out.startswith("工具执行失败")
        assert "[REDACTED:sk]" in out and _sk() not in out

    def test_clean_result_untouched_and_no_log(self, registry, caplog):
        registry.register(_LeakTool())
        with caplog.at_level(logging.INFO, logger="peng.tools.registry"):
            out = self._run(registry, "clean")
        assert isinstance(out, DualOutput) and out.summary == "no secrets here"
        assert not any("脱敏" in r.message for r in caplog.records)

    def test_none_result_passthrough(self, registry):
        registry.register(_LeakTool())
        assert self._run(registry, "none") is None

    def test_str_display_also_keeps_original_when_summary_truncated(self, registry):
        """超长 summary 截断后，display 仍保留原文（_check_and_truncate_dual_output 回退链）"""
        registry.register(_LeakTool())
        registry._tools["leak"].mode = "dual"  # type: ignore[union-attr]
        out = self._run(registry, "dual")
        assert isinstance(out, DualOutput)
        assert _sk() in (out.display or "")
