"""Conversion telemetry: word accounting, drop tracking, redaction and reports."""

from __future__ import annotations

import getpass
import json
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from pdf_to_epub.inline import strip_markup
from pdf_to_epub.model import unit_texts

REPORT_SCHEMA_VERSION = 2
RECALL_THRESHOLD = 0.98

_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD_RE = re.compile(rf"[{_CJK}]|[^\W{_CJK}]+")
_HYPHEN_RE = re.compile(r"(?<=[^\W\d_])[-\u00ad\u2010\u2011](?:[ \t]*\r?\n\s*|(?=[^\W\d_]))")

# Permitted removals. Only words the cleaner recorded explicitly are taken
# out of the recall denominator.
FURNITURE_REASONS = frozenset({"running_header_footer", "page_number", "cover_page", "ocr_noise"})


def normalize_for_words(text: str) -> str:
    text = unicodedata.normalize("NFKC", strip_markup(text))
    return _HYPHEN_RE.sub("", text).casefold()


def tokenize_words(text: str) -> list[str]:
    return _WORD_RE.findall(normalize_for_words(text))


def count_words(text: str) -> int:
    return len(tokenize_words(text))


_HOME_PATTERNS = (
    re.compile(r"(?<![\w])[a-zA-Z]:[\\/]+(?:Users|Documents and Settings|home)[\\/]+[^\\/\s\"'<>]+", re.IGNORECASE),
    re.compile(r"(?<![\w.])/(?:var/)?(?:home|Users)/[^/\s\"'<>:]+"),
    re.compile(r"(?<![\w.])/root(?=/|$|[\s\"'<>:])"),
)


def _redactor():
    try:
        username = os.environ.get("USERNAME") or os.environ.get("USER") or getpass.getuser()
    except Exception:
        username = ""
    home = os.path.expanduser("~").rstrip("/\\")
    home_re = re.compile(r"(?<![\w.])" + re.escape(home) + r"(?![\w-]|\.\w)") if len(home) > 1 else None
    user_re = re.compile(r"(?<![\w<])" + re.escape(username) + r"(?![\w>])", re.IGNORECASE) if username else None

    def clean(text: str) -> str:
        if home_re:
            text = home_re.sub("<home>", text)
        for pattern in _HOME_PATTERNS:
            text = pattern.sub("<home>", text)
        return user_re.sub("<user>", text) if user_re else text

    return clean


def sanitize_telemetry_payload(data: Any) -> Any:
    """Redact home directories and the local username on path and word boundaries."""
    clean = _redactor()

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return clean(value)
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [walk(v) for v in value]
        return value

    return walk(data)


@dataclass
class DroppedRegion:
    page: int
    bbox: tuple[float, float, float, float] | None
    reason: str
    tokens: list[str] = field(default_factory=list)
    whole_page: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_index": self.page - 1,
            "page_number": self.page,
            "bbox": [round(float(v), 2) for v in self.bbox] if self.bbox else None,
            "reason": self.reason,
            "words": len(self.tokens),
            "whole_page": self.whole_page,
        }


@dataclass
class ConversionStats:
    input_tokens: list[str] | None = None
    drops: list[DroppedRegion] = field(default_factory=list)
    ocr_pages: list[dict[str, Any]] = field(default_factory=list)
    ocr_engine: str | None = None
    ocr_skipped: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cover: dict[str, Any] = field(default_factory=dict)
    scanned: bool = False
    source_format: str = "pdf"
    stage_durations: dict[str, float] = field(default_factory=dict)
    page_count: int = 0
    layout_engine: str = ""
    structure_source: str = ""
    epubcheck: dict[str, Any] = field(default_factory=lambda: {"status": "not_run"})

    def drop(self, page: int, bbox: Sequence[float] | None, reason: str, text: str = "", whole_page: bool = False) -> None:
        typed = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])) if bbox is not None else None
        self.drops.append(DroppedRegion(page, typed, reason, tokenize_words(text), whole_page))

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def furniture_tokens(self) -> list[str]:
        return [token for item in self.drops if item.reason in FURNITURE_REASONS for token in item.tokens]


def output_tokens(document) -> list[str]:
    """Visible word tokens of the cleaned document model."""
    tokens: list[str] = []
    if document.title_page is not None:
        tokens.extend(tokenize_words("\n".join(document.title_page.all_lines())))
    for chapter in document.chapters:
        for item in chapter.items:
            for text in unit_texts(item):
                tokens.extend(tokenize_words(text))
    return tokens


def expected_tokens(input_tokens: Sequence[str], removed: Sequence[str] = ()) -> Counter[str]:
    """Input words the output must contain, after subtracting recorded removals."""
    return Counter(input_tokens) - Counter(removed)


def multiset_recall(input_tokens: list[str], produced_tokens: list[str], removed: Sequence[str] = ()) -> float:
    """Share of expected input words found in the output."""
    expected = expected_tokens(input_tokens, removed)
    total = sum(expected.values())
    if total == 0:
        # An empty denominator is success only when the source itself had no words.
        return 0.0 if input_tokens else 1.0
    return sum((expected & Counter(produced_tokens)).values()) / total


