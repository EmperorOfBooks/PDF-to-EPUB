# Reference-system review

This project reviewed the reference systems proposed in the task and adopted or skipped them deliberately.

## Adopted design patterns

### pypdfium2
- Adopted: yes
- Why: pypdfium2 wraps Google's permissively-licensed PDFium engine, avoiding the AGPL/commercial dual-licensing obligations the project previously carried with PyMuPDF, while still providing direct PDF text and image extraction suitable for a self-contained Windows/Python workflow.
- License note: pypdfium2 is Apache-2.0 OR BSD-3-Clause (the bundled PDFium library is itself BSD-3-Clause/Apache-2.0 dual-licensed). EPUB packaging is implemented in this repository, so ebooklib is no longer a dependency.

### Rust Native Extension (pdf_to_epub_core via PyO3 & Maturin)
- Adopted: yes
- Why: Provides high-performance spatial geometry, multi-column reading-order sorting, and table cell coordinate grid reconstruction. Rayon parallelism accelerates explicit multi-page batches while releasing the Python GIL (`py.detach`). Zip defense for input and output and OCF archive packaging also run in Rust.
- Dependencies: PyO3 (0.29, Apache-2.0 OR MIT), Rayon (1.10, Apache-2.0 OR MIT), zip (9, MIT).

### Security-Hardened Archive & Parser Architecture
- Adopted: yes
- Why: Comprehensive defense against Zip Slip directory traversal (`src/archive.rs`), decompression bombs (250 MB total / 50 MB entry / 100:1 ratio caps with bounded 64 KB chunk reads), hardened lxml parsing that refuses DOCTYPE and entity declarations, safe subprocess execution (`shell=False`, list arguments, UUID4 filenames in temp directories, timeouts), and ReDoS hardening on text assembly regexes.

### EPUB3 semantics and accessibility-oriented packaging
- Adopted: yes
- Why: EPUB3 with semantic XHTML, headings, ARIA document landmarks, NCX backward compatibility, and accessibility metadata is the standard for clean, vendor-compliant, reflowable output conforming to W3C EPUBCheck and IngramSpark guidelines.

### Multi-column text reconstruction heuristics
- Adopted: yes
- Why: The project reconstructs column boundaries and reading order signals from per-character geometry returned by `pypdfium2`'s text page API and sorts them in Rust with gutter-based column detection and Rayon concurrency.

## Studied but not adopted

### toolkit.bot/pdf2epub
- Capability reviewed: EPUB3 semantics, reading-order heuristics, accessibility checks, OCR, batch design.
- Status: studied for architecture only; not copied.
- Reason for skip: the project is a compact local converter and should not import a proprietary or closed source pipeline.

### Cisdem-style converters
- Capability reviewed: layout fidelity for tables and complex formatting.
- Status: studied conceptually only.
- Reason for skip: their implementation details are proprietary and not available for direct code reuse.

### AI-powered academic converters
- Capability reviewed: formula/code handling, TOC repair, multilingual support.
- Status: not adopted.
- Reason for skip: conversion is strictly local and uses no hosted LLM or cloud infrastructure.

## Open-source references reviewed for approach

- Calibre PDF input heuristics: reviewed for reading-order and chapter heuristics.
- Docling, Marker, MinerU: reviewed for extraction and semantic block grouping, but not copied.
- PyMuPDF4LLM and pymupdf_layout: reviewed for layout analysis ideas, but not required for the current codebase (the project no longer depends on PyMuPDF itself).
- pdfplumber / pdfminer.six: reviewed for block/column analysis approaches.
- OCRmyPDF / Tesseract: reviewed as optional OCR fallback for image-only or OCR-deficient PDFs.
- Ace by DAISY: reviewed as the target for accessibility-report style checks and compliance validation.
- W3C EPUBCheck: adopted as the compliance validation tool for local EPUB check passes.

## License note

The project is licensed under the EmperorOfBooks Source-Available and Provenance License (Version 1.0). Third-party dependencies include pypdfium2 (Apache-2.0 OR BSD-3-Clause), and Rust crates (PyO3, Rayon, Zip). See `LICENSE.md`, `NOTICE.md`, and `licenses/` for complete terms and third-party inventory.
