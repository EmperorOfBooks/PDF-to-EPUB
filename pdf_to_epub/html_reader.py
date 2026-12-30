"""Recursive HTML walker that consumes every block exactly once."""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from pdf_to_epub.extractor import safe_url
from pdf_to_epub.inline import StyledRun, clean_source, link, note_ref, render_runs, strip_markup
from pdf_to_epub.model import Cell, CleanedDocument, DocumentMetadata, NestedTable
from pdf_to_epub.office_flow import OfficeFlow, tidy
from pdf_to_epub.safexml import parse_html

HEADINGS = {f"h{n}": n for n in range(1, 7)}
SKIP = {"script", "style", "head", "template", "noscript", "nav", "button", "select", "iframe", "object", "colgroup", "col"}
CONTAINERS = {"html", "body", "div", "section", "article", "main", "header", "footer", "aside", "center", "details",
              "summary", "dl", "dd", "dt", "address", "form", "fieldset", "hgroup", "figure"}
BLOCKS = CONTAINERS | set(HEADINGS) | {"p", "ul", "ol", "li", "table", "pre", "blockquote", "hr", "figcaption"}


def tag(el: Any) -> str:
    return el.tag.lower() if isinstance(el.tag, str) else ""


def classes(el: Any) -> set[str]:
    return set((el.get("class") or "").lower().split())


def is_backlink(el: Any) -> bool:
    return tag(el) == "a" and (bool(classes(el) & {"footnote-back", "sdfootnotesym", "sdendnotesym"}) or el.get("role") == "doc-backlink")


def is_noteref(el: Any) -> bool:
    return (tag(el) == "a" and (el.get("href") or "").startswith("#")
            and (bool(classes(el) & {"footnote-ref", "sdfootnoteanc", "sdendnoteanc"}) or el.get("role") == "doc-noteref"))


