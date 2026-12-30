"""Hardened XML and HTML parsing for untrusted documents."""

from __future__ import annotations

from typing import Any

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]
from lxml import html as lxml_html

from pdf_to_epub.errors import UnsafeXmlError



def _xml_parser() -> Any:
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False,
                           huge_tree=False, remove_comments=True, remove_pis=True)


def parse_xml(data: bytes) -> Any:
    """Parse XML, refusing any DOCTYPE (OOXML and ODF never need one)."""
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise UnsafeXmlError("XML with a DOCTYPE or entity declaration is not allowed")
    try:
        root = etree.fromstring(data, _xml_parser())
    except (etree.XMLSyntaxError, ValueError) as error:
        raise UnsafeXmlError(f"Malformed XML: {error}") from None
    info = root.getroottree().docinfo
    if info.doctype or info.internalDTD is not None or info.externalDTD is not None:
        raise UnsafeXmlError("XML with a DOCTYPE or entity declaration is not allowed")
    return root


def parse_html(payload: str | bytes) -> Any:
    """Parse HTML into a document root without network access."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    parser = lxml_html.HTMLParser(no_network=True, huge_tree=False, remove_comments=True, remove_pis=True, encoding="utf-8")
    try:
        return lxml_html.document_fromstring(payload or b"<html><body></body></html>", parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as error:
        raise UnsafeXmlError(f"Malformed HTML: {error}") from None
