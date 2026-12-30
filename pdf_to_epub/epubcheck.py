"""Pinned EPUBCheck download and local execution."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from pdf_to_epub.archive_security import safe_extract_archive
from pdf_to_epub.errors import EpubCheckError, EpubCheckUnavailable

EPUBCHECK_VERSION = "5.4.0"
EPUBCHECK_URL = f"https://github.com/w3c/epubcheck/releases/download/v{EPUBCHECK_VERSION}/epubcheck-{EPUBCHECK_VERSION}.zip"
EPUBCHECK_SHA256 = "33350c61038e71dfb3d45a76aed04bf5481e6d5500cb780f6e98db8bbd15a28c"


def default_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pdf-to-epub" / "epubcheck"


def _jar_in(root: Path) -> Path:
    return root / f"epubcheck-{EPUBCHECK_VERSION}" / "epubcheck.jar"


def ensure_epubcheck(destination: str | Path | None = None) -> Path:
    """Fetch the pinned release once and verify its SHA-256 before extracting."""
    root = Path(destination or default_dir()).resolve()
    jar = _jar_in(root)
    if jar.is_file():
        return jar
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        archive = Path(tmp) / "epubcheck.zip"
        try:
            with urllib.request.urlopen(EPUBCHECK_URL, timeout=60) as response, archive.open("wb") as out:
                shutil.copyfileobj(response, out)
        except OSError as error:
            raise EpubCheckUnavailable(f"Could not download EPUBCheck {EPUBCHECK_VERSION}: {error}") from None
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if digest != EPUBCHECK_SHA256:
            raise EpubCheckError(f"EPUBCheck download checksum mismatch (got {digest}); refusing to use it.")
        safe_extract_archive(archive, root)
    if not jar.is_file():
        raise EpubCheckUnavailable("The EPUBCheck release contained no epubcheck.jar")
    return jar


def find_epubcheck() -> Path | None:
    configured = os.environ.get("EPUBCHECK_JAR")
    if configured:
        return Path(configured) if Path(configured).is_file() else None
    for root in (Path("epubcheck"), default_dir()):
        if _jar_in(root).is_file():
            return _jar_in(root)
    return None


def run_epubcheck(jar_path: str | Path, epub_path: str | Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    java = shutil.which("java") or "java"
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / f"{uuid.uuid4().hex}.epub"
        shutil.copyfile(epub_path, copy)
        return subprocess.run([java, "-jar", str(Path(jar_path).resolve()), str(copy)],
                              shell=False, capture_output=True, text=True, errors="replace", timeout=timeout)


def require_epubcheck() -> Path:
    if not shutil.which("java"):
        raise EpubCheckUnavailable("EPUBCheck needs Java, but 'java' was not found on PATH. Install a Java runtime.")
    return find_epubcheck() or ensure_epubcheck()


def check_epub(epub_path: str | Path, jar: str | Path | None = None) -> dict[str, Any]:
    jar = Path(jar) if jar else require_epubcheck()
    try:
        result = run_epubcheck(jar, epub_path)
    except subprocess.TimeoutExpired:
        raise EpubCheckError("EPUBCheck timed out.") from None
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    messages = [line.strip() for line in output.splitlines() if re.match(r"\s*(FATAL|ERROR|WARNING)", line)]
    return {"status": "passed" if result.returncode == 0 else "failed", "version": EPUBCHECK_VERSION, "messages": messages[:50]}


if __name__ == "__main__":
    print(ensure_epubcheck(sys.argv[1] if len(sys.argv) > 1 else None))
