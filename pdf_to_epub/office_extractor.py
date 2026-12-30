"""Office import: native DOCX parsing; ODT, RTF and DOC through local Pandoc or LibreOffice."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from pdf_to_epub.archive_security import read_zip_archive
from pdf_to_epub.docx_reader import DocxReader
from pdf_to_epub.errors import ArchiveSecurityError, MissingToolError, OfficeExtractionError
from pdf_to_epub.html_reader import HtmlReader
from pdf_to_epub.model import CleanedDocument
from pdf_to_epub.safexml import parse_xml
from pdf_to_epub.telemetry import ConversionStats, tokenize_words

TIMEOUT = 120


def _which(*names: str) -> str | None:
    return next((found for n in names if (found := shutil.which(n))), None)


def _soffice() -> str | None:
    return _which("soffice", "soffice.exe", "libreoffice")


def _run(cmd: list[str], tool: str, cwd: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", shell=False, timeout=TIMEOUT, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise OfficeExtractionError(f"{tool} did not finish within {TIMEOUT} seconds.") from None
    except OSError as error:
        raise OfficeExtractionError(f"Could not start {tool}: {error}") from None


class OfficeExtractor:
    """Convert office formats into the shared flow model and record source words."""

    def __init__(self, input_path: str | Path, stats: ConversionStats | None = None, source_format: str | None = None) -> None:
        self.input_path = Path(input_path).expanduser().resolve()
        self.stats = stats
        self.format = source_format or self.input_path.suffix.lower().lstrip(".")

    def extract(self) -> CleanedDocument:
        try:
            if self.format == "docx":
                return self._read(DocxReader(self.input_path))
            if self.format == "doc":
                return self._via_libreoffice()
            if self.format in ("odt", "rtf"):
                if self.format == "odt":
                    parts = read_zip_archive(self.input_path)
                    for name, data in parts.items():
                        if name.endswith(".xml"):
                            parse_xml(data)
                # LibreOffice keeps table headers and footnotes that some Pandoc readers drop.
                if _soffice():
                    return self._via_libreoffice()
                pandoc = _which("pandoc", "pandoc.exe")
                if pandoc:
                    return self._via_pandoc(pandoc)
                raise MissingToolError(f"Converting .{self.format} files requires Pandoc or LibreOffice to be installed and on PATH.")
        except ArchiveSecurityError as error:
            raise OfficeExtractionError(f"Security validation failed on {self.input_path.name}: {error}") from error
        raise OfficeExtractionError(f"Unsupported office format: {self.format or '<none>'}")

    def _note_tool(self, name: str) -> None:
        if self.stats is not None:
            self.stats.warnings.append(f"{name} imported {self.input_path.name}.")

    def _read(self, reader: DocxReader | HtmlReader) -> CleanedDocument:
        if self.stats is not None:
            self.stats.input_tokens = tokenize_words(reader.source_text())
            self.stats.structure_source = "styles"
        return reader.read()

    def _via_libreoffice(self) -> CleanedDocument:
        soffice = _soffice()
        if not soffice:
            raise MissingToolError(f"Converting .{self.format} files requires LibreOffice (the 'soffice' executable) to be installed and on PATH.")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / f"{uuid.uuid4().hex}.{self.format}"
            shutil.copyfile(self.input_path, source)
            profile = (Path(tmp) / f"profile-{uuid.uuid4().hex}").as_uri()
            result = _run([soffice, f"-env:UserInstallation={profile}", "--headless", "--norestore",
                           "--convert-to", "docx", "--outdir", tmp, str(source)], "LibreOffice", tmp)
            converted = source.with_suffix(".docx")
            if result.returncode != 0 or not converted.exists():
                raise OfficeExtractionError(f"LibreOffice failed to convert {self.input_path.name} to DOCX: {result.stderr.strip()}")
            self._note_tool("LibreOffice")
            return self._read(DocxReader(converted))

    def _via_pandoc(self, pandoc: str) -> CleanedDocument:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / f"{uuid.uuid4().hex}.{self.format}"
            shutil.copyfile(self.input_path, source)
            output = Path(tmp) / f"{uuid.uuid4().hex}.html"
            media = Path(tmp) / "media"
            result = _run([pandoc, "--from", self.format, "--to", "html5", "--standalone", "--wrap=none",
                           "--extract-media=media", "--output", output.name, source.name], "Pandoc", tmp)
            if result.returncode != 0 or not output.exists():
                raise OfficeExtractionError(f"Pandoc failed to convert {self.input_path.name}: {result.stderr.strip()}")
            self._note_tool("Pandoc")
            return self._read(HtmlReader(output.read_bytes(), media))

    def _extract_from_html5(self, html_payload: str, media_dir: Path) -> CleanedDocument:
        return self._read(HtmlReader(html_payload, media_dir))
