"""Cover disambiguation: graphic cover image vs. typographic title page."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, replace
from html import escape as _escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from pdf_to_epub.inline import normalize_invisible_separators, strip_markup, xml_safe

if TYPE_CHECKING:  # pragma: no cover
    from pdf_to_epub.extractor import PageData

COVER_IMAGE = "COVER_IMAGE"
TITLE_PAGE = "TITLE_PAGE"
NONE = "NONE"

CANDIDATE_PAGES = 3
COVER_IMAGE_RATIO = 0.70
COVER_TINT_RATIO = 0.85
COVER_MAX_WORDS = 35
TITLE_WHITESPACE_RATIO = 0.70
TITLE_MAX_IMAGE_RATIO = 0.15
TITLE_MAX_WORDS = 90
TITLE_MAX_WORDS_PER_BLOCK = 14
TITLE_MIN_VERTICAL_SPAN = 0.25

COVER_TARGET_SIZE = (1600, 2560)
NONWHITE_LUMA = 235


@dataclass(frozen=True)
class PageVisualStats:
    image_ratio: float = 0.0
    vector_ratio: float = 0.0
    nonwhite_ratio: float = 0.0

    @property
    def graphic_ratio(self) -> float:
        return max(self.image_ratio, self.vector_ratio)

    @property
    def whitespace_ratio(self) -> float:
        return 1.0 - self.nonwhite_ratio


@dataclass(frozen=True)
class PageCoverDecision:
    page_number: int
    kind: str
    confidence: float
    word_count: int
    block_count: int
    image_ratio: float
    nonwhite_ratio: float
    whitespace_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_number": self.page_number,
            "classification": self.kind,
            "confidence": self.confidence,
            "word_count": self.word_count,
            "image_ratio": round(self.image_ratio, 3),
            "nonwhite_ratio": round(self.nonwhite_ratio, 3),
            "whitespace_ratio": round(self.whitespace_ratio, 3),
        }


@dataclass(frozen=True)
class TitlePage:
    page_number: int
    title: str
    subtitle: str = ""
    authors: tuple[str, ...] = ()
    imprints: tuple[str, ...] = ()
    extras: tuple[str, ...] = ()

    def all_lines(self) -> list[str]:
        return [value for value in (self.title, self.subtitle, *self.authors, *self.imprints, *self.extras) if value]


@dataclass(frozen=True)
class CoverInfo:
    kind: str
    confidence: float
    page_number: int | None
    decisions: tuple[PageCoverDecision, ...] = ()
    jpeg: bytes | None = None
    width: int = 0
    height: int = 0
    text: str = ""
    source: str = ""

    def to_report(self) -> dict[str, Any]:
        return {
            "classification": self.kind,
            "confidence": self.confidence,
            "page_number": self.page_number,
            "source": self.source,
            "candidates": [decision.to_dict() for decision in self.decisions],
        }


def compute_visual_stats(page) -> PageVisualStats:
    """Measure image and background coverage using pypdfium2 page primitives."""
    import pypdfium2 as pdfium

    page_width, page_height = page.get_size()
    page_area = float(page_width * page_height) or 1.0
    image_area = 0.0
    try:
        for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
            x0, y0, x1, y1 = obj.get_bounds()
            image_area = max(image_area, abs(x1 - x0) * abs(y1 - y0))
    except Exception:
        pass
    gray = page.render(scale=0.25, grayscale=True).to_pil().convert("L")  # pyright: ignore[reportArgumentType]
    histogram = gray.histogram()
    total = sum(histogram) or 1
    nonwhite = sum(histogram[:NONWHITE_LUMA]) / total
    return PageVisualStats(
        image_ratio=min(1.0, image_area / page_area),
        vector_ratio=0.0,
        nonwhite_ratio=nonwhite,
    )


def classify_page_metrics(
    visual: PageVisualStats,
    word_count: int,
    block_count: int,
    vertical_span_ratio: float,
) -> tuple[str, float]:
    graphic = visual.graphic_ratio
    graphic_hit = graphic >= COVER_IMAGE_RATIO or visual.nonwhite_ratio > COVER_TINT_RATIO
    if graphic_hit and word_count <= COVER_MAX_WORDS:
        margin = max(
            (graphic - COVER_IMAGE_RATIO) / (1.0 - COVER_IMAGE_RATIO),
            (visual.nonwhite_ratio - COVER_TINT_RATIO) / (1.0 - COVER_TINT_RATIO),
            0.0,
        )
        confidence = 0.6 + 0.3 * min(1.0, margin) + (0.1 if word_count <= 15 else 0.05)
        return COVER_IMAGE, round(min(confidence, 0.99), 3)
    words_per_block = word_count / block_count if block_count else 0.0
    if (
        visual.whitespace_ratio >= TITLE_WHITESPACE_RATIO
        and visual.graphic_ratio <= TITLE_MAX_IMAGE_RATIO
        and 0 < word_count <= TITLE_MAX_WORDS
        and block_count >= 2
        and words_per_block <= TITLE_MAX_WORDS_PER_BLOCK
        and vertical_span_ratio >= TITLE_MIN_VERTICAL_SPAN
    ):
        margin = min(1.0, (visual.whitespace_ratio - TITLE_WHITESPACE_RATIO) / (1.0 - TITLE_WHITESPACE_RATIO))
        confidence = 0.55 + 0.2 * margin + (0.15 if vertical_span_ratio >= 0.4 else 0.05) + (0.1 if block_count >= 3 else 0.0)
        return TITLE_PAGE, round(min(confidence, 0.99), 3)
    return NONE, 0.0


def decide_page(page: "PageData") -> PageCoverDecision | None:
    visual = getattr(page, "visual", None)
    if visual is None:
        return None
    from pdf_to_epub.telemetry import count_words

    word_count = sum(count_words(block.text) for block in page.text_blocks)
    ys = [value for block in page.text_blocks for value in (block.bbox[1], block.bbox[3])]
    span = (max(ys) - min(ys)) / page.height if ys and page.height else 0.0
    kind, confidence = classify_page_metrics(visual, word_count, len(page.text_blocks), span)
    return PageCoverDecision(
        page_number=page.page_number,
        kind=kind,
        confidence=confidence,
        word_count=word_count,
        block_count=len(page.text_blocks),
        image_ratio=visual.graphic_ratio,
        nonwhite_ratio=visual.nonwhite_ratio,
        whitespace_ratio=visual.whitespace_ratio,
    )


@dataclass(frozen=True)
class CoverDetection:
    info: CoverInfo
    cover_page: int | None
    title_page: int | None


def detect_cover(pages: Sequence["PageData"]) -> CoverDetection:
    """Find a graphic cover and a title page among the leading pages.

    A candidate only counts while every earlier page is blank or is the cover,
    and only when some later page carries content, so a one-page document or
    an interior illustration is never taken out of the body.
    """
    from pdf_to_epub.language import is_chapter_heading

    decisions = [decision for page in pages[:CANDIDATE_PAGES] if (decision := decide_page(page)) is not None]
    by_page = {d.page_number: d for d in decisions}
    last_content = max((p.page_number for p in pages if p.text_blocks or p.tables), default=0)
    cover = title = None
    for page in pages[:CANDIDATE_PAGES]:
        decision = by_page.get(page.page_number)
        if decision is None or page.page_number >= last_content or page.tables:
            break
        if decision.kind == COVER_IMAGE and cover is None and title is None:
            cover = decision
            continue
        if decision.kind == TITLE_PAGE and not any(is_chapter_heading(b.text) for b in page.text_blocks):
            title = decision
            break
        if page.text_blocks:
            break
    if cover is None and title is None:
        return CoverDetection(CoverInfo(NONE, 0.0, None, tuple(decisions)), None, None)
    primary = cover or title
    assert primary is not None
    info = CoverInfo(primary.kind, primary.confidence, primary.page_number, tuple(decisions))
    return CoverDetection(info, cover.page_number if cover else None, title.page_number if title else None)


_IMPRINT_RE = re.compile(r"\b(press|publishers?|publishing|publications|books|editions?|printing|university|copyright|(?:1[5-9]|20)\d\d)\b|©", re.IGNORECASE)
_BY_RE = re.compile(r"^(by|edited by|translated by|written by)\b", re.IGNORECASE)


def parse_title_page(page: "PageData") -> TitlePage:
    """Map a typographic title page onto title / subtitle / author / imprint roles."""
    lines: list[tuple[str, float, float]] = []
    for block in page.text_blocks:
        if not block.lines and block.text.strip():
            lines.append((" ".join(strip_markup(block.text).split()), round(block.max_font_size * 2) / 2, block.bbox[1]))
        for line in block.lines:
            text = " ".join(normalize_invisible_separators(strip_markup(line.text)).split())
            if text:
                size = max((span.size for span in line.spans if span.text.strip()), default=block.max_font_size)
                lines.append((text, round(size * 2) / 2, line.bbox[1]))
    lines.sort(key=lambda item: item[2])
    if not lines:
        return TitlePage(page.page_number, "")

    def is_imprint(item) -> bool:
        text, _, y = item
        return y > page.height * 0.78 or bool(_IMPRINT_RE.search(text) and y > page.height * 0.5)

    imprints = [item[0] for item in lines if is_imprint(item)]
    rest = [item for item in lines if not is_imprint(item)]
    if not rest:
        rest, imprints = lines, []
    sizes = sorted({size for _, size, _ in rest}, reverse=True)
    title_lines = [text for text, size, _ in rest if size == sizes[0]]
    others = [(text, size) for text, size, _ in rest if size != sizes[0]]
    subtitle = ""
    authors: list[str] = []
    if others:
        other_sizes = sorted({size for _, size in others}, reverse=True)
        candidate = " ".join(text for text, size in others if size == other_sizes[0])
        nameish = len(candidate.split()) <= 4 and all(word[:1].isupper() for word in candidate.split())
        if len(other_sizes) >= 2 and not _BY_RE.match(candidate) and not nameish:
            subtitle = candidate
            authors = [text for text, size in others if size != other_sizes[0]]
        elif len(other_sizes) == 1 and len(candidate) > 30 and not nameish and not _BY_RE.match(candidate):
            subtitle = candidate
        else:
            authors = [text for text, _ in others]
    return TitlePage(
        page_number=page.page_number,
        title=" ".join(title_lines),
        subtitle=subtitle,
        authors=tuple(authors),
        imprints=tuple(imprints),
    )


def _encode_cover(image) -> tuple[bytes, int, int]:
    from PIL import Image, ImageOps

    image = image.convert("RGB")
    if image.width > COVER_TARGET_SIZE[0] or image.height > COVER_TARGET_SIZE[1]:
        image = ImageOps.contain(image, COVER_TARGET_SIZE, method=Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", COVER_TARGET_SIZE, "white")
    canvas.paste(image, ((COVER_TARGET_SIZE[0] - image.width) // 2, (COVER_TARGET_SIZE[1] - image.height) // 2))
    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=90, optimize=True, subsampling=0)
    return buffer.getvalue(), canvas.width, canvas.height


def render_cover_jpeg(pdf_path: str | Path, page_number: int, password: str | None = None) -> tuple[bytes, int, int]:
    """Render a PDF page as an sRGB JPEG that fits the 1600x2560 target box."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(pdf_path), password=password) if password else pdfium.PdfDocument(str(pdf_path))
    try:
        page = document[page_number - 1]
        try:
            width, height = page.get_size()
            zoom = min(COVER_TARGET_SIZE[0] / width, COVER_TARGET_SIZE[1] / height)
            image = page.render(scale=zoom).to_pil().convert("RGB")  # pyright: ignore[reportArgumentType]
        finally:
            page.close()
    finally:
        document.close()
    return _encode_cover(image)


