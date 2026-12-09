#!/usr/bin/env python3
"""事务#3152：SVG 被当图片附件 → provider 400 "image is not a supported ..."

事故链路（事务#3151 实测，2026-12-09 14:50/15:00）：
  模型 read 了骑车的鹈鹕 SVG（ride.svg，本质是 XML 文本）
  → read 工具按 ``mime.startswith("image/")`` 判定为图片（image/svg+xml）
  → _build_binary_attachment 对 PIL 不识别的非内建 mime 原样透传
  → history 里出现 ``data:image/svg+xml;base64,...`` 图片附件
  → 本地 vision 服务（qwen3.8-gyro-s）返回 HTTP 400
     "messages[44].content[1]: image is not a supported PNG, JPEG, WebP,
      GIF or BMP file"
  → 该文案不匹配内容解析类关键词 → 按普通 4xx 重试2次 → 跳出重试循环 →
     换 provider 同样失败 → 事务卡在反复失败/终止（风主报障）。

修复分层（风主指示：SVG 应该作为文本文件；此类格式错误不应该反复重试
或终止，而是应该把错误信息返回给大模型，并从上下文 history 中删除出错的
多模态数据）：
  层1 read 工具（tools/file.py + nest/local.py）：位图判定单一事实源
      （peng/common/media.py），SVG 按文本读取；_build_binary_attachment /
      build_content_part 拒绝非位图 mime 作为图片附件
  层2 错误分类（tool_engine）：该 400 归入"内容解析失败"，且
      compute_http_error_max_retry 对解析类 400 返回 0（不再反复重试）
      🔧 Fix2（事务#3154回归）：零重试只作用于附件**内容/格式**类
      （CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS）；content.type 等
      **协议/能力**类错误（provider 后端不支持多模态 content 结构，正常
      附件也被拒）保留原有2次重试——重试期 disable_provider_vision 生效
      后 get_provider(prefer_vision) 切换到真正的 vision provider，正常
      PNG 得以送达（z-glm5.3 实测对正常 PNG 报 "messages.content.type
      参数非法，取值范围 ['text']"，零重试曾误清有效附件）
  层3 定向移除（tool_engine._strip_rejected_attachments）：只删本地验证
      无法解码的图片附件（其余有效附件保留），占位说明带 provider 报错原文
      （错误返回给大模型），随后立即重试
"""

import asyncio
import base64
import io
import sys
import tempfile
from pathlib import Path

# 项目根目录加入 sys.path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image

from peng.common.media import is_raster_image_mime, is_raster_image_path
from peng.llm.multimodal import classify_file
from peng.llm.tool_engine import (
    CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS,
    CONTENT_PARSE_ERROR_KEYWORDS,
    CONTEXT_LENGTH_KEYWORDS,
    MessageHistory,
    RATE_LIMIT_RETRY_ROUNDS,
    ToolExecutionEngine,
    compute_http_error_max_retry,
)
from peng.tools.file import is_image_file

# 事务#3151 实际报错（原文）
REAL_ERROR = (
    "HTTP 400 请求参数错误 - messages[44].content[1]: "
    "image is not a supported PNG, JPEG, WebP, GIF or BMP file"
)

_SVG_BYTES = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 500">'
    b"<circle cx='100' cy='100' r='50'/></svg>\n"
) + b"<!-- padding -->" * 100

_PARSE_KIND = "内容解析失败(疑似损坏附件/内容类型不支持)"


# ==================== 测试工具 ====================


