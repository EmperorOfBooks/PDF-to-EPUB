"""Command-line interface for pdf-to-epub."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Sequence

from pdf_to_epub.errors import ConversionError, EncryptedPdfError
from pdf_to_epub.pipeline import SUPPORTED_FORMATS, ConversionPipeline

# Higher exit codes are more severe. A batch returns the worst code it saw.
_SEVERITY = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pdf-to-epub", description="Convert PDF, DOCX, ODT, RTF and DOC files into reflowable EPUB 3.")
    parser.add_argument("-i", "--input", help="source file, or a directory to convert in batch")
    parser.add_argument("-o", "--output", help="output .epub path or directory (default: next to the input)")
    parser.add_argument("--report", help="path for the JSON audit report (default: <output>.report.json)")
    parser.add_argument("--summary", action="store_true", help="also write a short text summary next to the report")
    parser.add_argument("--ui", action="store_true", help="open the local proof sheet in a browser")
    meta = parser.add_argument_group("metadata")
    meta.add_argument("--title")
    meta.add_argument("--author")
    meta.add_argument("--language", help="BCP 47 language tag, e.g. en, de, pt-BR")
    meta.add_argument("--isbn", help="ISBN-10 or ISBN-13")
    meta.add_argument("--publisher")
    parser.add_argument("--password", nargs="?", const="", metavar="PASSWORD",
                        help="password for an encrypted PDF; omit the value to be prompted")
    parser.add_argument("--cover", help="image file to use as the cover")
    parser.add_argument("--colophon", "--include-colophon", dest="include_colophon", action="store_true", help="append a colophon page")
    parser.add_argument("--no-colophon", dest="include_colophon", action="store_false", help="omit the colophon (default)")
    parser.add_argument("--ocr-heuristics", action="store_true", help="extra cleanup for OCR-derived text")
    parser.add_argument("--epubcheck", action="store_true", help="validate the result with EPUBCheck (requires Java)")
    return parser.parse_args(argv)


def resolve_output_path(input_path: Path, output_path: Path | None) -> Path:
    if output_path is None:
        return input_path.with_suffix(".epub")
    if output_path.is_dir():
        return output_path / f"{input_path.stem}.epub"
    return output_path if output_path.suffix.lower() == ".epub" else output_path.with_suffix(".epub")


def _worse(current: int, new: int) -> int:
    return new if _SEVERITY.get(new, new) > _SEVERITY.get(current, current) else current


def _password_for(path: Path, given: str | None, prompt: bool) -> str | None:
    if given:
        return given
    if not prompt:
        return given
    if path.suffix.lower() != ".pdf":
        return None
    try:
        with path.open("rb") as stream:
            head = stream.read(1024)
    except OSError:
        return None
    if b"/Encrypt" not in head and b"%PDF" not in head:
        return None
    # The header check is only a hint; the pipeline raises if the file is locked.
    if b"/Encrypt" not in path.read_bytes()[: min(path.stat().st_size, 2_000_000)]:
        return None
    entered = getpass.getpass(f"PDF password for {path.name}: ")
    return entered


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.ui:
        from pdf_to_epub.ui import serve
        return serve()
    if not args.input:
        print("Input file not found: (none)", file=sys.stderr)
        return 1
    source = Path(args.input).expanduser().resolve()
    if not source.exists():
        print(f"Input file not found: {source}", file=sys.stderr)
        return 1
    prompt = args.password == ""
    password = None if prompt else args.password
    output = Path(args.output).expanduser().resolve() if args.output else None

    if source.is_dir():
        shared = [name for name, value in (
            ("--title", args.title), ("--author", args.author), ("--language", args.language),
            ("--isbn", args.isbn), ("--publisher", args.publisher), ("--cover", args.cover),
            ("--report", args.report), ("--password", password),
        ) if value]
        if shared:
            print(f"{', '.join(shared)} apply to a single file, not a directory.", file=sys.stderr)
            return 1
        files = sorted(p for p in source.iterdir() if p.is_file() and p.suffix.lower().lstrip(".") in SUPPORTED_FORMATS)
        if not files:
            print(f"No supported documents in {source}", file=sys.stderr)
            return 1
        target_dir = output or source
        target_dir.mkdir(parents=True, exist_ok=True)
        stems = [p.stem for p in files]
        jobs = [(p, target_dir / (f"{p.stem}-{p.suffix[1:].lower()}.epub" if stems.count(p.stem) > 1 else f"{p.stem}.epub")) for p in files]
    else:
        jobs = [(source, resolve_output_path(source, output))]

    code = 0
    first_failure = ""
    for path, target in jobs:
        file_password = _password_for(path, password, prompt) if source.is_dir() or prompt else password
        try:
            pipeline = ConversionPipeline(
                path, target, title=args.title, include_colophon=args.include_colophon, ocr_heuristics=args.ocr_heuristics,
                report_path=args.report, author=args.author, language=args.language, isbn=args.isbn, publisher=args.publisher,
                password=file_password, cover=args.cover, epubcheck=args.epubcheck, summary=args.summary,
            )
        except ConversionError as error:
            print(error, file=sys.stderr)
            return error.exit_code
        outcome = pipeline.execute()
        if outcome.report:
            for warning in outcome.report["diagnostics"]["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
        if outcome.exit_code:
            message = f"{path.name}: {outcome.message}" if len(jobs) > 1 else outcome.message
            print(message, file=sys.stderr)
            if not first_failure:
                first_failure = message
            code = _worse(code, outcome.exit_code)
        else:
            print(outcome.output_path)
    if first_failure and len(jobs) > 1:
        print(f"First failure: {first_failure}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
