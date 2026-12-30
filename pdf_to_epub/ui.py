"""Local proof sheet: a thin face on ConversionPipeline, bound to this machine only."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree

from pdf_to_epub.pipeline import ConversionPipeline


def _epubcheck_ready() -> bool:
    import shutil as _shutil
    from pdf_to_epub import epubcheck
    return bool(epubcheck.find_epubcheck() and _shutil.which("java"))

HOST = "127.0.0.1"
PROOF = Path(__file__).resolve().parent / "proof"
_XHTML = "{http://www.w3.org/1999/xhtml}"

_state: dict[str, Any] = {"folder": None, "stages": {}}


def _safe_name(name: str) -> str:
    cleaned = os.path.basename(str(name).replace("\x00", "").replace("\\", "/"))
    if cleaned in {"", ".", ".."}:
        return "upload"
    return cleaned


def _inside(base: Path, name: str) -> Path:
    """Join one basename and refuse a path that resolves outside ``base``."""
    root = os.path.realpath(base)
    candidate = os.path.realpath(os.path.join(root, _safe_name(name)))
    if not candidate.startswith(root + os.sep):
        raise ValueError("Upload path left the temporary directory.")
    return Path(candidate)


def convert_uploads(files: list[dict[str, Any]], work: Path | None = None) -> dict[str, Any]:
    """Write each upload to a temp directory, convert it, then delete the uploads."""
    own = work is None
    root = Path(tempfile.mkdtemp(prefix="pdf-to-epub-proof-")) if own else Path(work)
    incoming = root / "in"
    outgoing = root / "out"
    incoming.mkdir(parents=True, exist_ok=True)
    outgoing.mkdir(parents=True, exist_ok=True)
    books = []
    try:
        stems = [Path(_safe_name(item.get("name") or "book")).stem for item in files]
        for item in files:
            name = _safe_name(str(item.get("name") or "book"))
            source = _inside(incoming, name)
            source.write_bytes(base64.b64decode(item.get("data") or ""))
            suffix = source.suffix.lower().lstrip(".")
            target_name = f"{source.stem}-{suffix}.epub" if stems.count(source.stem) > 1 else f"{source.stem}.epub"
            target = _inside(outgoing, target_name)
            cover_path = None
            cover = item.get("cover")
            if isinstance(cover, dict) and cover.get("data"):
                cover_path = _inside(incoming, f"{source.stem}-cover-{_safe_name(str(cover.get('name') or 'cover'))}")
                cover_path.write_bytes(base64.b64decode(cover["data"]))
            password = item.get("password")
            if password is None:
                password = None
            pipeline = ConversionPipeline(
                source, target,
                title=item.get("title") or None,
                author=item.get("author") or None,
                language=item.get("language") or None,
                isbn=item.get("isbn") or None,
                publisher=item.get("publisher") or None,
                password=password,
                cover=cover_path,
                epubcheck=_epubcheck_ready(),
            )
            outcome = pipeline.execute()
            books.append(_book_result(pipeline, outcome, target))
            _state["stages"] = dict(pipeline.stats.stage_durations)
    finally:
        shutil.rmtree(incoming, ignore_errors=True)
    _state["folder"] = str(outgoing)
    return {"ok": all(book["ok"] for book in books) if books else False, "books": books, "folder": str(outgoing),
            "stages": _display_stages(books)}


def _display_stages(books: list[dict[str, Any]]) -> dict[str, float]:
    stages: dict[str, float] = {}
    for book in books:
        for name, value in (book.get("stages") or {}).items():
            stages[name] = value
    return stages


def _book_result(pipeline: ConversionPipeline, outcome: Any, target: Path) -> dict[str, Any]:
    report = outcome.report or pipeline.report or {}
    words = report.get("words") or {}
    meta = report.get("metadata") or {}
    previous = (report.get("output") or {}).get("previous_moved_to")
    check = report.get("epubcheck") or {}
    if check.get("status") == "passed":
        epubcheck = "clean"
    elif check.get("status") == "failed":
        epubcheck = "\n".join((check.get("messages") or [])[:8]) or "EPUBCheck failed"
    else:
        epubcheck = ""
    found = words.get("denominator")
    recall = ""
    if found is not None and words.get("recall") is not None:
        kept = round((words.get("recall") or 0) * found)
        recall = f"{kept} / {found}"
        excluded = words.get("excluded_furniture") or 0
        if excluded:
            recall += f", {excluded} words excluded as furniture"
    book = {
        "ok": outcome.exit_code == 0,
        "message": outcome.message,
        "previous": previous,
        "title": (meta.get("title") or {}).get("value") or "",
        "author": (meta.get("author") or {}).get("value") or "",
        "language": (meta.get("language") or {}).get("value") or "",
        "isbn": (meta.get("isbn") or {}).get("value") or "",
        "publisher": (meta.get("publisher") or {}).get("value") or "",
        "recall": recall,
        "epubcheck": epubcheck,
        "warnings": list((report.get("diagnostics") or {}).get("warnings") or []),
        "chapters": _chapters(target) if outcome.exit_code == 0 and target.exists() else [],
        "excerpt": _excerpt(target) if outcome.exit_code == 0 and target.exists() else "",
        "cover": _cover(target) if outcome.exit_code == 0 and target.exists() else "",
        "stages": dict(pipeline.stats.stage_durations),
    }
    return book


def _chapters(epub: Path) -> list[dict[str, str]]:
    chapters = []
    with zipfile.ZipFile(epub) as archive:
        names = sorted(n for n in archive.namelist() if n.startswith("EPUB/text/chapter_") and n.endswith(".xhtml"))
        for name in names:
            root = ElementTree.fromstring(archive.read(name))
            title = root.findtext(f".//{_XHTML}title") or name
            pages = [el.get("id", "").removeprefix("page-") for el in root.iter() if (el.get("id") or "").startswith("page-")]
            span = f"pages {pages[0]}–{pages[-1]}" if pages else ""
            chapters.append({"title": title, "pages": span})
    return chapters


def _excerpt(epub: Path) -> str:
    with zipfile.ZipFile(epub) as archive:
        names = sorted(n for n in archive.namelist() if n.startswith("EPUB/text/chapter_") and n.endswith(".xhtml"))
        if not names:
            return ""
        root = ElementTree.fromstring(archive.read(names[0]))
        bits = []
        for el in root.iter(f"{_XHTML}p"):
            text = "".join(el.itertext()).strip()
            if text:
                bits.append(text)
            if sum(len(b) for b in bits) > 420:
                break
        return " ".join(bits)[:500]


def _cover(epub: Path) -> str:
    with zipfile.ZipFile(epub) as archive:
        for name in ("EPUB/images/cover.jpg", "EPUB/images/cover.jpeg"):
            if name in archive.namelist():
                return base64.b64encode(archive.read(name)).decode("ascii")
    return ""


class ProofHandler(BaseHTTPRequestHandler):
    server_version = "pdf-to-epub"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, (PROOF / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        allowed = {
            "/sheet.css": PROOF / "sheet.css",
            "/sheet.js": PROOF / "sheet.js",
            "/fonts/Fraunces.ttf": PROOF / "fonts" / "Fraunces.ttf",
            "/fonts/Literata.ttf": PROOF / "fonts" / "Literata.ttf",
            "/fonts/CourierPrime-Regular.ttf": PROOF / "fonts" / "CourierPrime-Regular.ttf",
            "/states/empty.html": PROOF / "states" / "empty.html",
            "/states/working.html": PROOF / "states" / "working.html",
            "/states/failed.html": PROOF / "states" / "failed.html",
            "/states/batch.html": PROOF / "states" / "batch.html",
        }
        target = allowed.get(path)
        if target is not None and target.is_file():
            kind = {".css": "text/css", ".js": "text/javascript", ".ttf": "font/ttf", ".html": "text/html"}[target.suffix]
            self._send(200, target.read_bytes(), kind)
            return
        self._send(404, b"Not found", "text/plain")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if path == "/job":
            payload = json.loads(raw.decode("utf-8"))
            result = convert_uploads(list(payload.get("files") or []))
            self._send(200, json.dumps(result).encode("utf-8"), "application/json")
            return
        if path == "/open":
            folder = _state.get("folder")
            if folder:
                opener = shutil.which("xdg-open") or shutil.which("open")
                if opener:
                    subprocess.Popen([opener, folder], shell=False)
            self._send(200, b"{}", "application/json")
            return
        self._send(404, b"Not found", "text/plain")


def make_server() -> ThreadingHTTPServer:
    return ThreadingHTTPServer((HOST, 0), ProofHandler)


def serve(open_browser: bool = True) -> int:
    server = make_server()
    host, port = server.server_address[:2]
    if host != HOST:
        server.server_close()
        raise RuntimeError("The proof sheet binds to this machine only.")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://{HOST}:{port}/"
    print(url)
    if open_browser:
        webbrowser.open(url)
    try:
        thread.join()
    except KeyboardInterrupt:
        server.shutdown()
    return 0
