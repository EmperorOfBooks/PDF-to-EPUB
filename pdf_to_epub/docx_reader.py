"""Direct OOXML (DOCX) reader over validated archive bytes and hardened XML."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any, Iterator

from pdf_to_epub.archive_security import read_zip_archive
from pdf_to_epub.errors import OfficeExtractionError
from pdf_to_epub.extractor import safe_url
from pdf_to_epub.inline import NOTE_RE, StyledRun, clean_source, link, note_ref, page_break, render_runs, strip_markup
from pdf_to_epub.model import Cell, CleanedDocument, DocumentMetadata, NestedTable, cell_text
from pdf_to_epub.office_flow import CAPTION_RE, OfficeFlow, tidy
from pdf_to_epub.safexml import parse_xml

_SKIP = {"del", "moveFrom", "Fallback", "instrText", "delText", "pPr", "rPr", "tblPr", "trPr", "tcPr", "sectPr",
         "tblGrid", "sdtPr", "sdtEndPr", "tblPrEx", "commentRangeStart", "commentRangeEnd", "proofErr"}


def ln(el: Any) -> str:
    return el.tag.rpartition("}")[2] if isinstance(el.tag, str) else ""


def attr(el: Any, name: str, default: str = "") -> str:
    if el is None:
        return default
    for key, value in el.attrib.items():
        if key.rpartition("}")[2] == name:
            return value
    return default


def child(el: Any, *path: str) -> Any:
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if ln(c) == name), None)
    return el


def val(el: Any, *path: str) -> str:
    return attr(child(el, *path), "val")


def on(el: Any) -> bool:
    return el is not None and attr(el, "val", "true").lower() not in ("0", "false", "off", "none")


def walk(el: Any) -> Iterator[Any]:
    """Descendants that contribute visible content."""
    for c in el:
        if ln(c) in _SKIP:
            continue
        yield c
        yield from walk(c)


class DocxReader:
    def __init__(self, path) -> None:
        self.parts = read_zip_archive(path)
        self.main = self._main_part()
        self.root = parse_xml(self.parts[self.main])
        self.body = child(self.root, "body")
        if self.body is None:
            raise OfficeExtractionError("The DOCX document has no body.")
        self.rels = self._rels(self.main)
        self.flow = OfficeFlow()
        self._styles()
        self._numbering()
        self.notes: dict[tuple[str, str], Any] = {}
        for kind in ("footnotes", "endnotes"):
            root = self._related(kind)
            for note in root if root is not None else ():
                if attr(note, "type", "normal") == "normal":
                    self.notes[(kind, attr(note, "id"))] = note
        self.note_numbers = {"footnotes": 0, "endnotes": 0}
        self.bookmarks = {attr(e, "anchor") for e in self.body.iter() if ln(e) == "hyperlink" and attr(e, "anchor")}
        self._anchor = ""
        self.rendered_breaks = any(ln(e) == "lastRenderedPageBreak" for e in self.body.iter())

    def _main_part(self) -> str:
        for kind, target, external in self._rels("").values():
            if kind == "officeDocument" and not external and target in self.parts:
                return target
        if "word/document.xml" in self.parts:
            return "word/document.xml"
        raise OfficeExtractionError("Unable to read DOCX: word/document.xml is missing.")

    def _rels(self, part: str) -> dict[str, tuple[str, str, bool]]:
        folder, name = posixpath.split(part)
        data = self.parts.get(posixpath.join(folder, "_rels", f"{name}.rels"))
        rels = {}
        for rel in parse_xml(data) if data else ():
            target, external = rel.get("Target", ""), rel.get("TargetMode") == "External"
            if not external:
                target = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
            rels[rel.get("Id", "")] = (rel.get("Type", "").rpartition("/")[2], target, external)
        return rels

    def _related(self, kind: str) -> Any:
        for k, target, external in self.rels.values():
            if k == kind and not external and target in self.parts:
                return parse_xml(self.parts[target])
        return None

    def _styles(self) -> None:
        root = self._related("styles")
        self.styles = {attr(s, "styleId"): s for s in (root if root is not None else ()) if ln(s) == "style"}
        self.default_lang = val(root, "docDefaults", "rPrDefault", "rPr", "lang")

    def _chain(self, style_id: str) -> Iterator[Any]:
        for _ in range(10):
            style = self.styles.get(style_id)
            if style is None:
                return
            yield style
            style_id = val(style, "basedOn")

    def _numbering(self) -> None:
        root = self._related("numbering")
        abstract: dict[str, dict[str, str]] = {}
        self.numfmt: dict[str, dict[str, str]] = {}
        for el in root if root is not None else ():
            if ln(el) == "abstractNum":
                abstract[attr(el, "abstractNumId")] = {attr(l, "ilvl"): val(l, "numFmt") for l in el if ln(l) == "lvl"}
        for el in root if root is not None else ():
            if ln(el) == "num":
                self.numfmt[attr(el, "numId")] = abstract.get(val(el, "abstractNumId"), {})

    # ------------------------------------------------------------------ public

    def source_text(self) -> str:
        """Independent census of visible text, used as the recall denominator."""
        out: list[str] = []

        def collect(root: Any) -> None:
            for el in walk(root):
                name = ln(el)
                if name in ("t",):
                    out.append(clean_source(el.text or ""))
                elif name in ("tab", "br", "cr", "p"):
                    out.append("\n")
                elif name == "noBreakHyphen":
                    out.append("-")
                elif name in ("footnoteReference", "endnoteReference"):
                    note = self.notes.get((name.replace("Reference", "s"), attr(el, "id")))
                    if note is not None:
                        out.append("\n")
                        collect(note)
                        out.append("\n")

        collect(self.body)
        return "".join(out)

    def read(self) -> CleanedDocument:
        self._blocks(self.body)
        core = parse_xml(self.parts["docProps/core.xml"]) if "docProps/core.xml" in self.parts else None

        def prop(name: str) -> str:
            el = child(core, name)
            return tidy(clean_source(el.text or "")) if el is not None else ""

        author = prop("creator")
        language = prop("language") or self.default_lang
        rtl = on(child(self.body, "sectPr", "bidi"))
        return self.flow.finish(DocumentMetadata(prop("title"), "" if author == "python-docx" else author, language), rtl)

    # ------------------------------------------------------------------ blocks

    def _blocks(self, parent: Any) -> None:
        for el in parent:
            name = ln(el)
            if name == "bookmarkStart" and attr(el, "name") in self.bookmarks:
                self._anchor = attr(el, "name")
            elif name == "p":
                self._paragraph(el)
            elif name == "tbl":
                self._table(el)
            elif name == "altChunk":
                self._alt_chunk(el)
            elif name not in _SKIP:
                self._blocks(el)

    def _alt_chunk(self, el: Any) -> None:
        """Keep the visible result of an embedded HTML or text chunk."""
        rel = self.rels.get(attr(el, "id"))
        if not rel or rel[2] or rel[1] not in self.parts:
            return
        payload = self.parts[rel[1]]
        head = payload.lstrip()[:32].lower()
        if head.startswith(b"<") or b"<html" in payload[:200].lower():
            from pdf_to_epub.html_reader import HtmlReader
            reader = HtmlReader(payload, Path("."))
            reader.blocks(reader.body)
            self.flow.items.extend(reader.flow.items)
            return
        text = payload.decode("utf-8", "replace")
        for line in text.splitlines():
            if line.strip():
                self.flow.text("paragraph", line)

    def _style_info(self, p: Any) -> tuple[str, int, str, str]:
        ppr = child(p, "pPr")
        style_id = val(ppr, "pStyle")
        chain = list(self._chain(style_id))
        name = (val(chain[0], "name") if chain else style_id).lower()
        level = 0
        outline = val(ppr, "outlineLvl")
        for style in chain:
            match = re.fullmatch(r"heading\s*([1-9])", val(style, "name").lower())
            if match:
                level = int(match.group(1))
                break
            outline = outline or val(style, "pPr", "outlineLvl")
        if not chain and (match := re.fullmatch(r"heading\s*([1-9])", style_id.lower())):
            level = int(match.group(1))
        if not level and outline.isdigit() and int(outline) < 9:
            level = int(outline) + 1
        if name == "title":
            level = 1
        numpr = child(ppr, "numPr")
        if numpr is None:
            numpr = next((n for s in chain if (n := child(s, "pPr", "numPr")) is not None), None)
        return name, level, val(numpr, "numId"), val(numpr, "ilvl") or "0"

    def _paragraph(self, p: Any) -> None:
        name, level, num_id, ilvl = self._style_info(p)
        if not self.rendered_breaks and on(child(p, "pPr", "pageBreakBefore")) and self.flow.items:
            self.flow.page += 1
        start = self.flow.page
        ctx = _Inline(self, styled=not level)
        ctx.visit(p)
        text = ctx.result()
        plain = strip_markup(text).strip()
        anchor = ctx.anchor or self._anchor
        self._anchor = "" if plain else anchor
        if level:
            self.flow.text("heading", text, level, anchor=anchor, page=start)
        elif num_id and num_id != "0" and self.numfmt.get(num_id, {}).get(ilvl) != "none":
            fmt = self.numfmt.get(num_id, {}).get(ilvl, "bullet")
            self.flow.text("list_item", text, (int(ilvl) if ilvl.isdigit() else 0) + 1, fmt != "bullet", anchor, start)
        elif name.startswith("list bullet") or name.startswith("list number"):
            depth = int(name[-1]) if name[-1].isdigit() else 1
            self.flow.text("list_item", text, depth, "number" in name, anchor, start)
        elif ("source code" in name or "preformatted" in name) and NOTE_RE.search(text) is None:
            self.flow.code("".join(clean_source(e.text or "") if ln(e) == "t" else "\n" if ln(e) == "br" else "    "
                                   for e in walk(p) if ln(e) in ("t", "br", "tab")))
        elif "quote" in name or name == "block text":
            self.flow.text("quote", text, anchor=anchor, page=start)
        elif plain and ("caption" in name or CAPTION_RE.match(plain)) and not ctx.images:
            self.flow.caption(text)
        else:
            self.flow.text("paragraph", text, anchor=anchor, page=start)
        ctx.flush_extras()

    def _table(self, tbl: Any) -> None:
        rows, header, extras = self._table_rows(tbl)
        self.flow.table(rows, header and len(rows) > 1)
        for ctx in extras:
            ctx.flush_extras()

    def _table_rows(self, tbl: Any) -> tuple[list[tuple[Cell, ...]], bool, list[_Inline]]:
        rows: list[tuple[Cell, ...]] = []
        extras: list[_Inline] = []
        header = False
        for tr in _children(tbl, "tr"):
            cells: list[Cell] = []
            bold_flags: list[bool] = []
            for tc in _children(tr, "tc"):
                ctx = _Inline(self, styled=True)
                cells.append(ctx.cell(tc))
                extras.append(ctx)
                span = val(tc, "tcPr", "gridSpan")
                cells.extend([""] * (min(int(span), 64) - 1 if span.isdigit() else 0))
                bold_flags.extend(ctx.bold_flags)
            if not cells:
                continue
            if not rows:
                header = on(child(tr, "trPr", "tblHeader")) or (bool(bold_flags) and all(bold_flags))
            elif header and not on(child(_first_row(tbl), "trPr", "tblHeader")) and bold_flags and all(bold_flags):
                header = False
            rows.append(tuple(cells))
        return rows, header, extras


def _children(el: Any, name: str) -> Iterator[Any]:
    for c in el:
        kind = ln(c)
        if kind == name:
            yield c
        elif kind in ("sdt", "sdtContent", "customXml", "ins", "moveTo", "smartTag"):
            yield from _children(c, name)


def _first_row(tbl: Any) -> Any:
    return next(_children(tbl, "tr"), None)


class _Inline:
    def __init__(self, reader: DocxReader, styled: bool, in_note: bool = False) -> None:
        self.r = reader
        self.styled = styled
        self.in_note = in_note
        self.out: list[str] = []
        self.runs: list[StyledRun] = []
        self.images: list[tuple[bytes, str, str]] = []
        self.boxes: list[Any] = []
        self.bold_flags: list[bool] = []
        self.anchor = ""

    def _flush(self) -> None:
        if self.runs:
            self.out.append(render_runs(self.runs))
            self.runs = []

    def raw(self, text: str) -> None:
        self._flush()
        self.out.append(text)

    def result(self) -> str:
        self._flush()
        return "".join(self.out)

    def cell(self, el: Any) -> Cell:
        nested: NestedTable | None = None
        for c in el:
            name = ln(c)
            if name == "tbl":
                rows, header, extras = self.r._table_rows(c)
                nested = NestedTable(tuple(rows), header and len(rows) > 1, tidy(self.result()))
                # The nested table's text stays inside the nested table.
                self.out, self.runs = [], []
                for extra in extras:
                    extra.images.clear()
                    extra.boxes.clear()
            elif name == "p":
                self.visit(c)
                self.raw(" ")
            elif name not in _SKIP:
                inner = self.cell(c)
                if isinstance(inner, NestedTable):
                    nested = inner
        text = tidy(self.result())
        if nested is not None:
            return NestedTable(nested.rows, nested.has_header_row, nested.lead or text)
        return text

    def visit(self, el: Any) -> None:
        for c in el:
            name = ln(c)
            if name in _SKIP:
                continue
            if name == "r":
                self.run(c)
            elif name == "hyperlink":
                rel = self.r.rels.get(attr(c, "id"))
                target = safe_url(rel[1]) if rel and rel[2] else (f"#{attr(c, 'anchor')}" if attr(c, "anchor") else "")
                self._flush()
                mark = len(self.out)
                self.visit(c)
                self._flush()
                inner = "".join(self.out[mark:])
                if target and inner.strip():
                    self.out[mark:] = [link(target, inner)]
            elif name == "bookmarkStart":
                if attr(c, "name") in self.r.bookmarks and not self.anchor:
                    self.anchor = attr(c, "name")
            elif name == "t":  # math text
                self.runs.append(StyledRun(clean_source(c.text or "")))
            else:
                self.visit(c)

    def run(self, r: Any) -> None:
        rpr = child(r, "rPr")
        bold, italic = on(child(rpr, "b")), on(child(rpr, "i"))
        align = val(rpr, "vertAlign")
        pos = {"superscript": "sup", "subscript": "sub"}.get(align, "base") if self.styled else "base"

        def add(text: str) -> None:
            if text.strip():
                self.bold_flags.append(bold)
            self.runs.append(StyledRun(clean_source(text), bold and self.styled, italic and self.styled, pos))

        for c in r:
            name = ln(c)
            if name == "t":
                add(c.text or "")
            elif name in ("tab", "ptab", "cr"):
                add(" ")
            elif name == "noBreakHyphen":
                add("-")
            elif name == "br":
                add(" ")
                if attr(c, "type") == "page" and not self.r.rendered_breaks and not self.in_note:
                    self._break()
            elif name == "lastRenderedPageBreak" and not self.in_note:
                self._break()
            elif name in ("footnoteReference", "endnoteReference") and not self.in_note:
                kind = name.replace("Reference", "s")
                note = self.r.notes.get((kind, attr(c, "id")))
                if note is not None:
                    self.r.note_numbers[kind] += 1
                    marker = str(self.r.note_numbers[kind])
                    inner = _Inline(self.r, styled=True, in_note=True)
                    note_id = self.r.flow.note(marker, cell_text(inner.cell(note)), kind == "endnotes")
                    self.raw(note_ref(note_id, marker))
            elif name in ("drawing", "pict", "object", "AlternateContent"):
                self.drawing(c)

    def _break(self) -> None:
        self.r.flow.page += 1
        self.raw(page_break(self.r.flow.page))

    def drawing(self, el: Any) -> None:
        alt = ""
        stack = [el]
        while stack:
            node = stack.pop()
            name = ln(node)
            if name in _SKIP:
                continue
            if name == "docPr":
                alt = clean_source(node.get("descr") or node.get("title") or "")
            elif name == "txbxContent":
                self.boxes.append(node)
                continue
            elif name in ("blip", "imagedata"):
                rel = self.r.rels.get(attr(node, "embed") or attr(node, "id"))
                if rel and not rel[2] and rel[1] in self.r.parts:
                    self.images.append((self.r.parts[rel[1]], posixpath.splitext(rel[1])[1].lstrip(".").lower(), alt))
            stack.extend(reversed(list(node)))

    def flush_extras(self) -> None:
        for data, ext, alt in self.images:
            self.r.flow.image(data, ext, alt)
        for box in self.boxes:
            self.r._blocks(box)
