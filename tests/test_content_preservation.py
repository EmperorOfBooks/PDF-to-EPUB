"""Regression tests for content-loss and recall-gate defects."""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace

import pytest

from fixtures import BODY, PdfPage, build_pdf, make_docx
from pdf_to_epub import epubcheck, pipeline
from pdf_to_epub.errors import EpubCheckError, RecallGateError
from pdf_to_epub.builder import EpubBuilder
from pdf_to_epub.cleaner import ChapterContent, CleanedDocument, FlowTableUnit, FlowTextUnit, PdfCleaner
from pdf_to_epub.extractor import ExtractedDocument, LineData, PageData, SpanData, TextBlockData
from pdf_to_epub.inline import strip_markup
from pdf_to_epub.office_extractor import OfficeExtractor
from pdf_to_epub.pipeline import ConversionPipeline
from pdf_to_epub.telemetry import ConversionStats, multiset_recall


def block(text, top, size=12.0, page=1, x=72.0, width=400.0, bold=0.0):
    bbox = (x, top, x + width, top + size)
    line = LineData(text, bbox, (SpanData(text, "Times", size, 0),), markup=text)
    return TextBlockData(page, 0, bbox, (line,), text, size, size, bold)


def page_of(*blocks, number=1):
    return PageData(number, 612, 792, tuple(blocks), (), raw_text="\n".join(b.text for b in blocks))


def items_of(document):
    return [item for chapter in document.chapters for item in chapter.items]


def words_of(document):
    return " ".join(strip_markup(item.text) for item in items_of(document) if isinstance(item, FlowTextUnit)).split()


FILLER = "Ordinary body text that establishes the dominant font size on this page."


@pytest.mark.parametrize("token", ["I", "IV", "III", "XML", "did", "civil", "mild", "LLM", "CLI", "DVD", "1999", "10", "123456", "Привет", "東京"])
def test_short_body_lines_survive(token):
    stats = ConversionStats()
    doc = ExtractedDocument((page_of(block(FILLER, 100), block(token, 300, width=40), block(FILLER, 500)),))
    cleaned = PdfCleaner(stats=stats).clean(doc)
    assert token in words_of(cleaned)
    assert not stats.drops


@pytest.mark.parametrize("token", ["12", "iv", "xii", "XIV"])
@pytest.mark.parametrize("top", [20, 760])
def test_margin_page_numbers_are_dropped_and_counted(token, top):
    stats = ConversionStats()
    doc = ExtractedDocument((page_of(block(FILLER, 300), block(token, top, x=300, width=20)),))
    cleaned = PdfCleaner(stats=stats).clean(doc)
    assert token not in words_of(cleaned)
    assert [drop.reason for drop in stats.drops] == ["page_number"]


@pytest.mark.parametrize("token", ["civil", "did", "mild", "XML", "iiii"])
def test_invalid_roman_numerals_in_margin_survive(token):
    stats = ConversionStats()
    doc = ExtractedDocument((page_of(block(FILLER, 300), block(token, 760, width=40)),))
    assert token in words_of(PdfCleaner(stats=stats).clean(doc))


@pytest.mark.parametrize("token", ["7", "IV"])
@pytest.mark.parametrize("top", [30, 100])
def test_bare_chapter_number_becomes_heading(token, top):
    doc = ExtractedDocument((page_of(block(token, top, size=28, width=40), block(FILLER, 200), block(FILLER, 260)),))
    headings = [item for item in items_of(PdfCleaner().clean(doc)) if isinstance(item, FlowTextUnit) and item.kind == "heading"]
    assert [h.text for h in headings] == [token]
    assert headings[0].level == 1


def test_html_blocks_are_consumed_once(tmp_path):
    html = (
        "<html><body><ul><li><p>Item</p></li></ul>"
        "<table><tr><td><p>Cell</p></td><td><h1>Inner</h1>"
        "<table><tr><td>Nested</td></tr></table></td></tr></table>"
        "<pre><code>keep = 1</code></pre><blockquote>Quoted words</blockquote><div>Loose words</div>"
        "</body></html>"
    )
    cleaned = OfficeExtractor(tmp_path / "x.odt")._extract_from_html5(html, tmp_path)
    items = items_of(cleaned)
    texts = [item for item in items if isinstance(item, FlowTextUnit)]
    tables = [item for item in items if isinstance(item, FlowTableUnit)]
    assert [strip_markup(t.text) for t in texts if "Item" in t.text] == ["Item"]
    assert [t.kind for t in texts if "Item" in t.text] == ["list_item"]
    from pdf_to_epub.model import NestedTable, cell_text
    assert len(tables) == 1 and len(tables[0].rows) == 1 and len(tables[0].rows[0]) == 2
    nested = tables[0].rows[0][1]
    assert isinstance(nested, NestedTable)
    assert "Inner" in nested.lead and "Nested" in cell_text(nested)
    assert not tables[0].has_header_row
    assert not any("Cell" in t.text or t.kind == "heading" for t in texts)
    joined = " ".join(t.text for t in texts)
    assert "keep = 1" in joined and "Quoted words" in joined and "Loose words" in joined


def render(*units):
    item, _ = EpubBuilder("unused.epub")._build_chapter(1, ChapterContent("T", tuple(units)))
    return item.content.decode()


def heading(text, level):
    return FlowTextUnit("heading", text, 0, 1, 18, 1.0, level=level, is_chapter_heading=level == 1)


def test_heading_levels_are_preserved():
    content = render(heading("Alpha", 1), heading("Beta", 2), heading("Gamma", 3))
    assert ">Alpha</h1>" in content and ">Beta</h2>" in content and ">Gamma</h3>" in content
    assert "subtitle" not in content


