"""End-to-end checks of the packaged EPUB."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from fixtures import BODY, PdfPage, book_pdf, build_pdf, make_docx, png_bytes
from pdf_to_epub import ConversionPipeline, MetadataError, cli, convert, epubcheck, pipeline
from pdf_to_epub.builder import EpubBuilder
from pdf_to_epub.cleaner import PdfCleaner
from pdf_to_epub.cover import TitlePage
from pdf_to_epub.extractor import ExtractedDocument, ImageData, LineData, PageData, TextBlockData
from pdf_to_epub.inline import link, note_ref, page_break
from pdf_to_epub.language import hyphenator_for, is_chapter_heading
from pdf_to_epub.model import ChapterContent, CleanedDocument, FlowImageUnit, FlowNoteUnit, FlowTableUnit, FlowTextUnit, NestedTable, unit_texts


def unpack(path) -> dict[str, str]:
    with zipfile.ZipFile(path) as archive:
        return {n.removeprefix("EPUB/"): archive.read(n).decode() for n in archive.namelist()
                if n.endswith((".xhtml", ".opf", ".ncx", ".css", ".svg"))}


def body_of(files):
    return "".join(v for k, v in files.items() if k.startswith("text/"))


def pdf(tmp_path, data, name="stem-name.pdf"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def build(tmp_path, *chapters, **options):
    doc = options.pop("doc", None) or CleanedDocument(tuple(ChapterContent(f"C{i}", tuple(c)) for i, c in enumerate(chapters)))
    out = tmp_path / "built.epub"
    EpubBuilder(out, **options).build(doc)
    return unpack(out)


def image(data=None, alt="", ext="png", **kw):
    return FlowImageUnit("image", 0, 1, data or png_bytes(), ext, alt, **kw)


def test_graphic_cover_becomes_cover_image_only(tmp_path):
    files = unpack(convert(pdf(tmp_path, book_pdf(with_cover=True))))
    assert 'href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"' in files["content.opf"]
    assert "Cover Art Words" not in body_of(files) and 'id="page-1"' not in body_of(files)
    assert 'id="page-2"' in body_of(files)
    report = json.loads((tmp_path / "stem-name.report.json").read_text())
    assert report["cover"]["source"] == "rendered"
    assert report["dropped_pages"][0]["reason"] == "cover_page"
    words = report["words"]
    assert words["recall_raw"] < words["recall"] == 1.0
    assert words["excluded_furniture"] > 0 and words["denominator"] == words["input"] - words["excluded_furniture"]


def test_synthesized_cover_and_override(tmp_path):
    source = pdf(tmp_path, book_pdf())
    files = unpack(convert(source, title="Synth Title"))
    assert 'href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"' in files["content.opf"]
    with zipfile.ZipFile(tmp_path / "stem-name.epub") as archive:
        cover = archive.read("EPUB/images/cover.jpg")
    assert cover[:2] == b"\xff\xd8"
    cover = tmp_path / "c.png"
    cover.write_bytes(png_bytes())
    assert 'href="images/cover.jpg"' in unpack(convert(source, cover=cover))["content.opf"]


def test_navigation_page_list_css_and_headings(tmp_path):
    files = unpack(convert(pdf(tmp_path, book_pdf())))
    nav, body = files["nav.xhtml"], body_of(files)
    for kind in ("toc", "landmarks", "page-list"):
        assert f'epub:type="{kind}"' in nav
    assert 'href="text/chapter_2.xhtml#page-2"' in nav
    assert 'role="doc-pagebreak" id="page-2"' in files["text/chapter_2.xhtml"]
    assert "<navMap>" in files["toc.ncx"]
    css = files["styles/book.css"]
    assert css.index('@namespace epub "http://www.idpf.org/2007/ops";') < css.index("epub|type")
    assert 'Chapter 1 <span class="subtitle">The Mill</span></h1>' in body
    assert ">Evening Stories</h2>" in body and ">Winter</h3>" in body
    assert 'alt="Figure 1: The old mill at dusk"' in body
    assert 'accessModeSufficient">textual<' in files["content.opf"]


def test_metadata_and_title_precedence(tmp_path):
    files = unpack(convert(pdf(tmp_path, book_pdf(title="Meta", author="Someone")), title="Flag", author="Ann Lee",
                           language="de-DE", isbn="978-3-16-148410-0", publisher="Acme"))
    opf = files["content.opf"]
    for expected in ("<dc:title>Flag<", ">Ann Lee</dc:creator>", "<dc:language>de-DE<", "urn:isbn:9783161484100", "<dc:publisher>Acme<"):
        assert expected in opf
    assert 'xml:lang="de-DE"' in files["text/chapter_1.xhtml"]
    assert "<dc:title>Meta<" in unpack(convert(tmp_path / "stem-name.pdf"))["content.opf"]
    assert "<dc:title>stem-name<" in unpack(convert(pdf(tmp_path, book_pdf())))["content.opf"]
    title = PdfPage().text(150, 200, "Detected Title", 30).text(200, 400, "by Jane Doe").text(200, 650, "Acme Press")
    files = unpack(convert(pdf(tmp_path, build_pdf([title, PdfPage().para(72, 100, BODY)]))))
    assert "<dc:title>Detected Title<" in files["content.opf"]
    with pytest.raises(MetadataError):
        ConversionPipeline("x.pdf", isbn="9783161484101")


def test_language_selects_hyphenation_and_patterns():
    de, en = hyphenator_for("de"), hyphenator_for("en")
    assert de and en and de.hd is not en.hd
    cleaner = PdfCleaner(language="de")
    assert cleaner.hyphenator and cleaner.hyphenator.hd is de.hd
    assert hyphenator_for("ja") is None
    assert is_chapter_heading("Kapitel 3", "de", emphasized=False)
    assert not is_chapter_heading("Kapitel 3", "en", emphasized=False)


def test_outline_drives_chapters(tmp_path):
    pages = [PdfPage().para(72, 100, BODY), PdfPage().para(72, 100, BODY)]
    source = pdf(tmp_path, build_pdf(pages, outline=[("Opening", 1), ("Closing", 2)]))
    run = ConversionPipeline(source)
    assert [c.title for c in run.extract().chapters] == ["Opening", "Closing"]
    assert run.stats.structure_source == "outline"


def test_outline_matches_numbered_headings(tmp_path):
    pages = [PdfPage().text(72, 100, "1 Opening", 16).para(72, 140, BODY), PdfPage().text(72, 100, "2 Closing", 16).para(72, 140, BODY)]
    body = body_of(unpack(convert(pdf(tmp_path, build_pdf(pages, outline=[("Opening", 1), ("Closing", 2)])))))
    assert ">1 Opening</h1>" in body and ">Opening</h1>" not in body


def test_pdf_links_survive_only_with_targets(tmp_path):
    first = PdfPage().para(72, 100, BODY).text(72, 200, "Visit the website.").text(72, 260, "Jump ahead.")
    first.links = [((70, 198, 250, 216), "https://example.com/a"), ((70, 258, 250, 276), 2)]
    second = PdfPage().text(72, 90, "Chapter 2", 24).para(72, 140, BODY)
    body = body_of(unpack(convert(pdf(tmp_path, build_pdf([first, second])))))
    assert '<a href="https://example.com/a">Visit the website.</a>' in body
    assert '<a href="chapter_2.xhtml#page-2">Jump ahead.</a>' in body
    files = build(tmp_path, [FlowTextUnit("paragraph", link("page:9", "gone") + " " + link("javascript:alert(1)", "bad"))])
    assert "<a " not in body_of(files) and "gone bad" in body_of(files)


def test_notes_link_across_files(tmp_path):
    files = build(tmp_path, [FlowTextUnit("paragraph", "Claim" + note_ref(1, "1"))], [FlowNoteUnit("endnote", 1, "1", "Source", 2)])
    assert 'href="chapter_2.xhtml#fn1"' in files["text/chapter_1.xhtml"]
    assert 'href="chapter_1.xhtml#fnref1" epub:type="backlink"' in files["text/chapter_2.xhtml"]


def block(text, box, page=1, size=12.0):
    return TextBlockData(page, 0, box, (LineData(text, box, ()),), text, size, size, 0.0)


def test_rtl_script_and_metadata_order():
    left, right = (40.0, 100.0, 280.0, 112.0), (330.0, 100.0, 570.0, 112.0)
    hebrew = PageData(1, 612, 792, (block("שמאל כאן", left), block("ימין כאן", right)), ())
    assert unit_texts(PdfCleaner().clean(ExtractedDocument((hebrew,))).chapters[0].items[0])[0] == "ימין כאן"
    latin = PageData(1, 612, 792, (block("left side.", left), block("right side.", right)), ())
    assert unit_texts(PdfCleaner().clean(ExtractedDocument((latin,), rtl=True)).chapters[0].items[0])[0] == "right side."


def test_repeated_figures_kept_and_margin_logos_dropped():
    pages = tuple(PageData(n, 612, 792, (block("Chapter 1" if n == 1 else f"Body {n}.", (72.0, 120.0, 500.0, 132.0), n),), (
        ImageData(n, 0, (500.0, 20.0, 560.0, 60.0), png_bytes("blue"), "png"),
        ImageData(n, 1, (100.0, 300.0, 400.0, 500.0), png_bytes("green"), "png"))) for n in (1, 2, 3))
    images = [i for c in PdfCleaner().clean(ExtractedDocument(pages)).chapters for i in c.items if isinstance(i, FlowImageUnit)]
    assert [i.page_number for i in images] == [1, 2, 3]
    assert all("Chapter 1" in i.alt and i.alt_inferred for i in images)


@pytest.mark.parametrize("alt", ["", "Figure illustration", "image1.png"])
def test_placeholder_alt_limits_accessibility_claims(tmp_path, alt):
    files = build(tmp_path, [image(alt=alt)])
    opf = files["content.opf"]
    assert 'accessModeSufficient">textual<' not in opf and 'accessibilityHazard">none<' not in opf
    assert "Figure illustration" not in body_of(files)


def test_images_use_core_media_types(tmp_path):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><script>x()</script><rect width="5" height="5"/></svg>'
    files = build(tmp_path, [image(png_bytes("red", fmt="BMP"), "A red square", "bmp"),
                             image(png_bytes("blue", fmt="WEBP"), "A blue square", "webp"),
                             image(svg, "A vector square", "svg"), image(b"garbage", "x", "emf", caption="Kept caption")])
    opf = files["content.opf"]
    assert "octet-stream" not in opf and "bmp" not in opf and "webp" not in opf
    assert opf.count('media-type="image/png"') == 2
    assert "<script" not in files["images/image_3.svg"]
    assert "Kept caption" in body_of(files)


def test_missing_ocr_warns_and_continues(tmp_path, monkeypatch):
    class NoEngine:
        name = None

        def __init__(self, *_):
            pass

    monkeypatch.setattr(pipeline, "OcrEngine", NoEngine)
    source = pdf(tmp_path, build_pdf([PdfPage().para(72, 100, BODY), PdfPage().image(0, 0, 612, 792)]))
    outcome = ConversionPipeline(source).execute()
    assert outcome.exit_code == 0 and outcome.report
    assert "No local OCR engine" in outcome.report["diagnostics"]["warnings"][0]


def test_docx_structure(tmp_path):
    files = unpack(convert(make_docx(tmp_path / "d.docx", title="Doc Title", author="Doc Author")))
    body = body_of(files)
    assert "<dc:title>Doc Title<" in files["content.opf"]
    assert ">A subsection</h2>" in body and ">Deeper detail</h3>" in body
    assert "<strong>bold</strong>" in body and "<li>First bullet</li>" in body and "<th" not in body


def test_cli_module_batch_and_summary(tmp_path):
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    pdf(src, build_pdf([PdfPage().para(72, 100, BODY)]), "one.pdf")
    make_docx(src / "two.docx")
    assert cli.main(["-i", str(src), "-o", str(out), "--summary", "--colophon"]) == 0
    assert "Word recall" in (out / "one.report.summary.txt").read_text()
    assert "text/colophon.xhtml" in unpack(out / "two.epub")
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, "-m", "pdf_to_epub", "-i", str(src / "one.pdf"), "-o", str(tmp_path / "m.epub"),
                           "--report", str(tmp_path / "r.json")], cwd=root, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "r.json").exists()


# ------------------------------------------------------------------ optional local tools


def _need(*tools):
    if not any(shutil.which(t) for t in tools):
        if os.environ.get("REQUIRE_OFFICE_TOOLS"):
            pytest.fail(f"missing tool: {tools}")
        pytest.skip(f"needs {' or '.join(tools)}")


def test_rtf_through_pandoc(tmp_path, monkeypatch):
    from pdf_to_epub import office_extractor

    _need("pandoc")
    monkeypatch.setattr(office_extractor, "_soffice", lambda: None)
    source = tmp_path / "r.rtf"
    source.write_text(r"{\rtf1\ansi{\fonttbl{\f0 Times;}}\f0 Hello from an RTF document.\par Second paragraph.}")
    assert "Hello from an RTF document." in body_of(unpack(convert(source)))


@pytest.mark.parametrize("fmt", ["odt", "doc"])
def test_office_formats_through_libreoffice(tmp_path, fmt):
    _need("soffice", "libreoffice")
    source = make_docx(tmp_path / "s.docx")
    subprocess.run([shutil.which("soffice") or "libreoffice", f"-env:UserInstallation={(tmp_path / 'p').as_uri()}", "--headless",
                    "--convert-to", fmt, "--outdir", str(tmp_path), str(source)], check=True, capture_output=True, timeout=120)
    body = body_of(unpack(convert(tmp_path / f"s.{fmt}")))
    assert "More body text in the second chapter." in body and body.count("First bullet") == 1


@pytest.fixture(scope="module")
def jar():
    found = epubcheck.find_epubcheck()
    if not found or not shutil.which("java"):
        if os.environ.get("REQUIRE_EPUBCHECK"):
            pytest.fail("EPUBCheck is required but Java or the jar is missing")
        pytest.skip("EPUBCheck jar and Java not available")
    return found


def assert_valid(jar, path):
    result = epubcheck.run_epubcheck(jar, path)
    output = result.stdout + result.stderr
    assert result.returncode == 0 and not re.search(r"^(FATAL|ERROR)", output, re.M), output


@pytest.mark.parametrize("kind", ["pdf", "cover", "docx"])
def test_fixture_books_pass_epubcheck(tmp_path, jar, kind):
    source = make_docx(tmp_path / "b.docx") if kind == "docx" else pdf(tmp_path, book_pdf(with_cover=kind == "cover"))
    out = convert(source, epubcheck=kind == "pdf", isbn="9783161484100", author="A. Writer", publisher="Acme")
    if kind != "pdf":
        assert_valid(jar, out)


def test_rich_markup_passes_epubcheck(tmp_path, jar):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="5" height="5"/></svg>'
    first = (
        FlowTextUnit("heading", "Chapter 1", level=1), FlowTextUnit("heading", "Title & <more>", level=1, anchor="x"),
        FlowTextUnit("paragraph", "Text" + note_ref(1, "1") + " and" + note_ref(2, "2") + " " + page_break(3) + link("#y", "go")),
        FlowTextUnit("heading", "Sub", page_number=3, level=2),
        FlowTextUnit("list_item", "one", page_number=3, level=1), FlowTextUnit("list_item", "two", page_number=4, level=2, ordered=True),
        FlowTextUnit("quote", "quoted", page_number=4), FlowTextUnit("code", "a < b", page_number=4),
        FlowTextUnit("verse", "line\nline", page_number=4),
        FlowTableUnit("table", 0, 4, (("A", "B"), ("1", NestedTable((("n", "m"),), False, "Inner"))), has_header_row=True),
        image(svg, "Vector", "svg"), image(),
        FlowNoteUnit("note", 1, "1", "Foot", 2),
    )
    second = (FlowTextUnit("heading", "Notes", page_number=5, level=1, anchor="y"), FlowNoteUnit("endnote", 2, "2", "End", 5))
    doc = CleanedDocument((ChapterContent("One", first), ChapterContent("Notes", second)),
                          title_page=TitlePage(1, "Book", "Sub", ("An Author",), ("Acme Press",)), rtl=True)
    out = tmp_path / "rich.epub"
    EpubBuilder(out, language="ar", isbn="080442957X").build(doc, include_colophon=True)
    assert_valid(jar, out)
