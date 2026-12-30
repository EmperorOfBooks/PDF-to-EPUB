"""Shared chapter assembly for office importers."""

from __future__ import annotations

import re
from dataclasses import replace

from pdf_to_epub.inline import PAGE_RE, strip_markup
from pdf_to_epub.language import is_chapter_heading, is_chapter_label
from pdf_to_epub.model import (
    Cell, ChapterContent, CleanedDocument, DocumentMetadata, FlowImageUnit, FlowNoteUnit, FlowTableUnit, FlowTextUnit,
    FlowUnit, cell_text,
)

CAPTION_RE = re.compile(r"^(?:fig(?:ure)?|abb(?:ildung)?|figura|image|plate|chart|diagram|table|таблица|рис(?:унок)?)\.?\s*\d", re.I)


def tidy(text: str) -> str:
    return " ".join(text.split())


class OfficeFlow:
    def __init__(self) -> None:
        self.items: list[FlowUnit] = []
        self.endnotes: list[FlowNoteUnit] = []
        self.page = 1
        self.note_count = 0
        self._pending_breaks = ""

    @property
    def y(self) -> float:
        return float(len(self.items))

    def text(self, kind: str, text: str, level: int = 0, ordered: bool = False, anchor: str = "", page: int | None = None) -> None:
        text = tidy(text)
        if not strip_markup(text).strip():
            self._pending_breaks += "".join(m.group(0) for m in PAGE_RE.finditer(text))
            return
        if self._pending_breaks:
            text, self._pending_breaks = self._pending_breaks + text, ""
        if kind == "heading":
            level = max(1, min(3, level))
        self.items.append(FlowTextUnit(kind, text, self.y, page or self.page, 12.0, 1.0 if kind == "heading" else 0.0,
                                       level, kind == "heading" and level == 1, ordered, anchor))

    def code(self, text: str) -> None:
        text = strip_markup(text).strip("\n")
        if text.strip():
            self.items.append(FlowTextUnit("code", text, self.y, self.page))

    def image(self, data: bytes, ext: str, alt: str = "", caption: str = "") -> None:
        self.items.append(FlowImageUnit("image", self.y, self.page, data, ext, tidy(alt), full_width=True, caption=tidy(caption)))

    def table(self, rows: list[tuple[Cell, ...]], header: bool) -> None:
        if any(strip_markup(cell_text(c)).strip() for r in rows for c in r):
            self.items.append(FlowTableUnit("table", self.y, self.page, tuple(rows), has_header_row=header))

    def note(self, marker: str, text: str, endnote: bool = False) -> int:
        self.note_count += 1
        unit = FlowNoteUnit("endnote" if endnote else "note", self.note_count, marker, tidy(text), self.page, self.y)
        (self.endnotes if endnote else self.items).append(unit)
        return self.note_count

    def caption(self, text: str) -> None:
        """Attach a caption to the figure just emitted, or keep it as a paragraph."""
        if self.items and isinstance(self.items[-1], FlowImageUnit) and not self.items[-1].caption:
            self.items[-1] = replace(self.items[-1], caption=tidy(text))
        else:
            self.text("paragraph", text)

    def finish(self, metadata: DocumentMetadata = DocumentMetadata(), rtl: bool = False) -> CleanedDocument:
        levels = [i.level for i in self.items if isinstance(i, FlowTextUnit) and i.kind == "heading"]
        split = min(levels, default=1)
        chapters: list[ChapterContent] = []
        title, current = "Front Matter", []

        def close() -> None:
            if current:
                chapters.append(ChapterContent(title, tuple(current)))

        label = ""
        for item in self.items:
            if isinstance(item, FlowTextUnit) and item.kind == "heading":
                text = tidy(strip_markup(item.text))
                if (len(current) == 1 and is_chapter_label(title, metadata.language or None)
                        and not is_chapter_heading(text, metadata.language or None) and item.level <= split):
                    title = f"{title}: {text}"
                elif item.level == split:
                    close()
                    title, current = text, []
                    item = replace(item, is_chapter_heading=True)
                label = text
            elif isinstance(item, FlowImageUnit) and not item.alt and not item.caption and label:
                item = replace(item, alt=f"Figure in “{label[:80]}”", alt_inferred=True)
            current.append(item)
        close()
        if self.endnotes:
            chapters.append(ChapterContent("Notes", (FlowTextUnit("heading", "Notes", 0, self.page, level=1, is_chapter_heading=True), *self.endnotes)))
        if not chapters:
            chapters.append(ChapterContent("Front Matter", ()))
        return CleanedDocument(tuple(chapters), metadata=metadata, rtl=rtl)
