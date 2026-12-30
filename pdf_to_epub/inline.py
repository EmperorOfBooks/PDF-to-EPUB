"""Inline typography helpers.

Inline styling, links and page breaks travel through the text pipeline as
private-use sentinel characters, so string-based paragraph assembly keeps
working. The builder converts the sentinels into balanced XHTML.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

STRONG_OPEN, STRONG_CLOSE = "\ue001", "\ue002"
EM_OPEN, EM_CLOSE = "\ue003", "\ue004"
SUP_OPEN, SUP_CLOSE = "\ue005", "\ue006"
SUB_OPEN, SUB_CLOSE = "\ue007", "\ue008"
NOTE_OPEN, NOTE_MID, NOTE_CLOSE = "\ue009", "\ue00a", "\ue00b"
LINK_OPEN, LINK_MID, LINK_CLOSE = "\ue00c", "\ue00d", "\ue00e"
PAGE_OPEN, PAGE_CLOSE = "\ue00f", "\ue010"

SENTINEL_RE = re.compile("[\ue001-\ue010]")
NOTE_RE = re.compile(f"{NOTE_OPEN}(\\d+){NOTE_MID}([^{NOTE_CLOSE}]*){NOTE_CLOSE}")
LINK_START_RE = re.compile(f"{LINK_OPEN}([^{LINK_MID}{LINK_CLOSE}]*){LINK_MID}")
PAGE_RE = re.compile(f"{PAGE_OPEN}(\\d+){PAGE_CLOSE}")
SUP_TOKEN_RE = re.compile(f"{SUP_OPEN}([^{SUP_CLOSE}]*){SUP_CLOSE}")
NOTE_MARKER_RE = re.compile(r"^(?:\[\d{1,3}\]|\d{1,3}|[*†‡§¶]{1,3})$")
LEADING_MARKER_RE = re.compile(r"^(\[\d{1,3}\]|\d{1,3}(?!\d)|[*†‡§¶]{1,3})[\.\):]?\s*(?=\S)")
ZERO_WIDTH_SPACE_RE = re.compile("\u200b+")
ZERO_WIDTH_NONBREAK_RE = re.compile("[\u2060\ufeff\ufffe\uffff]")
_XML_INVALID = dict.fromkeys([*(c for c in range(0x20) if c not in (0x09, 0x0A, 0x0D)), *range(0xD800, 0xE000), 0xFFFE, 0xFFFF])

MONO_NAME_HINTS = ("mono", "courier", "consolas", "menlo", "typewriter", "lucida console", "inconsolata", "source code")
BOLD_NAME_HINTS = ("bold", "black", "heavy", "semibold", "demi")
ITALIC_NAME_HINTS = ("italic", "oblique", "slanted")


def xml_safe(text: str) -> str:
    return text.translate(_XML_INVALID)


def clean_source(text: str) -> str:
    """Remove characters from source text that would collide with sentinels or break XML."""
    return SENTINEL_RE.sub("", xml_safe(text))


def strip_markup(text: str) -> str:
    """Return visible text with all inline sentinels removed (note refs keep their label)."""
    if not text or not SENTINEL_RE.search(text):
        return text or ""
    text = NOTE_RE.sub(lambda match: match.group(2), text)
    text = PAGE_RE.sub("", LINK_START_RE.sub("", text))
    return SENTINEL_RE.sub("", text)


def note_ref(note_id: int, label: str) -> str:
    return f"{NOTE_OPEN}{note_id}{NOTE_MID}{clean_source(label)}{NOTE_CLOSE}"


def link(target: str, inner: str) -> str:
    return f"{LINK_OPEN}{clean_source(target)}{LINK_MID}{inner}{LINK_CLOSE}"


def page_break(number: int) -> str:
    return f"{PAGE_OPEN}{number}{PAGE_CLOSE}"


def normalize_invisible_separators(text: str) -> str:
    """Turn extracted zero-width word separators into spaces and remove format marks."""
    text = ZERO_WIDTH_SPACE_RE.sub(" ", text)
    return ZERO_WIDTH_NONBREAK_RE.sub("", text)


def normalize_marker(marker: str) -> str:
    return marker.strip().strip("[]")


def is_bold_span(font: str, flags: int) -> bool:
    lowered = font.lower()
    return any(hint in lowered for hint in BOLD_NAME_HINTS) or bool(flags & 16)


def is_italic_span(font: str, flags: int) -> bool:
    lowered = font.lower()
    return any(hint in lowered for hint in ITALIC_NAME_HINTS) or bool(flags & 2)


def is_mono_font(font: str, flags: int) -> bool:
    lowered = font.lower()
    return any(hint in lowered for hint in MONO_NAME_HINTS) or bool(flags & 8)


@dataclass(frozen=True)
class StyledRun:
    text: str
    bold: bool = False
    italic: bool = False
    position: str = "base"  # "base", "sup" or "sub"
    href: str = ""


def span_position(size: float, origin_y: float | None, base_size: float, base_y: float | None, flags: int) -> str:
    """Classify a span as base text, superscript, or subscript from baseline offset."""
    if base_size <= 0:
        return "base"
    smaller = size < base_size * 0.88
    if origin_y is not None and base_y is not None:
        shift = origin_y - base_y
        if smaller and shift < -base_size * 0.18:
            return "sup"
        if smaller and shift > base_size * 0.12:
            return "sub"
        if not smaller:
            return "base"
    if flags & 1 and smaller:
        return "sup"
    return "base"


def render_runs(runs: Sequence[StyledRun]) -> str:
    merged: list[StyledRun] = []
    for run in runs:
        if merged and (merged[-1].bold, merged[-1].italic, merged[-1].position, merged[-1].href) == (run.bold, run.italic, run.position, run.href):
            merged[-1] = StyledRun(merged[-1].text + run.text, run.bold, run.italic, run.position, run.href)
        else:
            merged.append(run)
    parts: list[str] = []
    for run in merged:
        core = run.text.strip()
        if not core:
            parts.append(run.text)
            continue
        lead = run.text[: len(run.text) - len(run.text.lstrip())]
        trail = run.text[len(run.text.rstrip()):]
        wrapped = core
        if run.position == "sup":
            wrapped = f"{SUP_OPEN}{wrapped}{SUP_CLOSE}"
        elif run.position == "sub":
            wrapped = f"{SUB_OPEN}{wrapped}{SUB_CLOSE}"
        if run.italic:
            wrapped = f"{EM_OPEN}{wrapped}{EM_CLOSE}"
        if run.bold:
            wrapped = f"{STRONG_OPEN}{wrapped}{STRONG_CLOSE}"
        if run.href:
            wrapped = link(run.href, wrapped)
        parts.append(f"{lead}{wrapped}{trail}")
    return "".join(parts)


def sup_tokens(markup: str) -> list[str]:
    return [normalize_marker(token) for token in SUP_TOKEN_RE.findall(markup) if NOTE_MARKER_RE.match(token.strip())]


def link_note_refs(markup: str, mapping: dict[str, int], used_keys: set[str] | None = None) -> str:
    """Replace the first superscript for each paired marker with a note reference sentinel."""
    used = used_keys if used_keys is not None else set()

    def substitute(match: re.Match[str]) -> str:
        token = match.group(1).strip()
        key = normalize_marker(token)
        if key in mapping and key not in used and NOTE_MARKER_RE.match(token):
            used.add(key)
            return f"{NOTE_OPEN}{mapping[key]}{NOTE_MID}{token}{NOTE_CLOSE}"
        return match.group(0)

    # A PDF link wrapped around a note marker yields to the note reference.
    markup = re.sub(f"{LINK_OPEN}[^{LINK_MID}]*{LINK_MID}({SUP_OPEN}[^{SUP_CLOSE}]*{SUP_CLOSE}){LINK_CLOSE}",
                    lambda m: m.group(1) if normalize_marker(m.group(1)[1:-1]) in mapping else m.group(0), markup)
    return SUP_TOKEN_RE.sub(substitute, markup)
