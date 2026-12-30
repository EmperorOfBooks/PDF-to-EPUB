"""Turn extracted PDF pages into a structured flow document."""

from __future__ import annotations

import bisect
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any, Sequence

import ftfy

from pdf_to_epub import rust_bridge
from pdf_to_epub.config import (
    BARE_NUMBER_RE,
    BOLD_RATIO_THRESHOLD,
    DEFAULT_LANGUAGE,
    FONT_SIZE_HEADLINE_DELTA,
    FONT_SIZE_HEADLINE_MULTIPLIER,
    PARAGRAPH_X_TOLERANCE,
    TERMINAL_PUNCTUATION,
)
from pdf_to_epub.cover import COVER_IMAGE, attach_cover_image, detect_cover, parse_title_page
from pdf_to_epub.extractor import ExtractedDocument, OutlineEntry, PageData, TableData, TextBlockData
from pdf_to_epub.inline import (
    LEADING_MARKER_RE,
    LINK_START_RE,
    NOTE_MARKER_RE,
    NOTE_RE,
    PAGE_RE,
    SUP_TOKEN_RE,
    link_note_refs,
    normalize_marker,
    page_break,
    strip_markup,
)
from pdf_to_epub.language import hyphenator_for, is_chapter_heading, is_chapter_label, is_rtl_language, is_rtl_text
from pdf_to_epub.layout import LayoutAnalyzer, in_band
from pdf_to_epub.model import (  # noqa: F401  (re-exported)
    BBox,
    ChapterContent,
    CleanedDocument,
    FlowImageUnit,
    FlowNoteUnit,
    FlowTableUnit,
    FlowTextUnit,
    FlowUnit,
)
from pdf_to_epub.telemetry import ConversionStats

VERSE_CENTER_TOLERANCE = 0.04
VERSE_MIN_RAGGED_SPREAD = 0.04
VERSE_MAX_LINE_WIDTH = 0.72
COPYRIGHT_SEARCH_PAGES = 12
CAPTION_RE = re.compile(
    r"^(?:fig(?:ure)?|abb(?:ildung)?|ilustraci[oó]n|figura|image|plate|chart|diagram|map|photo|exhibit|рис(?:унок)?|图|図)\.?\s*(?:\d|[IVX]+\b|[A-Z]?\d)",
    re.IGNORECASE,
)
ENDNOTES_RE = re.compile(r"^(?:end\s?notes|notes|notes and references|anmerkungen|notas|примечания)$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^(?:[•◦▪●■‣]\s*|\(?\d{1,2}[.)]\s)")
_FORMULA_RE = re.compile(r"[=∑∫∏{}]|[∗∑∫∏]\s*[†‡]?$")
_TRAILING_HYPHEN = re.compile(r"(?<=[^\W\d_])[-\u00ad\u2010]([\ue001-\ue00e]*)$")


@dataclass(frozen=True)
class FlowLineUnit:
    kind: str
    text: str
    y: float
    x: float
    page_number: int
    font_size: float
    bold_ratio: float
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    is_chapter_heading: bool = False
    lines: int = 1


Element = FlowLineUnit | FlowImageUnit | FlowTableUnit


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", strip_markup(text).casefold())


def _numeric(cell: str) -> bool:
    return bool(re.fullmatch(r"[\s$€£%+\-–.,:/()\d]+", cell)) and any(ch.isdigit() for ch in cell)


def looks_like_header(rows: Sequence[Sequence[object]]) -> bool:
    """Infer a header row only when a label row sits above numeric data."""
    from pdf_to_epub.model import cell_text

    plain_rows: list[list[str]] = []
    for row in rows:
        plain_rows.append([c if isinstance(c, str) else cell_text(c) for c in row])  # type: ignore[arg-type]
    if len(plain_rows) < 2 or any(not c.strip() or _numeric(c) for c in plain_rows[0]):
        return False
    body = [c for row in plain_rows[1:] for c in row if c.strip()]
    return bool(body) and sum(_numeric(c) for c in body) >= len(body) * 0.4


