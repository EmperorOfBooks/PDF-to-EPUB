"""Local OCR adapters (RapidOCR or Tesseract). Page images never leave the machine."""

from __future__ import annotations

import importlib
import shutil
import subprocess
import tempfile
import uuid
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from PIL import Image

UNAVAILABLE_MESSAGE = (
    "No local OCR engine found (install Tesseract or rapidocr-onnxruntime); "
    "continuing with the digital text layer only."
)
_TESSERACT_LANGS = {"en": "eng", "de": "deu", "fr": "fra", "es": "spa", "it": "ita", "pt": "por", "nl": "nld",
                    "ru": "rus", "ar": "ara", "he": "heb", "zh": "chi_sim", "ja": "jpn"}


class OcrEngineUnavailable(RuntimeError):
    pass


def _tesseract() -> str | None:
    return shutil.which("tesseract") or shutil.which("tesseract.exe")


def run_tesseract_subprocess(image: Image.Image, timeout: int = 60, lang: str | None = None) -> str:
    binary = _tesseract()
    if not binary:
        raise OcrEngineUnavailable("Tesseract executable not found on PATH.")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / f"{uuid.uuid4().hex}.png"
        image.save(source, format="PNG")
        base = Path(tmp) / uuid.uuid4().hex
        cmd = [binary, str(source), str(base)] + (["-l", lang] if lang else [])
        result = subprocess.run(cmd, shell=False, capture_output=True, text=True, errors="replace", timeout=timeout)
        output = base.with_suffix(".txt")
        if result.returncode != 0:
            raise RuntimeError(f"Tesseract exited with status {result.returncode}")
        return output.read_text(encoding="utf-8", errors="replace").strip() if output.exists() else result.stdout.strip()


class OcrEngine:
    def __init__(self, language: str | None = None) -> None:
        self._engine: tuple[str, Any] | None = None
        self._lang: str | None = None
        # rapidocr_onnxruntime ships its models inside the wheel, so it needs no download.
        if find_spec("rapidocr_onnxruntime") is not None:
            try:
                self._engine = ("rapidocr", importlib.import_module("rapidocr_onnxruntime").RapidOCR())
                return
            except Exception:
                self._engine = None
        binary = _tesseract()
        if binary:
            self._engine = ("tesseract", None)
            wanted = _TESSERACT_LANGS.get((language or "").split("-")[0].lower())
            if wanted and wanted != "eng":
                try:
                    listed = subprocess.run([binary, "--list-langs"], shell=False, capture_output=True, text=True, timeout=15)
                    if wanted in listed.stdout.split():
                        self._lang = wanted
                except (OSError, subprocess.SubprocessError):
                    pass

    @property
    def name(self) -> str | None:
        return self._engine[0] if self._engine else None

    def recognize(self, image: Image.Image) -> str:
        if self._engine is None:
            raise OcrEngineUnavailable(UNAVAILABLE_MESSAGE)
        name, engine = self._engine
        if name == "tesseract":
            return run_tesseract_subprocess(image, 60, self._lang)
        numpy = importlib.import_module("numpy")
        results, _ = engine(numpy.asarray(image.convert("RGB")))
        return "\n".join(str(r[1]) for r in results or [])
