"""Field definitions for the profile editor, and form <-> profile conversion.

Each field maps a dotted profile key (``optimiser.dpi``) to an input type. The
templates render the fields generically, so adding a setting is one line here.
"""

from __future__ import annotations

import copy
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any

KNOWN_LANGS = ["slv", "eng", "hrv", "srp", "srp_latn", "bos", "sqi", "deu", "ita", "hun", "mkd"]


def installed_langs() -> list[str]:
    if shutil.which("tesseract"):
        try:
            out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10).stdout
            langs = [x.strip() for x in out.splitlines()[1:] if x.strip() and x.strip() != "osd"]
            if langs:
                return sorted(langs)
        except (OSError, subprocess.SubprocessError):
            pass
    return KNOWN_LANGS


@dataclass
class Field:
    key: str
    label: str
    kind: str  # text, int, float, bool, select, multi, langs, percent, textarea
    help: str = ""
    options: list[tuple[str, str]] = field(default_factory=list)
    min: float | None = None
    max: float | None = None
    audited_reason: bool = False  # changing it needs a written justification


SECTIONS: list[tuple[str, str, list[Field]]] = [
    ("general", "General", [
        Field("description", "Description", "text"),
        Field("document_type", "Default document type", "select", "Used when no separator sheet or rule gives a type."),
        Field("classification", "Default classification", "text", "Classification code, e.g. 4.2.1. Leave empty if not used."),
        Field("document_types", "Document types this profile accepts", "multi",
              "Separator sheets with another type are flagged for review."),
    ]),
    ("optimiser", "Optimiser", [
        Field("optimiser.despeckle", "Despeckle", "bool", "Removes isolated dots and scanner noise."),
        Field("optimiser.contrast", "Auto contrast", "bool", "Normalises faint or dark scans."),
        Field("optimiser.binarise", "Binarisation", "select", "Black/white conversion used for OCR, and for the page image when Black and white is chosen under Output.",
              [("sauvola", "Sauvola (adaptive, recommended)"), ("otsu", "Otsu (global)"), ("none", "None")]),
        Field("optimiser.deskew", "Deskew", "bool"),
        Field("optimiser.max_deskew_deg", "Maximum deskew angle (°)", "float", "", min=0, max=45),
        Field("optimiser.crop", "Remove black borders", "bool"),
        Field("optimiser.dpi", "Target resolution (dpi)", "int", "", min=150, max=600),
        Field("optimiser.min_dpi", "Minimum resolution (dpi)", "int", "Pages below this are flagged for review.", min=72, max=600),
        Field("optimiser.blank_threshold", "Blank page ink threshold (%)", "percent",
              "A page with less ink than this on its inner area counts as blank.", min=0, max=5),
    ]),
    ("ocr", "OCR & languages", [
        Field("ocr.osd", "Detect orientation and script on every page", "bool",
              "Each page is rotated upright and its script (Latin or Cyrillic) picks the language set."),
        Field("ocr.latin", "Language set for Latin pages", "langs"),
        Field("ocr.cyrillic", "Language set for Cyrillic pages", "langs", "Keep srp and srp_latn together for Serbian."),
        Field("ocr.default", "Default language set", "langs", "Used when a page has too little text to detect the script."),
        Field("ocr.mixed_scripts", "Pages can mix Latin and Cyrillic", "bool",
              "Every language set also reads the other script (adds srp or srp_latn), so a Cyrillic paragraph "
              "on a Latin page is recognised. Slightly slower."),
        Field("ocr.latin_search", "Search Cyrillic text in Latin", "select",
              "Cyrillic words get an invisible Latin copy in the text layer, so searching 'Beograd' also finds 'Београд'.",
              [("latin", "Yes (Beograd finds Београд)"),
               ("off", "No")]),
        Field("ocr.min_confidence", "Minimum page confidence", "int",
              "Below this the page is re-run with the other set and flagged for review.", min=0, max=100),
        Field("ocr.output", "PDF/A level", "select", "",
              [("auto", "Automatic (PDF/A-3 for single file, PDF/A-2 with sidecars)"), ("pdfa-2", "PDF/A-2b"), ("pdfa-3", "PDF/A-3b")]),
    ]),
    ("split", "Split", [
        Field("split.proposals", "Split proposals", "multi", "Automatic methods only propose split points. Select none for no splitting: every input file becomes one searchable PDF and nothing waits for an operator.",
              [("qr-separator", "QR separator sheets"), ("blank-page", "Blank pages"), ("text-rule", "Text rules"),
               ("fixed-count", "Fixed page count")]),
        Field("split.zone", "Top / bottom zone for rules (%)", "percent", "Share of the page height that 'top' and 'bottom' look at.",
              min=5, max=50),
        Field("split.fixed_count", "Fixed page count", "int", "Only used when 'Fixed page count' is on. Empty = off.", min=1, max=1000),
        Field("split.drop_blank_pages", "Remove blank pages from documents", "bool"),
        Field("split.auto_accept", "Accept split proposals automatically", "bool",
              "Off by default: batches wait for an operator to confirm the split. Turning it on needs a reason and is audited. Not needed when no split proposals are selected.",
              audited_reason=True),
    ]),
    ("qc", "Quality control", [
        Field("qc.mode", "Quality control before the timestamp", "select",
              "Off by default. With Sample or Full, a user with the QC reviewer role (never the operator who separated "
              "the batch) checks the documents against the paper originals before they are timestamped and written. "
              "Turning it off or from Full to Sample needs a reason and is audited.",
              [("off", "Off"), ("sample", "Sample (a share of each batch)"), ("full", "Full (every document)")],
              audited_reason=True),
        Field("qc.sample_percent", "Sample size (%)", "int",
              "Share of each batch's documents checked in Sample mode (at least one). Documents with flagged pages "
              "are always checked. A failed document sends the whole batch to full review.", min=1, max=100),
        Field("qc.max_skew_deg", "Automatic check: maximum skew (°)", "float",
              "Pages skewed more than this are flagged for the reviewer.", min=0, max=45),
        Field("qc.require_colour", "Automatic check: pages must be scanned in colour", "bool",
              "Flags pages scanned in black and white or grey, where signature and stamp colours are lost."),
    ]),
    ("output", "Output & naming", [
        Field("output.package", "Output package", "select", "",
              [("single", "One PDF/A-3 per document (XML embedded, PDF timestamp)"),
               ("sidecars", "PDF/A-2 with .xml, .manifest.xml and .tsr next to it")]),
        Field("optimiser.pdf_image", "Page image (colour or black and white)", "select",
              "Original scan keeps colour and grey exactly as scanned (recommended for archiving). "
              "Black and white stores the cleaned, straightened black-and-white page that OCR reads: "
              "typically 5 to 10 times smaller, but stamps, signatures, logos and photos lose their colour "
              "and faint marks can disappear. 'B&W, colour if signed or stamped' decides per page: "
              "pages with a handwritten signature or a stamp/seal keep the original scan, all other pages "
              "are black and white. The archived scan always keeps full colour.",
              [("original", "Original scan (colour)"), ("optimised", "Black and white (smallest file)"),
               ("mixed", "B&W, colour if signed or stamped")]),
        Field("optimiser.keep_colour_for", "Signed or stamped pages: what keeps colour", "multi",
              "Only used with 'B&W, colour if signed or stamped'. Coloured ink finds stamps, seals and "
              "signatures in blue or other coloured ink. Black-ink handwriting also finds signatures and stamps in "
              "black ink, but can mistake a drawing or chart for one. The job report says why each page kept colour.",
              [("colour-ink", "Stamps and signatures in coloured ink"),
               ("handwriting", "Signatures and stamps in black ink")]),
        Field("output.size", "File size", "select",
              "Original keeps the scan images exactly as scanned. Compact makes the smallest file: each page is checked "
              "for colour (stamps, signatures, logos); pages without colour are stored grey, pages with colour stay colour, "
              "and both are re-compressed as JPEG. Black-and-white pages and the text layer stay lossless.",
              [("original", "Original images (lossless)"), ("compact", "Compact (smallest file)")]),
        Field("output.jpeg_quality", "Compact: JPEG quality", "int", "30 to 95. Lower = smaller files. 50 is a good balance for colour scans; 75 or more saves little.", min=30, max=95),
        Field("output.compact_dpi", "Compact: image resolution (dpi)", "int",
              "0 keeps the scan's resolution. 200 roughly halves colour pages again and stays easy to read; "
              "OCR always uses the full scan.", min=0, max=600),
        Field("output.metadata", "Metadata", "multi", "",
              [("xml", "Metadata XML"), ("filename", "Metadata in the file name")]),
        Field("output.naming", "File name pattern", "text",
              "Tokens: {doctype} {classification} {batch} {seq} {date} {profile}, plus fields from separator sheets."),
        Field("output.keep_input_name", "Keep the scanned file's name when it is not split", "bool",
              "When a scan becomes exactly one document (no separator sheet, no split), the PDF keeps the "
              "scanned file's name, e.g. 'SPISAK STAVKI.tif' becomes 'SPISAK STAVKI.pdf'. Split scans use the "
              "file name pattern. If the name already exists, the rule below applies."),
        Field("output.date_format", "Date format", "select", "",
              [("%Y-%m-%d", "2026-11-25"), ("%Y%m%d", "20261125"), ("%d.%m.%Y", "25.11.2026")]),
        Field("output.max_length", "Maximum file name length", "int", "Characters, not bytes.", min=20, max=240),
        Field("output.on_collision", "If the name already exists", "select", "Existing files are never overwritten.",
              [("suffix", "Add _2, _3 …"), ("error", "Stop with an error")]),
    ]),
]