def attach_cover_image(info: CoverInfo, pages: Sequence["PageData"], source_path: str | None, password: str | None = None) -> CoverInfo:
    """Fill ``CoverInfo.jpeg`` for a detected graphic cover."""
    if info.kind != COVER_IMAGE or info.page_number is None:
        return info
    page = next(p for p in pages if p.page_number == info.page_number)
    text = " ".join(" ".join(strip_markup(b.text).split()) for b in page.text_blocks)
    rendered = None
    if source_path and Path(source_path).is_file():
        rendered = render_cover_jpeg(source_path, info.page_number, password)
    elif page.images:
        largest = max(page.images, key=lambda i: (i.bbox[2] - i.bbox[0]) * (i.bbox[3] - i.bbox[1]))
        try:
            rendered = load_cover_image(largest.image_bytes)
        except ValueError:
            rendered = None
    if rendered is None:
        return info
    jpeg, width, height = rendered
    return replace(info, jpeg=jpeg, width=width, height=height, text=text, source="rendered")


def load_cover_image(source: str | Path | bytes) -> tuple[bytes, int, int]:
    """Normalize a user-supplied cover to an sRGB JPEG, keeping its aspect ratio."""
    from PIL import Image, ImageOps

    from pdf_to_epub.errors import MetadataError

    try:
        with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise MetadataError(f"Cannot read cover image: {error}") from None
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue(), image.width, image.height


