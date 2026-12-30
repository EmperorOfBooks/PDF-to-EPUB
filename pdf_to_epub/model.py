"""Shared flow model produced by every extractor and consumed by the EPUB builder."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Union

if TYPE_CHECKING:  # pragma: no cover
    from pdf_to_epub.cover import CoverInfo, TitlePage

BBox = tuple[float, float, float, float]


@dataclass(frozen=True)
class FlowTextUnit:
    kind: str  # heading | paragraph | verse | code | list_item | quote
    text: str
    y: float = 0.0
    page_number: int = 1
    font_size: float = 12.0
    bold_ratio: float = 0.0
    level: int = 0  # heading level 1-3, or list nesting depth
    is_chapter_heading: bool = False
    ordered: bool = False
    anchor: str = ""


@dataclass(frozen=True)
class FlowImageUnit:
    kind: str
    y: float
    page_number: int
    image_bytes: bytes
    extension: str
    alt: str
    x: float = 0.0
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    native_width: int = 0
    native_height: int = 0
    full_width: bool = False
    caption: str = ""
    is_vector: bool = False
    alt_inferred: bool = False


@dataclass(frozen=True)
class NestedTable:
    """A table that lives inside one cell of another table."""

    rows: tuple[tuple["Cell", ...], ...]
    has_header_row: bool = False
    lead: str = ""


Cell = Union[str, NestedTable]


def cell_text(cell: Cell) -> str:
    """Visible text of a cell, including any nested table."""
    if isinstance(cell, NestedTable):
        parts = [cell.lead] if cell.lead else []
        parts.extend(cell_text(inner) for row in cell.rows for inner in row)
        return " ".join(part for part in parts if part)
    return cell


@dataclass(frozen=True)
class FlowTableUnit:
    kind: str
    y: float
    page_number: int
    rows: tuple[tuple[Cell, ...], ...]
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    x: float = 0.0
    has_header_row: bool = False


@dataclass(frozen=True)
class FlowNoteUnit:
    kind: str  # note | endnote
    note_id: int
    marker: str
    text: str
    page_number: int
    y: float = 0.0


FlowUnit = Union[FlowTextUnit, FlowImageUnit, FlowTableUnit, FlowNoteUnit]


@dataclass(frozen=True)
class ChapterContent:
    title: str
    items: tuple[FlowUnit, ...]


@dataclass(frozen=True)
class DocumentMetadata:
    title: str = ""
    author: str = ""
    language: str = ""
    publisher: str = ""


@dataclass(frozen=True)
class CleanedDocument:
    chapters: tuple[ChapterContent, ...]
    cover: "CoverInfo | None" = None
    title_page: "TitlePage | None" = None
    created: str | None = None
    metadata: DocumentMetadata = field(default_factory=DocumentMetadata)
    page_labels: dict[int, str] = field(default_factory=dict)
    rtl: bool = False


def unit_texts(unit: FlowUnit) -> list[str]:
    """All visible text carried by a flow unit."""
    if isinstance(unit, FlowTableUnit):
        return [cell_text(cell) for row in unit.rows for cell in row]
    if isinstance(unit, FlowImageUnit):
        return [unit.caption] if unit.caption else []
    if isinstance(unit, FlowNoteUnit):
        return [unit.marker, unit.text]
    return [unit.text]
