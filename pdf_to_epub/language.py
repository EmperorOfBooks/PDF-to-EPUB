"""Language handling: BCP 47 tags, local hyphenation, chapter patterns, direction."""

from __future__ import annotations

import re
import unicodedata

import pyphen

from pdf_to_epub.config import NAMED_PATTERNS, NUMBERED_PATTERNS
from pdf_to_epub.errors import MetadataError

RTL_LANGUAGES = frozenset({"ar", "he", "iw", "fa", "ur", "yi", "ps", "sd", "ug", "dv", "ckb"})
_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def normalize_language(tag: str | None, strict: bool = True) -> str | None:
    """Return a normalized BCP 47 tag. Invalid tags raise, or yield None when not strict."""
    if tag is None or not tag.strip():
        return None
    value = tag.strip().replace("_", "-")
    if not _TAG_RE.match(value):
        if strict:
            raise MetadataError(f"Invalid language tag {tag!r}; expected a BCP 47 tag such as 'en' or 'pt-BR'.")
        return None
    parts = value.split("-")
    out = [parts[0].lower()]
    for part in parts[1:]:
        out.append(part.upper() if len(part) == 2 else part.title() if len(part) == 4 and part.isalpha() else part.lower())
    return "-".join(out)


def primary(tag: str | None) -> str:
    return (tag or "en").split("-")[0].lower()


def hyphenator_for(tag: str | None) -> pyphen.Pyphen | None:
    """Local pyphen dictionary for the language, or None when none exists."""
    code = pyphen.language_fallback((tag or "en").replace("-", "_"))
    return pyphen.Pyphen(lang=code) if code else None


def is_rtl_language(tag: str | None) -> bool:
    return bool(tag) and primary(tag) in RTL_LANGUAGES


def is_rtl_text(text: str) -> bool:
    rtl = ltr = 0
    for ch in text[:20000]:
        kind = unicodedata.bidirectional(ch)
        if kind in ("R", "AL"):
            rtl += 1
        elif kind == "L":
            ltr += 1
    return rtl > ltr


_STOPWORDS = {
    "en": "the and of to is that with was for",
    "de": "der die und das ist nicht mit ein den",
    "fr": "le les des est une dans que pour pas",
    "es": "el los las del que una por con para",
    "it": "il gli della che una per non sono nel",
    "pt": "os uma não com para dos das em que",
    "nl": "het een van niet zijn voor met dat ook",
}


def detect_language(text: str) -> str | None:
    """Cheap local guess from script and stop words; None when unsure."""
    sample = text[:20000]
    counts = {"he": 0, "ar": 0, "ru": 0, "ja": 0, "zh": 0, "ko": 0}
    letters = 0
    for ch in sample:
        if not ch.isalpha():
            continue
        letters += 1
        o = ord(ch)
        if 0x590 <= o <= 0x5FF:
            counts["he"] += 1
        elif 0x600 <= o <= 0x6FF:
            counts["ar"] += 1
        elif 0x400 <= o <= 0x4FF:
            counts["ru"] += 1
        elif 0x3040 <= o <= 0x30FF:
            counts["ja"] += 1
        elif 0x4E00 <= o <= 0x9FFF:
            counts["zh"] += 1
        elif 0xAC00 <= o <= 0xD7AF:
            counts["ko"] += 1
    if not letters:
        return None
    if counts["ja"] > letters * 0.1:
        return "ja"
    best = max(counts, key=lambda k: counts[k])
    if counts[best] > letters * 0.5:
        return best
    words = re.findall(r"[^\W\d_]+", sample.lower())
    scores = sorted(
        ((sum(w in vocab for w in words), lang) for lang, vocab in ((k, set(v.split())) for k, v in _STOPWORDS.items())),
        reverse=True,
    )
    (top, lang), (second, _) = scores[0], scores[1]
    return lang if top >= 5 and top >= second * 1.5 else None


def _match(table: dict[str, tuple[re.Pattern[str], ...]], text: str, language: str | None) -> tuple[re.Match[str] | None, bool]:
    lang = primary(language)
    for pattern in table.get(lang, ()):
        if match := pattern.match(text):
            return match, True
    for other, patterns in table.items():
        if other != lang:
            for pattern in patterns:
                if match := pattern.match(text):
                    return match, False
    return None, False


def is_chapter_label(text: str, language: str | None = None) -> bool:
    """True for a bare label such as 'Chapter 4' or 'Kapitel IV' that expects a title after it."""
    text = text.strip().rstrip(".:-–— ")
    match, _ = _match(NUMBERED_PATTERNS, text, language)
    return bool(match) and match.end() == len(text)


def is_chapter_heading(text: str, language: str | None = None, emphasized: bool = True) -> bool:
    """Match chapter patterns, preferring the document language.

    Patterns of other languages apply only to short, visually emphasized lines,
    or when the document language has no patterns of its own.
    """
    text = text.strip()
    if not text or len(text) > 100 or len(text.split()) > 14:
        return False
    known = primary(language) in NUMBERED_PATTERNS
    for table, named in ((NUMBERED_PATTERNS, False), (NAMED_PATTERNS, True)):
        match, native = _match(table, text, language)
        if not match:
            continue
        if not native and known and not emphasized:
            continue
        rest = text[match.end():].strip()
        if not rest:
            return True
        if rest[0] in ".:-–—|(" or (named and re.match(r"^(?:[A-Z]|\d{1,2}|[IVX]+)\b", rest)):
            return emphasized or not rest.endswith(".") or len(text) < 60
        if emphasized:
            return True
        # Unemphasized: accept "Chapter 3 The Mill" but not "Part one of the plan failed."
        return not named and not rest.endswith((".", ",", ";")) and not rest[0].islower()
    return False