def get_path(data: dict[str, Any], key: str) -> Any:
    cur: Any = data
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def set_path(data: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    cur = data
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


def display_value(f: Field, value: Any) -> Any:
    if f.kind == "percent" and value is not None:
        return round(float(value) * 100, 4)
    if f.kind == "langs":
        return " ".join(value or [])
    return value


class FormError(ValueError):
    pass


def apply_form(profile: dict[str, Any], section: str, form: dict[str, Any], getlist) -> dict[str, Any]:  # noqa: ANN001
    """Return a copy of ``profile`` with one section's fields taken from the submitted form."""
    out = copy.deepcopy(profile)
    fields = next(fs for sid, _, fs in SECTIONS if sid == section)
    for f in fields:
        name = f.key
        if f.kind == "bool":
            value: Any = name in form
        elif f.kind == "multi":
            value = list(getlist(name))
        else:
            if f.kind == "select" and f.options and name not in form:
                continue  # not on the submitted form (older page): keep the current value
            raw = str(form.get(name, "")).strip()
            if f.kind in ("int", "float", "percent"):
                if raw == "":
                    if f.key == "split.fixed_count":
                        set_path(out, name, None)
                        continue
                    raise FormError(f"{f.label}: enter a number")
                try:
                    num = float(raw.replace(",", "."))
                except ValueError as e:
                    raise FormError(f"{f.label}: '{raw}' is not a number") from e
                if (f.min is not None and num < f.min) or (f.max is not None and num > f.max):
                    raise FormError(f"{f.label}: must be between {f.min:g} and {f.max:g}")
                value = int(num) if f.kind == "int" else (num / 100 if f.kind == "percent" else num)
            elif f.kind == "langs":
                value = [x for x in raw.replace(",", " ").replace("+", " ").split() if x]
                if not value:
                    raise FormError(f"{f.label}: choose at least one language")
                avail = set(installed_langs())
                bad = [x for x in value if x not in avail]
                if bad:
                    raise FormError(f"{f.label}: language pack(s) not installed: {', '.join(bad)}")
            else:
                value = raw
        set_path(out, name, value)
    return out
