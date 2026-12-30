from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

import pytest

from pdf_to_epub import rust_bridge as rust_bridge


def test_rust_core_available():
    assert rust_bridge.is_rust_available() is True


def test_spatial_layout_sorting_multicolumn():
    # 2 columns on a 600-width page: left column (x=40..250), right column (x=350..550)
    blocks = [
        {"bbox": [350.0, 100.0, 550.0, 140.0], "text": "Right top", "id": "R1"},
        {"bbox": [40.0, 200.0, 250.0, 240.0], "text": "Left bottom", "id": "L2"},
        {"bbox": [350.0, 200.0, 550.0, 240.0], "text": "Right bottom", "id": "R2"},
        {"bbox": [40.0, 100.0, 250.0, 140.0], "text": "Left top", "id": "L1"},
    ]

    sorted_blocks = rust_bridge.sort_reading_order(blocks, page_width=600.0)
    ids = [b["id"] for b in sorted_blocks]
    # Left column top-to-bottom, then right column top-to-bottom
    assert ids == ["L1", "L2", "R1", "R2"]


def test_detect_columns_partitioning():
    blocks = [
        {"bbox": [40.0, 100.0, 250.0, 140.0], "text": "Left 1"},
        {"bbox": [40.0, 150.0, 250.0, 190.0], "text": "Left 2"},
        {"bbox": [350.0, 100.0, 550.0, 140.0], "text": "Right 1"},
        {"bbox": [350.0, 150.0, 550.0, 190.0], "text": "Right 2"},
    ]

    columns = rust_bridge.detect_columns(blocks, page_width=600.0)
    assert len(columns) == 2
    assert len(columns[0]) == 2
    assert len(columns[1]) == 2
    assert [b["text"] for b in columns[0]] == ["Left 1", "Left 2"]
    assert [b["text"] for b in columns[1]] == ["Right 1", "Right 2"]


def test_reconstruct_table_grid():
    # 2 rows, 2 columns grid
    cells = [
        {"bbox": [10.0, 10.0, 100.0, 50.0], "text": "R0C0"},
        {"bbox": [105.0, 10.0, 200.0, 50.0], "text": "R0C1"},
        {"bbox": [10.0, 55.0, 100.0, 100.0], "text": "R1C0"},
        {"bbox": [105.0, 55.0, 200.0, 100.0], "text": "R1C1"},
    ]

    grid = rust_bridge.reconstruct_table_grid(cells, tolerance=5.0)
    assert len(grid) == 2
    assert len(grid[0]) == 2
    assert len(grid[1]) == 2

    assert grid[0][0]["text"] == "R0C0"
    assert grid[0][0]["row"] == 0
    assert grid[0][0]["col"] == 0
    assert grid[0][1]["text"] == "R0C1"
    assert grid[0][1]["col"] == 1

    assert grid[1][0]["text"] == "R1C0"
    assert grid[1][0]["row"] == 1
    assert grid[1][1]["text"] == "R1C1"


def test_build_epub_archive_generates_valid_ocf_container(tmp_path):
    output_file = tmp_path / "test_book.epub"
    manifest = [
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", b"<container><rootfiles/></container>"),
        ("EPUB/content.opf", b"<package><metadata/></package>"),
        ("EPUB/chapter1.xhtml", b"<html><body><p>Hello Rust</p></body></html>"),
    ]

    rust_bridge.build_epub_archive(manifest, str(output_file))
    assert output_file.exists()

    with zipfile.ZipFile(output_file, "r") as archive:
        entries = archive.infolist()
        # First entry must be mimetype and uncompressed
        assert entries[0].filename == "mimetype"
        assert entries[0].compress_type == zipfile.ZIP_STORED
        assert archive.read("mimetype") == b"application/epub+zip"
        assert archive.read("EPUB/chapter1.xhtml") == b"<html><body><p>Hello Rust</p></body></html>"


def test_build_epub_archive_rejects_directory_traversal(tmp_path):
    output_file = tmp_path / "evil.epub"
    evil_manifest = [
        ("mimetype", b"application/epub+zip"),
        ("../../../evil.sh", b"malicious content"),
    ]

    with pytest.raises(ValueError):
        rust_bridge.build_epub_archive(evil_manifest, str(output_file))


