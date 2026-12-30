"""Zip defense for ingestion and packaging.

The Rust implementation in ``src/archive.rs`` is authoritative. The pure-Python
mirror below is used only when the extension has not been built.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import unicodedata
import zipfile
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from pdf_to_epub.errors import ArchiveSecurityError

try:
    from pdf_to_epub import pdf_to_epub_core as _core  # pyright: ignore[reportMissingModuleSource]
except ImportError:  # pragma: no cover - exercised through monkeypatching
    _core = None  # type: ignore[assignment]

MAX_TOTAL_UNCOMPRESSED = 250 * 1024 * 1024
MAX_ENTRY_UNCOMPRESSED = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100.0
MAX_ENTRIES = 10_000
RATIO_FLOOR = 16 * 1024
CHUNK_SIZE = 64 * 1024


def _limits() -> tuple[int, int, float, int]:
    return (MAX_TOTAL_UNCOMPRESSED, MAX_ENTRY_UNCOMPRESSED, float(MAX_COMPRESSION_RATIO), MAX_ENTRIES)


def _native(call: Callable, *args):
    try:
        return call(*args)
    except ValueError as error:
        raise ArchiveSecurityError(str(error)) from None


def _canonical(name: str) -> str:
    return "/".join(part for part in name.replace("\\", "/").split("/") if part not in ("", "."))


def _py_check_path(name: str) -> None:
    if not name:
        raise ArchiveSecurityError("Empty archive entry path")
    if any(unicodedata.category(ch) == "Cc" for ch in name):
        raise ArchiveSecurityError(f"Control character in archive entry path: {name!r}")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        raise ArchiveSecurityError(f"Absolute path not allowed in archive: {name}")
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if ":" in part:
            raise ArchiveSecurityError(f"Drive or stream specifier not allowed in archive: {name}")
        if not part.rstrip(". "):
            raise ArchiveSecurityError(f"Directory traversal attempt with '..' in: {name}")
    if not _canonical(name):
        raise ArchiveSecurityError(f"Archive entry path has no name: {name}")


def validate_archive_entry_path(entry_name: str, dest_dir: str | Path | None = None) -> str:
    """Reject traversal, absolute, drive-qualified and control-character paths."""
    if _core is not None:
        _native(_core.check_entry_path, entry_name)
    else:
        _py_check_path(entry_name)
    if dest_dir is None:
        return entry_name
    return os.path.join(os.path.abspath(str(dest_dir)), *_canonical(entry_name).split("/"))


def _check_size(name: str, size: int, compressed: int) -> None:
    if size > MAX_ENTRY_UNCOMPRESSED:
        raise ArchiveSecurityError(f"Entry '{name}' uncompressed size {size} exceeds {MAX_ENTRY_UNCOMPRESSED} bytes")
    if size > RATIO_FLOOR and size / max(compressed, 1) > MAX_COMPRESSION_RATIO:
        raise ArchiveSecurityError(f"Entry '{name}' compression ratio {size / max(compressed, 1):.1f} exceeds {MAX_COMPRESSION_RATIO}")


def _py_walk(source: str | Path | BinaryIO) -> Iterator[tuple[zipfile.ZipInfo, bytes]]:
    try:
        stream = open(source, "rb") if isinstance(source, (str, Path)) else source
    except OSError:
        raise ArchiveSecurityError(f"Archive not found: {Path(str(source)).name}") from None
    try:
        if stream.read(4) not in (b"PK\x03\x04", b"PK\x05\x06"):
            raise ArchiveSecurityError("Not a zip archive")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ArchiveSecurityError(f"Archive has {len(infos)} entries, more than the limit of {MAX_ENTRIES}")
            seen: set[str] = set()
            total = 0
            end = 0
            for info in sorted(infos, key=lambda i: i.header_offset):
                if info.header_offset < end:
                    raise ArchiveSecurityError("Archive contains overlapping entries")
                end = info.header_offset + 30 + info.compress_size
            for info in infos:
                name = info.orig_filename
                _py_check_path(name)
                if _canonical(name) in seen:
                    raise ArchiveSecurityError(f"Archive contains duplicate entry path: {name}")
                seen.add(_canonical(name))
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ArchiveSecurityError(f"Symbolic link not allowed in archive: {name}")
                if info.flag_bits & 1:
                    raise ArchiveSecurityError(f"Encrypted zip entry not supported: {name}")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ArchiveSecurityError(f"Unsupported compression method in entry: {name}")
                _check_size(name, info.file_size, info.compress_size)
                total += info.file_size
                if total > MAX_TOTAL_UNCOMPRESSED:
                    raise ArchiveSecurityError(f"Archive total uncompressed size exceeds {MAX_TOTAL_UNCOMPRESSED} bytes")
            for info in infos:
                buffer = io.BytesIO()
                with archive.open(info) as entry:
                    while chunk := entry.read(CHUNK_SIZE):
                        buffer.write(chunk)
                        _check_size(info.filename, buffer.tell(), info.compress_size)
                yield info, buffer.getvalue()
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as error:
        if isinstance(error, ArchiveSecurityError):
            raise
        raise ArchiveSecurityError(f"Invalid zip archive: {error}") from None
    finally:
        if stream is not source:
            stream.close()


def validate_zip_archive(archive_path: str | Path) -> list[tuple[str, int]]:
    """Validate an archive and return ``(name, size)`` pairs; raise on anything unsafe or unreadable."""
    if _core is not None:
        return _native(_core.validate_zip, str(archive_path), _limits())
    return [(info.filename, len(data)) for info, data in _py_walk(archive_path)]


def read_zip_archive(archive_path: str | Path) -> dict[str, bytes]:
    """Return the validated, decompressed contents so callers never re-parse the zip."""
    if _core is not None:
        return dict(_native(_core.read_zip, str(archive_path), _limits()))
    return {info.filename: data for info, data in _py_walk(archive_path) if not info.is_dir()}


def safe_extract_archive(archive: str | Path | zipfile.ZipFile, dest_dir: str | Path) -> None:
    """Extract all entries or none."""
    path = archive.filename if isinstance(archive, zipfile.ZipFile) else archive
    if not path:
        raise ArchiveSecurityError("Archive must be a file on disk")
    if _core is not None:
        _native(_core.extract_zip, str(path), str(dest_dir), _limits())
        return
    dest = Path(dest_dir)
    created = not dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=dest))
    try:
        files = []
        for info, data in _py_walk(path):
            relative = _canonical(info.filename)
            target = staging / relative
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            files.append(relative)
        for relative in files:
            current = dest
            for part in relative.split("/"):
                current = current / part
                if current.is_symlink():
                    raise ArchiveSecurityError("Refusing to extract through a symbolic link")
        for relative in files:
            (dest / relative).parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging / relative, dest / relative)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if created and not any(dest.iterdir()):
            dest.rmdir()


def build_epub_archive(
    manifest: list[tuple[str, bytes]],
    output_path: str | Path,
    date_time: tuple[int, int, int, int, int, int] | None = None,
) -> None:
    """Write an OCF container atomically, enforcing the same checks used for ingestion."""
    if _core is not None:
        _native(_core.build_epub_archive, manifest, str(output_path), date_time)
        return
    seen: set[str] = set()
    for name, _ in manifest:
        _py_check_path(name)
        if _canonical(name) in seen:
            raise ArchiveSecurityError(f"Duplicate archive entry: {name}")
        seen.add(_canonical(name))
    stamp = date_time or (1980, 1, 1, 0, 0, 0)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mimetype", stamp), dict(manifest).get("mimetype", b"application/epub+zip"))
        for name, data in manifest:
            if name == "mimetype":
                continue
            info = zipfile.ZipInfo(name, stamp)
            stored = name.endswith((".png", ".jpg", ".jpeg", ".gif")) or (
                len(data) > RATIO_FLOOR and len(data) / max(len(zlib.compress(data)) * 0.9, 1) > MAX_COMPRESSION_RATIO
            )
            info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    buffer.seek(0)
    for _ in _py_walk(buffer):
        pass
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(prefix=".epub-", dir=out.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(buffer.getvalue())
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