class PdfCleaner:
    def __init__(
        self,
        layout: LayoutAnalyzer | None = None,
        stats: ConversionStats | None = None,
        ocr_heuristics: bool = False,
        language: str | None = None,
        password: str | None = None,
    ) -> None:
        self.layout = layout or LayoutAnalyzer()
        self.language = language or DEFAULT_LANGUAGE
        self._explicit_language = language
        self.hyphenator = hyphenator_for(self.language)
        self.stats = stats
        self.ocr_heuristics = ocr_heuristics
        self._password = password
        self._note_counter = 0
        self._rtl = False
        self._decorative: set[str] = set()
        self._pending_notes: list[tuple[int, str, str]] = []

    def _drop(self, page: PageData, bbox: BBox | None, reason: str, text: str = "", whole_page: bool = False) -> None:
        if self.stats is not None:
            self.stats.drop(page.page_number, bbox or (0.0, 0.0, page.width, page.height), reason, text, whole_page)

    # ------------------------------------------------------------------ document

    def clean(self, document: ExtractedDocument) -> CleanedDocument:
        self._note_counter = 0
        self._pending_notes = []
        sample = " ".join(b.text for p in document.pages[:40] for b in p.text_blocks)
        if document.rtl is not None:
            self._rtl = document.rtl
        else:
            self._rtl = is_rtl_text(sample) or is_rtl_language(self._explicit_language or document.metadata.language)

        body = self.layout.analyze(document.pages).body_font_size
        repeated = self.layout.repeated_margin_texts(document.pages, body)
        self._decorative = self._decorative_images(document.pages)

        detection = detect_cover(document.pages)
        cover = attach_cover_image(detection.info, document.pages, document.source_path, self._password)
        cover_page = detection.cover_page if cover.kind == COVER_IMAGE and cover.jpeg else None
        if self.stats is not None:
            self.stats.cover = cover.to_report()
            self.stats.layout_engine = "rust" if rust_bridge.is_rust_available() else "python"

        title_page = None
        flow_pages: list[PageData] = []
        prepared: list[tuple[list[Element], list[FlowNoteUnit]]] = []
        for page in document.pages:
            if page.page_number == cover_page:
                self._drop(page, None, "cover_page", self._page_text(page), whole_page=True)
            elif page.page_number == detection.title_page:
                title_page = parse_title_page(page)
            else:
                flow_pages.append(page)
                prepared.append(self._page_elements(page, body, repeated))

        import time
        order_started = time.perf_counter()
        orders = self.layout.batch_order(
            [([e.bbox for e in elements], page.width) for page, (elements, _) in zip(flow_pages, prepared)], self._rtl
        )
        if self.stats is not None:
            self.stats.stage_durations["order"] = round(time.perf_counter() - order_started, 3)
        page_items: list[tuple[PageData, list[FlowUnit]]] = []
        for page, (elements, notes), order in zip(flow_pages, prepared, orders):
            ordered = [elements[i] for i in order]
            if page.page_number <= COPYRIGHT_SEARCH_PAGES and self._is_copyright_page(page):
                page_items.append((page, self._copyright_items(page, ordered, body) + notes))
            else:
                page_items.append((page, self._assemble(page, ordered, body) + notes))

        outline = [e for e in document.outline if any(p.page_number == e.page_number for p, _ in page_items)]
        if len(outline) >= 2 or (outline and len(document.outline) == 1 and len(page_items) > 1):
            chapters = self._split_by_outline(page_items, outline)
            source = "outline"
        else:
            chapters = self._split_by_headings(page_items)
            source = "headings"
        if self.stats is not None:
            self.stats.structure_source = source
        chapters = self._link_endnotes(chapters)
        chapters = self._link_displaced_notes(chapters)
        chapters = self._continue_notes(chapters)
        chapters = self._describe_figures(chapters)
        if not chapters and title_page is None:
            chapters = [ChapterContent("Chapter 1", ())]
        return CleanedDocument(
            chapters=tuple(chapters),
            cover=cover,
            title_page=title_page,
            created=document.created,
            metadata=document.metadata,
            page_labels={p.page_number: p.label for p in document.pages if p.label},
            rtl=self._rtl,
        )

    @staticmethod
    def _page_text(page: PageData) -> str:
        return "\n".join(block.text for block in page.text_blocks)

    # ------------------------------------------------------------------ structure

    def _rank_levels(self, page_items: list[tuple[PageData, list[FlowUnit]]], top: int = 1) -> dict[float, int]:
        """Map distinct heading sizes, largest first, onto heading levels."""
        headings: list[FlowTextUnit] = []
        for _, items in page_items:
            for before, i in zip([None, *items], items):
                if not (isinstance(i, FlowTextUnit) and i.kind == "heading") or i.anchor == "copyright":
                    continue
                if isinstance(before, FlowTextUnit) and before.kind == "heading" and is_chapter_label(strip_markup(before.text), self.language):
                    continue  # a chapter's subtitle does not take a rank of its own
                headings.append(i)
        has_chapters = any(h.is_chapter_heading for h in headings)
        if has_chapters and top == 1:
            top = 2
        pool = [h.font_size for h in headings if not h.is_chapter_heading]
        sizes: list[float] = []
        for size in sorted(set(pool), reverse=True):
            if not sizes or sizes[-1] - size >= 0.9:
                sizes.append(size)
        return {s: min(3, top + next(n for n, r in enumerate(sizes) if r - s < 0.9)) for s in pool}

    def _split_by_headings(self, page_items: list[tuple[PageData, list[FlowUnit]]]) -> list[ChapterContent]:
        # Only the largest size-detected headings open chapters; smaller ones are sections.
        def size_only(i: FlowUnit) -> bool:
            return (isinstance(i, FlowTextUnit) and i.kind == "heading" and i.is_chapter_heading and i.anchor != "copyright"
                    and not BARE_NUMBER_RE.match(strip_markup(i.text)) and not is_chapter_heading(strip_markup(i.text), self.language))
        sizes = [i.font_size for _, items in page_items for i in items if isinstance(i, FlowTextUnit) and size_only(i)]
        largest = max(sizes, default=0.0)
        smaller = [s for s in sizes if largest - s >= 0.9]
        if len(sizes) - len(smaller) == 1 and len(smaller) >= 3:
            largest = max(smaller)  # a lone oversized heading is the document title
        page_items = [(p, [replace(i, is_chapter_heading=False) if isinstance(i, FlowTextUnit) and size_only(i)
                           and largest - i.font_size >= 0.9 else i for i in items]) for p, items in page_items]
        ranks = self._rank_levels(page_items)
        builder = _ChapterBuilder(self)
        for page, items in page_items:
            if self._is_copyright_items(items):
                builder.start("Copyright", force=True)
                builder.extend(items)
                builder.close("Front Matter")
                continue
            for item in items:
                if isinstance(item, FlowTextUnit) and item.kind == "heading":
                    level = 1 if item.is_chapter_heading else ranks.get(item.font_size, 2)
                    item = replace(item, level=level)
                    if builder.accepts_subtitle(item):
                        builder.add_subtitle(item)
                        continue
                    if level == 1 and (item.is_chapter_heading or builder.has_body()):
                        builder.start(item.text)
                        item = replace(item, is_chapter_heading=True)
                builder.add(item)
        return builder.finish()

    def _split_by_outline(self, page_items: list[tuple[PageData, list[FlowUnit]]], outline: list[OutlineEntry]) -> list[ChapterContent]:
        # A single wrapping root entry (often the book title) is skipped.
        base = min(e.level for e in outline)
        parents = sum(a.level == base and b.level > base for a, b in zip(outline, outline[1:]))
        roots = sum(e.level == base for e in outline)
        nested = sum(e.level == base + 1 for e in outline)
        if parents == 1 and (roots == 1 or (roots <= 3 and nested >= 6)):
            base += 1
        ranks = self._rank_levels(page_items, top=2)
        by_page: dict[int, list[OutlineEntry]] = {}
        for entry in outline:
            by_page.setdefault(entry.page_number, []).append(entry)

        builder = _ChapterBuilder(self)
        for page, items in page_items:
            content = [i for i in items if not isinstance(i, FlowNoteUnit)]
            notes = [i for i in items if isinstance(i, FlowNoteUnit)]
            marks: dict[int, list[tuple[OutlineEntry, bool]]] = {}
            cursor = 0
            for entry in by_page.get(page.page_number, []):
                index, matched = self._locate(entry, content, cursor, page)
                marks.setdefault(index, []).append((entry, matched))
                cursor = index + (1 if matched else 0)
            for index in range(len(content) + 1):
                item = content[index] if index < len(content) else None
                for entry, matched in marks.get(index, []):
                    level = max(1, min(3, entry.level - base + 1))
                    if level == 1:
                        builder.start(entry.title, force=True)
                    if matched and isinstance(item, FlowTextUnit):
                        item = replace(item, kind="heading", level=level, is_chapter_heading=level == 1)
                    elif level == 1 or not any(isinstance(c, FlowTextUnit) and c.kind == "heading" for c in content[index:index + 1]):
                        builder.add(FlowTextUnit("heading", entry.title, 0.0, page.page_number, 18.0, 1.0, level, level == 1))
                if item is None:
                    continue
                if isinstance(item, FlowTextUnit) and item.kind == "heading" and not any(m for _, m in marks.get(index, [])):
                    item = replace(item, level=ranks.get(item.font_size, 2), is_chapter_heading=False)
                    if builder.accepts_subtitle(item):
                        builder.add_subtitle(item)
                        continue
                builder.add(item)
            builder.extend(notes)
        return self._rehome_notes(builder.finish())

    @staticmethod
    def _rehome_notes(chapters: list[ChapterContent]) -> list[ChapterContent]:
        """Move each footnote into the chapter that holds its reference."""
        home = {int(m.group(1)): n for n, c in enumerate(chapters) for i in c.items
                if isinstance(i, FlowTextUnit) for m in NOTE_RE.finditer(i.text)}
        out: list[list[FlowUnit]] = [[] for _ in chapters]
        for n, chapter in enumerate(chapters):
            for item in chapter.items:
                out[home.get(item.note_id, n) if isinstance(item, FlowNoteUnit) else n].append(item)
        return [replace(c, items=tuple(items)) for c, items in zip(chapters, out)]

    @staticmethod
    def _locate(entry: OutlineEntry, content: Sequence[FlowUnit], cursor: int, page: PageData) -> tuple[int, bool]:
        wanted = _key(entry.title)
        best: tuple[int, int] | None = None
        for index in range(cursor, len(content)):
            item = content[index]
            if not isinstance(item, FlowTextUnit) or len(item.text) > 200:
                continue
            have = _key(item.text)
            if not have or not wanted:
                continue
            if have == wanted:
                return index, True
            if best is None and min(len(have), len(wanted)) >= 3 and (wanted.startswith(have) or have.startswith(wanted) or wanted.endswith(have)
                                                 or (have.endswith(wanted) and len(have) - len(wanted) <= 6)):
                best = (index, 1)
        if best is not None:
            return best[0], True
        if entry.top is not None and entry.top > page.height * 0.15:
            for index in range(cursor, len(content)):
                if content[index].y >= entry.top - 12:
                    return index, False
        return cursor, False

    # ------------------------------------------------------------------ page elements

    @staticmethod
    def _decorative_images(pages: Sequence[PageData]) -> set[str]:
        """Identical images repeated in the margin band of several pages (header logos)."""
        seen: Counter[str] = Counter()
        for page in pages:
            seen.update({
                hashlib.sha1(i.image_bytes).hexdigest() for i in page.images
                if in_band(i.bbox, page.height, 0.15) and (i.bbox[3] - i.bbox[1]) < page.height * 0.12
            })
        return {digest for digest, n in seen.items() if n >= 3}

    def _page_elements(self, page: PageData, body: float, repeated: set[str]) -> tuple[list[Element], list[FlowNoteUnit]]:
        elements: list[Element] = []
        kept: list[TextBlockData] = []
        tables = [t for t in page.tables if self._table_is_complete(t, page)]
        for block in page.text_blocks:
            text = self._normalize_text(block.text)
            if not text:
                continue
            cx, cy = (block.bbox[0] + block.bbox[2]) / 2, (block.bbox[1] + block.bbox[3]) / 2
            if any(t.bbox[0] <= cx <= t.bbox[2] and t.bbox[1] <= cy <= t.bbox[3] for t in tables):
                continue
            if self.layout.is_page_number(page, block, body):
                self._drop(page, block.bbox, "page_number", block.text)
            elif self.layout.is_running_head(page, block, body, repeated):
                self._drop(page, block.bbox, "running_header_footer", block.text)
            elif self._is_noise_text(text):
                self._drop(page, block.bbox, "ocr_noise", block.text)
            else:
                x0, y0, x1, y1 = block.bbox
                if len(text) > 4 and (y1 - y0) > (x1 - x0) * 2 > 0 and self.stats is not None:
                    self.stats.warn(
                        f"Rotated or vertical text on page {page.page_number} was kept in reading order."
                    )
                kept.append(block)

        notes, note_blocks, refs = self._collect_notes(page, kept, body)
        used: set[str] = set()
        for block in kept:
            if id(block) in note_blocks:
                continue
            size = block.max_font_size or body
            common: dict[str, Any] = dict(y=float(block.bbox[1]), x=float(block.bbox[0]), page_number=page.page_number,
                                          font_size=size, bold_ratio=block.bold_ratio, bbox=block.bbox, lines=max(1, len(block.lines)))
            if block.is_code:
                elements.append(self._code_element(page, block, body))
                continue
            lines = [self._normalize_text(link_note_refs(line.markup or line.text, refs, used)) for line in block.lines]
            text = self._join_block_lines([line for line in lines if line]) if any(lines) else self._normalize_text(block.text)
            chapter = self._heading_info(block, body, page.height)
            if chapter is not None:
                plain = self._clean_heading_text(strip_markup(text))
                if not (NOTE_RE.search(text) or LINK_START_RE.search(text)):
                    text = plain
                elements.append(FlowLineUnit("heading", text, is_chapter_heading=chapter, **common))
            else:
                elements.append(FlowLineUnit("line", text, **common))

        for image in page.images:
            area = max(0.0, image.bbox[2] - image.bbox[0]) * max(0.0, image.bbox[3] - image.bbox[1])
            coverage = area / (page.width * page.height) if page.width * page.height else 0.0
            if coverage >= 0.85 and len(self._page_text(page)) > 200:
                self._drop(page, image.bbox, "scan_background")
                continue
            if self._decorative and in_band(image.bbox, page.height, 0.15) and hashlib.sha1(image.image_bytes).hexdigest() in self._decorative:
                self._drop(page, image.bbox, "decorative_image")
                continue
            elements.append(FlowImageUnit(
                "image", (image.bbox[1] + image.bbox[3]) / 2.0, page.page_number, image.image_bytes, image.extension,
                image.alt, (image.bbox[0] + image.bbox[2]) / 2.0, image.bbox, image.native_width, image.native_height,
                self.layout.is_full_width_image(page, image.bbox), is_vector=image.is_vector,
            ))
        for table in tables:
            elements.append(FlowTableUnit("table", table.bbox[1], page.page_number, table.rows, table.bbox, table.bbox[0],
                                          looks_like_header(table.rows)))
        return elements, notes

    @staticmethod
    def _table_is_complete(table: TableData, page: PageData) -> bool:
        """Use a detected table only if it holds all the text of the blocks it replaces."""
        x0, y0, x1, y1 = table.bbox
        inside = "".join(b.text for b in page.text_blocks
                         if x0 <= (b.bbox[0] + b.bbox[2]) / 2 <= x1 and y0 <= (b.bbox[1] + b.bbox[3]) / 2 <= y1)
        from pdf_to_epub.model import cell_text
        cells = "".join(cell_text(c) if not isinstance(c, str) else c for row in table.rows for c in row)
        return not (Counter(_key(inside)) - Counter(_key(cells)))

    def _heading_info(self, block: TextBlockData, body: float, page_height: float) -> bool | None:
        """None for body text, otherwise whether the heading opens a chapter."""
        text = self._normalize_text(block.text)
        if len(text) > 120 or len(block.lines) > 4 or CAPTION_RE.match(text):
            return None
        x0, y0, x1, y1 = block.bbox
        if len(text) > 4 and y1 - y0 > (x1 - x0) * 2 > 0:
            return None  # rotated margin text
        size = block.max_font_size
        larger = size >= body + FONT_SIZE_HEADLINE_DELTA or size >= body * FONT_SIZE_HEADLINE_MULTIPLIER
        bold = len(text) <= 80 and block.bold_ratio >= BOLD_RATIO_THRESHOLD and len(block.lines) <= 2 and not text.endswith((".", ",", ";", ":"))
        emphasized = larger or bold
        if self.ocr_heuristics and re.match(r"^chapter\s+(?:1?&|s)(?=\s|$)", text, re.IGNORECASE):
            return True
        if is_chapter_heading(text, self.language, emphasized):
            return True
        if BARE_NUMBER_RE.match(text):
            return True if larger else None
        if not any(ch.isalnum() for ch in text) or _FORMULA_RE.search(text):
            return None
        if not larger and len(text) > 60 and ". " in text:
            return None  # a run-in bold lead-in, not a heading
        if larger:
            return len(text) < 60 and size >= body * 1.5 and block.bbox[1] < page_height * 0.35
        return False if bold else None

    # ------------------------------------------------------------------ assembly

    def _page_items(self, page: PageData, body: float, repeated: set[str]) -> list[FlowUnit]:
        elements, notes = self._page_elements(page, body, repeated)
        order = self.layout.order([e.bbox for e in elements], page.width, self._rtl)
        return self._assemble(page, [elements[i] for i in order], body) + notes

    def _find_captions(self, elements: list[Element], body: float) -> dict[int, tuple[int, str]]:
        """image index -> (caption index, caption text)."""
        found: dict[int, tuple[int, str]] = {}
        taken: set[int] = set()
        for index, image in enumerate(elements):
            if not isinstance(image, FlowImageUnit):
                continue
            for other in (index + 1, index - 1):
                if not 0 <= other < len(elements) or other in taken:
                    continue
                cand = elements[other]
                if not isinstance(cand, FlowLineUnit) or cand.kind not in ("line", "heading"):
                    continue
                gap = cand.bbox[1] - image.bbox[3] if other > index else image.bbox[1] - cand.bbox[3]
                overlap = min(cand.bbox[2], image.bbox[2]) - max(cand.bbox[0], image.bbox[0])
                if overlap <= 0 or gap < -body or gap > body * 3:
                    continue
                plain = strip_markup(cand.text)
                labelled = bool(CAPTION_RE.match(plain))
                italic = cand.text.startswith("\ue003") and cand.text.endswith("\ue004") and cand.text.count("\ue003") == 1
                small = (other > index and cand.kind == "line" and (cand.font_size <= body * 0.95 or italic)
                         and gap <= body * 2 and len(plain) <= 300)
                if labelled or small:
                    found[index] = (other, cand.text)
                    taken.add(other)
                    break
        return found

    def _assemble(self, page: PageData, ordered: list[Element], body: float) -> list[FlowUnit]:
        captions = self._find_captions(ordered, body)
        consumed = {c for c, _ in captions.values()}
        elements: list[Element] = []
        for index, element in enumerate(ordered):
            if index in consumed:
                continue
            if index in captions and isinstance(element, FlowImageUnit):
                # Pull following wrapped caption lines into the caption.
                at, text = captions[index]
                last = ordered[at]
                while isinstance(last, FlowLineUnit) and at + 1 < len(ordered) and at > index:
                    nxt = ordered[at + 1]
                    if not (isinstance(nxt, FlowLineUnit) and nxt.kind == "line" and abs(nxt.font_size - last.font_size) < 0.3
                            and nxt.font_size < body and 0 <= nxt.bbox[1] - last.bbox[3] < nxt.font_size * 0.8):
                        break
                    at += 1
                    consumed.add(at)
                    text, last = self._join(text, nxt.text), nxt
                element = replace(element, caption=text, alt=element.alt or strip_markup(text))
            elements.append(element)
        elements = self._group_verse(elements, page)
        edges = self.layout.column_edges([e.bbox for e in elements], page.width) if len(elements) > 1 else []

        def column(x: float) -> int:
            return max(0, bisect.bisect_right(edges, x + 1) - 1)

        items: list[FlowUnit] = []
        run: list[FlowLineUnit] = []
        text = ""

        def flush() -> None:
            nonlocal text
            if run:
                items.append(FlowTextUnit("paragraph", text.strip(), run[0].y, page.page_number,
                                          max(r.font_size for r in run), max(r.bold_ratio for r in run)))
                run.clear()
            text = ""

        previous: Element | None = None
        for element in elements:
            if not isinstance(element, FlowLineUnit):
                flush()
                items.append(element)
            elif element.kind == "heading":
                flush()
                last = items[-1] if items else None
                if (isinstance(previous, FlowLineUnit) and previous.kind == "heading" and isinstance(last, FlowTextUnit)
                        and abs(previous.font_size - element.font_size) < 0.3
                        and 0 <= element.bbox[1] - previous.bbox[3] < element.font_size * 0.8
                        and not is_chapter_label(strip_markup(last.text), self.language)
                        and not BARE_NUMBER_RE.match(strip_markup(last.text))
                        and not is_chapter_heading(strip_markup(element.text), self.language)):
                    items[-1] = replace(last, text=self._join(last.text, element.text))
                else:
                    items.append(FlowTextUnit("heading", element.text, element.y, page.page_number, element.font_size,
                                              element.bold_ratio, 1 if element.is_chapter_heading else 2, element.is_chapter_heading))
            elif element.kind in ("verse", "code"):
                flush()
                last = items[-1] if items else None
                if element.kind == "code" and isinstance(last, FlowTextUnit) and last.kind == "code":
                    items[-1] = replace(last, text=last.text + "\n" + element.text)
                else:
                    items.append(FlowTextUnit(element.kind, element.text, element.y, page.page_number, element.font_size, element.bold_ratio))
            else:
                if run and self._continues(run[-1], element, text, column(run[-1].x) == column(element.x)):
                    text = self._join(text, element.text)
                else:
                    flush()
                    text = element.text
                run.append(element)
            previous = element
        flush()
        return items

    def _continues(self, prev: FlowLineUnit, cur: FlowLineUnit, text: str, same_column: bool) -> bool:
        before, after = strip_markup(text).rstrip(), strip_markup(cur.text).lstrip()
        if not same_column or cur.bbox[1] < prev.bbox[1] - prev.font_size:
            return False
        shift = (cur.bbox[2] - prev.bbox[2]) if self._rtl else (prev.bbox[0] - cur.bbox[0])
        # shift > 0: the new line starts further out (end of a first-line indent).
        if shift < -PARAGRAPH_X_TOLERANCE or shift > max(PARAGRAPH_X_TOLERANCE, prev.font_size * 3):
            return False
        if cur.bbox[1] - prev.bbox[3] > max(prev.font_size, 8.0) * 1.6:
            return False
        if abs(cur.font_size - prev.font_size) > 1.5 or _BULLET_RE.match(after):
            return False
        if prev.bbox[1] - 2 <= cur.bbox[1] <= prev.bbox[3] - 2 and cur.bbox[0] >= prev.bbox[2]:
            return False
        if shift > prev.font_size * 0.8 and _BULLET_RE.match(before) and cur.bbox[1] - prev.bbox[3] > prev.font_size * 0.8:
            return False
        if shift < -prev.font_size * 0.8 and before.endswith(TERMINAL_PUNCTUATION):
            return False
        return after[:1].islower() or not before.rstrip("\"'”’»)").endswith(TERMINAL_PUNCTUATION)

    def _join(self, left: str, right: str, marker: str = "") -> str:
        """Join two fragments, resolving end-of-line hyphenation."""
        match = _TRAILING_HYPHEN.search(left)
        if match:
            head = re.search(r"[^\W\d_]+$", strip_markup(left[: match.start()]))
            tail = re.match(r"[^\W\d_]+", strip_markup(right))
            if head and tail and self._is_hyphenation(head.group(0), tail.group(0)):
                return left[: match.start()] + match.group(1) + marker + right
            if head and tail:
                return left + marker + right
        return f"{left} {marker}{right}"

    def _is_hyphenation(self, head: str, tail: str) -> bool:
        if not tail[0].islower():
            return False
        if self.hyphenator is None:
            return True
        word = (head + tail).lower()
        positions = self.hyphenator.positions(word)
        # Accept the dictionary break, or any break in a word the dictionary can split at all.
        return len(head) in positions or bool(positions)

    def _join_block_lines(self, lines: list[str]) -> str:
        joined = lines[0]
        for line in lines[1:]:
            joined = self._join(joined, line)
        return joined

    def merge_across_pages(self, prev: FlowUnit, item: FlowUnit) -> FlowUnit | None:
        if isinstance(prev, FlowTableUnit) and isinstance(item, FlowTableUnit):
            return self._join_tables(prev, item)
        if not (isinstance(prev, FlowTextUnit) and isinstance(item, FlowTextUnit)) or not item.text:
            return None
        breaks = PAGE_RE.findall(prev.text)
        if (int(breaks[-1]) if breaks else prev.page_number) >= item.page_number:
            return None
        before = strip_markup(prev.text).rstrip().rstrip("\"'”’»)").rstrip()
        after = strip_markup(item.text).lstrip()
        if prev.kind == "heading" and item.kind == "heading" and abs(prev.font_size - item.font_size) < 0.6:
            if before.endswith((*TERMINAL_PUNCTUATION, ":")) or is_chapter_heading(before, self.language):
                return None
            return replace(prev, text=self._join(prev.text, item.text, page_break(item.page_number)))
        if prev.kind == "verse" and item.kind == "verse":
            return replace(prev, text=prev.text.rstrip() + "\n" + page_break(item.page_number) + item.text)
        if prev.kind == "list_item" and item.kind in ("list_item", "paragraph") and not _BULLET_RE.match(after):
            if before.endswith((*TERMINAL_PUNCTUATION, ":")) and item.kind == "list_item":
                return None
            if item.kind == "list_item" and not after[:1].islower():
                return None
            if item.kind == "paragraph" and not (after[:1].islower() or _TRAILING_HYPHEN.search(prev.text)):
                return None
            return replace(prev, text=self._join(prev.text, item.text, page_break(item.page_number)))
        if prev.kind != "paragraph" or item.kind != "paragraph":
            return None
        hyphenated = bool(_TRAILING_HYPHEN.search(prev.text))
        if before.endswith((*TERMINAL_PUNCTUATION, ":")) and not hyphenated:
            return None
        joined = self._join(prev.text, item.text)
        # Keep a rejoined word whole; the page marker follows it.
        marker = page_break(item.page_number)
        if hyphenated and marker not in joined:
            return replace(prev, text=joined + marker)
        return replace(prev, text=self._join(prev.text, item.text, marker))

    @staticmethod
    def _join_tables(prev: FlowTableUnit, item: FlowTableUnit) -> FlowTableUnit | None:
        """A table that continues on the next page becomes one table."""
        if prev.page_number >= item.page_number or not prev.rows or not item.rows:
            return None
        if len(prev.rows[0]) != len(item.rows[0]):
            return None
        rows = list(prev.rows)
        incoming = list(item.rows)
        if incoming and rows and incoming[0] == rows[0]:
            incoming = incoming[1:]
        if not incoming:
            return prev
        return replace(prev, rows=tuple([*rows, *incoming]))

    @staticmethod
    def _group_verse(
        elements: Sequence[FlowLineUnit | FlowImageUnit | FlowTableUnit], page: PageData
    ) -> list[FlowLineUnit | FlowImageUnit | FlowTableUnit]:
        """Collapse runs of centered, ragged short lines (poems, epigraphs, dedications) into verse units."""

        def is_line(element: Any) -> bool:
            return isinstance(element, FlowLineUnit) and element.kind == "line" and element.bbox[2] > element.bbox[0]

        def is_verse_run(run: list[FlowLineUnit]) -> bool:
            if len(run) < 2:
                return False
            centers = [(line.bbox[0] + line.bbox[2]) / 2.0 for line in run]
            lefts = [line.bbox[0] for line in run]
            rights = [line.bbox[2] for line in run]
            tolerance = page.width * VERSE_CENTER_TOLERANCE
            return (
                all(abs(center - page.width / 2.0) <= tolerance for center in centers)
                and max(centers) - min(centers) <= tolerance
                and max(lefts) - min(lefts) >= page.width * VERSE_MIN_RAGGED_SPREAD
                and max(rights) - min(rights) >= page.width * VERSE_MIN_RAGGED_SPREAD
                and all(right - left <= page.width * VERSE_MAX_LINE_WIDTH for left, right in zip(lefts, rights))
            )

        grouped: list[FlowLineUnit | FlowImageUnit | FlowTableUnit] = []
        index = 0
        while index < len(elements):
            if not is_line(elements[index]):
                grouped.append(elements[index])
                index += 1
                continue
            end = index
            while end < len(elements) and is_line(elements[end]):
                end += 1
            run: list[FlowLineUnit] = [el for el in elements[index:end] if isinstance(el, FlowLineUnit)]
            if is_verse_run(run):
                grouped.append(
                    FlowLineUnit(
                        kind="verse",
                        text="\n".join(line.text for line in run),
                        y=run[0].y,
                        x=min(line.x for line in run),
                        page_number=run[0].page_number,
                        font_size=max(line.font_size for line in run),
                        bold_ratio=max(line.bold_ratio for line in run),
                        bbox=(
                            min(line.bbox[0] for line in run),
                            run[0].bbox[1],
                            max(line.bbox[2] for line in run),
                            run[-1].bbox[3],
                        ),
                    )
                )
            else:
                grouped.extend(run)
            index = end
        return grouped

    def _code_element(self, page: PageData, block: TextBlockData, body: float) -> FlowLineUnit:
        lines: list[str] = []
        for line in block.lines:
            pitch = (line.bbox[2] - line.bbox[0]) / max(len(line.text), 1)
            indent = int(round((line.bbox[0] - block.bbox[0]) / pitch)) if pitch > 0 else 0
            lines.append(" " * max(0, min(indent, 80)) + line.text.rstrip())
        return FlowLineUnit("code", "\n".join(lines) or block.text, float(block.bbox[1]), float(block.bbox[0]),
                            page.page_number, block.max_font_size or body, 0.0, block.bbox)

    # ------------------------------------------------------------------ notes

    def _collect_notes(self, page: PageData, blocks: list[TextBlockData], body: float) -> tuple[list[FlowNoteUnit], set[int], dict[str, int]]:
        """Pair small note blocks in the lower page with superscript markers above them."""
        candidates: list[tuple[list[TextBlockData], str, list[str]]] = []
        references: set[str] = set()
        for block in sorted(blocks, key=lambda b: b.bbox[1]):
            small = 0 < block.max_font_size <= body * 0.95
            lower = block.bbox[1] >= page.height * 0.55 and bool(block.lines)
            marked = bool(block.lines) and LEADING_MARKER_RE.match(block.text.strip())
            # A note may open the page, above the reference that points at it.
            top_note = bool(marked) and small and block.bbox[1] < page.height * 0.25
            if (lower or top_note) and (small or block.lines[0].starts_with_sup) and marked:
                for line in block.lines:
                    match = LEADING_MARKER_RE.match(line.text.strip())
                    markup = line.markup or line.text
                    if match:
                        candidates.append(([block], match.group(1), [self._strip_leading_marker(markup)]))
                    else:
                        candidates[-1][2].append(markup)
                continue
            if lower and small and candidates:
                last = candidates[-1][0][-1]
                if 0 <= block.bbox[1] - last.bbox[3] < body and abs(block.max_font_size - last.max_font_size) < 0.5:
                    candidates[-1][0].append(block)
                    candidates[-1][2].extend(line.markup or line.text for line in block.lines)
                    continue
            for line in block.lines:
                references.update(line.sup_tokens)
        keys = [normalize_marker(marker) for _, marker, _ in candidates]
        if not keys or len(set(keys)) != len(keys):
            return [], set(), {}
        units, ids, mapping = [], set(), {}
        for (group, marker, parts), key in zip(candidates, keys):
            text = self._join_block_lines([self._normalize_text(p) for p in parts])
            if not strip_markup(text).strip():
                continue
            if key not in references:
                # Keep the words in the flow. A later page may hold the reference.
                self._pending_notes.append((page.page_number, marker, text))
                continue
            self._note_counter += 1
            mapping[key] = self._note_counter
            ids.update(id(b) for b in group)
            units.append(FlowNoteUnit("note", self._note_counter, marker, text, page.page_number, group[0].bbox[1]))
        return units, ids, mapping

    @staticmethod
    def _strip_leading_marker(markup: str) -> str:
        markup = re.sub(r"^\ue00c[^\ue00d]*\ue00d([^\ue00e]*)\ue00e", r"\1", markup, count=1)
        pattern = r"^([\ue001\ue003\ue005\ue007\t ]{0,10})(?:\[\d{1,3}\]|\d{1,3}(?!\d)|[*†‡§¶]{1,3})([\ue002\ue004\ue006\ue008]{0,10})[\.\):]?\s*"
        rest = re.sub(pattern, r"\1\2", markup, count=1)
        return re.sub("\ue001\ue002|\ue003\ue004|\ue005\ue006|\ue007\ue008", "", rest).lstrip()

    def _link_endnotes(self, chapters: list[ChapterContent]) -> list[ChapterContent]:
        """Link numbered paragraphs in a 'Notes' chapter back to superscripts in earlier chapters."""
        index = next((n for n in range(len(chapters) - 1, 0, -1) if ENDNOTES_RE.match(strip_markup(chapters[n].title).strip())), None)
        if index is None:
            return chapters
        note_items: list[FlowUnit] = []
        mapping: dict[str, int] = {}
        for item in chapters[index].items:
            match = LEADING_MARKER_RE.match(strip_markup(item.text)) if isinstance(item, FlowTextUnit) and item.kind == "paragraph" else None
            key = normalize_marker(match.group(1)) if match else ""
            if match and isinstance(item, FlowTextUnit) and key.isdigit() and key not in mapping and not LINK_START_RE.match(item.text):
                self._note_counter += 1
                mapping[key] = self._note_counter
                note_items.append(FlowNoteUnit("endnote", self._note_counter, match.group(1), self._strip_leading_marker(item.text), item.page_number, item.y))
            else:
                note_items.append(item)
        used: set[str] = set()
        updated: list[ChapterContent] = []
        for chapter in chapters[:index]:
            updated.append(replace(chapter, items=tuple(
                replace(i, text=link_note_refs(i.text, mapping, used)) if isinstance(i, FlowTextUnit) and i.kind == "paragraph" else i
                for i in chapter.items)))
        linked = {mapping[k] for k in used}
        if not linked:
            return chapters
        final = tuple(new if not isinstance(new, FlowNoteUnit) or new.note_id in linked or new is old else old
                      for old, new in zip(chapters[index].items, note_items))
        return [*updated, replace(chapters[index], items=final), *chapters[index + 1:]]

    def _link_displaced_notes(self, chapters: list[ChapterContent]) -> list[ChapterContent]:
        """Link a note whose reference is on another page, without dropping the note text."""
        if not self._pending_notes:
            return chapters
        refs: dict[str, list[tuple[int, int]]] = {}
        for ci, chapter in enumerate(chapters):
            for ii, item in enumerate(chapter.items):
                if isinstance(item, FlowTextUnit):
                    for token in SUP_TOKEN_RE.findall(item.text):
                        key = normalize_marker(token)
                        if NOTE_MARKER_RE.match(token.strip()):
                            refs.setdefault(key, []).append((ci, ii))
        used = {normalize_marker(n.marker) for c in chapters for n in c.items if isinstance(n, FlowNoteUnit)}
        linked_keys: set[str] = set()
        rebuilt = [list(c.items) for c in chapters]
        for page, marker, text in self._pending_notes:
            key = normalize_marker(marker)
            if key in used or key in linked_keys or key not in refs or not strip_markup(text).strip():
                continue
            self._note_counter += 1
            note_id = self._note_counter
            ci, ii = refs[key][0]
            item = rebuilt[ci][ii]
            if isinstance(item, FlowTextUnit):
                rebuilt[ci][ii] = replace(item, text=link_note_refs(item.text, {key: note_id}))
            # Remove the note paragraph from wherever it was kept as body text.
            plain = strip_markup(text).strip()
            for items in rebuilt:
                for index, unit in enumerate(items):
                    if isinstance(unit, FlowTextUnit) and plain and plain in strip_markup(unit.text) and LEADING_MARKER_RE.match(strip_markup(unit.text).strip()):
                        items.pop(index)
                        break
                else:
                    continue
                break
            target = next((n for n, c in enumerate(chapters) if any(u.page_number == page for u in c.items)), len(chapters) - 1)
            rebuilt[target].append(FlowNoteUnit("note", note_id, marker, text, page))
            linked_keys.add(key)
        return [replace(chapter, items=tuple(items)) for chapter, items in zip(chapters, rebuilt)]

    def _continue_notes(self, chapters: list[ChapterContent]) -> list[ChapterContent]:
        """Append a note that runs onto the next page and does not start a new marker."""
        flat: list[tuple[int, FlowUnit]] = [(ci, item) for ci, chapter in enumerate(chapters) for item in chapter.items]
        drop: set[int] = set()
        updates: dict[int, FlowNoteUnit] = {}
        for index, (_, item) in enumerate(flat):
            if not isinstance(item, FlowNoteUnit) or index + 1 >= len(flat):
                continue
            before = strip_markup(item.text).rstrip()
            if before.endswith(TERMINAL_PUNCTUATION):
                continue
            nxt = flat[index + 1][1]
            if not isinstance(nxt, FlowTextUnit) or nxt.kind != "paragraph" or nxt.page_number <= item.page_number:
                continue
            plain = strip_markup(nxt.text).strip()
            if LEADING_MARKER_RE.match(plain) or not plain[:1].islower():
                continue
            updates[index] = replace(item, text=self._join(item.text, nxt.text, page_break(nxt.page_number)))
            drop.add(index + 1)
        if not updates and not drop:
            return chapters
        rebuilt: list[list[FlowUnit]] = [[] for _ in chapters]
        for index, (ci, item) in enumerate(flat):
            if index in drop:
                continue
            rebuilt[ci].append(updates.get(index, item))
        return [replace(chapter, items=tuple(items)) for chapter, items in zip(chapters, rebuilt)]

    @staticmethod
    def _describe_figures(chapters: list[ChapterContent]) -> list[ChapterContent]:
        """Give uncaptioned figures a short description from the nearest heading."""
        result = []
        for chapter in chapters:
            label = strip_markup(chapter.title) if chapter.title != "Front Matter" else ""
            count = 0
            items: list[FlowUnit] = []
            for item in chapter.items:
                if isinstance(item, FlowTextUnit) and item.kind == "heading":
                    label = strip_markup(item.text)
                elif isinstance(item, FlowImageUnit) and not item.alt and not item.caption and label:
                    count += 1
                    item = replace(item, alt=f"Figure {count} in “{label[:80]}” (page {item.page_number})", alt_inferred=True)
                items.append(item)
            result.append(replace(chapter, items=tuple(items)))
        return result

    # ------------------------------------------------------------------ copyright

    def _is_copyright_page(self, page: PageData) -> bool:
        text = self._normalize_text(self._page_text(page)).lower()
        return "all rights reserved" in text and ("©" in text or "copyright" in text)

    @staticmethod
    def _is_copyright_items(items: list[FlowUnit]) -> bool:
        return bool(items) and isinstance(items[0], FlowTextUnit) and items[0].anchor == "copyright"

    def _copyright_items(self, page: PageData, ordered: list[Element], body: float) -> list[FlowUnit]:
        units: list[FlowUnit] = [FlowTextUnit("heading", "Copyright", 0.0, page.page_number, body * 1.5, 1.0, 1, True, anchor="copyright")]
        for element in ordered:
            if not isinstance(element, FlowLineUnit):
                units.append(element)
                continue
            last = units[-1]
            plain = strip_markup(element.text)
            if (isinstance(last, FlowTextUnit) and last.kind == "paragraph" and plain[:1].islower()
                    and not strip_markup(last.text).endswith(TERMINAL_PUNCTUATION)):
                units[-1] = replace(last, text=self._join(last.text, element.text))
            else:
                units.append(FlowTextUnit("paragraph", element.text, element.y, page.page_number, body, 0.0))
        return units

    # ------------------------------------------------------------------ text

    def _clean_heading_text(self, text: str) -> str:
        t = text.strip()
        t = re.sub(r"\s+pg\.?\s*\d+$", "", t, flags=re.IGNORECASE)
        if self.ocr_heuristics:
            t = re.sub(r"^(chapter)\s+1&(?=\s|$)", r"\1 14", t, flags=re.IGNORECASE)
            t = re.sub(r"^(chapter)\s+&(?=\s|$)", r"\1 4", t, flags=re.IGNORECASE)
            t = re.sub(r"^(chapter)\s+s(?=\s|$)", r"\1 5", t, flags=re.IGNORECASE)
            t = re.sub(r"^(chapter\s+[0-9ivxlcdm]+)\s*&\s*", r"\1 ", t, flags=re.IGNORECASE)
        t = re.sub(r"\s*[:\-–—]+\s*$", "", t)
        return self._normalize_text(t) or text.strip()

    @staticmethod
    def _normalize_text(text: str) -> str:
        return " ".join(ftfy.fix_text(text).split())

    def _is_noise_text(self, text: str) -> bool:
        """Only the opt-in OCR heuristics discard text; digits and letters are never noise by default."""
        if not self.ocr_heuristics:
            return False
        compact = re.sub(r"\s+", "", strip_markup(text))
        return bool(re.fullmatch(r"([^\d])\1{2,}", compact) or (len(compact) <= 3 and re.fullmatch(r"[^\w]+", compact)))


