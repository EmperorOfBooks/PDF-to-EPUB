import unittest
import os
import tempfile
import zipfile

from pdf_to_epub.cleaner import ChapterContent, FlowImageUnit, FlowTextUnit, PdfCleaner
from pdf_to_epub.builder import EPUB_CSS, EpubBuilder
from pdf_to_epub.extractor import ExtractedDocument, ImageData, LineData, PageData, PdfExtractor, TextBlockData
from pdf_to_epub.layout import LayoutAnalyzer
from pdf_to_epub.inline import strip_markup
from fixtures import png_bytes


class PdfPipelineTests(unittest.TestCase):
    def test_multicolumn_layout_prefers_left_column_before_right_column(self):
        left_block = TextBlockData(
            page_number=1,
            block_index=0,
            bbox=(40.0, 300.0, 320.0, 420.0),
            lines=(),
            text='Left column body text',
            max_font_size=12.0,
            avg_font_size=12.0,
            bold_ratio=0.0,
        )
        right_block = TextBlockData(
            page_number=1,
            block_index=1,
            bbox=(520.0, 100.0, 820.0, 220.0),
            lines=(),
            text='Right column body text',
            max_font_size=12.0,
            avg_font_size=12.0,
            bold_ratio=0.0,
        )
        document = ExtractedDocument(
            pages=(
                PageData(
                    page_number=1,
                    width=1000.0,
                    height=1200.0,
                    text_blocks=(left_block, right_block),
                    images=(),
                ),
            )
        )

        cleaned = PdfCleaner().clean(document)
        paragraphs = [
            strip_markup(item.text)
            for chapter in cleaned.chapters
            for item in chapter.items
            if isinstance(item, FlowTextUnit) and item.kind == "paragraph"
        ]

        self.assertEqual(paragraphs, ['Left column body text', 'Right column body text'])

    def test_epub_builder_uses_semantic_responsive_image_markup(self):
        chapter = ChapterContent(
            title='Chapter 1',
            items=(
                FlowTextUnit(kind='heading', text='Chapter 1', y=10.0, page_number=1, font_size=18.0, bold_ratio=0.75, level=1),
                FlowImageUnit(kind='image', y=80.0, page_number=1, image_bytes=png_bytes(), extension='png', alt='Diagram'),
                FlowTextUnit(kind='paragraph', text='Some body copy here.', y=160.0, page_number=1, font_size=12.0, bold_ratio=0.0, level=0),
            ),
        )

        html_item, _ = EpubBuilder('out.epub')._build_chapter(1, chapter)
        content = html_item.content.decode('utf-8')

        self.assertIn('<section', content)
        self.assertIn('<figure class="figure-inline">', content)
        self.assertIn('Diagram', content)
        self.assertIn('max-width: 100%', EPUB_CSS)
        self.assertIn('text-indent: 1.5em', EPUB_CSS)

    def test_consecutive_headings_render_as_one_chapter_title(self):
        chapter = ChapterContent(
            title='Chapter 1',
            items=(
                FlowTextUnit(kind='heading', text='Chapter 1', y=10.0, page_number=1, font_size=18.0, bold_ratio=0.8),
                FlowTextUnit(kind='heading', text='The Calling', y=30.0, page_number=1, font_size=16.0, bold_ratio=0.8),
            ),
        )

        html_item, _ = EpubBuilder('out.epub')._build_chapter(1, chapter)
        content = html_item.content.decode('utf-8')

        self.assertIn('class="chapter-title">Chapter 1 <span class="subtitle">The Calling</span></h1>', content)

    def test_micro_image_blocks_are_ignored(self):
        extractor = PdfExtractor('unused.pdf')

        self.assertIsNone(
            extractor._parse_image_block(
                1,
                0,
                {'image': b'not-used', 'width': 10, 'height': 10, 'ext': 'png'},
            )
        )

    def test_clean_heading_strips_trailing_page_markers(self):
        cleaner = PdfCleaner()

        self.assertEqual(cleaner._clean_heading_text('Chapter One pg. 12'), 'Chapter One')
        self.assertEqual(cleaner._clean_heading_text('Chapter Two -'), 'Chapter Two')

    def test_lowercase_block_continuation_is_joined_after_terminal_punctuation(self):
        first_block = TextBlockData(
            page_number=1,
            block_index=0,
            bbox=(40.0, 100.0, 500.0, 120.0),
            lines=(),
            text='The first block ends here.',
            max_font_size=12.0,
            avg_font_size=12.0,
            bold_ratio=0.0,
        )
        second_block = TextBlockData(
            page_number=1,
            block_index=1,
            bbox=(40.0, 125.0, 500.0, 145.0),
            lines=(),
            text='and this block continues the same paragraph.',
            max_font_size=12.0,
            avg_font_size=12.0,
            bold_ratio=0.0,
        )
        document = ExtractedDocument(
            pages=(PageData(page_number=1, width=600.0, height=800.0, text_blocks=(first_block, second_block), images=()),)
        )

        cleaned = PdfCleaner().clean(document)
        paragraphs = [
            strip_markup(item.text)
            for chapter in cleaned.chapters
            for item in chapter.items
            if isinstance(item, FlowTextUnit) and item.kind == 'paragraph'
        ]

        self.assertEqual(paragraphs, ['The first block ends here. and this block continues the same paragraph.'])

    def test_lowercase_page_start_continuation_is_joined(self):
        first_page = PageData(
            page_number=1,
            width=600.0,
            height=800.0,
            text_blocks=(TextBlockData(1, 0, (40.0, 100.0, 500.0, 120.0), (), 'The paragraph continues', 12.0, 12.0, 0.0),),
            images=(),
        )
        second_page = PageData(
            page_number=2,
            width=600.0,
            height=800.0,
            text_blocks=(TextBlockData(2, 0, (40.0, 100.0, 500.0, 120.0), (), 'on the next page.', 12.0, 12.0, 0.0),),
            images=(),
        )

        cleaned = PdfCleaner().clean(ExtractedDocument(pages=(first_page, second_page)))
        paragraphs = [
            strip_markup(item.text)
            for chapter in cleaned.chapters
            for item in chapter.items
            if isinstance(item, FlowTextUnit) and item.kind == 'paragraph'
        ]

        self.assertEqual(paragraphs, ['The paragraph continues on the next page.'])

    def test_uppercase_page_start_continuation_is_joined_when_previous_is_open(self):
        first_page = PageData(
            page_number=1,
            width=600.0,
            height=800.0,
            text_blocks=(TextBlockData(1, 0, (40.0, 100.0, 500.0, 120.0), (), 'The paragraph continues', 12.0, 12.0, 0.0),),
            images=(),
        )
        second_page = PageData(
            page_number=2,
            width=600.0,
            height=800.0,
            text_blocks=(TextBlockData(2, 0, (40.0, 100.0, 500.0, 120.0), (), 'Next page continues it.', 12.0, 12.0, 0.0),),
            images=(),
        )

        cleaned = PdfCleaner().clean(ExtractedDocument(pages=(first_page, second_page)))
        paragraphs = [strip_markup(item.text) for chapter in cleaned.chapters for item in chapter.items if isinstance(item, FlowTextUnit) and item.kind == 'paragraph']

        self.assertEqual(paragraphs, ['The paragraph continues Next page continues it.'])

    def test_wide_block_forces_single_column(self):
        page = PageData(
            page_number=1,
            width=1000.0,
            height=1200.0,
            text_blocks=(TextBlockData(1, 0, (0.0, 100.0, 600.0, 140.0), (), 'Wide block', 12.0, 12.0, 0.0),),
            images=(),
        )

        self.assertEqual(len(LayoutAnalyzer().column_edges([b.bbox for b in page.text_blocks], page.width)), 1)

    def test_repeated_margin_block_is_artifact(self):
        block = TextBlockData(
            page_number=1,
            block_index=0,
            bbox=(40.0, 10.0, 200.0, 20.0),
            lines=(LineData('Running head', (40.0, 10.0, 200.0, 20.0), ()),),
            text='Running head',
            max_font_size=12.0,
            avg_font_size=12.0,
            bold_ratio=0.0,
        )
        page = PageData(1, 600.0, 800.0, (block,), ())

        layout = LayoutAnalyzer()
        self.assertFalse(layout.is_running_head(page, block, 12.0, layout.repeated_margin_texts([page], 12.0)))
        self.assertTrue(layout.is_running_head(page, block, 12.0, layout.repeated_margin_texts([page, page], 12.0)))

    def test_chapter_title_line_stays_with_chapter_label(self):
        blocks = (
            TextBlockData(1, 0, (40.0, 80.0, 300.0, 110.0), (), 'Chapter 4', 24.0, 24.0, 0.8),
            TextBlockData(1, 1, (40.0, 130.0, 400.0, 160.0), (), 'A Seed is Sown', 22.0, 22.0, 0.8),
            TextBlockData(1, 2, (40.0, 300.0, 500.0, 340.0), (), 'Body text follows here.', 12.0, 12.0, 0.0),
            TextBlockData(1, 3, (40.0, 360.0, 500.0, 400.0), (), 'More body text follows here.', 12.0, 12.0, 0.0),
            TextBlockData(1, 4, (40.0, 420.0, 500.0, 460.0), (), 'Still more body text here.', 12.0, 12.0, 0.0),
        )
        cleaned = PdfCleaner().clean(ExtractedDocument(pages=(PageData(1, 600.0, 800.0, blocks, ()),)))

        self.assertEqual(len(cleaned.chapters), 1)
        self.assertIn('Chapter 4', cleaned.chapters[0].title)
        self.assertIn('A Seed is Sown', cleaned.chapters[0].title)
    def test_copyright_page_is_own_chapter_with_all_lines(self):
        def block(i, y, text):
            line = LineData(text, (40.0, y, 300.0, y + 12.0), ())
            return TextBlockData(1, i, (40.0, y, 300.0, y + 12.0), (line,), text, 12.0, 12.0, 0.0)

        texts = (
            '© 2026 Jane Doe. All rights reserved.',
            'No part of this book may be reproduced in any form or',
            'by any means without permission.',
            'Edited by John Roe',
            'ISBN: 979-8-9969524-0-3',
            'LCCN: 2026917448',
            'Printed in the United States of America',
        )
        blocks = tuple(block(i, 100.0 + i * 30.0, text) for i, text in enumerate(texts))
        cleaned = PdfCleaner().clean(ExtractedDocument(pages=(PageData(1, 396.0, 612.0, blocks, ()),)))

        self.assertEqual(cleaned.chapters[0].title, 'Copyright')
        paragraphs = [item.text for item in cleaned.chapters[0].items if isinstance(item, FlowTextUnit) and item.kind == 'paragraph']
        self.assertEqual(
            paragraphs,
            [
                '© 2026 Jane Doe. All rights reserved.',
                'No part of this book may be reproduced in any form or by any means without permission.',
                *texts[3:],
            ],
        )
    def test_centered_ragged_lines_become_verse_not_a_run_on_paragraph(self):
        def block(i, y, left, right, text):
            line = LineData(text, (left, y, right, y + 14.0), ())
            return TextBlockData(1, i, (left, y, right, y + 14.0), (line,), text, 14.0, 14.0, 0.0)

        lines = (
            (99.0, 297.0, 'One bright everlasting light to guide them all'),
            (96.0, 300.0, 'In the land of light where the moon doth shine'),
            (116.0, 280.0, 'One mystic unknown behind them all'),
            (137.0, 260.0, 'One circlet for her protector'),
        )
        blocks = tuple(block(i, 100.0 + i * 19.0, left, right, text) for i, (left, right, text) in enumerate(lines))
        items = PdfCleaner()._page_items(PageData(1, 396.0, 612.0, blocks, ()), 14.0, set())

        verses = [item for item in items if isinstance(item, FlowTextUnit) and item.kind == 'verse']
        self.assertEqual(len(verses), 1)
        self.assertEqual(verses[0].text.split('\n'), [text for _, _, text in lines])

    def test_left_aligned_wrapped_body_lines_are_not_verse(self):
        def block(i, y, text):
            line = LineData(text, (54.0, y, 342.0, y + 14.0), ())
            return TextBlockData(1, i, (54.0, y, 342.0, y + 14.0), (line,), text, 14.0, 14.0, 0.0)

        blocks = tuple(block(i, 100.0 + i * 15.0, text) for i, text in enumerate(
            ('The world of Varis Mogul is a tapestry woven from a lifetime of', 'inspiration. The groundbreaking works of J.R.R. Tolkien.')))
        items = PdfCleaner()._page_items(PageData(1, 396.0, 612.0, blocks, ()), 14.0, set())

        self.assertEqual([item.kind for item in items], ['paragraph'])
    def test_subheading_does_not_create_new_chapter_file(self):
        blocks = (
            TextBlockData(1, 0, (40.0, 80.0, 300.0, 100.0), (), 'Chapter 1', 18.0, 18.0, 0.8),
            TextBlockData(1, 1, (40.0, 120.0, 300.0, 140.0), (), 'The Calling', 14.0, 14.0, 0.8),
            TextBlockData(1, 2, (40.0, 180.0, 500.0, 220.0), (), 'Body text follows.', 12.0, 12.0, 0.0),
        )
        cleaned = PdfCleaner().clean(ExtractedDocument(pages=(PageData(1, 600.0, 800.0, blocks, ()),)))

        self.assertEqual(len(cleaned.chapters), 1)
        self.assertIn('The Calling', cleaned.chapters[0].title)

    def test_colophon_is_omitted_by_default_and_included_when_requested(self):
        chapter = ChapterContent(
            title='Chapter 1',
            items=(FlowTextUnit(kind='heading', text='Chapter 1', y=10.0, page_number=1, font_size=18.0, bold_ratio=0.8),),
        )
        from pdf_to_epub.cleaner import CleanedDocument

        document = CleanedDocument(chapters=(chapter,))

        with tempfile.TemporaryDirectory() as temp_dir:
            default_path = os.path.join(temp_dir, 'default.epub')
            colophon_path = os.path.join(temp_dir, 'colophon.epub')
            EpubBuilder(default_path).build(document)
            EpubBuilder(colophon_path).build(document, include_colophon=True)

            with zipfile.ZipFile(default_path) as archive:
                default_names = archive.namelist()
            with zipfile.ZipFile(colophon_path) as archive:
                colophon_names = archive.namelist()

            self.assertFalse(any('colophon' in name.lower() for name in default_names))
            self.assertTrue(any('colophon' in name.lower() for name in colophon_names))

    def test_ocr_heuristics_flag_filters_repeated_character_noise(self):
        cleaner_default = PdfCleaner()
        cleaner_ocr = PdfCleaner(ocr_heuristics=True)

        self.assertFalse(cleaner_default._is_noise_text('zzzzzz'))
        self.assertTrue(cleaner_ocr._is_noise_text('zzzzzz'))

    def test_zip_slip_payload_raises_security_exception(self):
        from pdf_to_epub.archive_security import ArchiveSecurityError, safe_extract_archive
        from pdf_to_epub import rust_bridge as rust_bridge

        with tempfile.TemporaryDirectory() as temp_dir:
            evil_zip = os.path.join(temp_dir, 'slip.zip')
            with zipfile.ZipFile(evil_zip, 'w') as z:
                z.writestr('../../evil.sh', b'#!/bin/sh\necho evil')

            extract_dest = os.path.join(temp_dir, 'extracted')
            with zipfile.ZipFile(evil_zip) as z:
                with self.assertRaises((ArchiveSecurityError, ValueError)):
                    safe_extract_archive(z, extract_dest)

            # Also verify Rust bridge rejects zip slip in container packaging
            with self.assertRaises(ValueError):
                rust_bridge.build_epub_archive(
                    [('mimetype', b'application/epub+zip'), ('../../evil.sh', b'evil')],
                    os.path.join(temp_dir, 'slip.epub'),
                )

    def test_decompression_bomb_payload_aborts(self):
        from pdf_to_epub.archive_security import ArchiveSecurityError, safe_extract_archive

        with tempfile.TemporaryDirectory() as temp_dir:
            bomb_zip = os.path.join(temp_dir, 'bomb.zip')
            with zipfile.ZipFile(bomb_zip, 'w', compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr('large.txt', b'0' * (52 * 1024 * 1024))

            extract_dest = os.path.join(temp_dir, 'extracted')
            with zipfile.ZipFile(bomb_zip) as z:
                with self.assertRaises((ArchiveSecurityError, ValueError)):
                    safe_extract_archive(z, extract_dest)

    def test_xml_entity_expansion_rejected(self):
        from pdf_to_epub.errors import UnsafeXmlError
        from pdf_to_epub.safexml import parse_xml

        xxe_payload = b'<!DOCTYPE test [<!ENTITY xxe "expansion">]><test>&xxe;</test>'
        with self.assertRaises(UnsafeXmlError):
            parse_xml(xxe_payload)

    def test_command_injection_filename_handled_safely(self):
        import subprocess
        from unittest.mock import patch
        from pdf_to_epub import epubcheck as epubcheck_harvester

        with tempfile.TemporaryDirectory() as temp_dir:
            fake_epub = os.path.join(temp_dir, 'book;calc.exe;&echo hacked.epub')
            with open(fake_epub, 'wb') as f:
                f.write(b'PK fake epub')
            fake_jar = os.path.join(temp_dir, 'epubcheck.jar')
            with open(fake_jar, 'wb') as f:
                f.write(b'PK fake jar')

            with patch('subprocess.run') as mock_run:
                mock_run.return_value = subprocess.CompletedProcess([], returncode=0, stdout='', stderr='')
                epubcheck_harvester.run_epubcheck(fake_jar, fake_epub)

                self.assertTrue(mock_run.called)
                args, kwargs = mock_run.call_args
                self.assertFalse(kwargs.get('shell', True))
                self.assertEqual(kwargs.get('timeout'), 120)
                cmd = args[0]
                self.assertNotIn(';calc.exe', cmd[-1])
                self.assertNotIn('echo hacked', cmd[-1])


if __name__ == '__main__':
    unittest.main()