def escape(text: str) -> str:
    return _escape(xml_safe(text))


def _wrap(text: str, limit: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in (w[i:i + limit] for w in text.split() for i in range(0, len(w), limit)):
        candidate = f"{current} {word}".strip()
        if len(candidate) > limit and current:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


_PAPER = (244, 239, 230)
_INK = (28, 25, 21)
_COVER_FONTS = (
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/Library/Fonts/Georgia.ttf",
    "C:\\Windows\\Fonts\\georgia.ttf",
)


def synthesize_cover_svg(title: str, author: str = "", subtitle: str = "") -> bytes:
    """Letterpress title page. The packaged cover is the JPEG raster of this design."""
    width, height = COVER_TARGET_SIZE
    title_lines = _wrap(title or "Untitled", 16)[:6]
    size = 148 if len(title_lines) <= 3 else 120
    y = 980 - (len(title_lines) - 1) * size * 0.55
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">',
        f"<title>{escape(title or 'Untitled')}</title>",
        f'<rect width="{width}" height="{height}" fill="#f4efe6"/>',
        '<g fill="#1c1915" font-family="Georgia, \'Liberation Serif\', serif" text-anchor="middle">',
    ]
    for index, line in enumerate(title_lines):
        parts.append(
            f'<text x="{width // 2}" y="{int(y + index * size * 1.15)}" font-size="{size}">{escape(line)}</text>'
        )
    rule_y = int(y + len(title_lines) * size * 1.15 + 36)
    parts.append(f'<line x1="{width // 2 - 180}" y1="{rule_y}" x2="{width // 2 + 180}" y2="{rule_y}" stroke="#1c1915" stroke-width="1"/>')
    if subtitle:
        for index, line in enumerate(_wrap(subtitle, 32)[:3]):
            parts.append(f'<text x="{width // 2}" y="{rule_y + 90 + index * 70}" font-size="52">{escape(line)}</text>')
    if author:
        for index, line in enumerate(_wrap(author, 28)[:2]):
            parts.append(f'<text x="{width // 2}" y="{height - 420 + index * 64}" font-size="48">{escape(line)}</text>')
    parts.append("</g></svg>")
    return "".join(parts).encode("utf-8")


