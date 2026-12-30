"""Tunable constants and multilingual chapter patterns. No credentials live here."""

from __future__ import annotations

import re

HEADER_FOOTER_MARGIN_RATIO = 0.10
PAGE_NUMBER_MARGIN_RATIO = 0.10
HEADER_REPEAT_RATIO = 0.3
MIN_HEADER_REPEAT_COUNT = 2
FONT_SIZE_HEADLINE_DELTA = 1.4
FONT_SIZE_HEADLINE_MULTIPLIER = 1.2
BOLD_RATIO_THRESHOLD = 0.5
TERMINAL_PUNCTUATION = (".", "!", "?", "。", "！", "？", "؟")
DEFAULT_LANGUAGE = "en"
DEFAULT_TITLE = "Converted Book"
PARAGRAPH_X_TOLERANCE = 24.0
OCR_MIN_CHARS = 50
OCR_BAD_GLYPH_RATIO = 0.30
OCR_MIN_PAGE_AREA = 40000.0

# Canonical roman numerals only: "iv" and "xii" match, "civil" and "iiii" do not.
ROMAN = r"(?=[ivxlcdm])m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
ROMAN_RE = re.compile(rf"^{ROMAN}$", re.IGNORECASE)
PAGE_NUMBER_PATTERN = re.compile(
    rf"^\s*[-–—\[(]?\s*(?:(?:page|p\.|pg\.?)\s+)?(?:\d{{1,4}}(?:\s*(?:/|of)\s*\d{{1,4}})?|{ROMAN})\s*[-–—\])]?\s*$",
    re.IGNORECASE,
)
BARE_NUMBER_RE = re.compile(rf"^(?:\d{{1,3}}|{ROMAN})\.?$", re.IGNORECASE)


def _numbered(words: str, spelled: str = "") -> re.Pattern[str]:
    number = rf"\d{{1,3}}|{ROMAN}" + (f"|{spelled}" if spelled else "")
    return re.compile(rf"^(?:{words})\s+(?:{number})(?!\w)", re.IGNORECASE)


def _named(words: str) -> re.Pattern[str]:
    return re.compile(rf"^(?:{words})(?!\w)", re.IGNORECASE)


_EN = "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
NUMBERED_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "en": (_numbered("chapter|part|book", _EN),),
    "de": (_numbered("kapitel|teil", "eins|zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn"),),
    "fr": (_numbered("chapitre|partie|livre", "un|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|premier|première"),),
    "es": (_numbered("cap[ií]tulo|parte", "uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|primero"),),
    "it": (_numbered("capitolo|parte", "uno|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|primo"),),
    "pt": (_numbered("cap[ií]tulo|parte", "um|dois|três|quatro|cinco|seis|sete|oito|nove|dez"),),
    "nl": (_numbered("hoofdstuk|deel", "een|twee|drie|vier|vijf|zes|zeven|acht|negen|tien"),),
    "ru": (_numbered("глава|часть"),),
    "ar": (re.compile(r"^(?:الفصل|الباب|الجزء)\s+\S+"),),
    "he": (re.compile(r"^(?:פרק|חלק)\s+\S+"),),
    "zh": (re.compile(r"^第[0-9一二三四五六七八九十百千]+[章节節部回]"),),
    "ja": (re.compile(r"^第[0-9一二三四五六七八九十百千]+[章節部話]"),),
}
NAMED_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "en": (_named("prologue|epilogue|appendix|preface|foreword|introduction|acknowledg(?:e)?ments|afterword"),),
    "de": (_named("prolog|epilog|vorwort|einleitung|anhang"),),
    "fr": (_named("prologue|épilogue|préface|introduction|annexe|avant-propos"),),
    "es": (_named("pr[óo]logo|ep[íi]logo|prefacio|introducci[óo]n|ap[ée]ndice"),),
    "it": (_named("prologo|epilogo|prefazione|introduzione|appendice"),),
    "pt": (_named("pr[óo]logo|ep[íi]logo|pref[áa]cio|introdu[çc][ãa]o|ap[êe]ndice"),),
    "nl": (_named("proloog|epiloog|voorwoord|inleiding|bijlage"),),
    "ru": (_named("пролог|эпилог|предисловие|введение|приложение"),),
    "ar": (_named("مقدمة|خاتمة|تمهيد"),),
    "he": (_named("הקדמה|מבוא|אחרית דבר"),),
    "zh": (re.compile(r"^(?:序章|序言|前言|引言|附录|尾声)"),),
    "ja": (re.compile(r"^(?:序章|はじめに|まえがき|あとがき|終章)"),),
}
CHAPTER_PATTERNS = tuple(p for table in (NUMBERED_PATTERNS, NAMED_PATTERNS) for group in table.values() for p in group)