class _ChapterBuilder:
    def __init__(self, cleaner: PdfCleaner) -> None:
        self.cleaner = cleaner
        self.chapters: list[ChapterContent] = []
        self.title = "Front Matter"
        self.items: list[FlowUnit] = []
        self.notes: list[FlowUnit] = []

    def has_body(self) -> bool:
        return any(not (isinstance(i, FlowTextUnit) and i.kind == "heading") for i in self.items)

    def accepts_subtitle(self, item: FlowTextUnit) -> bool:
        if len(self.items) != 1:
            return False
        first = self.items[0]
        return (isinstance(first, FlowTextUnit) and first.kind == "heading"
                and is_chapter_label(strip_markup(first.text), self.cleaner.language)
                and not is_chapter_heading(strip_markup(item.text), self.cleaner.language))

    def add_subtitle(self, item: FlowTextUnit) -> None:
        self.title = f"{self.title}: {strip_markup(item.text)}"
        self.items.append(replace(item, level=1, is_chapter_heading=False))

    def start(self, title: str, force: bool = False) -> None:
        if force or self.has_body() or not self.items:
            self.close(strip_markup(title))
        else:
            self.title = strip_markup(title)

    def close(self, next_title: str) -> None:
        if self.items or self.notes:
            self.chapters.append(ChapterContent(self.title, (*self.items, *self.notes)))
        self.title, self.items, self.notes = next_title, [], []

    def add(self, item: FlowUnit) -> None:
        if isinstance(item, FlowNoteUnit):
            self.notes.append(item)
            return
        merged = self.cleaner.merge_across_pages(self.items[-1], item) if self.items else None
        if merged is not None:
            self.items[-1] = merged
            return
        if isinstance(item, FlowTextUnit) and item.kind == "paragraph":
            for index in range(len(self.items) - 1, -1, -1):
                previous = self.items[index]
                if isinstance(previous, FlowTextUnit) and previous.kind == "paragraph" and _TRAILING_HYPHEN.search(previous.text):
                    joined = self.cleaner.merge_across_pages(previous, item)
                    if joined is not None:
                        self.items[index] = joined
                        return
                if isinstance(previous, FlowTextUnit) and previous.page_number == item.page_number:
                    break
        if not self.items and self.title == "Front Matter" and isinstance(item, FlowTextUnit) and item.kind == "heading":
            self.title = strip_markup(item.text)
        self.items.append(item)

    def extend(self, items: Sequence[FlowUnit]) -> None:
        for item in items:
            self.add(item)

    def finish(self) -> list[ChapterContent]:
        self.close("")
        return self.chapters


__all__ = ["PdfCleaner", "ChapterContent", "CleanedDocument", "FlowImageUnit", "FlowNoteUnit", "FlowTableUnit", "FlowTextUnit"]
