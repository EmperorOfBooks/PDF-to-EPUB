"""Bridge to the Rust core (``pdf_to_epub.pdf_to_epub_core``).

Every public function dispatches to Rust when the extension is built. The
``_py_*`` functions mirror ``src/geometry.rs`` for unbuilt checkouts.
"""

from __future__ import annotations

import bisect
import math
from typing import Any

from pdf_to_epub.archive_security import build_epub_archive, read_zip_archive, validate_zip_archive

__all__ = [
    "batch_sort_reading_order",
    "build_epub_archive",
    "detect_columns",
    "is_rust_available",
    "read_zip_archive",
    "reconstruct_table_grid",
    "sort_reading_order",
    "validate_zip_archive",
]

try:
    from pdf_to_epub import pdf_to_epub_core as _core  # pyright: ignore[reportMissingModuleSource]
except ImportError:  # pragma: no cover
    _core = None  # type: ignore[assignment]

Block = dict[str, Any]
Box = tuple[float, float, float, float]
Group = tuple[float, float, list[int]]
_MAX_DEPTH = 24


def is_rust_available() -> bool:
    return _core is not None


def _get_bbox(block: Block) -> Box:
    raw = block.get("bbox")
    if raw is None:
        x0, y0 = float(block.get("x0", 0.0)), float(block.get("y0", 0.0))
        raw = (x0, y0, block.get("x1", x0), block.get("y1", y0))
    x0, y0, x1, y1 = (float(v) if math.isfinite(float(v)) else 0.0 for v in list(raw)[:4])
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


