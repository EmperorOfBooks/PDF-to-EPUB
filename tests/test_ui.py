"""Proof sheet behavior that does not need a browser."""

from __future__ import annotations

import base64
import json
import threading
from urllib.request import Request, urlopen

from fixtures import BODY, FIXTURE_PASSWORD, PdfPage, build_pdf
from pdf_to_epub.ui import HOST, convert_uploads, make_server


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_server_binds_to_localhost_only():
    server = make_server()
    try:
        host, port = server.server_address[:2]
        assert host == HOST == "127.0.0.1"
        assert port > 0
    finally:
        server.server_close()


def test_job_calls_the_pipeline_and_names_previous(tmp_path, monkeypatch):
    data = build_pdf([PdfPage().para(72, 100, BODY)])
    first = convert_uploads([{"name": "mill.pdf", "data": _b64(data), "title": "The Mill"}], tmp_path)
    assert first["ok"] and first["books"][0]["title"] == "The Mill"
    assert first["books"][0]["recall"]
    assert (tmp_path / "out" / "mill.epub").exists()

    from pdf_to_epub import pipeline as pipeline_mod
    original = pipeline_mod.PdfCleaner.clean

    def lossy(self, document):
        cleaned = original(self, document)
        chapter = cleaned.chapters[0]
        from pdf_to_epub.model import ChapterContent, FlowTextUnit
        return cleaned.__class__((ChapterContent(chapter.title, (FlowTextUnit("paragraph", "The", 0, 1, 12, 0),)),))

    monkeypatch.setattr(pipeline_mod.PdfCleaner, "clean", lossy)
    failed = convert_uploads([{"name": "mill.pdf", "data": _b64(data)}], tmp_path)
    assert failed["ok"] is False
    assert failed["books"][0]["previous"] == "mill.epub.previous"
    assert (tmp_path / "out" / "mill.epub.previous").exists()


def test_batch_does_not_reuse_another_files_password():
    plain = build_pdf([PdfPage().para(72, 100, BODY)])
    locked = build_pdf([PdfPage().para(72, 100, BODY)], encrypted=True)
    result = convert_uploads([
        {"name": "open.pdf", "data": _b64(plain), "password": FIXTURE_PASSWORD},
        {"name": "locked.pdf", "data": _b64(locked)},
    ])
    by_name = {book["title"] or book["message"]: book for book in result["books"]}
    assert result["books"][0]["ok"] is True
    assert result["books"][1]["ok"] is False
    assert FIXTURE_PASSWORD not in json.dumps(result)


def test_http_job_round_trip():
    server = make_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        assert host == "127.0.0.1"
        page = urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode()
        assert "Make the EPUB" in page and "AI" not in page
        try:
            urlopen(f"http://127.0.0.1:{port}/../../etc/passwd", timeout=5)
            raise AssertionError("path traversal was served")
        except Exception as error:
            assert "404" in str(error) or "Not Found" in str(error)
        payload = json.dumps({"files": [{"name": "mill.pdf", "data": _b64(build_pdf([PdfPage().para(72, 100, BODY)]))}]}).encode()
        request = Request(f"http://127.0.0.1:{port}/job", data=payload, headers={"Content-Type": "application/json"})
        result = json.loads(urlopen(request, timeout=30).read().decode())
        assert result["books"][0]["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