def three_columns(spanning=False):
    blocks = [{"bbox": (40.0 + c * 190, 100.0 + r * 60, 200.0 + c * 190, 140.0 + r * 60), "id": f"{c}{r}"}
              for r in range(3) for c in (2, 0, 1)]
    if spanning:
        blocks.insert(4, {"bbox": (40.0, 40.0, 580.0, 70.0), "id": "T"})
    return blocks


def ids(blocks):
    return [b["id"] for b in blocks]


LTR = [f"{c}{r}" for c in range(3) for r in range(3)]
RTL = [f"{c}{r}" for c in (2, 1, 0) for r in range(3)]


@pytest.mark.parametrize("spanning", [False, True])
@pytest.mark.parametrize("rtl,expected", [(False, LTR), (True, RTL)])
def test_three_columns_match_python_fallback(spanning, rtl, expected):
    blocks = three_columns(spanning)
    expected = (["T"] if spanning else []) + expected
    native = rust_bridge.batch_sort_reading_order([blocks, blocks], rtl=rtl, page_widths=[620.0, 620.0])
    assert ids(native[0]) == ids(native[1]) == expected
    assert ids(rust_bridge._py_sort_reading_order(blocks, 620.0, rtl)) == expected
    assert ids(rust_bridge.sort_reading_order(blocks, 620.0, rtl)) == expected
    columns = rust_bridge.detect_columns(blocks, 620.0, rtl)
    assert len(columns) == 3
    assert [ids(c) for c in columns] == [ids(c) for c in rust_bridge._py_detect_columns(blocks, 620.0, rtl)]


def test_random_layouts_match_python_fallback():
    import random

    rng = random.Random(7)
    pages = []
    for _ in range(60):
        page = []
        for i in range(rng.randint(0, 30)):
            x, y = rng.uniform(0, 500), rng.uniform(0, 700)
            page.append({"bbox": (x, y, x + rng.uniform(5, 250), y + rng.uniform(5, 60)), "id": i})
        pages.append(page)
    for rtl in (False, True):
        native = rust_bridge.batch_sort_reading_order(pages, 800.0, rtl)
        assert [ids(p) for p in native] == [ids(rust_bridge._py_sort_reading_order(p, 800.0, rtl)) for p in pages]
        for p in pages:
            assert [ids(c) for c in rust_bridge.detect_columns(p, 800.0, rtl)] == [
                ids(c) for c in rust_bridge._py_detect_columns(p, 800.0, rtl)]
    cells = [dict(b) for b in pages[5] + pages[6]]
    assert rust_bridge.reconstruct_table_grid([dict(c) for c in cells], 3.0) == rust_bridge._py_reconstruct_table_grid(cells, 3.0)


def test_pipeline_orders_whole_document_in_one_rust_call(tmp_path, monkeypatch):
    from fixtures import PdfPage, build_pdf
    from pdf_to_epub import ConversionPipeline

    calls = []
    core = rust_bridge._core

    class Spy:
        def __getattr__(self, name):
            def wrapped(*args, **kwargs):
                calls.append((name, len(args[0])))
                return getattr(core, name)(*args, **kwargs)
            return wrapped

    monkeypatch.setattr(rust_bridge, "_core", Spy())
    page = PdfPage()
    for row in range(4):
        for col, word in enumerate(("alpha", "bravo", "charlie")):
            page.text(40 + col * 190, 120 + row * 16, f"{word} column prose line here", 9)
    source = tmp_path / "cols.pdf"
    source.write_bytes(build_pdf([page, page]))
    pipeline = ConversionPipeline(source)
    document = pipeline.extract()
    assert [c for c in calls if c[0] == "batch_sort_reading_order"] == [("batch_sort_reading_order", 2)]
    assert pipeline.stats.layout_engine == "rust"
    text = " ".join(getattr(i, "text", "") for c in document.chapters for i in c.items)
    assert text.index("alpha") < text.index("bravo") < text.index("charlie")
    assert text[: text.index("bravo")].count("alpha") == 4