class _Layout:
    def __init__(self, boxes: list[Box], width: float | None, rtl: bool) -> None:
        self.b = boxes
        self.rtl = rtl
        if width is not None and math.isfinite(width) and width > 0:
            self.width = float(width)
        else:
            self.width = max((b[2] for b in boxes), default=612.0) if boxes else 612.0
            self.width = max(self.width, 0.0)

    def lead(self, i: int) -> float:
        return -self.b[i][2] if self.rtl else self.b[i][0]

    def w(self, i: int) -> float:
        return self.b[i][2] - self.b[i][0]

    def rows(self, idx: list[int]) -> list[int]:
        ordered = sorted(idx, key=lambda i: (self.b[i][1], self.lead(i), i))
        out: list[int] = []
        start = 0
        while start < len(ordered):
            first = self.b[ordered[start]]
            end = start + 1
            while end < len(ordered):
                nxt = self.b[ordered[end]]
                overlap = min(first[3], nxt[3]) - nxt[1]
                shorter = min(first[3] - first[1], nxt[3] - nxt[1])
                if shorter > 0 and overlap >= shorter * 0.5:
                    end += 1
                else:
                    break
            out.extend(sorted(ordered[start:end], key=lambda i: (self.lead(i), self.b[i][1], i)))
            start = end
        return out

    def split(self, idx: list[int]) -> list[Group]:
        gap = max(8.0, self.width * 0.015)
        groups: list[Group] = []
        for i in sorted(idx, key=lambda i: (self.b[i][0], self.b[i][2], i)):
            x0, x1 = self.b[i][0], self.b[i][2]
            if groups and x0 - groups[-1][1] < gap:
                left, right, members = groups[-1]
                members.append(i)
                groups[-1] = (left, max(right, x1), members)
            else:
                groups.append((x0, x1, [i]))
        return groups

    def _narrow(self, idx: list[int]) -> list[int]:
        widths = sorted(self.w(i) for i in idx)
        typical = widths[len(widths) // 2] if widths else 0.0
        if typical <= 0:
            return list(idx)
        return [i for i in idx if self.w(i) <= typical * 1.8]

    def span(self, idx: list[int]) -> tuple[float, float]:
        return min(self.b[i][1] for i in idx), max(self.b[i][3] for i in idx)

    def plausible(self, groups: list[Group], strict: bool) -> bool:
        if len(groups) < 2 or any(g[1] - g[0] < self.width * 0.08 for g in groups):
            return False
        if any(groups[i + 1][0] < groups[i][1] - max(8.0, self.width * 0.015) for i in range(len(groups) - 1)):
            return False
        if not strict:
            return True
        spans = [self.span(g[2]) for g in groups]
        return all(min(a[1], b[1]) - max(a[0], b[0]) > 0 for a, b in zip(spans, spans[1:])) and any(
            len(g[2]) >= 2 for g in groups
        )

    def order(self, idx: list[int], depth: int, out: list[int]) -> None:
        if len(idx) <= 1 or depth > _MAX_DEPTH:
            out.extend(self.rows(idx))
            return
        narrow = self._narrow(idx)
        groups = self.split(idx)
        if len(narrow) == len(idx) and self.plausible(groups, depth > 0):
            for group in reversed(groups) if self.rtl else groups:
                self.order(group[2], depth + 1, out)
            return
        candidates = self.split(narrow)
        if len(narrow) < len(idx) and self.plausible(candidates, False):
            cuts = [(a[1] + b[0]) / 2.0 for a, b in zip(candidates, candidates[1:])]
            band: list[int] = []
            for i in sorted(idx, key=lambda i: (self.b[i][1], self.lead(i), i)):
                if any(self.b[i][0] < c < self.b[i][2] for c in cuts):
                    if band:
                        self.order(band, depth + 1, out)
                    band = []
                    out.append(i)
                else:
                    band.append(i)
            if band:
                self.order(band, depth + 1, out)
            return
        if self.plausible(groups, depth > 0):
            for group in reversed(groups) if self.rtl else groups:
                self.order(group[2], depth + 1, out)
            return
        out.extend(self.rows(idx))

    def columns(self) -> list[list[int]]:
        idx = list(range(len(self.b)))
        groups = self.split(idx)
        if not self.plausible(groups, False):
            groups = self.split(self._narrow(idx))
            if not self.plausible(groups, True):
                return [self.rows(idx)]
            for i in idx:
                if self.w(i) > self.width * 0.5:
                    k = max((n for n, g in enumerate(groups) if g[0] <= self.b[i][0]), default=0)
                    groups[k][2].append(i)
        return [self.rows(g[2]) for g in (reversed(groups) if self.rtl else groups)]


def _py_sort_reading_order(blocks: list[Block], page_width: float | None = None, rtl: bool = False) -> list[Block]:
    out: list[int] = []
    _Layout([_get_bbox(b) for b in blocks], page_width, rtl).order(list(range(len(blocks))), 0, out)
    return [blocks[i] for i in out]


def _py_detect_columns(blocks: list[Block], page_width: float, rtl: bool = False) -> list[list[Block]]:
    return [[blocks[i] for i in col] for col in _Layout([_get_bbox(b) for b in blocks], page_width, rtl).columns()]


def _snap(coords: list[float], tol: float) -> list[float]:
    out: list[float] = []
    total, n = 0.0, 0
    for value in sorted(coords):
        if n and abs(value - total / n) > tol:
            out.append(total / n)
            total, n = 0.0, 0
        total += value
        n += 1
    if n:
        out.append(total / n)
    return out


def _closest(bounds: list[float], value: float) -> int:
    k = bisect.bisect_left(bounds, value)
    if k == 0:
        return 0
    return k - 1 if k == len(bounds) or value - bounds[k - 1] <= bounds[k] - value else k


def _py_reconstruct_table_grid(cells: list[Block], tolerance: float = 3.0) -> list[list[Block]]:
    tol = tolerance if tolerance > 0 else 3.0
    boxes = [_get_bbox(c) for c in cells]
    xs = _snap([v for b in boxes for v in (b[0], b[2])], tol)
    ys = _snap([v for b in boxes for v in (b[1], b[3])], tol)
    rows: dict[int, list[Block]] = {}
    for cell, (x0, y0, x1, y1) in zip(cells, boxes):
        col, row = _closest(xs, x0), _closest(ys, y0)
        cell.update(row=row, col=col, rowspan=max(1, _closest(ys, y1) - row), colspan=max(1, _closest(xs, x1) - col))
        rows.setdefault(row, []).append(cell)
    return [sorted(rows[r], key=lambda c: c["col"]) for r in sorted(rows)]


def sort_reading_order(blocks: list[Block], page_width: float | None = None, rtl: bool = False) -> list[Block]:
    """Order blocks column by column; ``rtl`` reads the rightmost column first."""
    if _core is not None:
        return _core.sort_reading_order(blocks, page_width, rtl)
    return _py_sort_reading_order(blocks, page_width, rtl)


def detect_columns(blocks: list[Block], page_width: float, rtl: bool = False) -> list[list[Block]]:
    if _core is not None:
        return _core.detect_columns(blocks, page_width, rtl)
    return _py_detect_columns(blocks, page_width, rtl)


def batch_sort_reading_order(
    pages_blocks: list[list[Block]],
    page_width: float | None = None,
    rtl: bool = False,
    page_widths: list[float] | None = None,
) -> list[list[Block]]:
    """Order every page of a document in one call (parallel in Rust)."""
    if _core is not None:
        return _core.batch_sort_reading_order(pages_blocks, page_width, rtl, page_widths)
    widths: list[float | None] = list(page_widths) if page_widths else [page_width] * len(pages_blocks)
    return [_py_sort_reading_order(page, w, rtl) for page, w in zip(pages_blocks, widths)]


def reconstruct_table_grid(cells: list[Block], tolerance: float = 3.0) -> list[list[Block]]:
    if _core is not None:
        return _core.reconstruct_table_grid(cells, tolerance)
    return _py_reconstruct_table_grid(cells, tolerance)