def _img_bytes(fmt: str, size=(60, 50), color=(10, 180, 20)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


def _png_url() -> str:
    return "data:image/png;base64," + base64.b64encode(_img_bytes("PNG")).decode()


def _svg_url() -> str:
    return "data:image/svg+xml;base64," + base64.b64encode(_SVG_BYTES).decode()


def _garbage_url() -> str:
    """声明 image/png 但字节不是任何图片（模拟损坏/伪造数据）"""
    return "data:image/png;base64," + base64.b64encode(b"not-an-image" * 10).decode()


class _FakeLLM:
    def __init__(self, error: str = REAL_ERROR):
        self.error = error


def make_engine(kind: str = _PARSE_KIND, deletions: int = 0, error: str = REAL_ERROR):
    engine = object.__new__(ToolExecutionEngine)
    engine._content_filter_kind = kind
    engine._content_filter_deletions = deletions
    engine._CONTENT_FILTER_MIN_MESSAGES = 6
    engine.llm = _FakeLLM(error)
    return engine


def make_history(parts: list[dict], tool_parts: list[dict] | None = None) -> MessageHistory:
    """user任务 + assistant(tool_calls) + tool结果（可带附件）+ 补充轮次"""
    h = MessageHistory()
    h.add_system("你是助手")
    h.add_user([{"type": "text", "text": "写一个鹈鹕骑车的svg动画"}, *parts], merge=False)
    h.add_assistant(
        "",
        tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
        ],
    )
    h.add_tool_result(
        "c1",
        "read",
        [{"type": "text", "text": "图片 读取成功"}, *(tool_parts or [])],
        add_timestamp=False,
    )
    h.add_assistant("继续")
    return h


def _all_parts(h: MessageHistory) -> list[dict]:
    out = []
    for m in h._messages:
        c = m.get("content")
        if isinstance(c, list):
            out.extend(p for p in c if isinstance(p, dict))
    return out


def _image_urls(h: MessageHistory) -> list[str]:
    return [
        p["image_url"]["url"] if isinstance(p.get("image_url"), dict) else p.get("image_url")
        for p in _all_parts(h)
        if p.get("type") in ("image_url", "input_image")
    ]


# ==================== 层2：错误分类与重试上限 ====================


class TestErrorClassification:
    def test_real_error_matches_parse_keywords(self):
        low = REAL_ERROR.lower()
        assert any(kw in low for kw in CONTENT_PARSE_ERROR_KEYWORDS), "未匹配内容解析类关键词"

    def test_real_error_not_context_overflow(self):
        low = REAL_ERROR.lower()
        assert not any(kw in low for kw in CONTEXT_LENGTH_KEYWORDS)

    def test_variants_match(self):
        for msg in (
            "messages[3].content[1]: image is not a supported PNG, JPEG, WebP, GIF or BMP file",
            "unsupported image format",
            "image format is not supported",
            "invalid image format",
            "not a valid image",
            "unsupported media type",
            "图片格式不支持",
            "不支持的图片格式",
        ):
            assert any(kw in msg.lower() for kw in CONTENT_PARSE_ERROR_KEYWORDS), msg

    def test_parse_error_zero_retry(self):
        """解析/格式类 400 是确定性失败：不反复重试（上限0）"""
        assert (
            compute_http_error_max_retry(
                status_code=400, is_content_filtered=True, is_content_parse_error=True
            )
            == 0
        )

    def test_audit_error_keeps_retry(self):
        """内容审核拦截保持原有1次重试语义（kind=审核时不走解析类零重试）"""
        assert compute_http_error_max_retry(status_code=400, is_content_filtered=True) == 2

    def test_context_overflow_zero_retry(self):
        assert compute_http_error_max_retry(status_code=400, is_context_overflow=True) == 0

    def test_generic_4xx_and_5xx(self):
        assert compute_http_error_max_retry(status_code=400) == 2
        assert compute_http_error_max_retry(status_code=404) == 2
        assert compute_http_error_max_retry(status_code=500) == 5
        assert compute_http_error_max_retry(status_code=503) == 5

    def test_429_paths(self):
        assert (
            compute_http_error_max_retry(status_code=429, is_rate_limited=True)
            == RATE_LIMIT_RETRY_ROUNDS
        )
        assert compute_http_error_max_retry(status_code=429) == 2
        assert compute_http_error_max_retry(status_code=429, provider_blocked=True) == 0