def _cover_font(size: int):
    from PIL import ImageFont

    for path in _COVER_FONTS:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def synthesize_cover_jpeg(title: str, author: str = "", subtitle: str = "") -> bytes:
    """Raster letterpress cover: warm paper, one ink, one hairline, title large, author small."""
    from PIL import Image, ImageDraw

    width, height = COVER_TARGET_SIZE
    image = Image.new("RGB", (width, height), _PAPER)
    draw = ImageDraw.Draw(image)
    title_lines = _wrap(title or "Untitled", 16)[:6]
    size = 132 if len(title_lines) <= 3 else 108
    font = _cover_font(size)
    y = 820
    for line in title_lines:
        box = draw.textbbox((0, 0), line, font=font)
        draw.text(((width - (box[2] - box[0])) / 2, y), line, font=font, fill=_INK)
        y += int(size * 1.2)
    rule_y = y + 28
    draw.line((width // 2 - 180, rule_y, width // 2 + 180, rule_y), fill=_INK, width=2)
    if subtitle:
        sub = _cover_font(48)
        y = rule_y + 48
        for line in _wrap(subtitle, 32)[:3]:
            box = draw.textbbox((0, 0), line, font=sub)
            draw.text(((width - (box[2] - box[0])) / 2, y), line, font=sub, fill=_INK)
            y += 64
    if author:
        small = _cover_font(42)
        y = height - 460
        for line in _wrap(author, 28)[:2]:
            box = draw.textbbox((0, 0), line, font=small)
            draw.text(((width - (box[2] - box[0])) / 2, y), line, font=small, fill=_INK)
            y += 58
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()
