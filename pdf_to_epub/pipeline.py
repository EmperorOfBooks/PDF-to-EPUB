"""The single conversion pipeline: sniff, defend, extract, OCR, clean, build, gate, validate."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]

from pdf_to_epub.archive_security import read_zip_archive
from pdf_to_epub.builder import EpubBuilder, normalize_isbn, title_page_title
from pdf_to_epub.cleaner import PdfCleaner
from pdf_to_epub.config import DEFAULT_LANGUAGE, OCR_BAD_GLYPH_RATIO, OCR_MIN_CHARS, OCR_MIN_PAGE_AREA
from pdf_to_epub.cover import CoverInfo, load_cover_image
from pdf_to_epub.errors import (
    ConversionError, EpubCheckError, MetadataError, OfficeExtractionError, RecallGateError, ScannedPdfError,
    UnsupportedFormatError,
)
from pdf_to_epub.extractor import ExtractedDocument, LineData, PageData, PdfExtractor, TextBlockData, open_pdf
from pdf_to_epub.inline import clean_source, strip_markup
from pdf_to_epub.language import detect_language, is_rtl_language, normalize_language
from pdf_to_epub.model import CleanedDocument, unit_texts
from pdf_to_epub.ocr import UNAVAILABLE_MESSAGE, OcrEngine, OcrEngineUnavailable
from pdf_to_epub.office_extractor import OfficeExtractor
from pdf_to_epub.telemetry import (
    RECALL_THRESHOLD, ConversionStats, build_report, multiset_recall, sanitize_telemetry_payload, summarize_report, tokenize_words, write_report,
)

logger = logging.getLogger("pdf_to_epub")


def scrub_password(text: str, password: str | None) -> str:
    """Remove the exact password. A one-character password is not stripped out of longer words."""
    if not password or not text:
        return text
    if len(password) == 1:
        return re.sub(rf"(?<!\w){re.escape(password)}(?!\w)", "<redacted>", text)
    return text.replace(password, "<redacted>")
SUPPORTED_FORMATS = ("pdf", "docx", "odt", "rtf", "doc")
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_JUNK_TITLE = re.compile(r"^(?:untitled.*|title|document\d*|microsoft word\s*-.*|.*\.(?:docx?|pdf|indd|tex|dvi|qxd))$", re.I)


def sniff_format(path: Path) -> str:
    """Identify the input by content. Zip inputs pass archive defense here."""
    if not path.is_file():
        raise UnsupportedFormatError(f"Input file not found: {path.name}")
    with path.open("rb") as stream:
        head = stream.read(1024)
    suffix = path.suffix.lower().lstrip(".")
    if head.startswith(b"PK"):
        try:
            parts = read_zip_archive(path)
        except ConversionError as error:
            raise OfficeExtractionError(f"Security validation failed on {path.name}: {error}") from error
        if parts.get("mimetype", b"").startswith(b"application/vnd.oasis.opendocument.text") or (
                "content.xml" in parts and "[Content_Types].xml" not in parts):
            return "odt"
        if "word/document.xml" in parts or "[Content_Types].xml" in parts:
            return "docx"
        raise UnsupportedFormatError(f"{path.name} is a zip archive but not a DOCX or ODT document.")
    if head.lstrip().startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(_OLE):
        if suffix == "docx":
            raise OfficeExtractionError(f"{path.name} appears to be an encrypted or legacy Word file; remove the password or rename it to .doc.")
        return "doc"
    if b"%PDF-" in head:
        return "pdf"
    if suffix in ("docx", "odt"):
        raise OfficeExtractionError(f"Security validation failed on {path.name}: not a zip archive")
    if suffix == "pdf":
        return "pdf"  # the extractor reports a precise PdfError
    raise UnsupportedFormatError(f"Unsupported input '{path.name}'; expected one of: {', '.join(SUPPORTED_FORMATS)}.")


def needs_ocr(char_count: int, bad_glyph_ratio: float, page_width: float, page_height: float) -> bool:
    return (char_count < OCR_MIN_CHARS and page_width * page_height >= OCR_MIN_PAGE_AREA) or bad_glyph_ratio >= OCR_BAD_GLYPH_RATIO


def _page_source(page: PageData) -> str:
    return page.raw_text or "\n".join(b.text for b in page.text_blocks)


def route_pages(document: ExtractedDocument, stats: ConversionStats, ocr_engine: Any = None,
                password: str | None = None, language: str | None = None) -> ExtractedDocument:
    """OCR only deficient pages and keep the digital extraction everywhere else."""
    engine = ocr_engine
    engine_name: str | None = None
    stats.scanned = bool(document.pages) and all(not p.text_blocks and not p.tables for p in document.pages)
    updated: list[PageData] = []
    pdf = None
    try:
        for page in document.pages:
            raw = _page_source(page)
            chars = len("".join(raw.split()))
            page = replace(page, raw_text=raw)
            broken = page.bad_glyph_ratio >= OCR_BAD_GLYPH_RATIO
            # A short digital page without imagery (a dedication, say) has nothing for OCR to add.
            if not needs_ocr(chars, page.bad_glyph_ratio, page.width, page.height) or (chars and not broken and not page.images):
                updated.append(page)
                continue
            if engine is None:
                engine = OcrEngine(language)
            engine_name = getattr(engine, "name", None) or (None if isinstance(engine, OcrEngine) else type(engine).__name__)
            if engine_name is None:
                stats.ocr_skipped.append({"page_number": page.page_number, "reason": "no_ocr_engine"})
                stats.warn(UNAVAILABLE_MESSAGE)
                updated.append(page)
                continue
            try:
                if pdf is None:
                    pdf = open_pdf(document.source_path or "", password)
                pdf_page = pdf[page.page_number - 1]
                try:
                    scale = min(300.0 / 72.0, 5000.0 / max(page.width, page.height, 1.0))
                    image = pdf_page.render(scale=scale).to_pil().convert("RGB")
                finally:
                    pdf_page.close()
                text = clean_source(engine.recognize(image) or "")
            except OcrEngineUnavailable:
                stats.ocr_skipped.append({"page_number": page.page_number, "reason": "no_ocr_engine"})
                stats.warn(UNAVAILABLE_MESSAGE)
                updated.append(page)
                continue
            except Exception as error:
                stats.warn(f"OCR failed on page {page.page_number}: {error}")
                updated.append(page)
                continue
            found = len("".join(text.split()))
            if not found or (chars and not broken and found < max(OCR_MIN_CHARS, chars * 2)):
                updated.append(page)
                continue
            kept = []
            for img in page.images:
                area = max(0.0, img.bbox[2] - img.bbox[0]) * max(0.0, img.bbox[3] - img.bbox[1])
                if page.width * page.height and area / (page.width * page.height) >= 0.85:
                    stats.drop(page.page_number, img.bbox, "ocr_replaced_scan")
                else:
                    kept.append(img)
            updated.append(replace(page, text_blocks=_ocr_text_blocks(text, page), images=tuple(kept), tables=(),
                                   raw_text=text, ocr_used=True, bad_glyph_ratio=0.0))
            stats.ocr_pages.append({"page_number": page.page_number, "characters": len(text)})
            stats.ocr_engine = engine_name
    finally:
        if pdf is not None:
            pdf.close()
    if not any(p.text_blocks or p.tables for p in updated):
        reason = UNAVAILABLE_MESSAGE if stats.ocr_skipped else "Local OCR did not recover any text."
        raise ScannedPdfError(f"The PDF has no usable text. {reason}")
    return replace(document, pages=tuple(updated))


def _ocr_text_blocks(text: str, page: PageData) -> tuple[TextBlockData, ...]:
    """Lay OCR lines out inside the body area so none is mistaken for margin furniture."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    top, span = page.height * 0.12, page.height * 0.76
    step = min(16.0, span / max(len(lines), 1))
    blocks = []
    for i, value in enumerate(lines):
        y0 = top + i * step
        bbox = (page.width * 0.1, y0, page.width * 0.9, y0 + step * 0.8)
        blocks.append(TextBlockData(page.page_number, i, bbox, (LineData(value, bbox, (), markup=value),), value, 12.0, 12.0, 0.0))
    return tuple(blocks)