class HtmlReader:
    def __init__(self, payload: str | bytes, media_dir: Path) -> None:
        self.root = parse_html(payload)
        body = self.root.find("body")
        self.body = body if body is not None else self.root
        self.media_dir = Path(media_dir).resolve()
        self.flow = OfficeFlow()
        self.ids = {el.get("id"): el for el in self.body.iter() if tag(el) and el.get("id")}
        self.targets = {unquote(a.get("href")[1:]) for a in self.body.iter("a") if (a.get("href") or "").startswith("#") and not is_noteref(a)}
        self.note_nodes: set[Any] = set()
        self.note_ids: dict[str, int] = {}
        for a in self.body.iter("a"):
            if is_noteref(a) and (node := self.ids.get(unquote(a.get("href")[1:]))) is not None:
                self.note_nodes.add(node)
        self.consumed: set[Any] = set()

    def source_text(self) -> str:
        out: list[str] = []

        def collect(el: Any) -> None:
            name = tag(el)
            if name in SKIP or is_backlink(el) or is_noteref(el) or self._generated_header(el):
                return
            block = name in BLOCKS or name in ("td", "th", "tr", "br")
            if block:
                out.append("\n")
            out.append(clean_source(el.text or ""))
            for c in el:
                collect(c)
                out.append(clean_source(c.tail or ""))
            if block:
                out.append("\n")

        collect(self.body)
        return "".join(out)

    @staticmethod
    def _generated_header(el: Any) -> bool:
        return el.get("id") == "title-block-header"

    def read(self) -> CleanedDocument:
        title_el = self.root.find(".//head/title")
        authors = [m.get("content", "") for m in self.root.iter("meta") if (m.get("name") or "").lower() in ("author", "dcterms.creator")]
        title = tidy(clean_source(title_el.text_content())) if title_el is not None else ""
        self.blocks(self.body)
        lang = self.root.get("lang") or self.root.get("xml:lang") or ""
        return self.flow.finish(DocumentMetadata(title, ", ".join(a for a in authors if a), lang), self.root.get("dir") == "rtl")

    # ------------------------------------------------------------------ blocks

    def blocks(self, el: Any, kind: str = "paragraph", depth: int = 0, ordered: bool = False) -> None:
        """Walk children, gathering loose inline content into paragraphs."""
        buf = _Inline(self)

        def flush() -> None:
            nonlocal buf
            text = buf.result()
            self.flow.text(kind, text, depth, ordered, buf.anchor)
            buf.emit_images()
            buf = _Inline(self)

        buf.add(el.text)
        for c in el:
            name = tag(c)
            if c in self.note_nodes or self._generated_header(c) or name in SKIP:
                pass
            elif name in BLOCKS:
                flush()
                self.block(c, kind, depth, ordered)
            elif name:
                buf.visit(c)
            buf.add(c.tail)
        flush()

    def block(self, el: Any, kind: str, depth: int, ordered: bool) -> None:
        name = tag(el)
        if name in HEADINGS:
            buf = _Inline(self, styled=False)
            buf.children(el)
            self.flow.text("heading", buf.result(), HEADINGS[name], anchor=self._anchor(el) or buf.anchor)
            buf.emit_images()
        elif name == "p":
            buf = _Inline(self)
            buf.children(el)
            text = buf.result()
            if kind == "paragraph" and text.startswith(("• ", "● ", "◦ ")):
                self.flow.text("list_item", text[2:], 1, False, self._anchor(el) or buf.anchor)
            else:
                self.flow.text(kind, text, depth, ordered, self._anchor(el) or buf.anchor)
            buf.emit_images()
        elif name in ("ul", "ol"):
            for li in el:
                if tag(li) == "li" and li not in self.note_nodes:
                    self.blocks(li, "list_item", depth + 1, name == "ol")
        elif name == "li":
            self.blocks(el, "list_item", depth + 1, ordered)
        elif name == "pre":
            self.flow.code(clean_source(el.text_content()))
        elif name == "table":
            self.table(el)
        elif name == "blockquote":
            self.blocks(el, "quote" if kind == "paragraph" else kind, depth, ordered)
        elif name == "figure":
            caption_el = el.find("figcaption")
            caption = ""
            if caption_el is not None:
                cap = _Inline(self)
                cap.children(caption_el)
                caption = cap.result()
            buf = _Inline(self)
            for c in el:
                if c is not caption_el and tag(c) not in SKIP:
                    buf.visit(c)
                    buf.add(" ")
            if buf.images:
                self.flow.text(kind, buf.result(), depth, ordered)
                buf.emit_images(caption)
            else:
                self.blocks(el, kind, depth, ordered)
        elif name == "hr":
            return
        elif name in ("section", "aside", "div") and ("footnotes" in classes(el) or el.get("role") == "doc-endnotes") and self.note_nodes:
            return
        else:
            self.blocks(el, kind, depth, ordered)

    def _anchor(self, el: Any) -> str:
        for node in (el, el.getparent()):
            if node is not None and node.get("id") in self.targets:
                return node.get("id")
        return ""

    def table(self, el: Any) -> None:
        caption = el.find("caption")
        if caption is not None:
            cap = _Inline(self)
            cap.children(caption)
            self.flow.text("paragraph", cap.result())
        rows, header, extras = self._table_rows(el)
        self.flow.table(rows, header)
        for buf in extras:
            buf.emit_images()
        return

    def _table_rows(self, el: Any) -> tuple[list[tuple[Cell, ...]], bool, list[_Inline]]:
        rows: list[tuple[Cell, ...]] = []
        extras: list[_Inline] = []
        header = False
        for group in el:
            gname = tag(group)
            trs = [group] if gname == "tr" else [r for r in group if tag(r) == "tr"] if gname in ("thead", "tbody", "tfoot") else []
            for tr in trs:
                cells = [c for c in tr if tag(c) in ("td", "th")]
                if not cells:
                    continue
                if not rows:
                    header = gname == "thead" or all(tag(c) == "th" for c in cells)
                row: list[Cell] = []
                for c in cells:
                    buf = _Inline(self)
                    nested_el = next((n for n in c.iter("table") if n is not c), None)
                    if nested_el is not None:
                        lead = _Inline(self)
                        lead.add(c.text)
                        for child in c:
                            if child is nested_el or nested_el in child.iter():
                                continue
                            lead.visit(child)
                            lead.add(child.tail)
                        nested_rows, nested_header, nested_extras = self._table_rows(nested_el)
                        extras.extend(nested_extras)
                        extras.append(lead)
                        row.append(NestedTable(tuple(nested_rows), nested_header, tidy(lead.result())))
                    else:
                        buf.children(c)
                        extras.append(buf)
                        row.append(tidy(buf.result()))
                    span = c.get("colspan") or "1"
                    row.extend([""] * (min(int(span), 64) - 1 if span.isdigit() else 0))
                rows.append(tuple(row))
        return rows, header, extras

    def note(self, a: Any) -> str:
        key = unquote(a.get("href")[1:])
        label = tidy(clean_source(a.text_content())) or "*"
        node = self.ids.get(key)
        if node is None:
            return label
        if key not in self.note_ids:
            self.note_ids[key] = 0
            buf = _Inline(self)
            buf.children(node)
            endnote = "sdendnoteanc" in classes(a)
            self.note_ids[key] = self.flow.note(label, buf.result(), endnote)
        return note_ref(self.note_ids[key], label) if self.note_ids[key] else label

    def load_image(self, src: str) -> tuple[bytes, str] | None:
        """Load only data URIs or files inside the conversion's media directory."""
        if src.startswith("data:image/"):
            header, _, data = src.partition(",")
            if ";base64" not in header:
                return None
            try:
                return base64.b64decode(data), header[11:].split(";")[0]
            except (binascii.Error, ValueError):
                return None
        parsed = urlparse(src)
        if parsed.scheme not in ("", "file") and len(parsed.scheme) > 1:
            return None
        path = Path(unquote(parsed.path) if parsed.scheme == "file" else unquote(src))
        for candidate in (path if path.is_absolute() else self.media_dir / path, self.media_dir.parent / path, self.media_dir / path.name):
            resolved = candidate.resolve()
            if resolved.is_relative_to(self.media_dir) and resolved.is_file():
                return resolved.read_bytes(), resolved.suffix.lstrip(".").lower()
        return None


