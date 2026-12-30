"""Archive defense, hostile XML, encrypted PDFs and telemetry redaction."""

from __future__ import annotations

import zipfile

import pytest

from fixtures import BODY, FIXTURE_PASSWORD, PdfPage, build_pdf, make_docx
from pdf_to_epub import ArchiveSecurityError, ConversionPipeline, EncryptedPdfError, OfficeExtractionError
from pdf_to_epub import archive_security as sec
from pdf_to_epub.errors import UnsafeXmlError
from pdf_to_epub.safexml import parse_xml
from pdf_to_epub.telemetry import sanitize_telemetry_payload


@pytest.fixture(params=["rust", "python"], autouse=True)
def backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(sec, "_core", None)
    elif sec._core is None:
        pytest.skip("Rust extension not built")
    return request.param


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def assert_rejected(path, tmp_path):
    for check in (sec.validate_zip_archive, sec.read_zip_archive, lambda p: sec.safe_extract_archive(p, tmp_path / "out")):
        with pytest.raises(ArchiveSecurityError):
            check(path)


def test_valid_archive_round_trips(tmp_path):
    path = make_zip(tmp_path / "ok.zip", [("a/b.txt", b"hello")])
    assert sec.read_zip_archive(path) == {"a/b.txt": b"hello"}
    sec.safe_extract_archive(path, tmp_path / "out")
    assert (tmp_path / "out/a/b.txt").read_bytes() == b"hello"


def test_missing_path_is_rejected(tmp_path):
    assert_rejected(tmp_path / "missing.zip", tmp_path)


@pytest.mark.parametrize("payload", [b"", b"just some text", b"PK\x03\x04 truncated"])
def test_non_zip_is_rejected(tmp_path, payload):
    path = tmp_path / "fake.zip"
    path.write_bytes(payload)
    assert_rejected(path, tmp_path)


@pytest.mark.parametrize("name", ["../evil", "a/../../evil", "/etc/evil", "..\\evil", "C:/evil"])
def test_traversal_is_rejected(tmp_path, name):
    assert_rejected(make_zip(tmp_path / "t.zip", [(name, b"x")]), tmp_path)
    with pytest.raises(ArchiveSecurityError):
        sec.build_epub_archive([(name, b"x")], tmp_path / "t.epub")
    assert not (tmp_path / "t.epub").exists()


def test_over_ratio_entry_is_rejected(tmp_path):
    assert_rejected(make_zip(tmp_path / "r.zip", [("zeros", bytes(2_000_000))]), tmp_path)


def test_entry_count_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(sec, "MAX_ENTRIES", 3)
    assert_rejected(make_zip(tmp_path / "n.zip", [(f"f{i}", b"x") for i in range(4)]), tmp_path)


@pytest.mark.parametrize("limit", ["MAX_TOTAL_UNCOMPRESSED", "MAX_ENTRY_UNCOMPRESSED"])
def test_quota_failure_leaves_no_partial_output(tmp_path, monkeypatch, limit):
    path = make_zip(tmp_path / "q.zip", [("first", b"a" * 600), ("second", b"b" * 1500)])
    monkeypatch.setattr(sec, limit, 1000)
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(ArchiveSecurityError):
        sec.safe_extract_archive(path, dest)
    assert list(dest.iterdir()) == []


def test_packaging_and_docx_ingestion_use_the_same_core(tmp_path, monkeypatch, backend):
    if backend != "rust":
        pytest.skip("checks dispatch into Rust")
    calls = []
    core = sec._core

    class Spy:
        def __getattr__(self, name):
            calls.append(name)
            return getattr(core, name)

    monkeypatch.setattr(sec, "_core", Spy())
    ConversionPipeline(make_docx(tmp_path / "a.docx")).run()
    assert "read_zip" in calls and "build_epub_archive" in calls


XXE = '<?xml version="1.0" encoding="{enc}"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'


@pytest.mark.parametrize("enc", ["utf-8", "utf-16"])
def test_xml_entities_are_refused(enc):
    with pytest.raises(UnsafeXmlError):
        parse_xml(XXE.format(enc=enc).encode(enc))


def test_hostile_ooxml_is_refused(tmp_path):
    path = make_zip(tmp_path / "x.docx", [("word/document.xml", XXE.format(enc="utf-8").encode())])
    with pytest.raises(OfficeExtractionError):
        ConversionPipeline(path).run()


def test_encrypted_pdf(tmp_path, caplog):
    source = tmp_path / "locked.pdf"
    source.write_bytes(build_pdf([PdfPage().para(72, 100, BODY)], encrypted=True))
    with pytest.raises(EncryptedPdfError, match="password"):
        ConversionPipeline(source).run()
    with pytest.raises(EncryptedPdfError) as caught:
        ConversionPipeline(source, password="wrong-guess").run()
    assert "wrong-guess" not in str(caught.value)
    pipeline = ConversionPipeline(source, password=FIXTURE_PASSWORD)
    assert pipeline.run().exists()
    assert FIXTURE_PASSWORD not in repr(pipeline) + pipeline.report_path.read_text() + caplog.text


def test_redaction_respects_boundaries(monkeypatch):
    monkeypatch.setenv("USER", "ann")
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setenv("HOME", "/home/ann")
    cleaned = sanitize_telemetry_payload({"m": ["/home/ann/annual.pdf by ann", "C:\\Users\\bob\\x", "/home/annie/y"]})["m"]
    assert cleaned[0] == "<home>/annual.pdf by <user>"
    assert "bob" not in cleaned[1] and "annie" not in cleaned[2]


def test_xml_safe_drops_only_invalid_characters():
    from pdf_to_epub.inline import xml_safe

    valid = "a\t\n\r \ud7ff\ue000\ufffd\U0001f600\U0010ffff"
    assert xml_safe("\x00\x0b\x1f\ud800\udfff\ufffe\uffff" + valid) == valid
