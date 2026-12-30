# PDF and Office to EPUB Converter

`pdf-to-epub` converts PDF, DOCX, ODT, RTF and DOC files into accessible, reflowable EPUB 3.

**Conversion and OCR run entirely on your machine. No API key, account, hosted OCR, LLM or conversion service is used**, and documents and page images are never uploaded. The only network access in the converter is the optional one-time download of the pinned EPUBCheck release from GitHub.

## Installation

You need Python 3.10 or newer and a Rust toolchain (1.89 or newer). Installing builds the Rust core with maturin.

```bash
pip install .
# for development
pip install -e ".[dev]"
```

A digital PDF or a DOCX converts with only the dependencies installed by this command.

## Command line

```bash
pdf-to-epub --input book.pdf --output book.epub
python -m pdf_to_epub -i manuscript.docx --author "Jane Doe" --language en --isbn 9783161484100 --publisher "Acme Press"
pdf-to-epub --ui
python -m pdf_to_epub --ui
```

| Flag | Meaning |
| --- | --- |
| `-i`, `--input` | Source file, or a directory whose supported files are converted in batch. |
| `-o`, `--output` | Output `.epub` file or directory. Defaults to a file next to the input. |
| `--report` | Path of the JSON report. Defaults to `<output stem>.report.json`. |
| `--summary` | Also write a short text summary (`*.summary.txt`) next to the report. |
| `--title` | Book title. Defaults to the document metadata, then a detected title page, then the file name. |
| `--author` | Author. Defaults to the document metadata, then a detected title page. |
| `--language` | BCP 47 tag such as `de` or `pt-BR`. Defaults to the document metadata, then a local guess, then `en`. |
| `--isbn` | ISBN-10 or ISBN-13. The checksum is validated. |
| `--publisher` | Publisher. |
| `--password [PASSWORD]` | Password for an encrypted PDF. Without a value you are prompted, which keeps it out of shell history. |
| `--cover` | Image file to use as the cover. |
| `--colophon`, `--no-colophon` | Append or omit a colophon page. Omitted by default. |
| `--ocr-heuristics` | Extra cleanup for OCR-derived text, such as repairing `Chapter &` and dropping repeated-character noise. |
| `--epubcheck` | Validate the result with EPUBCheck before writing it. Requires Java. |
| `--ui` | Open the local proof sheet. It binds to `127.0.0.1` on a free port. The command line still works without it. |

In batch mode `--title`, `--author`, `--language`, `--isbn`, `--publisher`, `--password` with a value, `--cover` and `--report` are refused, because they describe a single book. `--password` with no value prompts once for each encrypted PDF. Files that share a stem keep both books: `notes.pdf` and `notes.docx` become `notes-pdf.epub` and `notes-docx.epub`. A batch reports the first failure, continues, and returns the most severe exit code.

Exit codes: `0` success, `1` general failure or invalid input, `2` no usable text or office import failure, `3` recall gate failure, `4` archive security failure, `5` encrypted PDF, `6` EPUBCheck failure. The most severe code is the highest of these.

## Python API

```python
from pdf_to_epub import ConversionPipeline, RecallGateError, convert

convert("book.pdf", "book.epub", title="My Book", language="en")

pipeline = ConversionPipeline("book.pdf", "book.epub", author="Jane Doe", include_colophon=True, epubcheck=True)
try:
    pipeline.run()
except RecallGateError as error:
    print(error.recall, pipeline.report)
```

`ConversionPipeline` accepts `input_path`, `output_path`, `report_path`, `title`, `author`, `language`, `isbn`, `publisher`, `password`, `cover`, `include_colophon`, `ocr_heuristics`, `epubcheck`, `summary` and an optional `ocr_engine`. `run()` raises a subclass of `ConversionError`. `execute()` returns an outcome with the same exit code the CLI uses.

## Optional local tools

| Tool | Used for | When absent |
| --- | --- | --- |
| LibreOffice (`soffice`) | DOC, ODT and RTF import | DOC fails with an error. ODT and RTF use Pandoc. |
| Pandoc | ODT and RTF import when LibreOffice is absent | ODT and RTF fail with an error if LibreOffice is also absent. |
| Tesseract or `rapidocr-onnxruntime` | OCR of scanned PDF pages | A warning is issued and conversion continues with the digital text. A PDF with no text at all fails. |
| Java | EPUBCheck | `--epubcheck` fails with an error. |

LibreOffice is preferred for ODT and RTF because it keeps table headers and footnotes that some Pandoc readers drop. Both tools run as ordinary local processes with your user's permissions. They are **not sandboxed**. They are started without a shell, on a copy with a random name in a temporary directory, with a 120 second timeout.

EPUBCheck 5.4.0 is downloaded once into your cache directory and its SHA-256 is verified. Set `EPUBCHECK_JAR` to use a jar you already have.

## What the output contains

- A cover image marked `properties="cover-image"`. A graphic cover found at the start of a PDF is rendered to a 1600×2560 JPEG and left out of the reading order. Otherwise a letterpress title page is drawn on warm paper and saved as a JPEG of the same size. The cover is declared in the package metadata and has no page of its own in the spine.
- `h1`–`h3` headings, a nav document, an NCX, landmarks and a page list. Source pages are marked with `role="doc-pagebreak"`. Office documents get page markers from their recorded page breaks, or a single first-page marker when they have none.
- Title, author, language, ISBN and publisher metadata, plus schema.org accessibility metadata. If any figure lacks a real description, the book does not claim that text alone is sufficient or that it has no hazards.
- Footnotes and endnotes linked in both directions, including across files.
- Images in PNG, JPEG, GIF or sanitized SVG. Other raster formats are converted to PNG, and unreadable images are skipped with a warning.

