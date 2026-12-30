from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import io
import math
from pathlib import Path
import re
from typing import Any, Iterable

import ftfy
from PIL import Image
import pypdfium2 as pdfium

from pdf_to_epub.cover import CANDIDATE_PAGES, PageVisualStats, compute_visual_stats
from pdf_to_epub.errors import EncryptedPdfError, PdfError, ScannedPdfError
from pdf_to_epub.model import DocumentMetadata
from pdf_to_epub.inline import (
    clean_source,
    StyledRun,
    is_bold_span,
    is_italic_span,
    is_mono_font,
    render_runs,
    span_position,
    sup_tokens,
)
from pdf_to_epub.tables import DetectedTable, detect_ruled_tables, detect_whitespace_tables


@dataclass(frozen=True)
class SpanData:
    text: str
    font: str
    size: float
    flags: int
    origin_y: float | None = None
    href: str = ""


@dataclass(frozen=True)
class LineData:
    text: str
    bbox: tuple[float, float, float, float]
    spans: tuple[SpanData, ...]
    markup: str = ""
    sup_tokens: tuple[str, ...] = ()
    starts_with_sup: bool = False
    is_code: bool = False


@dataclass(frozen=True)
class TextBlockData:
    page_number: int
    block_index: int
    bbox: tuple[float, float, float, float]
    lines: tuple[LineData, ...]
    text: str
    max_font_size: float
    avg_font_size: float
    bold_ratio: float
    is_code: bool = False


@dataclass(frozen=True)
class ImageData:
    page_number: int
    block_index: int
    bbox: tuple[float, float, float, float]
    image_bytes: bytes
    extension: str
    alt: str = ""
    native_width: int = 0
    native_height: int = 0
    has_alpha: bool = False
    xref: int | None = None
    is_vector: bool = False


@dataclass(frozen=True)
class TableData:
    page_number: int
    bbox: tuple[float, float, float, float]
    rows: tuple[tuple[str, ...], ...]
    method: str = "ruled"


@dataclass(frozen=True)
class PageData:
    page_number: int
    width: float
    height: float
    text_blocks: tuple[TextBlockData, ...]
    images: tuple[ImageData, ...]
    tables: tuple[TableData, ...] = ()
    visual: PageVisualStats | None = None
    raw_text: str = ""
    bad_glyph_ratio: float = 0.0
    ocr_used: bool = False
    label: str = ""


@dataclass(frozen=True)
class OutlineEntry:
    title: str
    page_number: int
    level: int = 0
    top: float | None = None


@dataclass(frozen=True)
class ExtractedDocument:
    pages: tuple[PageData, ...]
    source_path: str | None = None
    created: str | None = None
    outline: tuple[OutlineEntry, ...] = ()
    metadata: DocumentMetadata = field(default_factory=DocumentMetadata)
    rtl: bool | None = None


def open_pdf(path: str | Path, password: str | None = None) -> Any:
    """Open a PDF, translating PDFium failures. The password never appears in messages."""
    try:
        return pdfium.PdfDocument(str(path), password=password) if password else pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as error:
        code = getattr(error, "err_code", None)
        if code == pdfium.raw.FPDF_ERR_PASSWORD:
            raise EncryptedPdfError(
                "The PDF is password-protected and the supplied password was rejected."
                if password else "The PDF is password-protected. Supply the password with --password."
            ) from None
        if code == pdfium.raw.FPDF_ERR_SECURITY:
            raise EncryptedPdfError("The PDF uses an unsupported encryption scheme.") from None
        raise PdfError(f"Cannot open PDF '{Path(path).name}': the file is damaged or not a valid PDF.") from None
    except FileNotFoundError:
        raise PdfError(f"PDF not found: {Path(path).name}") from None


def safe_url(url: str) -> str:
    """Accept only web and mail links."""
    url = url.strip()
    if re.match(r"^(?:https?://[^\s/]+|mailto:[^\s])", url, re.IGNORECASE) and not re.search(r"[\s\x00-\x1f<>\"]", url):
        return url
    return ""


def _dest_top(dest: Any, doc: Any, page_height: float) -> float | None:
    has_x, has_y, has_z = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
    x, y, z = ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
    ok = pdfium.raw.FPDFDest_GetLocationInPage(dest, ctypes.byref(has_x), ctypes.byref(has_y), ctypes.byref(has_z),
                                               ctypes.byref(x), ctypes.byref(y), ctypes.byref(z))
    return page_height - y.value if ok and has_y.value else None


