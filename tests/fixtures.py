"""Deterministic fixture books generated in pure Python (no external PDF tooling)."""

from __future__ import annotations

import hashlib
import io
import struct
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw

PAGE_W, PAGE_H = 612, 792


@dataclass
class PdfPage:
    ops: list[str] = field(default_factory=list)
    images: list[bytes] = field(default_factory=list)
    links: list[tuple[tuple[float, float, float, float], str | int]] = field(default_factory=list)

    def text(self, x: float, top: float, value: str, size: float = 12, bold: bool = False) -> "PdfPage":
        escaped = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        font = "F2" if bold else "F1"
        self.ops.append(f"BT /{font} {size} Tf {x} {PAGE_H - top - size} Td ({escaped}) Tj ET")
        return self

    def para(self, x: float, top: float, lines: list[str], size: float = 12) -> "PdfPage":
        for index, line in enumerate(lines):
            self.text(x, top + index * size * 1.3, line, size)
        return self

    def image(self, x: float, top: float, w: float, h: float, color: str = "navy", px: tuple[int, int] = (120, 160)) -> "PdfPage":
        self.images.append(jpeg_bytes(color, px))
        self.ops.append(f"q {w} 0 0 {h} {x} {PAGE_H - top - h} cm /Im{len(self.images) - 1} Do Q")
        return self


def jpeg_bytes(color: str = "navy", px: tuple[int, int] = (120, 160)) -> bytes:
    image = Image.new("RGB", px, color)
    ImageDraw.Draw(image).rectangle((px[0] // 4, px[1] // 4, px[0] // 2, px[1] // 2), fill="gold")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def png_bytes(color: str = "red", px: tuple[int, int] = (40, 30), fmt: str = "PNG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", px, color).save(buffer, format=fmt)
    return buffer.getvalue()


_PAD = bytes.fromhex("28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A")
# Precomputed PDF 1.4 standard-handler values for the fixed test password and file id below.
FIXTURE_PASSWORD = "s3cret-pass"
_OWNER_ENTRY = bytes.fromhex("d157f6107575b9a78a1cfb69122fd09230266228a8dd7a08022b46d1e9b4972f")
_FILE_KEY = bytes.fromhex("0adbae8640")


def _rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def build_pdf(
    pages: list[PdfPage],
    *,
    outline: list[tuple[str, int]] | None = None,
    title: str | None = None,
    author: str | None = None,
    lang: str | None = None,
    encrypted: bool = False,
) -> bytes:
    objects: list[bytes] = []

    def reserve() -> int:
        objects.append(b"")
        return len(objects)

    def put(num: int, body: bytes | str) -> None:
        objects[num - 1] = body.encode("latin-1") if isinstance(body, str) else body

    def add(body: bytes | str) -> int:
        num = reserve()
        put(num, body)
        return num

    file_id = b"0123456789abcdef"
    key = b""
    encrypt_dict = ""
    if encrypted:
        key = _FILE_KEY
        user = _rc4(key, _PAD)
        encrypt_dict = f"<< /Filter /Standard /V 1 /R 2 /O <{_OWNER_ENTRY.hex()}> /U <{user.hex()}> /P -4 >>"

    def stream(num: int, extra: str, data: bytes) -> None:
        if key:
            obj_key = hashlib.md5(key + struct.pack("<I", num)[:3] + b"\0\0").digest()[:10]
            data = _rc4(obj_key, data)
        put(num, f"<< {extra} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream")

    catalog, tree = reserve(), reserve()
    f1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    f2 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    page_ids = [reserve() for _ in pages]

    for page, page_id in zip(pages, page_ids):
        content = reserve()
        stream(content, "", "\n".join(page.ops).encode("latin-1"))
        xobjects = []
        for index, data in enumerate(page.images):
            w, h = Image.open(io.BytesIO(data)).size
            num = reserve()
            stream(num, f"/Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode", data)
            xobjects.append(f"/Im{index} {num} 0 R")
        annots = []
        for (x0, top, x1, bottom), target in page.links:
            rect = f"[{x0} {PAGE_H - bottom} {x1} {PAGE_H - top}]"
            if isinstance(target, int):
                action = f"/Dest [{page_ids[target - 1]} 0 R /XYZ 0 {PAGE_H} 0]"
            else:
                action = f"/A << /S /URI /URI ({target}) >>"
            annots.append(f"{add(f'<< /Type /Annot /Subtype /Link /Rect {rect} /Border [0 0 0] {action} >>')} 0 R")
        put(
            page_id,
            f"<< /Type /Page /Parent {tree} 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] /Contents {content} 0 R "
            f"/Resources << /Font << /F1 {f1} 0 R /F2 {f2} 0 R >> /XObject << {' '.join(xobjects)} >> >> "
            f"/Annots [{' '.join(annots)}] >>",
        )
    put(tree, f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in page_ids)}] /Count {len(pages)} >>")

    extra = f" /Lang ({lang})" if lang else ""
    if outline:
        root = reserve()
        ids = [reserve() for _ in outline]
        for index, ((label, target), num) in enumerate(zip(outline, ids)):
            links = (f" /Prev {ids[index - 1]} 0 R" if index else "") + (f" /Next {ids[index + 1]} 0 R" if index + 1 < len(ids) else "")
            put(num, f"<< /Title ({label}) /Parent {root} 0 R{links} /Dest [{page_ids[target - 1]} 0 R /XYZ 0 {PAGE_H} 0] >>")
        put(root, f"<< /Type /Outlines /First {ids[0]} 0 R /Last {ids[-1]} 0 R /Count {len(ids)} >>")
        extra += f" /Outlines {root} 0 R"
    put(catalog, f"<< /Type /Catalog /Pages {tree} 0 R{extra} >>")

    trailer = f"/Root {catalog} 0 R"
    if title or author:
        info = (f"/Title ({title}) " if title else "") + (f"/Author ({author})" if author else "")
        trailer += f" /Info {add(f'<< {info} >>')} 0 R"
    if key:
        trailer += f" /Encrypt {add(encrypt_dict)} 0 R /ID [<{file_id.hex()}> <{file_id.hex()}>]"

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} {trailer} >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