# ==================== 层2b：能力/协议类错误保留重试（事务#3154回归） ====================


class TestCapabilityErrorKeepsRetry:
    """content.type 类错误是 provider 能力问题（正常附件也被拒），换 provider
    可能成功：必须保留原有2次重试，让 disable_provider_vision 后 get_provider
    切换到真正支持 vision 的 provider（正常 PNG 得以送达，不被清除）。
    事务#3154 实测：z-glm5.3 对正常 PNG 报
    "messages.content.type 参数非法，取值范围 ['text']"，零重试误清有效附件。
    """

    CAPABILITY_ERROR = (
        "HTTP 400 请求参数错误 - messages.content.type 参数非法，取值范围 ['text']"
    )

    def test_capability_error_still_matches_parse_keywords(self):
        """分类不变（仍归入内容解析类：不冷却不切换provider走清除级联）"""
        low = self.CAPABILITY_ERROR.lower()
        assert any(kw in low for kw in CONTENT_PARSE_ERROR_KEYWORDS)

    def test_capability_error_not_in_format_keywords(self):
        """能力类错误不属于附件格式类（不触发零重试）"""
        low = self.CAPABILITY_ERROR.lower()
        assert not any(kw in low for kw in CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS)

    def test_capability_error_keeps_two_retries(self):
        assert (
            compute_http_error_max_retry(
                status_code=400, is_content_filtered=True, is_content_parse_error=False
            )
            == 2
        )

    def test_protocol_keywords_are_not_format_keywords(self):
        for kw in ("image_url", "base64", "b64_", "content.type", "file_id", "file_url", "file_data"):
            assert kw not in CONTENT_ATTACHMENT_FORMAT_ERROR_KEYWORDS, kw
            assert kw in CONTENT_PARSE_ERROR_KEYWORDS, kw

    def test_valid_png_survives_capability_retry_cycle(self):
        """级联兜底语义：本地可解码的 PNG 不被定向移除（能力类错误重试期间保留）"""
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _png_url()}}])
        engine = make_engine()
        assert engine._strip_rejected_attachments(h) == 0
        assert _image_urls(h) and _image_urls(h)[0].startswith("data:image/png;base64,")


# ==================== 层3：定向移除出错附件 + 错误返回给大模型 ====================


class TestTargetedStrip:
    def test_svg_removed_and_error_returned(self):
        """SVG（provider 无法解码）被定向移除，provider 报错进入模型可见上下文"""
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _svg_url()}}])
        engine = make_engine()
        removed = engine._strip_rejected_attachments(h)
        assert removed == 1
        assert _image_urls(h) == []
        tool_msg = [m for m in h._messages if m["role"] == "tool"][0]
        assert isinstance(tool_msg["content"], str)
        assert "image is not a supported" in tool_msg["content"]
        assert "禁止臆测" in tool_msg["content"]
        assert "已随上一轮请求发送给你" not in tool_msg["content"]

    def test_valid_png_kept_when_other_part_rejected(self):
        """只删坏附件：同消息内的有效 PNG 必须保留（不丢视觉信息）"""
        h = make_history(
            [{"type": "image_url", "image_url": {"url": _png_url()}}],
            tool_parts=[{"type": "image_url", "image_url": {"url": _svg_url()}}],
        )
        engine = make_engine()
        removed = engine._strip_rejected_attachments(h)
        assert removed == 1
        urls = _image_urls(h)
        assert len(urls) == 1 and urls[0].startswith("data:image/png;base64,")
        # 有效附件消息不带"被拒绝"说明；坏附件消息带 provider 报错
        bad_msg = [m for m in h._messages if m["role"] == "tool"][0]
        assert "image is not a supported" in bad_msg["content"]

    def test_garbage_data_url_removed(self):
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _garbage_url()}}])
        engine = make_engine()
        assert engine._strip_rejected_attachments(h) == 1
        assert _image_urls(h) == []

    def test_all_valid_returns_zero(self):
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _png_url()}}])
        before = [m.get("content") for m in h._messages]
        engine = make_engine()
        assert engine._strip_rejected_attachments(h) == 0
        assert [m.get("content") for m in h._messages] == before

    def test_external_url_image_kept(self):
        """http(s) 图片无法本地验证，保守保留（由全量清除兜底）"""
        h = make_history(
            [], tool_parts=[{"type": "image_url", "image_url": {"url": "https://x/y.png"}}]
        )
        engine = make_engine()
        assert engine._strip_rejected_attachments(h) == 0
        assert _image_urls(h) == ["https://x/y.png"]

    def test_notice_template_mentions_count_and_error(self):
        notice = MessageHistory.attachment_part_rejected_notice(REAL_ERROR, 2)
        assert "2 个" in notice and "image is not a supported" in notice
        assert "其余有效附件保留" in notice