_LINE_BREAK_CHARS = frozenset({"\r", "\n"})
_MIN_IMAGE_DIMENSION = 15
_BOLD_WEIGHT_THRESHOLD = 600
_LIST_MARKER_RE = re.compile(r"[•◦▪●○■□‣∙·–\-*o]|\(?\d{1,3}[.)]?|\(?[a-zA-Z][.)]")
BAD_GLYPH_RE = re.compile(r"\ufffd|\(cid:\d+\)")


class PdfExtractor:
    """Extracts outline, metadata, text, links, images and tables from a PDF with pypdfium2."""

    def __init__(self, input_path: str | Path, require_text: bool = True, password: str | None = None) -> None:
        self.input_path = Path(input_path)
        self.require_text = require_text
        self._password = password

    def extract(self) -> ExtractedDocument:
        document = open_pdf(self.input_path, self._password)
        pages: list[PageData] = []
        try:
            outline = self._outline(document)
            metadata = self._metadata(document)
            rtl = self._direction(document)
            created = self._creation_date(document)
            for page_index in range(len(document)):
                page_number = page_index + 1
                page = document[page_index]
                try:
                    width, height = (float(v) for v in page.get_size())
                    links = self._links(document, page, height)
                    text_blocks, words = self._extract_text(page, page_number, height, links)
                    images = self._extract_images(page, page_number, height)
                    detected: list[DetectedTable] = detect_ruled_tables(page, words)
                    detected.extend(detect_whitespace_tables(words, exclude=[t.bbox for t in detected]))
                    tables = tuple(TableData(page_number, t.bbox, t.rows, t.method) for t in detected)
                    visual = compute_visual_stats(page) if page_number <= CANDIDATE_PAGES else None
                finally:
                    page.close()
                raw_text = "\n".join(block.text for block in text_blocks)
                raw_chars = len(re.sub(r"\s+", "", raw_text))
                bad_chars = sum(len(m.group(0)) for m in BAD_GLYPH_RE.finditer(raw_text))
                pages.append(PageData(
                    page_number=page_number, width=width, height=height,
                    text_blocks=tuple(text_blocks), images=tuple(images), tables=tables, visual=visual,
                    raw_text=raw_text, bad_glyph_ratio=(bad_chars / raw_chars) if raw_chars else 0.0,
                    label=clean_source(document.get_page_label(page_index) or "").strip(),
                ))
        finally:
            document.close()
        if self.require_text and not any(p.text_blocks or p.tables for p in pages):
            if any(p.images for p in pages):
                raise ScannedPdfError("The PDF appears to be scanned images without an OCR text layer. Add OCR before conversion.")
            raise ScannedPdfError("No extractable text layer was found in the PDF.")
        return ExtractedDocument(tuple(pages), str(self.input_path), created, outline, metadata, rtl)

    @staticmethod
    def _outline(document: Any) -> tuple[OutlineEntry, ...]:
        entries: list[OutlineEntry] = []
        try:
            for bookmark in document.get_toc(max_depth=8):
                dest = bookmark.get_dest()
                index = dest.get_index() if dest is not None else None
                title = " ".join(ftfy.fix_text(clean_source(bookmark.get_title() or "")).split())
                if dest is None or index is None or not title or not 0 <= index < len(document):
                    continue
                height = float(document.get_page_size(index)[1])
                entries.append(OutlineEntry(title, index + 1, int(bookmark.level), _dest_top(dest.raw, document, height)))
                if len(entries) >= 5000:
                    break
        except Exception:
            return tuple(entries)
        return tuple(entries)

    @staticmethod
    def _metadata(document: Any) -> DocumentMetadata:
        info = document.get_metadata_dict(skip_empty=True)
        language = ""
        size = pdfium.raw.FPDFCatalog_GetLanguage(document, None, 0)
        if 2 < size < 256:
            buffer = ctypes.create_string_buffer(size)
            pdfium.raw.FPDFCatalog_GetLanguage(document, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)), size)
            language = buffer.raw.decode("utf-16-le", "ignore").strip("\x00 ")

        def value(key: str) -> str:
            return " ".join(ftfy.fix_text(clean_source(info.get(key, ""))).split())

        return DocumentMetadata(title=value("Title"), author=value("Author"), language=language)

    @staticmethod
    def _direction(document: Any) -> bool | None:
        buffer = ctypes.create_string_buffer(16)
        size = pdfium.raw.FPDF_VIEWERREF_GetName(document, b"Direction", buffer, 16)
        if not size:
            return None
        return {b"R2L": True, b"L2R": False}.get(buffer.value)

    def _links(self, document: Any, page: Any, height: float) -> list[tuple[tuple[float, float, float, float], str]]:
        raw = pdfium.raw
        links = []
        position, handle = ctypes.c_int(0), raw.FPDF_LINK()
        while raw.FPDFLink_Enumerate(page, ctypes.byref(position), ctypes.byref(handle)) and len(links) < 2000:
            rect = raw.FS_RECTF()
            if not raw.FPDFLink_GetAnnotRect(handle, ctypes.byref(rect)):
                continue
            target = ""
            dest = raw.FPDFLink_GetDest(document, handle)
            action = raw.FPDFLink_GetAction(handle)
            kind = raw.FPDFAction_GetType(action) if action else 0
            if kind == raw.PDFACTION_URI:
                size = raw.FPDFAction_GetURIPath(document, action, None, 0)
                if 1 < size < 4096:
                    buffer = ctypes.create_string_buffer(size)
                    raw.FPDFAction_GetURIPath(document, action, buffer, size)
                    target = safe_url(buffer.value.decode("utf-8", "ignore"))
            else:
                if not dest and kind == raw.PDFACTION_GOTO:
                    dest = raw.FPDFAction_GetDest(document, action)
                index = raw.FPDFDest_GetDestPageIndex(document, dest) if dest else -1
                if index >= 0:
                    target = f"page:{index + 1}"
            if target:
                box = self._flip_box((min(rect.left, rect.right), min(rect.top, rect.bottom),
                                      max(rect.left, rect.right), max(rect.top, rect.bottom)), height)
                links.append((box, target))
        return links

    @staticmethod
    def _creation_date(document: Any) -> str | None:
        metadata = document.get_metadata_dict(skip_empty=True)
        raw = metadata.get("CreationDate", "")
        match = re.match(r"D:(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", raw)
        if not match:
            return None
        year, month, day, hour, minute, second = (int(group) if group else 0 for group in match.groups())
        if not (1980 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31 and hour < 24 and minute < 60 and second < 60):
            return None
        return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"

    def _flip_box(
        self, box: tuple[float, float, float, float], page_height: float
    ) -> tuple[float, float, float, float]:
        """Convert pdfium's bottom-left-origin (left, bottom, right, top) box to a
        top-left-origin (x0, y0, x1, y1) box, matching the convention the rest of the
        pipeline (layout.py/cleaner.py) expects."""
        left, bottom, right, top = box
        return (float(left), page_height - float(top), float(right), page_height - float(bottom))

    def _extract_text(self, page: Any, page_number: int, height: float, links: list) -> tuple[list[TextBlockData], list[tuple]]:
        """One pass over the characters, producing line blocks and positioned words."""
        raw = pdfium.raw
        textpage = page.get_textpage()
        blocks: list[TextBlockData] = []
        words: list[tuple] = []
        fonts: dict[int, tuple[str, float, int, float]] = {}

        def font_of(index: int) -> tuple[str, float, int, float | None]:
            handle = raw.FPDFText_GetTextObject(textpage, index)
            key = ctypes.cast(handle, ctypes.c_void_p).value if handle else None
            if key is None:
                return ("", 0.0, 0, None)
            if key not in fonts:
                try:
                    obj = textpage.get_textobj(index)
                    matrix = obj.get_matrix()
                    scale = math.hypot(matrix.c, matrix.d) or 1.0
                    size = round(float(obj.get_font_size() or 0.0) * scale, 1)
                    font = obj.get_font()
                    name = str(font.get_base_name() or "")
                    flags = 16 if int(font.get_weight() or 0) >= _BOLD_WEIGHT_THRESHOLD else 0
                    fonts[key] = (name, size, flags, height - float(matrix.f))
                except Exception:
                    fonts[key] = ("", 0.0, 0, 0.0)
            return fonts[key]

        line: list[tuple] = []
        segments: list[list[tuple]] = []

        def flush(final: bool = False) -> None:
            for segment in self._split_at_gaps(line) if line else ():
                if segments and self._continues_line(segments[-1], segment):
                    segments[-1] = [*segments[-1], (" ", *segment[0][1:6], ""), *segment]
                else:
                    segments.append(segment)
            line.clear()
            if final:
                for segment in segments:
                    block = self._build_line_block(segment, page_number, len(blocks), height)
                    if block is not None:
                        blocks.append(block)
                        words.extend(self._words(segment, height))

        try:
            total = textpage.count_chars()
            index = 0
            while index < total:
                code = raw.FPDFText_GetUnicode(textpage, index)
                here = index
                index += 1
                if 0xD800 <= code < 0xDC00 and index < total:
                    low = raw.FPDFText_GetUnicode(textpage, index)
                    if 0xDC00 <= low < 0xE000:
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                        index += 1
                char = chr(code) if code <= 0x10FFFF else ""
                if char in _LINE_BREAK_CHARS:
                    flush()
                    continue
                # PDFium folds a line-end hyphen into one marker and joins both lines.
                hyphen = char in ("\x02", "\ufffe") or (char in ("-", "\xad") and raw.FPDFText_IsHyphen(textpage, here) == 1)
                char = "-" if hyphen else clean_source(char)
                if not char:
                    continue
                box = textpage.get_charbox(here)
                href = ""
                if links and not char.isspace():
                    cx, cy = (box[0] + box[2]) / 2, height - (box[1] + box[3]) / 2
                    href = next((t for b, t in links if b[0] <= cx <= b[2] and b[1] <= cy <= b[3]), "")
                line.append((char, box, *font_of(here), href))
                if hyphen:
                    flush()
            flush(final=True)
        finally:
            textpage.close()
        return blocks, words

    @staticmethod
    def _continues_line(left: list[tuple], right: list[tuple]) -> bool:
        """PDFium sometimes breaks a line at a superscript; rejoin the halves."""
        a = next((c for c in reversed(left) if not c[0].isspace()), None)
        b = next((c for c in right if not c[0].isspace()), None)
        if a is None or b is None or a[5] is None or b[5] is None or left[-1][0] == "-":
            return False
        size = max(a[3], b[3])
        return (size > 0 and min(a[3], b[3]) < size * 0.88 and 0 <= b[1][0] - a[1][2] <= size
                and abs(a[5] - b[5]) <= size * 0.6)

    @staticmethod
    def _split_at_gaps(line: list[tuple]) -> list[list[tuple]]:
        """PDFium joins text on one baseline across column gutters; split it again."""
        segments: list[list[tuple]] = [[]]
        previous = None
        spaced = False
        for item in line:
            if item[0].isspace():
                spaced = True
            else:
                if previous is not None:
                    a, b = previous[1], item[1]
                    gap = max(b[0] - a[2], a[0] - b[2])
                    size = max(previous[3], item[3]) or (a[3] - a[1]) or 10.0
                    if gap > max(9.0, size * 1.1):
                        lead = "".join(c[0] for c in segments[-1]).strip()
                        # Keep list bullets and footnote markers attached to their text.
                        if not (_LIST_MARKER_RE.fullmatch(lead) and gap < size * 3):
                            segments.append([])
                        elif not spaced:
                            segments[-1].append((" ", *item[1:6], ""))
                previous, spaced = item, False
            segments[-1].append(item)
        return segments

    def _words(self, chars: list[tuple], height: float) -> list[tuple]:
        words: list[tuple] = []
        current: list[tuple] = []
        for item in [*chars, (" ",)]:
            if not item[0].isspace():
                current.append(item)
            elif current:
                box = (min(c[1][0] for c in current), min(c[1][1] for c in current),
                       max(c[1][2] for c in current), max(c[1][3] for c in current))
                words.append((*self._flip_box(box, height), ftfy.fix_text("".join(c[0] for c in current))))
                current = []
        return words

    def _build_line_block(self, chars: list[tuple], page_number: int, block_index: int, height: float) -> TextBlockData | None:
        visible = [c for c in chars if not c[0].isspace()]
        if not visible:
            return None
        line_text = ftfy.fix_text("".join(c[0] for c in chars)).strip()
        bbox = self._flip_box((min(c[1][0] for c in visible), min(c[1][1] for c in visible),
                               max(c[1][2] for c in visible), max(c[1][3] for c in visible)), height)
        spans = self._group_spans(chars)
        dominant = max(spans, key=lambda span: len(span.text.strip()))
        positions = [span_position(s.size, s.origin_y, dominant.size, dominant.origin_y, s.flags) for s in spans]
        markup = render_runs([
            StyledRun(ftfy.fix_text(s.text), is_bold_span(s.font, s.flags), is_italic_span(s.font, s.flags), pos, s.href)
            for s, pos in zip(spans, positions)
        ]).strip()
        first = next((pos for s, pos in zip(spans, positions) if s.text.strip()), "base")
        line_data = LineData(line_text, bbox, spans, markup, tuple(sup_tokens(markup)), first == "sup")
        shown = [s for s in spans if s.text.strip()] or list(spans)
        sizes = [s.size for s in shown]
        weight = sum(max(1, len(s.text.strip())) for s in shown)
        # One oversized glyph (a math operator) must not turn the line into a heading.
        typical = max((s.size for s in shown if len(s.text.strip()) * 4 >= weight), default=dominant.size)
        return TextBlockData(
            page_number=page_number, block_index=block_index, bbox=bbox, lines=(line_data,), text=line_text,
            max_font_size=typical, avg_font_size=sum(sizes) / len(sizes),
            bold_ratio=sum(max(1, len(s.text.strip())) for s in shown if is_bold_span(s.font, s.flags)) / weight,
            is_code=all(is_mono_font(s.font, s.flags) for s in shown),
        )

    def _group_spans(self, chars: Iterable[tuple]) -> tuple[SpanData, ...]:
        spans: list[SpanData] = []
        key: tuple | None = None
        buffer: list[str] = []

        def flush() -> None:
            if buffer and key is not None:
                spans.append(SpanData("".join(buffer), *key))
            buffer.clear()

        for text, _box, name, size, flags, origin_y, href in chars:
            current = (name, size, flags, origin_y, href)
            if key is not None and (text.isspace() or (not name and size <= 0)):
                buffer.append(text)
                continue
            if current != key:
                flush()
                key = current
            buffer.append(text)
        flush()
        return tuple(spans)

    def _extract_images(self, page: Any, page_number: int, page_height: float) -> list[ImageData]:
        images: list[ImageData] = []
        block_index = 0
        for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
            if not isinstance(obj, pdfium.PdfImage):
                continue
            try:
                bitmap = obj.get_bitmap(render=True)
                pil_image = bitmap.to_pil()
            except Exception:
                continue
            image_bytes, extension, has_alpha = self._encode_image(pil_image)
            if image_bytes is None:
                continue
            try:
                bbox = self._flip_box(obj.get_bounds(), page_height)
            except Exception:
                bbox = (0.0, 0.0, 0.0, 0.0)
            block = {
                "image": image_bytes,
                "width": pil_image.width,
                "height": pil_image.height,
                "ext": extension,
                "alpha": has_alpha,
                "bbox": bbox,
            }
            image_data = self._parse_image_block(page_number, block_index, block)
            if image_data is not None:
                images.append(image_data)
                block_index += 1
        return images

    def _encode_image(self, pil_image: Image.Image) -> tuple[bytes | None, str, bool]:
        """Normalize any colorspace (CMYK, palette-with-transparency, etc.) pdfium's
        renderer hands back into a web-safe PNG or JPEG payload."""
        try:
            if pil_image.mode == "CMYK":
                pil_image = pil_image.convert("RGB")
            if pil_image.mode == "RGBA" and pil_image.getchannel("A").getextrema() == (255, 255):
                pil_image = pil_image.convert("RGB")
            if pil_image.mode in ("RGBA", "LA") or (pil_image.mode == "P" and "transparency" in pil_image.info):
                pil_image = pil_image.convert("RGBA")
                buffer = io.BytesIO()
                pil_image.save(buffer, format="PNG")
                return buffer.getvalue(), "png", True
            if pil_image.mode != "RGB":
                pil_image = pil_image.convert("RGB")
            buffer = io.BytesIO()
            pil_image.save(buffer, format="JPEG", quality=92)
            return buffer.getvalue(), "jpg", False
        except (OSError, ValueError):
            return None, "png", False

    def _parse_image_block(self, page_number: int, block_index: int, block: dict) -> ImageData | None:
        image_bytes = block.get("image")
        if not image_bytes:
            return None
        native_width = int(block.get("width", 0) or 0)
        native_height = int(block.get("height", 0) or 0)
        if native_width and native_height and (native_width < _MIN_IMAGE_DIMENSION or native_height < _MIN_IMAGE_DIMENSION):
            return None
        extension = str(block.get("ext", "png"))
        alpha = bool(block.get("alpha", 0))
        raw_bbox = block.get("bbox", (0.0, 0.0, 0.0, 0.0))
        bbox = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))
        return ImageData(
            page_number=page_number,
            block_index=block_index,
            bbox=bbox,
            image_bytes=image_bytes,
            extension=extension,
            alt="",
            native_width=native_width,
            native_height=native_height,
            has_alpha=alpha,
            xref=None,
        )