class _Inline:
    def __init__(self, reader: HtmlReader, styled: bool = True) -> None:
        self.r = reader
        self.styled = styled
        self.out: list[str] = []
        self.runs: list[StyledRun] = []
        self.images: list[tuple[bytes, str, str]] = []
        self.anchor = ""
        self.style = (False, False, "base")

    def add(self, text: str | None) -> None:
        if text:
            bold, italic, pos = self.style if self.styled else (False, False, "base")
            self.runs.append(StyledRun(clean_source(text), bold, italic, pos))

    def raw(self, text: str) -> None:
        if self.runs:
            self.out.append(render_runs(self.runs))
            self.runs = []
        self.out.append(text)

    def result(self) -> str:
        self.raw("")
        return tidy("".join(self.out))

    def children(self, el: Any) -> None:
        self.add(el.text)
        for c in el:
            self.visit(c)
            self.add(c.tail)

    def visit(self, el: Any) -> None:
        name = tag(el)
        if not name or name in SKIP or is_backlink(el):
            return
        if el.get("id") in self.r.targets and not self.anchor:
            self.anchor = el.get("id")
        if name == "br":
            self.add(" ")
            return
        if name == "img":
            loaded = self.r.load_image(el.get("src") or "")
            if loaded:
                self.images.append((*loaded, clean_source(el.get("alt") or "")))
            return
        if is_noteref(el):
            self.raw(self.r.note(el))
            return
        if name == "a" and el.get("href"):
            href = el.get("href")
            target = f"#{unquote(href[1:])}" if href.startswith("#") else safe_url(href)
            if target:
                self.raw("")
                mark = len(self.out)
                self.children(el)
                self.raw("")
                inner = "".join(self.out[mark:])
                if strip_markup(inner).strip():
                    self.out[mark:] = [link(target, inner)]
                return
        saved = self.style
        bold, italic, pos = saved
        self.style = (bold or name in ("b", "strong"), italic or name in ("i", "em", "cite"),
                      name if name in ("sup", "sub") else pos)
        block = name in BLOCKS or name in ("td", "th", "tr")
        if block:
            self.add(" ")
        self.children(el)
        self.style = saved
        if block:
            self.add(" ")

    def emit_images(self, caption: str = "") -> None:
        for n, (data, ext, alt) in enumerate(self.images):
            self.r.flow.image(data, ext, alt, caption if n == len(self.images) - 1 else "")