_XHTML = "{http://www.w3.org/1999/xhtml}"
_BLOCK_TAGS = {_XHTML + t for t in ("p", "h1", "h2", "h3", "li", "td", "th", "pre", "figcaption", "br", "div", "aside", "section")}


def epub_tokens(path: Path) -> list[str]:
    """Words actually present in the packaged content documents."""
    tokens: list[str] = []
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not (name.startswith("EPUB/text/") and name.endswith(".xhtml")) or name.endswith("colophon.xhtml"):
                continue
            body = etree.fromstring(archive.read(name), parser).find(f"{_XHTML}body")
            out: list[str] = []

            def collect(el: Any) -> None:
                block = el.tag in _BLOCK_TAGS
                if block:
                    out.append("\n")
                out.append(el.text or "")
                for c in el:
                    collect(c)
                    out.append(c.tail or "")
                if block:
                    out.append("\n")

            if body is not None:
                collect(body)
            tokens.extend(tokenize_words("".join(out)))
    return tokens


@dataclass(frozen=True)
class ConversionOutcome:
    exit_code: int
    output_path: Path | None
    message: str = ""
    report: dict[str, Any] | None = None


class ConversionPipeline:
    def __init__(
        self,
        input_path: str | Path,
        output_path: str | Path | None = None,
        title: str | None = None,
        include_colophon: bool = False,
        ocr_heuristics: bool = False,
        report_path: str | Path | None = None,
        ocr_engine: Any = None,
        *,
        author: str | None = None,
        language: str | None = None,
        isbn: str | None = None,
        publisher: str | None = None,
        password: str | None = None,
        cover: str | Path | None = None,
        epubcheck: bool = False,
        summary: bool = False,
    ) -> None:
        self.input_path = Path(input_path).expanduser().resolve()
        self.output_path = Path(output_path).expanduser().resolve() if output_path else self.input_path.with_suffix(".epub")
        self.report_path = Path(report_path).expanduser().resolve() if report_path else self.output_path.with_suffix(".report.json")
        self.title, self.author, self.publisher = title, author, publisher
        self.language = normalize_language(language)
        if isbn:
            self.isbn = normalize_isbn(isbn)
        else:
            self.isbn = None
        self.include_colophon, self.ocr_heuristics = include_colophon, ocr_heuristics
        self.ocr_engine = ocr_engine
        self._password = password
        self.cover = Path(cover).expanduser() if cover else None
        self.epubcheck, self.summary = epubcheck, summary
        self.stats = ConversionStats()
        self.report: dict[str, Any] | None = None

    def __repr__(self) -> str:
        return f"ConversionPipeline(input_path={self.input_path.name!r})"

    @contextmanager
    def _stage(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.stats.stage_durations[name] = round(time.perf_counter() - started, 3)

    def _resolve_language(self, declared: str, sample: str) -> tuple[str, str]:
        """CLI language wins. Otherwise a clear reading of the text beats a conflicting metadata tag."""
        if self.language:
            return self.language, "flag"
        guessed = detect_language(sample)
        declared_n = normalize_language(declared, strict=False)
        if guessed and declared_n and guessed != declared_n.split("-")[0].lower():
            return guessed, "text"
        if declared_n:
            return declared_n, "document"
        if guessed:
            return guessed, "text"
        return DEFAULT_LANGUAGE, "default"

    def extract(self) -> CleanedDocument:
        """Run every stage up to a cleaned document and fill ``self.stats.input_tokens``."""
        self.stats = stats = ConversionStats()
        with self._stage("sniff"):
            stats.source_format = sniff_format(self.input_path)
        if stats.source_format == "pdf":
            with self._stage("extract"):
                extracted = PdfExtractor(self.input_path, require_text=False, password=self._password).extract()
            stats.page_count = len(extracted.pages)
            with self._stage("ocr"):
                extracted = route_pages(extracted, stats, self.ocr_engine, self._password, self.language or extracted.metadata.language)
            # Pages left empty because OCR was unavailable contribute no tokens.
            # Join pages before counting so a word hyphenated across a page break is one word.
            stats.input_tokens = tokenize_words("\n".join(p.raw_text for p in extracted.pages))
            language, language_source = self._resolve_language(
                extracted.metadata.language, " ".join(p.raw_text for p in extracted.pages[:30])
            )
            with self._stage("clean"):
                document = PdfCleaner(stats=stats, ocr_heuristics=self.ocr_heuristics, language=language, password=self._password).clean(extracted)
        else:
            with self._stage("extract"):
                document = OfficeExtractor(self.input_path, stats, stats.source_format).extract()
            sample = " ".join(strip_markup(t) for c in document.chapters[:10] for u in c.items for t in unit_texts(u))
            language, language_source = self._resolve_language(document.metadata.language, sample)
            stats.page_count = max((u.page_number for c in document.chapters for u in c.items), default=0)
        meta = document.metadata
        junk = bool(meta.title and _JUNK_TITLE.match(meta.title))
        if junk:
            meta = replace(meta, title="")
        self._language_source = language_source
        self._title_was_junk = junk
        return replace(document, metadata=replace(meta, language=language), rtl=document.rtl or is_rtl_language(language))

    def run(self) -> Path:
        """Convert and return the EPUB path. Raises a ``ConversionError`` on any failure."""
        started = time.perf_counter()
        if self.output_path == self.input_path or self.report_path in (self.input_path, self.output_path):
            raise MetadataError("Input, output and report paths must be different files.")
        override = load_cover_image(self.cover) if self.cover else None
        jar = None
        if self.epubcheck:
            from pdf_to_epub import epubcheck
            jar = epubcheck.require_epubcheck()

        document = self.extract()
        stats = self.stats
        if stats.warnings:
            logger.warning("%d conversion warning(s); details are in the report.", len(stats.warnings))
        if override:
            base = document.cover or CoverInfo("NONE", 0.0, None)
            document = replace(document, cover=replace(base, jpeg=override[0], width=override[1], height=override[2], source="override"))
        title = self.title or document.metadata.title or title_page_title(document.title_page) or self.input_path.stem
        if self.title:
            title_source = "flag"
        elif document.metadata.title:
            title_source = "document"
        elif title_page_title(document.title_page):
            title_source = "title page"
        else:
            title_source = "file name"
        if document.metadata.title and document.title_page and title_page_title(document.title_page):
            page_title = title_page_title(document.title_page)
            if page_title and document.metadata.title and page_title.casefold() != document.metadata.title.casefold() and not self.title:
                stats.warnings.append(
                    f"The title page reads “{page_title}”; the document metadata reads “{document.metadata.title}”. "
                    f"The title was taken from the {title_source}."
                )
        author = self.author or document.metadata.author
        author_source = "flag" if self.author else ("document" if document.metadata.author else "none")
        if not author and document.title_page and document.title_page.authors:
            author_source = "title page"

        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pdf-to-epub-", dir=self.output_path.parent) as tmp:
            staged = Path(tmp) / "staged.epub"
            with self._stage("build"):
                result = EpubBuilder(staged, title=title, language=document.metadata.language, publisher=self.publisher,
                                     author=self.author, isbn=self.isbn).build(document, include_colophon=self.include_colophon)
            stats.warnings.extend(result.warnings)
            stats.cover = {**(stats.cover or {"classification": "NONE", "confidence": 0.0, "page_number": None}), "source": result.cover_source}
            produced = epub_tokens(staged)
            source = stats.input_tokens or []
            with self._stage("recall"):
                recall = multiset_recall(source, produced, stats.furniture_tokens())

            def report(failure: ConversionError | None = None) -> dict[str, Any]:
                data = build_report(stats=stats, document=document, chapter_files=result.chapter_files,
                                    runtime_seconds=time.perf_counter() - started, input_path=self.input_path,
                                    output_path=self.output_path, counts=result.counts, produced=produced)
                if failure is not None:
                    data["status"], data["output"]["written"] = "failed", False
                    previous = self._set_aside_previous()
                    if previous is not None:
                        data["output"]["previous_moved_to"] = sanitize_telemetry_payload(previous.name)
                        failure.add_detail(f"The earlier file at that path was moved to {previous.name}.")
                data["metadata"] = {
                    "title": {"value": title, "source": title_source},
                    "author": {"value": author or "", "source": author_source},
                    "language": {"value": document.metadata.language, "source": getattr(self, "_language_source", "default")},
                    "publisher": {"value": self.publisher or document.metadata.publisher or "", "source": "flag" if self.publisher else "document"},
                    "isbn": {"value": self.isbn or "", "source": "flag" if self.isbn else "none"},
                }
                if getattr(self, "_title_was_junk", False) and not self.title:
                    data["metadata"]["title"]["rejected"] = "document title looked like a placeholder"
                data = self._scrub_report(data)
                write_report(self.report_path, data)
                if self.summary:
                    self.report_path.with_suffix(".summary.txt").write_text(summarize_report(data), encoding="utf-8")
                self.report = data
                return data

            try:
                if recall < RECALL_THRESHOLD:
                    raise RecallGateError(recall, RECALL_THRESHOLD)
                if jar is not None:
                    from pdf_to_epub import epubcheck
                    stats.epubcheck = {"status": "failed"}
                    with self._stage("epubcheck"):
                        stats.epubcheck = epubcheck.check_epub(staged, jar)
                    if stats.epubcheck["status"] != "passed":
                        raise EpubCheckError("EPUBCheck reported errors:\n" + "\n".join(stats.epubcheck["messages"][:10]))
            except (RecallGateError, EpubCheckError) as error:
                report(error)
                raise
            os.replace(staged, self.output_path)
        report()
        return self.output_path

    def _set_aside_previous(self) -> Path | None:
        """Clear a stale EPUB from the output path without destroying it."""
        if not self.output_path.is_file():
            return None
        target, n = self.output_path.with_name(self.output_path.name + ".previous"), 1
        while target.exists():
            n += 1
            target = self.output_path.with_name(f"{self.output_path.name}.previous{n}")
        os.replace(self.output_path, target)
        return target

    def execute(self) -> ConversionOutcome:
        """Run without raising and map the result to a process exit code."""
        try:
            return ConversionOutcome(0, self.run(), "", self.report)
        except ConversionError as error:
            return ConversionOutcome(error.exit_code, None, self._scrub(str(error)), self.report)
        except Exception as error:  # unexpected failures still map to a defined exit code
            return ConversionOutcome(1, None, self._scrub(f"Conversion failed: {error}"), self.report)

    def _scrub(self, message: str) -> str:
        return scrub_password(message, self._password)

    def _scrub_report(self, data: dict[str, Any]) -> dict[str, Any]:
        if not self._password:
            return data

        def walk(value: Any) -> Any:
            if isinstance(value, str):
                return scrub_password(value, self._password)
            if isinstance(value, dict):
                return {k: walk(v) for k, v in value.items()}
            if isinstance(value, list):
                return [walk(v) for v in value]
            return value

        return walk(data)


def convert(input_path: str | Path, output_path: str | Path | None = None, **options: Any) -> Path:
    return ConversionPipeline(input_path, output_path, **options).run()
