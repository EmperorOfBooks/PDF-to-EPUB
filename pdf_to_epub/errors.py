"""Typed conversion errors. Each carries the process exit code the CLI returns."""

from __future__ import annotations


class ConversionError(RuntimeError):
    exit_code = 1

    def add_detail(self, detail: str) -> None:
        self.args = (f"{self} {detail}",)


class UnsupportedFormatError(ConversionError, ValueError):
    pass


class PdfError(ConversionError):
    pass


class EncryptedPdfError(PdfError):
    exit_code = 5


class ScannedPdfError(PdfError):
    exit_code = 2


class OfficeExtractionError(ConversionError):
    exit_code = 2


class MissingToolError(OfficeExtractionError):
    pass


class ArchiveSecurityError(ConversionError, ValueError):
    exit_code = 4


class UnsafeXmlError(ArchiveSecurityError):
    pass


class RecallGateError(ConversionError):
    exit_code = 3

    def __init__(self, recall: float, threshold: float) -> None:
        self.recall = recall
        self.threshold = threshold
        super().__init__(f"Word recall {recall:.4f} is below the required {threshold:.2f}; no EPUB was written.")


class EpubCheckError(ConversionError):
    exit_code = 6


class EpubCheckUnavailable(EpubCheckError):
    pass


class MetadataError(ConversionError, ValueError):
    pass
