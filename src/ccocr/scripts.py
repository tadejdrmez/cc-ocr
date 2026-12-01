"""Latin and Cyrillic in one document: transliteration and the Latin search layer.

A search typed in Latin must also find words printed in Cyrillic ("Beograd"
finds "Београд"). PDF viewers only search the text that is in the file, so
every Cyrillic word of the text layer gets an invisible Latin twin at the same
place on the page (Serbian Gaj alphabet, ``ocr.latin_search: latin``).

The twin is drawn with Tesseract's own invisible GlyphLessFont, in the same
way Tesseract writes the recognised text, so it adds a few hundred bytes per
page and stays valid PDF/A. The recognised text itself is never changed.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

import pikepdf

LATIN_SEARCH_MODES = ("off", "latin")

# Tesseract language packs written in Cyrillic (the rest of the usual sets are Latin).
CYRILLIC_LANGS = {"srp", "mkd", "rus", "ukr", "bel", "bul", "kaz", "kir", "mon", "tgk", "uzb_cyrl", "aze_cyrl",
                  "script/Cyrillic"}

_CYR = re.compile(r"[Ѐ-ӿ]")

# Serbian Cyrillic -> Serbian Latin (Gaj), plus Macedonian and common Russian/Ukrainian letters.
_LOWER = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "ђ": "đ", "е": "e", "ж": "ž", "з": "z", "и": "i",
    "ј": "j", "к": "k", "л": "l", "љ": "lj", "м": "m", "н": "n", "њ": "nj", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "ћ": "ć", "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "č", "џ": "dž", "ш": "š",
    # Macedonian
    "ѓ": "gj", "ќ": "kj", "ѕ": "dz",
    # Russian / Ukrainian / Belarusian
    "й": "j", "ы": "y", "э": "e", "ю": "ju", "я": "ja", "ё": "jo", "щ": "šč", "ъ": "", "ь": "",
    "є": "je", "і": "i", "ї": "ji", "ґ": "g", "ў": "u",
}


def has_cyrillic(s: str) -> bool:
    return bool(_CYR.search(s))


def to_latin(s: str) -> str:
    """Serbian Cyrillic to Serbian Latin. Digraphs follow the case of the word:
    "Љубљана" -> "Ljubljana", "ЉУБЉАНА" -> "LJUBLJANA"."""
    out = []
    for i, ch in enumerate(s):
        low = ch.lower()
        lat = _LOWER.get(low)
        if lat is None:
            out.append(ch)
            continue
        if ch != low and lat:  # upper case
            nxt = s[i + 1] if i + 1 < len(s) else ""
            prv = s[i - 1] if i else ""
            all_caps = (nxt.isalpha() and nxt.isupper()) or (not nxt.isalpha() and prv.isalpha() and prv.isupper())
            lat = lat.upper() if all_caps else lat[0].upper() + lat[1:]
        out.append(lat)
    return "".join(out)


def search_forms(word: str, mode: str) -> list[str]:
    """Latin form of a recognised Cyrillic word to put into the search layer (may be empty)."""
    if mode == "off" or not word:
        return []
    if not has_cyrillic(word):
        return []
    lat = to_latin(word)
    return [lat] if lat != word else []


def with_other_script(languages: list[str], other: list[str]) -> list[str]:
    """Make sure a language set reads both scripts: when ``languages`` has no
    language of the other script, the first one of ``other`` that does is added."""
    cyr = [lang for lang in languages if lang in CYRILLIC_LANGS]
    want_cyr = not cyr
    if not want_cyr and len(cyr) < len(languages):
        return list(languages)  # already both scripts
    for lang in other:
        if (lang in CYRILLIC_LANGS) == want_cyr and lang not in languages:
            return [*languages, lang]
    return list(languages)


@dataclass
class Word:
    text: str
    left: int
    top: int
    width: int
    height: int


def words_from_tsv(tsv: str) -> list[Word]:
    out = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            out.append(Word(text, int(row["left"]), int(row["top"]), int(row["width"]), int(row["height"])))
        except (KeyError, ValueError):
            continue
    return out


def _hex_utf16(s: str) -> str:
    return s.encode("utf-16-be").hex().upper()


def add_search_layer(text_pdf: bytes, words: list[Word], image_size: tuple[int, int], mode: str) -> tuple[bytes, int]:
    """Append the invisible twins of ``words`` to Tesseract's text-only page.

    Returns the new PDF and the number of twins written (0 = PDF unchanged).
    """
    if mode not in LATIN_SEARCH_MODES:
        raise ValueError(f"ocr.latin_search must be one of {', '.join(LATIN_SEARCH_MODES)}")
    if mode == "off" or not text_pdf:
        return text_pdf, 0
    twins = [(w, f) for w in words for f in search_forms(w.text, mode)]
    if not twins:
        return text_pdf, 0
    with pikepdf.open(io.BytesIO(text_pdf)) as pdf:
        page = pdf.pages[0]
        fonts = page.Resources.get("/Font") or {}
        font = next(iter(fonts.keys()), None)
        if font is None:
            return text_pdf, 0
        x0, y0, x1, y1 = (float(v) for v in page.mediabox)
        sx = (x1 - x0) / image_size[0]
        sy = (y1 - y0) / image_size[1]
        ops = ["BT", "3 Tr"]
        for w, form in twins:
            size = max(1.0, w.height * sy)
            width = w.width * sx
            # GlyphLessFont: every glyph is 0.5 em wide; stretch horizontally to cover the word.
            tz = 100.0 * width / max(0.01, len(form) * 0.5 * size)
            x = x0 + w.left * sx
            y = y1 - (w.top + w.height) * sy
            ops.append(f"{font} {size:.2f} Tf {tz:.3f} Tz 1 0 0 1 {x:.2f} {y:.2f} Tm <{_hex_utf16(form + ' ')}> Tj")
        ops.append("ET")
        page.contents_add(pdf.make_stream(("\n".join(ops) + "\n").encode()), prepend=False)
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue(), len(twins)
