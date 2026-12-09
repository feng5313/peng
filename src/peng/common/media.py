"""多模态媒体类型判定（单一事实源）

背景（事务#3152，风主指示"SVG 格式应该作为文本文件，而不是图片文件"）：
大模型 vision 只接受位图图片（PNG/JPEG/WebP/GIF/BMP 等）。SVG 本质是 XML
文本，read 工具曾按 ``mime.startswith("image/")`` 把 ``.svg`` 当图片附件注入
history（``data:image/svg+xml;base64,...``），本地 vision 服务直接拒绝：
HTTP 400 ``image is not a supported PNG, JPEG, WebP, GIF or BMP file``，
换 provider 同样失败，事务卡在重试循环（事务#3151 实测）。

``tools/file.py``（read 工具本地路径）与 ``nest/local.py``（nest 端 read）
必须使用同一判定，避免两处 ``mime.startswith("image/")`` 漂移。
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

# 可作为 vision 附件发送的**位图** MIME 白名单。
# 含 heic/heif/avif：位图格式，但 PIL 标准安装无法解码（依赖可选插件），
# 由 provider 端判断（见 tools/file.py _build_binary_attachment）。
# 不含 image/svg+xml 等矢量/图标字体格式——它们是文本，必须按文本读取。
RASTER_IMAGE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/x-bmp",
        "image/x-ms-bmp",
        "image/tiff",
        "image/x-icon",
        "image/vnd.microsoft.icon",
        "image/avif",
        "image/heic",
        "image/heif",
    }
)

# mimetypes 在不同平台/Python 版本可能不认识的位图扩展名
EXTRA_RASTER_IMAGE_EXTENSIONS = frozenset(
    {".webp", ".ico", ".tiff", ".tif", ".avif", ".heic", ".heif"}
)


def is_raster_image_mime(mime: str | None) -> bool:
    """MIME 是否为可交给 vision 的位图格式（SVG 等矢量格式返回 False）"""
    if not mime:
        return False
    return mime.split(";", 1)[0].strip().lower() in RASTER_IMAGE_MIMES


def is_raster_image_path(file_path: str) -> bool:
    """路径是否为位图图片文件（排除 SVG 等矢量/文本格式）

    判定顺序：mimetypes 结果优先；mimetypes 不认识的位图扩展名按白名单补充。
    """
    mime, _ = mimetypes.guess_type(str(file_path))
    if is_raster_image_mime(mime):
        return True
    if mime:
        # mimetypes 给出了明确类型（如 image/svg+xml）：以它为准，不再按扩展名兜底
        return False
    return Path(file_path).suffix.lower() in EXTRA_RASTER_IMAGE_EXTENSIONS