def build_report(
    *,
    stats: ConversionStats,
    document,
    chapter_files: int,
    runtime_seconds: float,
    input_path: Path,
    output_path: Path,
    counts: dict[str, int],
    produced: list[str] | None = None,
) -> dict[str, Any]:
    produced = output_tokens(document) if produced is None else produced
    removed = stats.furniture_tokens()
    source = stats.input_tokens
    recall = raw = denominator = None
    excluded = 0
    if source is not None:
        recall = multiset_recall(source, produced, removed)
        raw = round(multiset_recall(source, produced), 4)
        denominator = sum(expected_tokens(source, removed).values())
        excluded = len(source) - denominator
    body = any(
        not (getattr(item, "kind", "") == "heading")
        for chapter in document.chapters
        for item in chapter.items
    )
    if recall is not None and source and not body:
        recall = 0.0
    passed = None if recall is None else recall >= RECALL_THRESHOLD
    cover = dict(stats.cover) if stats.cover else {"classification": "NONE", "confidence": 0.0, "page_number": None}
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": "failed" if passed is False else "ok",
        "input": {"path": input_path.name, "format": stats.source_format},
        "output": {"path": output_path.name, "written": passed is not False},
        "words": {
            "input": None if source is None else len(source),
            "output": len(produced),
            "denominator": denominator,
            "excluded_furniture": excluded,
            "recall": None if recall is None else round(recall, 4),
            "recall_raw": raw,
            "recall_threshold": RECALL_THRESHOLD,
            "recall_gate_applies": recall is not None,
            "recall_passed": passed,
        },
        "dropped_pages": [item.to_dict() for item in stats.drops if item.whole_page],
        "dropped_regions": [item.to_dict() for item in stats.drops if not item.whole_page],
        "cover": cover,
        "counts": counts,
        "chapters": {"file_count": chapter_files, "structure_source": stats.structure_source},
        "epubcheck": dict(stats.epubcheck),
        "diagnostics": {
            "runtime_seconds": round(runtime_seconds, 3),
            "stage_durations": dict(stats.stage_durations),
            "page_count": stats.page_count,
            "layout_engine": stats.layout_engine,
            "scanned_input": stats.scanned,
            "ocr_engine": stats.ocr_engine,
            "ocr_pages": stats.ocr_pages,
            "ocr_skipped": stats.ocr_skipped,
            "warnings": list(stats.warnings),
        },
    }
    # Only free-text fields can carry user data; fixed vocabulary stays intact.
    clean = _redactor()
    report["input"]["path"] = clean(input_path.name)
    report["output"]["path"] = clean(output_path.name)
    report["diagnostics"]["warnings"] = [clean(w) for w in stats.warnings]
    report["epubcheck"] = sanitize_telemetry_payload(report["epubcheck"])
    return report


def recall_gate_failed(report: dict[str, Any]) -> bool:
    return report["words"].get("recall_passed") is False


def write_report(path: Path, report: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def summarize_report(report: dict[str, Any]) -> str:
    words, diag = report["words"], report["diagnostics"]
    reasons = Counter(d["reason"] for d in report["dropped_pages"] + report["dropped_regions"])
    recall = "n/a" if words["recall"] is None else f"{words['recall']:.2%}"
    lines = [
        f"Conversion of {report['input']['path']} -> {report['output']['path']}: {report['status'].upper()}",
        f"Word recall: {recall} (required {words['recall_threshold']:.0%}; {words['input']} source words, "
        f"{words['excluded_furniture']} excluded as page furniture)",
        f"Chapters: {report['chapters']['file_count']}",
        f"Cover: {report['cover'].get('source', 'unknown')}",
        f"OCR pages: {len(diag['ocr_pages'])}" + (f" ({diag['ocr_engine']})" if diag["ocr_engine"] else "")
        + f"; skipped: {len(diag['ocr_skipped'])}",
        "Dropped regions: " + (", ".join(f"{k}={v}" for k, v in sorted(reasons.items())) or "none"),
        f"EPUBCheck: {report['epubcheck'].get('status', 'not_run')}",
    ]
    lines += [f"Warning: {w}" for w in diag["warnings"]]
    return "\n".join(lines) + "\n"


REQUIRED_REPORT_KEYS = ("schema_version", "input", "output", "words", "dropped_pages", "dropped_regions", "cover", "counts", "chapters", "diagnostics")


def validate_report(report: dict[str, Any]) -> list[str]:
    """Return a list of schema problems (empty when the report is valid)."""
    problems = [f"missing key: {key}" for key in REQUIRED_REPORT_KEYS if key not in report]
    if problems:
        return problems
    for key in ("input", "output", "recall", "recall_threshold", "recall_gate_applies"):
        if key not in report["words"]:
            problems.append(f"words.{key} missing")
    if report["cover"].get("classification") not in {"COVER_IMAGE", "TITLE_PAGE", "NONE"}:
        problems.append("cover.classification invalid")
    for key in ("tables", "images", "notes"):
        if not isinstance(report["counts"].get(key), int):
            problems.append(f"counts.{key} must be int")
    for entry in report["dropped_pages"] + report["dropped_regions"]:
        if not {"page_index", "bbox", "reason"} <= set(entry):
            problems.append("dropped entry missing page_index/bbox/reason")
            break
    return problems
