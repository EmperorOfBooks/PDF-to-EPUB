from __future__ import annotations

import os
from pathlib import Path

import pytest

from pdf_to_epub.cleaner import PdfCleaner
from pdf_to_epub.extractor import PdfExtractor
from pdf_to_epub.metrics import detect_junk_paragraphs, detect_chapter_sequence, paragraph_stats

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BOOK_PDF = Path(os.environ.get("BOOK_PDF", PROJECT_ROOT / "Book Done.pdf")).expanduser()


@pytest.fixture(scope="session")
def book_fixture():
    if not BOOK_PDF.exists():
        pytest.skip(f"PDF fixture not present at {BOOK_PDF}; this Phase 2 gate is intentionally xfail-only until the sample input is available.")
    document = PdfExtractor(str(BOOK_PDF)).extract()
    return PdfCleaner().clean(document), document


def test_paragraph_lowercase_start_ratio_is_under_phase2_target(book_fixture):
    cleaned, _ = book_fixture
    paragraphs = [item.text for chapter in cleaned.chapters for item in chapter.items if getattr(item, 'kind', None) == 'paragraph']
    stats = paragraph_stats(paragraphs)
    assert stats['lowercase_start_ratio'] <= 0.02


def test_paragraph_fragmentation_is_under_phase2_target(book_fixture):
    cleaned, _ = book_fixture
    paragraphs = [item.text for chapter in cleaned.chapters for item in chapter.items if getattr(item, 'kind', None) == 'paragraph']
    stats = paragraph_stats(paragraphs)
    assert stats['under_40_chars'] <= max(1, int(len(paragraphs) * 0.05))


def test_junk_paragraphs_are_low_enough_for_phase2(book_fixture):
    cleaned, _ = book_fixture
    paragraphs = [item.text for chapter in cleaned.chapters for item in chapter.items if getattr(item, 'kind', None) == 'paragraph']
    junk = detect_junk_paragraphs(paragraphs)
    assert len(junk) <= 2


def test_chapter_titles_have_clean_monotonic_sequence(book_fixture):
    cleaned, _ = book_fixture
    titles = [chapter.title for chapter in cleaned.chapters]
    result = detect_chapter_sequence(titles)
    assert not result['gaps']
    assert not result['duplicates']


def test_image_retention_matches_source_pdf(book_fixture):
    cleaned, document = book_fixture
    source_images = sum(len(page.images) for page in document.pages)
    epub_images = sum(
        1
        for chapter in cleaned.chapters
        for item in chapter.items
        if getattr(item, 'kind', None) == 'image'
    )
    assert epub_images >= max(1, int(source_images * 0.9))


@pytest.mark.skip(reason="Synthetic corpus coverage is still pending before Phase 2 begins.")
def test_synthetic_corpus_covers_multicolumn_and_ocr_edge_cases():
    assert True


@pytest.mark.skip(reason="Ace EPUB accessibility validation is still pending before Phase 2 begins.")
def test_ace_a11y_gate_for_epub3_semantics():
    assert True


@pytest.mark.skip(reason="Playwright overflow guard is still pending before Phase 2 begins.")
def test_playwright_overflow_guard_for_screenshots():
    assert True