def test_chapter_label_and_title_merge():
    content = render(heading("Chapter 1", 1), heading("The Mill", 1))
    assert 'Chapter 1 <span class="subtitle">The Mill</span></h1>' in content


def test_pdf_headings_get_ranked_levels():
    doc = ExtractedDocument((page_of(
        block("The Mill", 90, size=24), block(FILLER, 150),
        block("Evening", 200, size=18), block(FILLER, 250),
        block("Winter", 300, size=15), block(FILLER, 350),
    ),))
    levels = [item.level for item in items_of(PdfCleaner().clean(doc)) if isinstance(item, FlowTextUnit) and item.kind == "heading"]
    assert levels == [1, 2, 3]


def _lossy_cleaner(monkeypatch):
    original = pipeline.PdfCleaner.clean

    def lossy(self, document):
        cleaned = original(self, document)
        chapter = cleaned.chapters[0]
        return replace(cleaned, chapters=(replace(chapter, items=(FlowTextUnit("paragraph", "The", 0, 1, 12, 0),)),))

    monkeypatch.setattr(pipeline.PdfCleaner, "clean", lossy)


def test_low_recall_fails_pipeline_without_output(tmp_path, monkeypatch):
    source = tmp_path / "a.pdf"
    source.write_bytes(build_pdf([PdfPage().para(72, 100, BODY)]))
    _lossy_cleaner(monkeypatch)
    with pytest.raises(Exception, match="[Rr]ecall"):
        ConversionPipeline(source, tmp_path / "a.epub").run()
    assert not (tmp_path / "a.epub").exists()
    report = json.loads((tmp_path / "a.report.json").read_text())
    assert report["words"]["recall_passed"] is False


def test_office_documents_have_input_tokens(tmp_path, monkeypatch):
    source = make_docx(tmp_path / "a.docx")
    ConversionPipeline(source, tmp_path / "a.epub").run()
    report = json.loads((tmp_path / "a.report.json").read_text())
    assert report["words"]["input"] and report["words"]["recall_passed"] is True

    original = pipeline.OfficeExtractor.extract

    def lossy(self):
        return CleanedDocument((ChapterContent("x", (FlowTextUnit("paragraph", "Office", 0, 1, 12, 0),)),)) if original(self) else None

    monkeypatch.setattr(pipeline.OfficeExtractor, "extract", lossy)
    with pytest.raises(Exception, match="[Rr]ecall"):
        ConversionPipeline(source, tmp_path / "b.epub").run()
    assert not (tmp_path / "b.epub").exists()


class FakeOcr:
    name = "fake-ocr"

    def recognize(self, image):
        return "\n".join(BODY * 2)


def test_ocr_recovered_book_is_gated(tmp_path, monkeypatch):
    source = tmp_path / "scan.pdf"
    source.write_bytes(build_pdf([PdfPage().image(0, 0, 612, 792, "gray")]))
    ConversionPipeline(source, tmp_path / "ok.epub", ocr_engine=FakeOcr()).run()
    report = json.loads((tmp_path / "ok.report.json").read_text())
    assert report["words"]["input"] > 20 and report["words"]["recall_gate_applies"] is True
    with zipfile.ZipFile(tmp_path / "ok.epub") as archive:
        assert "villagers" in archive.read("EPUB/text/chapter_1.xhtml").decode()
    _lossy_cleaner(monkeypatch)
    with pytest.raises(Exception, match="[Rr]ecall"):
        ConversionPipeline(source, tmp_path / "bad.epub", ocr_engine=FakeOcr()).run()


def test_removed_furniture_cannot_mask_lost_body_words():
    furniture = ["the"] * 50
    body = ["the"] * 50
    # Two lost body words are 4% of the body, even though they are 2% of all input.
    assert multiset_recall(furniture + body, body[2:], furniture) == pytest.approx(0.96)
    assert multiset_recall(furniture + body, body, furniture) == 1.0
    assert multiset_recall(["a", "b"], ["a"], ["unrelated"]) == 0.5


def _existing_output(tmp_path):
    source = tmp_path / "book.pdf"
    source.write_bytes(build_pdf([PdfPage().para(72, 100, BODY)]))
    output = tmp_path / "book.epub"
    output.write_bytes(b"earlier book")
    return source, output


def _assert_set_aside(tmp_path, output):
    assert not output.exists()
    assert (tmp_path / "book.epub.previous").read_bytes() == b"earlier book"
    report = json.loads((tmp_path / "book.report.json").read_text())
    assert report["status"] == "failed" and report["output"]["written"] is False
    assert report["output"]["previous_moved_to"] == "book.epub.previous"


def test_failed_recall_clears_existing_output(tmp_path, monkeypatch):
    source, output = _existing_output(tmp_path)
    _lossy_cleaner(monkeypatch)
    with pytest.raises(RecallGateError, match="book.epub.previous"):
        ConversionPipeline(source, output).run()
    _assert_set_aside(tmp_path, output)
    output.write_bytes(b"second book")
    assert ConversionPipeline(source, output).execute().exit_code == 3
    assert (tmp_path / "book.epub.previous2").read_bytes() == b"second book"
    assert (tmp_path / "book.epub.previous").read_bytes() == b"earlier book"


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_epubcheck_clears_existing_output(tmp_path, monkeypatch, timeout):
    source, output = _existing_output(tmp_path)

    def check(*_):
        if timeout:
            raise EpubCheckError("EPUBCheck timed out.")
        return {"status": "failed", "messages": ["ERROR"]}

    monkeypatch.setattr(epubcheck, "require_epubcheck", lambda: tmp_path / "fake.jar")
    monkeypatch.setattr(epubcheck, "check_epub", check)
    with pytest.raises(EpubCheckError):
        ConversionPipeline(source, output, epubcheck=True).run()
    _assert_set_aside(tmp_path, output)
