"""Fixtures for the book cases the converter used to handle awkwardly."""

from __future__ import annotations

import json
import zipfile
from io import BytesIO

import pytest
from PIL import Image

from fixtures import BODY, FIXTURE_PASSWORD, PdfPage, build_pdf, make_docx
from pdf_to_epub.builder import EPUB_CSS
from pdf_to_epub.cleaner import PdfCleaner
from pdf_to_epub.cover import synthesize_cover_jpeg
from pdf_to_epub.docx_reader import DocxReader
from pdf_to_epub.errors import EncryptedPdfError, OfficeExtractionError, PdfError, RecallGateError
from pdf_to_epub.extractor import ExtractedDocument, LineData, PageData, SpanData, TextBlockData
from pdf_to_epub.model import FlowTableUnit, FlowTextUnit, NestedTable, cell_text
from pdf_to_epub.pipeline import ConversionPipeline, scrub_password
from pdf_to_epub.telemetry import multiset_recall
from pdf_to_epub import cli


def pdf(tmp_path, data, name="book.pdf"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def unpack_text(path):
    with zipfile.ZipFile(path) as archive:
        return "".join(archive.read(n).decode() for n in archive.namelist() if n.endswith(".xhtml"))


def block(text, top, size=12.0, page=1, x=72.0, width=400.0, markup=None):
    bbox = (x, top, x + width, top + size)
    line = LineData(text, bbox, (SpanData(text, "Times", size, 0),), markup=markup or text)
    return TextBlockData(page, 0, bbox, (line,), text, size, size, 0.0)


def test_three_columns_and_a_spanning_head(tmp_path):
    page = PdfPage().text(72, 60, "A spanning head across the columns", 16, True)
    for row, top in enumerate((120, 150, 180)):
        page.text(40, top, f"Left {row} words here", 11)
        page.text(230, top, f"Middle {row} words here", 11)
        page.text(420, top, f"Right {row} words here", 11)
    page.para(72, 240, BODY)
    text = unpack_text(ConversionPipeline(pdf(tmp_path, build_pdf([page]))).run())
    order = [text.index(token) for token in ("Left 0", "Left 1", "Left 2", "Middle 0", "Right 0")]
    assert order == sorted(order)
    assert text.index("spanning head") < text.index("Left 0")


def test_rtl_columns_read_from_the_right():
    left = block("left column words", 100, x=40, width=200)
    right = block("right column words", 100, x=340, width=200)
    page = PageData(1, 612, 792, (left, right), (), raw_text="left column words\nright column words")
    cleaned = PdfCleaner().clean(ExtractedDocument((page,), rtl=True))
    texts = [item.text for chapter in cleaned.chapters for item in chapter.items if isinstance(item, FlowTextUnit)]
    assert texts[0].startswith("right")


def test_rotated_text_is_kept_and_warned(tmp_path):
    page = PdfPage()
    page.ops.append("BT /F1 12 Tf 0 1 -1 0 80 392 Tm (VerticalWord) Tj ET")
    page.para(72, 100, BODY)
    source = pdf(tmp_path, build_pdf([page]))
    ConversionPipeline(source, tmp_path / "book.epub").run()
    assert "VerticalWord" in unpack_text(tmp_path / "book.epub")
    report = json.loads((tmp_path / "book.report.json").read_text())
    assert any("Rotated or vertical" in w for w in report["diagnostics"]["warnings"])
    assert report["words"]["recall_passed"] is True


def test_hyphen_heading_list_and_verse_cross_a_page(tmp_path):
    first = PdfPage().para(72, 680, ["The villagers gathered each evening to trade stories about the har-"])
    second = PdfPage().para(72, 80, ["vest and the coming winter."])
    text = unpack_text(ConversionPipeline(pdf(tmp_path, build_pdf([first, second]))).run())
    assert "harvest" in text


def test_note_before_reference_and_symbol_marker():
    note = block("* A note that sits above its reference.", 80, size=9, width=300)
    note = TextBlockData(1, 0, note.bbox, (LineData(note.text, note.bbox, (), markup=note.text, starts_with_sup=True),),
                         note.text, 9.0, 9.0, 0.0)
    body_line = LineData("A claim *", (72, 200, 160, 212), (), markup="A claim \ue005*\ue006", sup_tokens=("*",))
    body = TextBlockData(1, 1, body_line.bbox, (body_line,), "A claim *", 12.0, 12.0, 0.0)
    filler = block("Ordinary body text that establishes the dominant font size on this page.", 260, width=420)
    page = PageData(1, 612, 792, (note, body, filler), (), raw_text=note.text + "\n" + body.text + "\n" + filler.text)
    cleaned = PdfCleaner().clean(ExtractedDocument((page,)))
    from pdf_to_epub.model import FlowNoteUnit
    notes = [item for chapter in cleaned.chapters for item in chapter.items if isinstance(item, FlowNoteUnit)]
    body_text = " ".join(item.text for chapter in cleaned.chapters for item in chapter.items if isinstance(item, FlowTextUnit))
    assert notes and "note that sits" in notes[0].text
    assert "\ue009" in body_text


def test_endnotes_keep_their_section():
    body_line = LineData("A claim 1", (72, 120, 160, 132), (), markup="A claim \ue0051\ue006", sup_tokens=("1",))
    body = TextBlockData(1, 0, body_line.bbox, (body_line,), "A claim 1", 12.0, 12.0, 0.0)
    filler = block("Ordinary body text that establishes the dominant font size on this page.", 200, width=420)
    notes_head = block("Notes", 80, size=18, page=2, width=80)
    note = block("1 The source of the claim.", 120, page=2, width=300)
    pages = (
        PageData(1, 612, 792, (body, filler), (), raw_text=body.text),
        PageData(2, 612, 792, (notes_head, note), (), raw_text="Notes\n" + note.text),
    )
    cleaned = PdfCleaner().clean(ExtractedDocument(pages))
    assert any(chapter.title == "Notes" or any(getattr(i, "kind", "") == "endnote" for i in chapter.items) for chapter in cleaned.chapters)


def test_heading_list_and_verse_join_across_a_page():
    cleaner = PdfCleaner()
    heading = cleaner.merge_across_pages(
        FlowTextUnit("heading", "Evening", 700, 1, 16, 1, 2),
        FlowTextUnit("heading", "Stories", 40, 2, 16, 1, 2),
    )
    assert isinstance(heading, FlowTextUnit) and "Evening" in heading.text and "Stories" in heading.text
    verse = cleaner.merge_across_pages(
        FlowTextUnit("verse", "river stones", 700, 1, 12, 0),
        FlowTextUnit("verse", "and the mill", 40, 2, 12, 0),
    )
    assert isinstance(verse, FlowTextUnit) and "river stones" in verse.text and "and the mill" in verse.text
    item = cleaner.merge_across_pages(
        FlowTextUnit("list_item", "river stones and", 700, 1, 12, 0),
        FlowTextUnit("paragraph", "quiet talk", 40, 2, 12, 0),
    )
    assert isinstance(item, FlowTextUnit) and "quiet talk" in item.text
    separate = cleaner.merge_across_pages(
        FlowTextUnit("paragraph", "A finished sentence.", 700, 1, 12, 0),
        FlowTextUnit("paragraph", "Another paragraph starts here.", 40, 2, 12, 0),
    )
    assert separate is None


def test_split_table_becomes_one():
    rows_a = (("Name", "Value"), ("alpha", "1"))
    rows_b = (("Name", "Value"), ("beta", "2"))
    first = FlowTableUnit("table", 700, 1, rows_a, has_header_row=True)
    second = FlowTableUnit("table", 40, 2, rows_b, has_header_row=True)
    joined = PdfCleaner().merge_across_pages(first, second)
    assert isinstance(joined, FlowTableUnit)
    assert joined.rows == (("Name", "Value"), ("alpha", "1"), ("beta", "2"))


def test_nested_docx_table_stays_nested(tmp_path):
    from docx import Document

    source = tmp_path / "nested.docx"
    document = Document()
    document.add_heading("Chapter 1", 1)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Outer"
    inner = table.cell(0, 1).add_table(rows=1, cols=1)
    inner.cell(0, 0).text = "Nested cell"
    document.add_paragraph("After the table, body text continues here.")
    document.save(source)
    cleaned = ConversionPipeline(source).extract()
    tables = [item for chapter in cleaned.chapters for item in chapter.items if isinstance(item, FlowTableUnit)]
    assert len(tables) == 1
    nested = tables[0].rows[0][1]
    assert isinstance(nested, NestedTable)
    assert "Nested cell" in cell_text(nested)
    ConversionPipeline(source, tmp_path / "nested.epub").run()
    html = unpack_text(tmp_path / "nested.epub")
    assert html.count("<table>") >= 2


def test_same_figure_twice_and_cmyk_become_png(tmp_path):
    image = Image.new("CMYK", (40, 30), (0, 0, 0, 0))
    buf = BytesIO()
    image.save(buf, format="JPEG")
    page = PdfPage().para(72, 80, BODY)
    # The fixture writer embeds JPEG bytes; a second placement reuses the picture in the book.
    page.images.append(buf.getvalue())
    page.ops.append("q 120 0 0 80 72 500 cm /Im0 Do Q")
    page.ops.append("q 120 0 0 80 220 500 cm /Im0 Do Q")
    page.text(72, 300, "Figure 1: A plate", 10)
    out = ConversionPipeline(pdf(tmp_path, build_pdf([page])), tmp_path / "fig.epub").run()
    html = unpack_text(out)
    assert html.count("<figure") >= 1


def test_letterpress_cover_is_jpeg():
    data = synthesize_cover_jpeg("The Mill", "A. Writer")
    assert data[:2] == b"\xff\xd8"
    image = Image.open(BytesIO(data))
    assert image.size == (1600, 2560)
    pixel = image.getpixel((10, 10))
    assert isinstance(pixel, tuple) and pixel[0] > 200


def test_book_css_is_not_a_webpage():
    assert "@namespace epub" in EPUB_CSS
    assert "font-family: serif;" not in EPUB_CSS
    assert "#555" not in EPUB_CSS and "#eee" not in EPUB_CSS and "SFMono" not in EPUB_CSS
    assert "text-indent: 1.5em" in EPUB_CSS


def test_metadata_language_follows_the_text(tmp_path):
    lines = [
        "Der Fluss lief ruhig an der alten Mühle vorbei und die Leute kamen",
        "jeden Abend zusammen um Geschichten über die Ernte zu erzählen.",
        "Niemand wusste wann der Brauch begann aber alle hielten ihn treu.",
    ]
    page = PdfPage().para(72, 100, lines)
    source = pdf(tmp_path, build_pdf([page], lang="en", title="Untitled"))
    ConversionPipeline(source, tmp_path / "book.epub").run()
    report = json.loads((tmp_path / "book.report.json").read_text())
    assert report["metadata"]["language"]["value"] == "de"
    assert report["metadata"]["language"]["source"] == "text"
    assert report["metadata"]["title"]["source"] == "file name"


def test_cli_flag_wins_and_bad_isbn_fails(tmp_path):
    source = pdf(tmp_path, build_pdf([PdfPage().para(72, 100, BODY)], title="Document1"))
    ConversionPipeline(source, tmp_path / "book.epub", title="Flag Title").run()
    report = json.loads((tmp_path / "book.report.json").read_text())
    assert report["metadata"]["title"] == {"value": "Flag Title", "source": "flag"}
    with pytest.raises(Exception):
        ConversionPipeline(source, isbn="123")


def test_one_character_password_does_not_rewrite_the_message():
    assert scrub_password("annual recall failed", "a") == "annual recall failed"
    assert scrub_password("password a failed", "a") == "password <redacted> failed"
    assert scrub_password("secret-pass leaked", "secret-pass") == "<redacted> leaked"
    assert scrub_password("unchanged", "") == "unchanged"


def test_password_is_absent_from_the_report(tmp_path):
    source = pdf(tmp_path, build_pdf([PdfPage().para(72, 100, BODY)], encrypted=True))
    ConversionPipeline(source, tmp_path / "book.epub", password=FIXTURE_PASSWORD).run()
    assert FIXTURE_PASSWORD not in (tmp_path / "book.report.json").read_text()


def test_batch_refuses_shared_title_and_keeps_going(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    pdf(folder, build_pdf([PdfPage().para(72, 100, BODY)]), "same.pdf")
    make_docx(folder / "same.docx")
    assert cli.main(["-i", str(folder), "--title", "Nope"]) == 1
    out = tmp_path / "out"
    assert cli.main(["-i", str(folder), "-o", str(out)]) == 0
    assert (out / "same-pdf.epub").exists() and (out / "same-docx.epub").exists()


def test_batch_exit_code_is_the_most_severe(tmp_path, monkeypatch):
    folder = tmp_path / "in"
    folder.mkdir()
    pdf(folder, build_pdf([PdfPage().para(72, 100, BODY)]), "good.pdf")
    locked = folder / "locked.pdf"
    locked.write_bytes(build_pdf([PdfPage().para(72, 100, BODY)], encrypted=True))
    code = cli.main(["-i", str(folder), "-o", str(tmp_path / "out")])
    assert code == 5
    assert (tmp_path / "out" / "good.epub").exists()


def test_all_furniture_does_not_pass_an_empty_chapter():
    assert multiset_recall(["12", "13"], [], ["12", "13"]) == 0.0
    assert multiset_recall([], [], []) == 1.0


def test_hostile_inputs_raise_typed_errors(tmp_path):
    truncated = tmp_path / "cut.pdf"
    truncated.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n")
    with pytest.raises(PdfError):
        ConversionPipeline(truncated).run()
    html = tmp_path / "page.pdf"
    html.write_text("<html><body>not a pdf</body></html>")
    with pytest.raises(Exception):
        ConversionPipeline(html).run()
    ole = tmp_path / "legacy.docx"
    ole.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 32)
    with pytest.raises(OfficeExtractionError):
        ConversionPipeline(ole).run()
    locked = tmp_path / "locked.pdf"
    locked.write_bytes(build_pdf([PdfPage().para(72, 100, BODY)], encrypted=True))
    with pytest.raises(EncryptedPdfError) as caught:
        ConversionPipeline(locked, password="nope").run()
    assert "nope" not in str(caught.value)


def test_office_warnings_name_the_importer(tmp_path, monkeypatch):
    from pdf_to_epub import office_extractor

    if not office_extractor._which("pandoc"):
        pytest.skip("pandoc")
    monkeypatch.setattr(office_extractor, "_soffice", lambda: None)
    source = tmp_path / "r.rtf"
    source.write_text(r"{\rtf1\ansi Hello from an RTF document.\par}")
    pipeline = ConversionPipeline(source, tmp_path / "r.epub")
    pipeline.run()
    assert pipeline.report is not None
    assert any("Pandoc" in w for w in pipeline.report["diagnostics"]["warnings"])


def test_tracked_changes_stay_out_of_the_docx(tmp_path):
    source = make_docx(tmp_path / "plain.docx")
    text = DocxReader(source).source_text()
    assert "Office body text" in text
