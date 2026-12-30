"""Assemble a reflowable, accessible EPUB 3 package."""

from __future__ import annotations

import hashlib
import html
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from pdf_to_epub import rust_bridge
from pdf_to_epub.config import DEFAULT_LANGUAGE, DEFAULT_TITLE
from pdf_to_epub.cover import TitlePage, synthesize_cover_jpeg, synthesize_cover_svg
from pdf_to_epub.errors import MetadataError
from pdf_to_epub.images import normalize_image
from pdf_to_epub.inline import (
    EM_CLOSE, EM_OPEN, LINK_CLOSE, LINK_OPEN, LINK_START_RE, NOTE_OPEN, NOTE_RE, PAGE_OPEN, PAGE_RE,
    SENTINEL_RE, STRONG_CLOSE, STRONG_OPEN, SUB_CLOSE, SUB_OPEN, SUP_CLOSE, SUP_OPEN, strip_markup, xml_safe,
)
from pdf_to_epub.language import is_chapter_heading, is_chapter_label, is_rtl_language, normalize_language
from pdf_to_epub.model import (
    ChapterContent, CleanedDocument, FlowImageUnit, FlowNoteUnit, FlowTableUnit, FlowTextUnit, FlowUnit, NestedTable, cell_text,
)

EPUB_CSS = """@charset "utf-8";
@namespace epub "http://www.idpf.org/2007/ops";

html, body {
  margin: 0;
  padding: 0;
  font-family: "Palatino Linotype", Palatino, "Book Antiqua", "Liberation Serif", "Nimbus Roman", serif;
  font-style: normal;
  font-weight: normal;
  line-height: 1.45;
  text-rendering: optimizeLegibility;
}

body {
  margin: 0;
  padding: 0;
}

p {
  margin: 0;
  text-indent: 1.5em;
  text-align: justify;
  hyphens: auto;
  font-style: normal;
  font-weight: normal;
}

h1, h2, h3 {
  text-align: start;
  text-indent: 0;
  margin-top: 1.8em;
  margin-bottom: 0.6em;
  page-break-after: avoid;
  break-after: avoid;
}

h1 { page-break-before: auto; break-before: auto; }
h1.chapter-title { page-break-before: always; break-before: page; margin-top: 2em; }
h2, h3 { page-break-before: auto; break-before: auto; page-break-after: avoid; break-after: avoid; }
body > section:first-child .chapter-title:first-child { page-break-before: avoid; break-before: auto; }
h1 + p, h2 + p, h3 + p, figure + p { text-indent: 0; }

figure {
  margin: 1.5em 0;
  text-align: center;
  page-break-inside: avoid;
  break-inside: avoid;
}

figure img, figure svg, img, svg {
  max-width: 100%;
  height: auto;
  display: block;
  margin: 1.5em auto;
}

figcaption {
  font-size: 0.85em;
  margin-top: 0.5em;
  text-indent: 0;
  text-align: center;
}

pre, code {
  font-family: "Liberation Mono", "Nimbus Mono PS", "Courier New", monospace;
}

pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

em, i { font-style: italic; }
strong, b { font-weight: bold; }
sup, sub { line-height: 0; font-size: 0.75em; }
a.noteref, a[epub|type~="noteref"] { text-decoration: none; }
aside[epub|type~="footnote"], aside[epub|type~="endnote"] { font-size: 0.85em; margin: 0.6em 0; }
aside p { text-indent: 0; text-align: start; }
aside a[epub|type~="backlink"] { margin-right: 0.35em; }
pre { margin: 1em 0; }
pre code { display: block; background: transparent; }
table { border-collapse: collapse; margin: 1.5em auto; max-width: 100%; }
th, td { border: 0.5pt solid currentColor; padding: 0.25em 0.5em; text-indent: 0; text-align: start; vertical-align: top; background: transparent; }
td table, th table { margin: 0.4em 0; }
section.titlepage { text-align: center; margin-top: 15%; }
section.titlepage h1, section.titlepage h2 { text-align: center; }
p.verse { text-indent: 0; text-align: center; margin: 1.5em 0; white-space: normal; }
p.doc-author, p.doc-imprint { text-indent: 0; text-align: center; margin: 0.8em 0; }
p.doc-author { font-size: 1.2em; }
p.doc-imprint { font-size: 0.9em; }
h1 + p, h2 + p, h3 + p, figure + p, blockquote + p, table + p, pre + p, aside + p { text-indent: 0; }
span.subtitle { display: block; font-size: 0.8em; font-weight: normal; margin-top: 0.3em; }
p.doc-subtitle { text-indent: 0; text-align: center; font-size: 1.3em; }
blockquote { margin: 1em 2em; }
blockquote p { text-indent: 0; }
ul, ol { margin: 0.8em 0; }
"""

