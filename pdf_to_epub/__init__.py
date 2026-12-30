"""Convert PDF and office documents into accessible, reflowable EPUB 3."""

from pdf_to_epub.errors import (
    ArchiveSecurityError,
    ConversionError,
    EncryptedPdfError,
    EpubCheckError,
    MetadataError,
    MissingToolError,
    OfficeExtractionError,
    PdfError,
    RecallGateError,
    ScannedPdfError,
    UnsupportedFormatError,
)
from pdf_to_epub.pipeline import ConversionOutcome, ConversionPipeline, convert

__version__ = "0.2.0"
__all__ = [
    "ArchiveSecurityError", "ConversionError", "ConversionOutcome", "ConversionPipeline", "EncryptedPdfError",
    "EpubCheckError", "MetadataError", "MissingToolError", "OfficeExtractionError", "PdfError", "RecallGateError",
    "ScannedPdfError", "UnsupportedFormatError", "convert",
]