class TestCascadeWithTargetedStrip:
    def test_targeted_strip_does_not_escalate_to_user_delete(self):
        """可重复定向移除：第一轮删SVG、第二轮（若还有坏附件）仍停留在附件级，
        绝不因单个坏附件就把user消息删掉"""
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _svg_url()}}])
        engine = make_engine()
        act1 = engine._content_filter_next_action(h)
        assert "定向移除" in act1 and engine._content_filter_deletions == 0
        # 再放一个坏附件（模拟另一个消息里的坏图）→ 仍然只删坏附件
        h.add_user(
            [{"type": "text", "text": "再读一张"}, {"type": "image_url", "image_url": {"url": _garbage_url()}}],
            merge=False,
        )
        act2 = engine._content_filter_next_action(h)
        assert "定向移除" in act2 and engine._content_filter_deletions == 0
        assert any(m["role"] == "user" for m in h._messages)

    def test_only_valid_attachment_goes_full_strip_with_error_notice(self):
        """全部附件本地验证有效但 provider 仍拒绝 → 全量清除（含报错反馈）"""
        h = make_history([], tool_parts=[{"type": "image_url", "image_url": {"url": _png_url()}}])
        engine = make_engine()
        act = engine._content_filter_next_action(h)
        assert "清除多模态附件 1 个" in act and engine._content_filter_deletions == 1
        tool_msg = [m for m in h._messages if m["role"] == "tool"][0]
        assert "image is not a supported" in tool_msg["content"]

    def test_no_attachment_escalates_to_user_delete(self):
        h = make_history([])
        engine = make_engine()
        act = engine._content_filter_next_action(h)
        assert "user" in act and engine._content_filter_deletions == 2


# ==================== 层1：SVG 按文本读取（read 工具层） ====================