PUBLISHER_RE = re.compile(r"\b(press|publishers?|publishing|publications|books|editions?|llc|inc\.?)\b", re.IGNORECASE)
COPYRIGHT_LINE_RE = re.compile(r"copyright|\u00a9|\b(?:1[5-9]|20)\d\d\b", re.IGNORECASE)
AUTHOR_PREFIX_RE = re.compile(r"^\s*(?:written\s+by|by)\s*[:\-\s]+", re.IGNORECASE)
PLACEHOLDER_ALT_RE = re.compile(
    r"^(?:(?:figure|image|img|picture|photo|illustration|graphic|embedded|document|untitled|placeholder|logo|icon|screenshot)[\s_-]*)*\d*$"
    r"|^.*\.(?:png|jpe?g|gif|svg|webp|bmp|tiff?|emf|wmf)$",
    re.IGNORECASE,
)
EPOCH_DATE = "1980-01-01T00:00:00Z"
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
XHTML_NS = 'xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"'

_OPEN = {STRONG_OPEN: "strong", EM_OPEN: "em", SUP_OPEN: "sup", SUB_OPEN: "sub"}
_CLOSE = {STRONG_CLOSE: "strong", EM_CLOSE: "em", SUP_CLOSE: "sup", SUB_CLOSE: "sub", LINK_CLOSE: "a"}


def esc(text: str) -> str:
    return html.escape(xml_safe(text), quote=True)


def plain(text: str) -> str:
    return " ".join(xml_safe(strip_markup(text)).split())


def clean_author(name: str) -> str:
    return AUTHOR_PREFIX_RE.sub("", name).strip() or name.strip()


def is_placeholder_alt(alt: str) -> bool:
    return bool(PLACEHOLDER_ALT_RE.match(alt.strip()))


def normalize_isbn(value: str) -> str:
    """Validate an ISBN-10 or ISBN-13 checksum and return its compact form."""
    isbn = re.sub(r"^(?:urn:isbn:|isbn(?:-1[03])?:?)", "", value.strip(), flags=re.I)
    isbn = re.sub(r"[\s-]", "", isbn).upper()
    if re.fullmatch(r"\d{13}", isbn) and sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(isbn)) % 10 == 0:
        return isbn
    if re.fullmatch(r"\d{9}[\dX]", isbn) and sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(isbn)) % 11 == 0:
        return isbn
    raise MetadataError(f"Invalid ISBN {value!r}: expected a valid ISBN-10 or ISBN-13.")


def title_page_title(title_page: TitlePage | None) -> str:
    if title_page is None or not title_page.title:
        return ""
    return f"{title_page.title}: {title_page.subtitle}" if title_page.subtitle else title_page.title


@dataclass
class PackageItem:
    file_name: str
    media_type: str
    content: bytes
    item_id: str = ""
    properties: str = ""
    title: str = ""


@dataclass(frozen=True)
class BuildResult:
    output_path: Path
    counts: dict[str, int] = field(default_factory=dict)
    chapter_files: int = 0
    cover_source: str = ""
    warnings: tuple[str, ...] = ()