The package follows the EPUB 3 conventions retailers such as IngramSpark expect. Check the retailer's current requirements, and supply a raster cover with `--cover` if a retailer asks for one.

## How conversion works

`ConversionPipeline` runs every stage for both the CLI and the API: format detection, archive checks, extraction, OCR, cleaning, building, the recall gate and optional EPUBCheck.

- **Structure.** A PDF outline defines the chapters when one exists. Otherwise font size and multilingual chapter patterns do. The chosen language selects the preferred patterns and the local `pyphen` hyphenation dictionary. DOCX heading styles map to `h1`–`h3`.
- **Reading order.** All pages are ordered in one call to the Rust core. Any number of columns separated by clear gutters is supported. Right-to-left order is used when the PDF direction setting, the script or the language calls for it.
- **Page furniture.** Only repeated running headers and footers, and bare page numbers (digits or valid roman numerals) in the top or bottom 10% of the page, are removed. Short body lines such as `I`, `IV` or `1999` are kept.
- **Figures.** A detected caption becomes the alt text. Without one, a short label is derived from the nearest heading, and that figure still counts as undescribed. Full-page scan backgrounds and logos repeated in the margins are dropped. Repeated content figures are kept each time.
- **Links and tables.** PDF web links and internal links are kept when their targets survive. A table's first row is a header only when the source marks it as one or, for PDFs, when labels sit above numeric data.

## Recall gate

The converter compares the words in the source with the words in the packaged EPUB. Below 98% the conversion fails and no EPUB is written, though the report is. If the recall gate or EPUBCheck rejects the result and an earlier file already exists at the output path, that file is renamed to `<output>.previous` so it cannot be mistaken for the new result. The gate covers office documents and text recovered by OCR. Pages left empty because no OCR engine was available add nothing to the count.

Removed page furniture, the text of a detected cover page and noise removed by `--ocr-heuristics` are subtracted from the denominator, but only when the cleaner recorded each removal. The gate therefore measures body text alone. The report lists those removals and their word count in `excluded_furniture`. `recall_raw` shows the score with those words left in the denominator. If every source word was classified as furniture, the gate fails rather than treating an empty chapter as a perfect recall. For ODT, RTF and DOC the source words are taken from the output of LibreOffice or Pandoc, and the report names which of those tools ran.

The `metadata` section of the report says whether the title, author, language, publisher and ISBN came from a flag, the document, the title page, the text, or the file name. A placeholder title such as `Untitled` or `Document1` is ignored. A language flag wins. Otherwise, when the document language and the text disagree, the language of the text is written into the book and used for hyphenation.

Reports contain file names only, and home directories and the local user name are redacted.

## Security

Archive checks live in Rust (`src/archive.rs`) and apply to both DOCX/ODT input and EPUB output. They reject non-zip input, path traversal, symlinks, duplicate, overlapping and encrypted entries, more than 10,000 entries, entries over 50 MB, totals over 250 MB, and compression ratios over 100:1 for entries above 16 KiB. Extraction and packaging write nothing when a check fails. The same limits apply to the EPUB being produced.

XML with a DOCTYPE or entity declaration is refused. Password-protected PDFs raise `EncryptedPdfError`, and passwords are not logged. The exact password is removed from warnings and from the report before either is written. A one-character password is removed only when it stands alone, so it cannot rewrite the rest of the message. An empty password stays empty.

## Proof sheet

`pdf-to-epub --ui` serves a proof sheet from this machine and opens it in the local browser. Uploaded files are written to a temporary directory, converted with the same pipeline as the command line, and deleted after the job. Nothing is sent off the machine. Each file has its own title, author, language, ISBN, publisher, password and cover. After a run the sheet shows the cover, the metadata that was used, the chapters and their page ranges, recall as a fraction, EPUBCheck, and the warnings. A failed job shows the report and, when an earlier EPUB was moved aside, the `.previous` path.

## Development

```bash
python -m pdf_to_epub.epubcheck epubcheck   # optional, enables the EPUBCheck tests
pytest
cargo test
pyright
```

GitHub Actions (`.github/workflows/ci.yml`) runs all three, including EPUBCheck on generated fixture books, and needs no secrets. `qa_loop.py` and `run_broad_validation.py` are manual scripts for checking your own or public sample PDFs. They are not part of the package or CI.

Python code lives in `pdf_to_epub/` and Rust code in `src/`. If the extension is not built, for example when running straight from a checkout, pure-Python fallbacks with the same behavior are used.

## License & Provenance

This project is licensed under the **EmperorOfBooks Source-Available and Provenance License (Version 1.0)**.

- **Noncommercial Use**: Free for personal reading, study, academic research, and non-profit educational instruction.
- **Commercial Use**: Prohibited without a separate, written Commercial License Agreement and Royalty Schedule executed directly with EmperorOfBooks.
- **AI & Model Training Provenance**: Any Transformed Corpus and any machine learning model trained, aligned, or fine-tuned on data processed by this engine must publicly acknowledge the EmperorOfBooks PDF-to-EPUB engine and preserve authorial and source metadata.

For full license terms, refer to [`LICENSE.md`](LICENSE.md).  
For third-party dependency licenses and notices, refer to [`NOTICE.md`](NOTICE.md) and the [`licenses/`](licenses/) directory.