class TestSvgIsText:
    def test_raster_predicate(self):
        assert is_raster_image_path("a.png") is True
        assert is_raster_image_path("a.JPEG") is True
        assert is_raster_image_path("a.webp") is True
        assert is_raster_image_path("a.svg") is False
        assert is_raster_image_path("a.txt") is False
        assert is_raster_image_mime("image/svg+xml") is False
        assert is_raster_image_mime("image/png") is True
        assert is_raster_image_mime("image/heic") is True

    def test_is_image_file_excludes_svg(self):
        assert is_image_file("ride.svg") is False
        assert is_image_file("shot.png") is True

    def test_classify_file_excludes_svg(self):
        """SVG 不是多模态图片（@file=引用/附件注入不会把它当图片）"""
        assert classify_file("ride.svg") is None
        assert classify_file("shot.png") == "image"

    def test_build_binary_attachment_rejects_svg(self):
        from peng.tools.file import _build_binary_attachment

        out = _build_binary_attachment(
            "ride.svg", base64.b64encode(_SVG_BYTES).decode(), "image/svg+xml"
        )
        assert not out.attachments
        assert "位图" in out.summary

    def test_build_binary_attachment_keeps_png(self):
        from peng.tools.file import _build_binary_attachment

        out = _build_binary_attachment(
            "shot.png", base64.b64encode(_img_bytes("PNG")).decode(), "image/png"
        )
        assert out.attachments and out.attachments[0]["url"].startswith("data:image/png;base64,")

    def test_local_read_returns_svg_as_text(self):
        """本地 read：.svg 返回源码文本，而不是图片附件

        直接调用 _execute_local_read（不经 nest 客户端），避免测试依赖
        运行中的 nest 服务版本。
        """
        from peng.tools.file import ReadTool

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ride.svg"
            p.write_text(_SVG_BYTES.decode("utf-8"), encoding="utf-8")
            out = asyncio.run(ReadTool()._execute_local_read(str(p), 1, 2000))
        assert not out.attachments
        assert "<svg" in out.summary

    def test_nest_read_returns_svg_as_text(self):
        """nest 端 read：.svg 走文本分支（返回 lines），不返回 binary"""
        from peng.nest.local import LocalExecutor

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ride.svg"
            p.write_text(_SVG_BYTES.decode("utf-8"), encoding="utf-8")

            async def _run():
                return await LocalExecutor()._handle_read({"path": str(p)})

            resp = asyncio.run(_run())
        data = resp.data
        assert isinstance(data, dict) and data.get("type") != "binary", data
        assert any("<svg" in line for line in data.get("lines", []))

    def test_via_nest_old_nest_svg_binary_returns_text(self):
        """🔧 事务#3157：远端旧版 nest 把 .svg 按二进制图片返回时，客户端
        必须兜底按文本读取（风主指示：.svg 应直接以 txt 读取，而不是报错）"""
        from peng.tools.file import ReadTool

        class _OldNestClient:
            def __init__(self, result):
                self._result = result

            async def read(self, file_path, offset, limit):
                return self._result

        svg_b64 = base64.b64encode(_SVG_BYTES).decode()
        out = asyncio.run(
            ReadTool()._execute_via_nest(
                _OldNestClient(
                    {"type": "binary", "data": svg_b64, "mime": "image/svg+xml"}
                ),
                "D:/downloads/t/ride.svg",
                1,
                2000,
            )
        )
        assert not out.attachments, out.summary
        assert "<svg" in out.summary and "<content>" in out.summary
        assert "1: " in out.summary  # 带行号的文本输出格式
        assert "读取失败" not in out.summary
        assert "位图" not in out.summary

    def test_via_nest_old_nest_png_binary_still_attachment(self):
        """正常位图二进制仍走附件路径（兜底不影响图片附件）"""
        from peng.tools.file import ReadTool

        class _OldNestClient:
            def __init__(self, result):
                self._result = result

            async def read(self, file_path, offset, limit):
                return self._result

        png_b64 = base64.b64encode(_img_bytes("PNG")).decode()
        out = asyncio.run(
            ReadTool()._execute_via_nest(
                _OldNestClient({"type": "binary", "data": png_b64, "mime": "image/png"}),
                "D:/shot.png",
                1,
                2000,
            )
        )
        assert out.attachments and out.attachments[0]["url"].startswith("data:image/png;base64,")

    def test_via_nest_old_nest_pdf_binary_still_attachment(self):
        from peng.tools.file import ReadTool

        class _OldNestClient:
            def __init__(self, result):
                self._result = result

            async def read(self, file_path, offset, limit):
                return self._result

        pdf = b"%PDF-1.4 " + b"%fake-pdf-body%" * 200
        out = asyncio.run(
            ReadTool()._execute_via_nest(
                _OldNestClient(
                    {
                        "type": "binary",
                        "data": base64.b64encode(pdf).decode(),
                        "mime": "application/pdf",
                    }
                ),
                "D:/doc.pdf",
                1,
                2000,
            )
        )
        assert out.attachments and out.attachments[0]["url"].startswith("data:application/pdf")

    def test_build_content_part_rejects_svg_mime(self):
        from peng.llm.multimodal import build_content_part

        assert build_content_part("image", "ride.svg", _SVG_BYTES) is None