class EpubBuilder:
    def __init__(
        self,
        output_path: str | Path,
        title: str | None = None,
        language: str | None = None,
        publisher: str | None = None,
        author: str | None = None,
        isbn: str | None = None,
        fallback_title: str = DEFAULT_TITLE,
    ) -> None:
        self.output_path = Path(output_path)
        self.title = title
        self.fallback_title = fallback_title
        self.publisher = publisher
        self.author = author
        self.isbn = normalize_isbn(isbn) if isbn else None
        self._language_arg = normalize_language(language)
        self.language = self._language_arg or DEFAULT_LANGUAGE
        self._meta_title = title or fallback_title
        self._rtl = is_rtl_language(self.language)
        self._reset()

    def _reset(self) -> None:
        self._counts = {"tables": 0, "images": 0, "figures": 0, "notes": 0, "note_refs": 0, "links": 0,
                        "page_breaks": 0, "images_without_alt": 0}
        self._note_files: dict[int, str] = {}
        self._ref_files: dict[int, str] = {}
        self._page_targets: dict[int, tuple[str, str]] = {}
        self._anchors: dict[str, str] = {}
        self._page_list: list[tuple[int, str]] = []
        self._emitted_pages: set[int] = set()
        self._labels: dict[int, str] = {}
        self._images: dict[str, PackageItem | None] = {}
        self._warnings: list[str] = []
        self._file = ""

    # ------------------------------------------------------------------ package

    def build(self, document: CleanedDocument, include_colophon: bool = False) -> BuildResult:
        self._reset()
        meta, title_page = document.metadata, document.title_page
        self.language = self._language_arg or normalize_language(meta.language, strict=False) or DEFAULT_LANGUAGE
        self._rtl = document.rtl or is_rtl_language(self.language)
        self._meta_title = plain(self.title or meta.title or title_page_title(title_page) or self.fallback_title) or DEFAULT_TITLE
        detected_author = ", ".join(clean_author(n) for n in title_page.authors) if title_page else ""
        author = plain(self.author or meta.author or detected_author)
        publisher = plain(self.publisher or meta.publisher or self._metadata_publisher(title_page))
        created = document.created if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", document.created or "") else EPOCH_DATE
        assert created is not None
        self._labels = dict(document.page_labels)

        items: list[PackageItem] = [PackageItem("styles/book.css", "text/css", EPUB_CSS.encode(), "style")]
        cover_item, cover_source = self._cover_item(document, author)
        items.append(cover_item)

        self._index(document)
        spine: list[PackageItem] = []
        toc: list[tuple[str, str, list[tuple[str, str]]]] = []
        if title_page is not None:
            self._file = "titlepage.xhtml"
            page = PackageItem("text/titlepage.xhtml", "application/xhtml+xml",
                               self._wrap_xhtml(title_page.title or self._meta_title, self._title_page_html(title_page)).encode(),
                               "titlepage", "", "Title Page")
            spine.append(page)
            toc.append((page.file_name, "Title Page", []))

        chapters: list[PackageItem] = []
        for index, chapter in enumerate(document.chapters, start=1):
            item, _, sections = self._render_chapter(index, chapter)
            chapters.append(item)
            toc.append((item.file_name, item.title, sections))
        spine.extend(chapters)
        items.extend(img for img in self._images.values() if img is not None)
        items.extend(spine)

        if include_colophon:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            colophon = PackageItem("text/colophon.xhtml", "application/xhtml+xml", self._wrap_xhtml(
                "Colophon",
                f"<h1>Colophon</h1><p>This EPUB edition of <em>{esc(self._meta_title)}</em> was generated automatically "
                f"from the source document using the EmperorOfBooks PDF-to-EPUB conversion engine.</p><p>Generated: {stamp}</p>",
            ).encode(), "colophon", "", "Colophon")
            items.append(colophon)
            spine.append(colophon)
            toc.append((colophon.file_name, "Colophon", []))
        if not spine:
            raise MetadataError("The document has no content to package.")

        nav = PackageItem("nav.xhtml", "application/xhtml+xml",
                          self._nav_xhtml(toc, chapters, title_page is not None).encode(), "nav", "nav", "Contents")
        identifier = f"urn:isbn:{self.isbn}" if self.isbn else self._identifier(items)
        files = {
            "META-INF/container.xml": CONTAINER_XML.encode(),
            "EPUB/content.opf": self._opf(identifier, author, publisher, created, [nav, *items], spine).encode(),
            "EPUB/nav.xhtml": nav.content,
            "EPUB/toc.ncx": self._ncx(identifier, toc).encode(),
        }
        files.update({f"EPUB/{item.file_name}": item.content for item in items})
        manifest = [("mimetype", b"application/epub+zip"), *sorted(files.items())]
        rust_bridge.build_epub_archive(manifest, str(self.output_path), date_time=self._zip_timestamp(created))
        return BuildResult(self.output_path, dict(self._counts), len(chapters), cover_source, tuple(self._warnings))

    def _cover_item(self, document: CleanedDocument, author: str) -> tuple[PackageItem, str]:
        cover = document.cover
        if cover is not None and cover.jpeg:
            normalized = normalize_image(cover.jpeg)
            if normalized is not None:
                data, ext, media = normalized
                return PackageItem(f"images/cover.{ext}", media, data, "cover-image", "cover-image"), cover.source or "rendered"
            self._warnings.append("Cover image was unreadable; a synthesized cover was used.")
        subtitle = document.title_page.subtitle if document.title_page and not self.title else ""
        title = document.title_page.title if subtitle and document.title_page and self._meta_title == title_page_title(document.title_page) else self._meta_title
        jpeg = synthesize_cover_jpeg(title, author, subtitle if title != self._meta_title else "")
        return PackageItem("images/cover.jpg", "image/jpeg", jpeg, "cover-image", "cover-image"), "synthesized"

    @staticmethod
    def _texts(unit: FlowUnit) -> list[str]:
        if isinstance(unit, FlowTableUnit):
            return [cell_text(c) for row in unit.rows for c in row]
        if isinstance(unit, FlowImageUnit):
            return [unit.caption]
        return [] if unit.kind == "code" else [unit.text]

    def _index(self, document: CleanedDocument) -> None:
        """First pass: record where notes, references, pages and anchors will live."""
        if document.title_page is not None:
            n = document.title_page.page_number
            self._page_targets[n] = ("titlepage.xhtml", f"page-{n}")
        for index, chapter in enumerate(document.chapters, start=1):
            name = f"chapter_{index}.xhtml"
            for unit in self._ordered(chapter):
                texts = self._texts(unit)
                if isinstance(unit, FlowNoteUnit):
                    self._note_files.setdefault(unit.note_id, name)
                if isinstance(unit, FlowTextUnit) and unit.anchor:
                    self._anchors.setdefault(unit.anchor, name)
                for n in [unit.page_number, *(int(p) for t in texts for p in PAGE_RE.findall(t))]:
                    self._page_targets.setdefault(n, (name, f"page-{n}"))
                for text in texts:
                    for ref in NOTE_RE.finditer(text):
                        self._ref_files.setdefault(int(ref.group(1)), name)

    @staticmethod
    def _ordered(chapter: ChapterContent) -> list[FlowUnit]:
        return [u for u in chapter.items if not isinstance(u, FlowNoteUnit)] + [u for u in chapter.items if isinstance(u, FlowNoteUnit)]

    @staticmethod
    def _metadata_publisher(title_page: TitlePage | None) -> str:
        for line in title_page.imprints if title_page else ():
            if PUBLISHER_RE.search(line) and not COPYRIGHT_LINE_RE.search(line):
                return line.strip()
        return ""

    @staticmethod
    def _zip_timestamp(created: str) -> tuple[int, int, int, int, int, int]:
        y, mo, d, h, mi, s = (int(v) for v in re.findall(r"\d+", created)[:6])
        return (y, mo, d, h, mi, s - s % 2) if 1980 <= y <= 2107 else ZIP_EPOCH

    def _identifier(self, items: list[PackageItem]) -> str:
        digest = hashlib.sha256(self._meta_title.encode())
        for item in sorted(items, key=lambda e: e.file_name):
            digest.update(item.file_name.encode())
            digest.update(item.content)
        return f"urn:uuid:{uuid.UUID(bytes=digest.digest()[:16], version=5)}"

    def _label(self, n: int) -> str:
        return plain(self._labels.get(n, "")) or str(n)

    def _opf(self, identifier: str, author: str, publisher: str, created: str, items: list[PackageItem], spine: list[PackageItem]) -> str:
        c = self._counts
        figures = c["images"] + c["figures"]
        missing = c["images_without_alt"]
        meta = [
            f'<dc:identifier id="book-id">{esc(identifier)}</dc:identifier>',
            f"<dc:title>{esc(self._meta_title)}</dc:title>",
            f"<dc:language>{esc(self.language)}</dc:language>",
        ]
        if self.isbn:
            meta.insert(1, f'<meta refines="#book-id" property="identifier-type" scheme="onix:codelist5">{"15" if len(self.isbn) == 13 else "02"}</meta>')
        if author:
            meta += [f'<dc:creator id="creator">{esc(author)}</dc:creator>',
                     '<meta refines="#creator" property="role" scheme="marc:relators">aut</meta>']
        if publisher:
            meta.append(f"<dc:publisher>{esc(publisher)}</dc:publisher>")
        if self._page_list:
            meta += [f'<dc:source id="src">{esc(identifier if self.isbn else "Source document")}</dc:source>',
                     '<meta refines="#src" property="source-of">pagination</meta>']
        meta.append(f'<meta property="dcterms:modified">{created}</meta>')

        def a11y(prop: str, value: str) -> None:
            meta.append(f'<meta property="schema:{prop}">{esc(value)}</meta>')

        a11y("accessMode", "textual")
        if figures:
            a11y("accessMode", "visual")
        a11y("accessModeSufficient", "textual,visual" if missing else "textual")
        features = ["structuralNavigation", "tableOfContents", "readingOrder"]
        if self._page_list:
            features.append("printPageNumbers")
        if figures > missing:
            features.append("alternativeText")
        for feature in features:
            a11y("accessibilityFeature", feature)
        a11y("accessibilityHazard", "unknown" if missing else "none")
        summary = "Reflowable text with a navigable table of contents and structural headings."
        if self._page_list:
            summary += " Page breaks from the source document are marked."
        if missing:
            summary += f" {missing} of {figures} images lack a descriptive text alternative."
        elif figures:
            summary += " All images have text alternatives."
        a11y("accessibilitySummary", summary)
        meta.append('<meta name="cover" content="cover-image"/>')

        manifest = "\n".join(
            f'    <item id="{i.item_id}" href="{i.file_name}" media-type="{i.media_type}"'
            + (f' properties="{i.properties}"' if i.properties else "") + "/>" for i in items)
        direction = ' page-progression-direction="rtl"' if self._rtl else ""
        refs = "\n".join(f'    <itemref idref="{i.item_id}"/>' for i in spine)
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id" xml:lang="{esc(self.language)}">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n    ' + "\n    ".join(meta) + "\n  </metadata>\n"
            f'  <manifest>\n{manifest}\n    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n  </manifest>\n'
            f'  <spine toc="ncx"{direction}>\n{refs}\n  </spine>\n</package>\n'
        )

    def _ncx(self, identifier: str, toc: list[tuple[str, str, list[tuple[str, str]]]]) -> str:
        order = 0

        def point(href: str, label: str, children: str = "") -> str:
            return f'<navPoint id="np{order}" playOrder="{order}"><navLabel><text>{esc(label)}</text></navLabel><content src="{href}"/>{children}</navPoint>'

        points = []
        for href, label, children in toc:
            order += 1
            head = f'<navPoint id="np{order}" playOrder="{order}"><navLabel><text>{esc(label)}</text></navLabel><content src="{href}"/>'
            inner = ""
            for child_href, child_label in children:
                order += 1
                inner += point(child_href, child_label)
            points.append(head + inner + "</navPoint>")
        depth = 2 if any(children for _, _, children in toc) else 1
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            f'  <head><meta name="dtb:uid" content="{esc(identifier)}"/><meta name="dtb:depth" content="{depth}"/>'
            '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>\n'
            f"  <docTitle><text>{esc(self._meta_title)}</text></docTitle>\n  <navMap>\n" + "\n".join(points) + "\n  </navMap>\n</ncx>\n"
        )

    def _nav_xhtml(self, toc, chapters: list[PackageItem], has_title: bool) -> str:
        def entry(href: str, label: str, children=()) -> str:
            inner = "<ol>" + "".join(entry(h, l) for h, l in children) + "</ol>" if children else ""
            return f'<li><a href="{href}">{esc(label)}</a>{inner}</li>'

        landmarks = []
        if has_title:
            landmarks.append('<li><a epub:type="titlepage" href="text/titlepage.xhtml">Title Page</a></li>')
        start = next((c for c in chapters if is_chapter_heading(c.title, self.language)), None)
        start = start or next((c for c in chapters if c.title != "Copyright"), chapters[0] if chapters else None)
        if start is not None:
            landmarks.append(f'<li><a epub:type="bodymatter" href="{start.file_name}">Start of Content</a></li>')
        pages = ""
        if self._page_list:
            pages = ('\n<nav epub:type="page-list" role="doc-pagelist" id="page-list" hidden="hidden"><h2>Pages</h2><ol>\n'
                     + "\n".join(entry(f"text/{f}#page-{n}", self._label(n)) for n, f in self._page_list) + "\n</ol></nav>")
        body = ('<nav epub:type="toc" role="doc-toc" id="toc"><h1>Contents</h1><ol>\n' + "\n".join(entry(*t) for t in toc)
                + '\n</ol></nav>\n<nav epub:type="landmarks" id="landmarks" hidden="hidden"><h2>Landmarks</h2><ol>'
                + "".join(landmarks) + "</ol></nav>" + pages)
        return self._document("Contents", body, "")

    # ------------------------------------------------------------------ content

    def _page_marker(self, n: int) -> str:
        if n <= 0 or n in self._emitted_pages:
            return ""
        self._emitted_pages.add(n)
        self._page_list.append((n, self._file))
        self._counts["page_breaks"] += 1
        label = esc(self._label(n))
        return f'<span epub:type="pagebreak" role="doc-pagebreak" id="page-{n}" aria-label="{label}" title="{label}"></span>'

    def _href(self, file: str, fragment: str) -> str:
        return f"{'' if file == self._file else file}#{fragment}"

    def _resolve(self, target: str) -> str:
        if target.startswith("page:"):
            found = self._page_targets.get(int(target[5:])) if target[5:].isdigit() else None
            return self._href(*found) if found else ""
        if target.startswith("#"):
            file = self._anchors.get(target[1:])
            return self._href(file, _anchor_id(target[1:])) if file else ""
        if re.match(r"^(?:https?://|mailto:)", target, re.I):
            return esc(quote(xml_safe(target), safe=":/?#[]@!$&'()*+,;=%~"))
        return ""

    def _inline(self, text: str) -> str:
        """Render sentinel markup as well-formed XHTML, repairing unbalanced or crossed tags."""
        out: list[str] = []
        stack: list[str] = []
        pos = 0
        while match := SENTINEL_RE.search(text, pos):
            out.append(html.escape(xml_safe(text[pos:match.start()]), quote=False))
            ch, pos = match.group(0), match.end()
            if ch in _OPEN:
                stack.append(_OPEN[ch])
                out.append(f"<{_OPEN[ch]}>")
            elif ch in _CLOSE:
                tag = _CLOSE[ch]
                if tag in stack:
                    while True:
                        top = stack.pop()
                        out.append(f"</{top}>")
                        if top == tag:
                            break
            elif ch == NOTE_OPEN and (m := NOTE_RE.match(text, match.start())):
                pos = m.end()
                note_id, label = int(m.group(1)), esc(m.group(2)) or "*"
                if note_id in self._note_files and self._ref_files.get(note_id) == self._file and "a" not in stack:
                    self._ref_files[note_id] = "\0" + self._file
                    self._counts["note_refs"] += 1
                    out.append(f'<a href="{self._href(self._note_files[note_id], f"fn{note_id}")}" id="fnref{note_id}" '
                               f'epub:type="noteref" role="doc-noteref">{label}</a>')
                else:
                    out.append(f"<sup>{label}</sup>")
            elif ch == LINK_OPEN and (m := LINK_START_RE.match(text, match.start())):
                pos = m.end()
                href = self._resolve(m.group(1))
                if href and "a" not in stack:
                    self._counts["links"] += 1
                    stack.append("a")
                    out.append(f'<a href="{href}">')
            elif ch == PAGE_OPEN and (m := PAGE_RE.match(text, match.start())):
                pos = m.end()
                out.append(self._page_marker(int(m.group(1))))
        out.append(html.escape(xml_safe(text[pos:]), quote=False))
        out.extend(f"</{tag}>" for tag in reversed(stack))
        return "".join(out)

    def _title_page_html(self, tp: TitlePage) -> str:
        parts = ['<section epub:type="titlepage" class="titlepage">', self._page_marker(tp.page_number)]
        if tp.title:
            parts.append(f"<h1>{esc(tp.title)}</h1>")
        if tp.subtitle:
            parts.append(f'<p class="doc-subtitle">{esc(tp.subtitle)}</p>')
        parts += [f'<p class="doc-author">{esc(a)}</p>' for a in tp.authors]
        parts += [f'<p class="doc-imprint">{esc(i)}</p>' for i in (*tp.imprints, *tp.extras)]
        return "".join(parts) + "</section>"

    def _build_chapter(self, chapter_index: int, chapter: ChapterContent) -> tuple[PackageItem, list[PackageItem]]:
        self._reset()
        self._index(CleanedDocument(tuple([ChapterContent("", ())] * (chapter_index - 1) + [chapter])))
        item, images, _ = self._render_chapter(chapter_index, chapter)
        return item, images

    def _pairs_with(self, first: FlowTextUnit, second: FlowUnit | None) -> bool:
        """Only a bare chapter label followed by its title becomes title plus subtitle."""
        return (isinstance(second, FlowTextUnit) and second.kind == "heading" and bool(plain(second.text))
                and is_chapter_label(plain(first.text), self.language)
                and not is_chapter_heading(plain(second.text), self.language)
                and second.level <= 1)

    def _render_chapter(self, index: int, chapter: ChapterContent) -> tuple[PackageItem, list[PackageItem], list[tuple[str, str]]]:
        self._file = f"chapter_{index}.xhtml"
        units = self._ordered(chapter)
        parts: list[str] = []
        images: list[PackageItem] = []
        sections: list[tuple[str, str]] = []
        lists: list[str] = []
        seen_anchors: set[str] = set()

        def extend_last(markup: str) -> None:
            parts[-1] += markup

        def close_lists(depth: int = 0) -> None:
            while len(lists) > depth:
                extend_last(f"</li></{lists.pop()}>")

        def anchor(unit: FlowTextUnit, fallback: str = "") -> str:
            if unit.anchor and unit.anchor not in seen_anchors and self._anchors.get(unit.anchor) == self._file:
                seen_anchors.add(unit.anchor)
                return _anchor_id(unit.anchor)
            return fallback

        def id_attr(value: str) -> str:
            return f' id="{value}"' if value else ""

        i = 0
        while i < len(units):
            unit = units[i]
            i += 1
            marker = self._page_marker(unit.page_number)
            if isinstance(unit, FlowTextUnit) and unit.kind == "list_item":
                tag, depth = ("ol" if unit.ordered else "ul"), max(1, min(unit.level or 1, len(lists) + 1))
                close_lists(depth)
                if len(lists) == depth and lists[-1] != tag:
                    close_lists(depth - 1)
                entry = f"<li{id_attr(anchor(unit))}>{marker}{self._inline(unit.text)}"
                if len(lists) < depth:
                    if lists:
                        extend_last(f"<{tag}>{entry}")
                    else:
                        parts.append(f"<{tag}>{entry}")
                    lists.append(tag)
                else:
                    extend_last(f"</li>{entry}")
                continue
            close_lists()
            if isinstance(unit, FlowNoteUnit):
                self._counts["notes"] += 1
                label = esc(unit.marker.strip("[]")) or "*"
                ref = self._ref_files.get(unit.note_id, "")
                back = (f'<a href="{self._href(ref.lstrip(chr(0)), f"fnref{unit.note_id}")}" epub:type="backlink" role="doc-backlink">{label}.</a>'
                        if ref else f"{label}.")
                kind = 'epub:type="endnote" role="note"' if unit.kind == "endnote" else 'epub:type="footnote" role="doc-footnote"'
                parts.append(f'<aside id="fn{unit.note_id}" {kind}><p>{marker}{back} {self._inline(unit.text)}</p></aside>')
            elif isinstance(unit, FlowTableUnit):
                parts.append(marker + self._render_table(unit))
            elif isinstance(unit, FlowImageUnit):
                parts.append(marker + self._render_figure(unit, images))
            elif unit.kind == "heading":
                text = plain(unit.text)
                if not text:
                    parts.append(marker)
                    continue
                level = min(3, max(1, unit.level or (1 if unit.is_chapter_heading or is_chapter_label(text, self.language) else 2)))
                ident = anchor(unit, f"h{i}")
                body = self._inline(unit.text.strip())
                following = units[i] if i < len(units) else None
                if level == 1 and isinstance(following, FlowTextUnit) and self._pairs_with(unit, following):
                    body += f' {self._page_marker(following.page_number)}<span class="subtitle"{id_attr(anchor(following))}>{self._inline(following.text.strip())}</span>'
                    i += 1
                elif level > 1 and len(sections) < 200 and not (i == 1 and text == plain(chapter.title)):
                    sections.append((f"text/{self._file}#{ident}", text))
                css = ' class="chapter-title"' if level == 1 else ""
                parts.append(f'{marker}<h{level} id="{ident}"{css}>{body}</h{level}>')
            elif unit.kind == "verse":
                lines = "<br/>".join(self._inline(line) for line in unit.text.split("\n"))
                parts.append(f'{marker}<p class="verse"{id_attr(anchor(unit))}>{lines}</p>')
            elif unit.kind == "code":
                parts.append(f"{marker}<pre{id_attr(anchor(unit))}><code>{html.escape(xml_safe(strip_markup(unit.text)), quote=False)}</code></pre>")
            elif unit.kind == "quote":
                parts.append(f"{marker}<blockquote{id_attr(anchor(unit))}><p>{self._inline(unit.text)}</p></blockquote>")
            else:
                parts.append(f"{marker}<p{id_attr(anchor(unit))}>{self._inline(unit.text)}</p>")
        close_lists()
        title = plain(chapter.title) or f"Section {index}"
        content = self._wrap_xhtml(title, "\n".join(p for p in parts if p))
        return PackageItem(f"text/{self._file}", "application/xhtml+xml", content.encode(), f"chapter_{index}", "", title), images, sections

    def _render_figure(self, unit: FlowImageUnit, images: list[PackageItem]) -> str:
        key = hashlib.sha256(unit.image_bytes).hexdigest()
        if key not in self._images:
            normalized = normalize_image(unit.image_bytes)
            if normalized is None:
                self._images[key] = None
                self._warnings.append(f"Skipped an unreadable or unsupported image ({unit.extension or 'unknown'}) on page {unit.page_number}.")
            else:
                data, ext, media = normalized
                n = len(self._images) + 1
                self._images[key] = PackageItem(f"images/image_{n}.{ext}", media, data, f"image_{n}")
                images.append(self._images[key])  # type: ignore[arg-type]
        image = self._images[key]
        caption = f"<figcaption>{self._inline(unit.caption)}</figcaption>" if plain(unit.caption) else ""
        if image is None:
            return f"<p>{self._inline(unit.caption)}</p>" if caption else ""
        self._counts["figures" if unit.is_vector else "images"] += 1
        alt = plain(unit.alt)
        if is_placeholder_alt(alt):
            alt = plain(unit.caption)
        if is_placeholder_alt(alt):
            alt = f"Image on page {unit.page_number} (no description available)"
            self._counts["images_without_alt"] += 1
        elif unit.alt_inferred:
            self._counts["images_without_alt"] += 1
        css = "figure-block" if unit.full_width else "figure-inline"
        return f'<figure class="{css}"><img src="../{image.file_name}" alt="{esc(alt)}"/>{caption}</figure>'

    def _render_table(self, table: FlowTableUnit) -> str:
        rows = [row for row in table.rows if any(plain(cell_text(c)) or PAGE_RE.search(cell_text(c)) for c in row)]
        if not rows:
            return ""
        self._counts["tables"] += 1
        width = max(len(r) for r in rows)

        def cell_html(cell: str | NestedTable) -> str:
            if isinstance(cell, NestedTable):
                lead = self._inline(cell.lead) if plain(cell.lead) else ""
                return lead + self._render_table(FlowTableUnit("table", 0, table.page_number, cell.rows, has_header_row=cell.has_header_row))
            return self._inline(" ".join(cell.split()))

        def row_html(row: tuple, tag: str) -> str:
            scope = ' scope="col"' if tag == "th" else ""
            cells = tuple(row) + ("",) * (width - len(row))
            return "<tr>" + "".join(f"<{tag}{scope}>{cell_html(c)}</{tag}>" for c in cells) + "</tr>"

        head = f"<thead>{row_html(rows[0], 'th')}</thead>" if table.has_header_row else ""
        body = "".join(row_html(r, "td") for r in rows[1 if table.has_header_row else 0:])
        return f"<table>{head}{f'<tbody>{body}</tbody>' if body else ''}</table>"

    def _wrap_xhtml(self, title: str, body: str) -> str:
        if not body.startswith("<section"):
            body = f'<section epub:type="chapter" role="doc-chapter" id="chapter">\n{body}\n</section>'
        return self._document(title, body, "../")

    def _document(self, title: str, body: str, prefix: str) -> str:
        lang = esc(self.language)
        direction = ' dir="rtl"' if self._rtl else ""
        return (f'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html {XHTML_NS} xml:lang="{lang}" lang="{lang}"{direction}>'
                f'<head><meta charset="utf-8"/><title>{esc(plain(title) or "Untitled")}</title>'
                f'<link rel="stylesheet" type="text/css" href="{prefix}styles/book.css"/></head>\n<body>{body}</body></html>\n')


def _anchor_id(anchor: str) -> str:
    return "a-" + hashlib.sha1(anchor.encode()).hexdigest()[:12]


CONTAINER_XML = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
    '  <rootfiles>\n    <rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/>\n'
    "  </rootfiles>\n</container>\n"
)