BODY = [
    "The river ran quietly past the old mill where the villagers gathered",
    "each evening to trade stories about the harvest and the coming winter.",
    "Nobody remembered when the custom began, but everyone kept it faithfully.",
]


def book_pdf(with_cover: bool = False, **kwargs) -> bytes:
    pages: list[PdfPage] = []
    offset = 0
    if with_cover:
        pages.append(PdfPage().image(0, 0, PAGE_W, PAGE_H, "darkred").text(150, 300, "Cover Art Words", 24))
        offset = 1
    first = PdfPage().text(72, 90, "Chapter 1", 24, True).text(72, 130, "The Mill", 20)
    first.para(72, 180, BODY).text(72, 250, "Evening Stories", 16, True).para(72, 280, BODY)
    first.text(72, 350, "Winter", 14, True).para(72, 380, BODY).text(300, 750, "1")
    second = PdfPage().text(72, 90, "Chapter 2", 24, True).para(72, 140, BODY)
    second.image(72, 220, 240, 160, "darkgreen").text(72, 388, "Figure 1: The old mill at dusk", 10)
    second.para(72, 430, BODY).text(300, 750, "2")
    pages += [first, second]
    if "outline" in kwargs and kwargs["outline"] is True:
        kwargs["outline"] = [("Chapter 1", 1 + offset), ("Chapter 2", 2 + offset)]
    return build_pdf(pages, **kwargs)


def make_docx(path: Path, title: str | None = None, author: str | None = None) -> Path:
    from docx import Document

    document = Document()
    document.core_properties.title = title or ""
    document.core_properties.author = author or ""
    document.add_heading("Chapter 1", level=1)
    paragraph = document.add_paragraph("Office body text with ")
    paragraph.add_run("bold").bold = True
    paragraph.add_run(" and ")
    paragraph.add_run("italic").italic = True
    paragraph.add_run(" words.")
    document.add_heading("A subsection", level=2)
    document.add_paragraph("First bullet", style="List Bullet")
    document.add_paragraph("Second bullet", style="List Bullet")
    document.add_heading("Deeper detail", level=3)
    document.add_picture(io.BytesIO(png_bytes()))
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, (("Name", "Value"), ("alpha", "1"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.add_heading("Chapter 2", level=1)
    document.add_paragraph("More body text in the second chapter.")
    document.save(str(path))
    return path
