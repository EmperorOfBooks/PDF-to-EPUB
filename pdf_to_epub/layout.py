"""Page geometry: font statistics, margin furniture and reading order."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from math import ceil
from statistics import median
from typing import Iterable, Sequence

from pdf_to_epub import rust_bridge
from pdf_to_epub.config import (
    HEADER_FOOTER_MARGIN_RATIO,
    HEADER_REPEAT_RATIO,
    MIN_HEADER_REPEAT_COUNT,
    PAGE_NUMBER_MARGIN_RATIO,
    PAGE_NUMBER_PATTERN,
)
from pdf_to_epub.extractor import PageData, TextBlockData

BBox = tuple[float, float, float, float]


@dataclass(frozen=True)
class LayoutStats:
    body_font_size: float
    median_line_height: float


def in_band(bbox: BBox, page_height: float, ratio: float) -> bool:
    return bbox[3] <= page_height * ratio or bbox[1] >= page_height * (1.0 - ratio)


class LayoutAnalyzer:
    def analyze(self, document_pages: Iterable[PageData]) -> LayoutStats:
        sizes: Counter[float] = Counter()
        heights: list[float] = []
        for page in document_pages:
            for block in page.text_blocks:
                if not block.lines and block.max_font_size > 0:
                    sizes[round(block.max_font_size, 1)] += max(1, len(block.text))
                for line in block.lines:
                    if line.bbox[3] > line.bbox[1]:
                        heights.append(line.bbox[3] - line.bbox[1])
                    for span in line.spans:
                        if span.text.strip() and span.size > 0:
                            sizes[round(span.size, 1)] += len(span.text.strip())
                    if not line.spans and block.max_font_size > 0:
                        sizes[round(block.max_font_size, 1)] += max(1, len(line.text))
        return LayoutStats(
            float(sizes.most_common(1)[0][0]) if sizes else 12.0,
            float(median(heights)) if heights else 12.0,
        )

    @staticmethod
    def furniture_key(text: str) -> str:
        """Running heads often embed the page number, so digits are folded."""
        return re.sub(r"\d+", "#", " ".join(text.split()).casefold())

    def is_furniture_candidate(self, page: PageData, block: TextBlockData, body: float) -> bool:
        return (
            len(block.lines) <= 2
            and len(block.text) <= 120
            and block.max_font_size <= body * 1.1
            and in_band(block.bbox, page.height, HEADER_FOOTER_MARGIN_RATIO)
        )

    def repeated_margin_texts(self, document_pages: Iterable[PageData], body_font_size: float | None = None) -> set[str]:
        pages = tuple(document_pages)
        body = body_font_size or self.analyze(pages).body_font_size
        counts: Counter[str] = Counter()
        for page in pages:
            counts.update({
                self.furniture_key(b.text) for b in page.text_blocks
                if b.text.strip() and self.is_furniture_candidate(page, b, body)
            })
        threshold = max(MIN_HEADER_REPEAT_COUNT, min(4, ceil(len(pages) * HEADER_REPEAT_RATIO)))
        return {key for key, n in counts.items() if n >= threshold}

    def is_running_head(self, page: PageData, block: TextBlockData, body: float, repeated: set[str]) -> bool:
        if not repeated or not self.is_furniture_candidate(page, block, body):
            return False
        return self.furniture_key(block.text) in repeated or self.normalize(block.text) in repeated

    def is_page_number(self, page: PageData, block: TextBlockData, body: float) -> bool:
        """A bare arabic or valid roman numeral inside the top or bottom margin band."""
        text = self.normalize(block.text)
        if len(block.lines) > 1 or len(text) > 20 or not PAGE_NUMBER_PATTERN.match(text):
            return False
        if not in_band(block.bbox, page.height, PAGE_NUMBER_MARGIN_RATIO):
            return False
        # An enlarged numeral is a chapter number, even near the top edge.
        return block.max_font_size <= body * 1.15

    def batch_order(self, pages: Sequence[tuple[Sequence[BBox], float]], rtl: bool = False) -> list[list[int]]:
        """Reading order for the whole document in a single call into the core."""
        payload = [[{"bbox": tuple(float(v) for v in box), "i": i} for i, box in enumerate(boxes)] for boxes, _ in pages]
        ordered = rust_bridge.batch_sort_reading_order(payload, rtl=rtl, page_widths=[float(w) for _, w in pages])
        return [[item["i"] for item in page] for page in ordered]

    def order(self, boxes: Sequence[BBox], page_width: float, rtl: bool = False) -> list[int]:
        return self.batch_order([(boxes, page_width)], rtl)[0]

    def column_edges(self, boxes: Sequence[BBox], page_width: float) -> list[float]:
        """Left edges of detected columns, left to right."""
        columns = rust_bridge.detect_columns([{"bbox": tuple(map(float, b))} for b in boxes], float(page_width))
        return sorted(min(b["bbox"][0] for b in col) for col in columns if col)

    def ordered_blocks(self, page: PageData, rtl: bool = False) -> list[TextBlockData]:
        return [page.text_blocks[i] for i in self.order([b.bbox for b in page.text_blocks], page.width, rtl)]

    def is_full_width_image(self, page: PageData, bbox: BBox) -> bool:
        return (bbox[2] - bbox[0]) > page.width * 0.6

    @staticmethod
    def normalize(text: str) -> str:
        return " ".join(text.split())
