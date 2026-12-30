"""Normalize images to EPUB core media types that retail readers accept."""

from __future__ import annotations

import io
import re

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]
from PIL import Image

from pdf_to_epub.errors import UnsafeXmlError
from pdf_to_epub.safexml import parse_xml

SVG_NS = "http://www.w3.org/2000/svg"
_CORE = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"), "GIF": ("gif", "image/gif")}
_SVG_BANNED = {"script", "foreignObject", "iframe", "object", "embed", "audio", "video", "handler", "listener"}


def sanitize_svg(data: bytes) -> bytes | None:
    """Return a self-contained SVG without scripts or external references, or None."""
    # Many exporters emit a DOCTYPE; drop a plain one and refuse any with an internal subset.
    data = re.sub(rb"<!DOCTYPE[^\[>]*(\[[^\]]*\])?\s*>", lambda m: m.group(0) if m.group(1) else b"", data, count=1)
    try:
        root = parse_xml(data)
    except UnsafeXmlError:
        return None
    if root.tag != f"{{{SVG_NS}}}svg":
        return None
    for element in list(root.iter()):
        if not isinstance(element.tag, str):
            continue
        name = etree.QName(element).localname
        parent = element.getparent()
        if parent is not None and (name in _SVG_BANNED or not element.tag.startswith(f"{{{SVG_NS}}}")):
            parent.remove(element)
            continue
        if name == "style" and element.text and re.search(r"@import|url\(\s*['\"]?(?!#)", element.text, re.I):
            element.text = ""
        for attr, value in list(element.attrib.items()):
            local = etree.QName(attr).localname.lower()
            if local.startswith("on") or (local == "href" and not value.startswith(("#", "data:image/png", "data:image/jpeg"))):
                del element.attrib[attr]
            elif re.search(r"javascript:|url\(\s*['\"]?(?!#)", value, re.I):
                del element.attrib[attr]
    if not root.get("version"):
        root.set("version", "1.1")
    return etree.tostring(root, xml_declaration=True, encoding="utf-8")


def normalize_image(data: bytes) -> tuple[bytes, str, str] | None:
    """Return ``(bytes, extension, media_type)`` judged by content, or None if unusable.

    WebP, BMP, TIFF and other raster formats Pillow can read become PNG.
    """
    head = data[:1024].lstrip()
    if head.startswith(b"<") or head.startswith(b"\xef\xbb\xbf<"):
        svg = sanitize_svg(data)
        return (svg, "svg", "image/svg+xml") if svg else None
    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = image.format or ""
            if fmt in _CORE and image.mode != "CMYK":
                image.verify()
                ext, media = _CORE[fmt]
                return data, ext, media
            converted = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            buffer = io.BytesIO()
            converted.save(buffer, format="PNG")
            return buffer.getvalue(), "png", "image/png"
    except Exception:
        return None
