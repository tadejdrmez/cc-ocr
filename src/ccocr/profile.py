"""Processing profiles.

In the finished product profiles are edited in the admin UI and stored in the
database; YAML is only an import/export format (spec 2.7). The proof of
concept reads the YAML directly.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .rules import Rule, compile_rule
from .scripts import LATIN_SEARCH_MODES

DEFAULTS: dict[str, Any] = {
    "profile": "default",
    "document_type": "document",
    "classification": "",
    "optimiser": {
        "despeckle": True,
        "contrast": True,
        "binarise": "sauvola",  # sauvola | otsu | none
        "deskew": True,
        "max_deskew_deg": 10.0,
        "crop": True,
        "dpi": 300,
        "min_dpi": 200,
        "blank_threshold": 0.004,  # ink share of the inner page area
        "pdf_image": "original",  # original | optimised | mixed
        # mixed: which marks keep a page's original scan (colour-ink and/or handwriting)
        "keep_colour_for": ["colour-ink", "handwriting"],
    },
    "ocr": {
        "osd": True,
        "default": ["slv", "eng"],
        "latin": ["slv", "hrv", "srp_latn", "eng"],
        "cyrillic": ["srp", "srp_latn"],
        "min_confidence": 60,
        # Pages often mix both scripts: add a language of the other script to every set.
        "mixed_scripts": True,
        # Full-text search across scripts: Cyrillic words get an invisible Latin twin so a
        # search typed in Latin finds them. off | latin
        "latin_search": "latin",
        "output": "auto",  # auto = pdfa-3 for single-file output, pdfa-2 for sidecars
    },
    "split": {
        "proposals": ["qr-separator", "blank-page", "text-rule"],
        "zone": 0.25,
        "fixed_count": None,
        "rules": [],
        # Split proposals are confirmed by an operator (spec 3.2). A profile may switch
        # auto-accept on (decided 25 Nov 2026: off by default, available per profile,
        # justified and audited in the admin console); the report then says so.
        "auto_accept": False,
        "drop_blank_pages": True,
    },
    "output": {
        # single  = one PDF/A-3 per document: metadata XML embedded, PAdES document timestamp
        # sidecars = PDF/A-2 + .xml + .manifest.xml + .tsr next to each other
        "package": "single",
        "metadata": ["xml"],  # xml and/or filename
        "naming": "{doctype}_{batch}_{seq}",
        # A batch that becomes exactly one document (no separator sheet, no split) keeps the
        # scanned file's name (scan.tif -> scan.pdf). Split batches use the naming pattern.
        "keep_input_name": True,
        "date_format": "%Y-%m-%d",
        "max_length": 120,
        "on_collision": "suffix",
        # File size: original = scan images kept as they are (lossless only);
        # compact = smallest file, colour/grey images re-compressed (text stays sharp).
        "size": "original",
        "jpeg_quality": 50,
        # compact only: resolution of stored colour/grey images (0 = keep the scan's resolution)
        "compact_dpi": 0,
    },
    # Quality control by a second person before the timestamp (qc.py). Off by default;
    # sample = a share of each batch's documents, full = every document.
    "qc": {
        "mode": "off",
        "sample_percent": 10,
        "max_skew_deg": 2.0,
        "require_colour": False,
    },
    "timestamp": {
        "mode": "openssl-local",  # openssl-local | http | none
        "url": "",
        "ca_file": "",
        "tsa_cert": "",
        "openssl_dir": "",
        "qualified": False,
        "hash": "sha256",
        # A document is never delivered without a verified timestamp: if the TSA fails,
        # the batch fails and the watcher retries it later (then error/).
        "required": True,
        "ca_file": "",  # trusted root (PEM/DER) used to verify the TSA's tokens
        "chain_file": "",  # intermediate CA certificate(s)
        # Fetch the TSA chain's OCSP/CRL at timestamping time and store them in the PDF (LTV).
        "embed_validation": False,
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Profile:
    raw: dict[str, Any]
    rules: list[Rule]

    @property
    def name(self) -> str:
        return self.raw["profile"]

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]


class ProfileError(ValueError):
    pass


def load_profile(source: str | Path | dict[str, Any] | None) -> Profile:
    if source is None:
        data: dict[str, Any] = {}
    elif isinstance(source, dict):
        data = source
    else:
        data = yaml.safe_load(Path(source).read_text(encoding="utf-8")) or {}
    raw = _merge(DEFAULTS, data)

    opt = raw["optimiser"]
    if opt["pdf_image"] not in {"original", "optimised", "mixed"}:
        raise ProfileError("optimiser.pdf_image must be 'original', 'optimised' or 'mixed'")
    for c in opt["keep_colour_for"]:
        if c not in {"colour-ink", "handwriting"}:
            raise ProfileError(f"unknown optimiser.keep_colour_for check {c!r}")
    if opt["pdf_image"] == "mixed" and not opt["keep_colour_for"]:
        raise ProfileError("optimiser.keep_colour_for: choose at least one check for 'mixed' page images")
    if opt["binarise"] not in {"sauvola", "otsu", "none"}:
        raise ProfileError("optimiser.binarise must be sauvola, otsu or none")
    for m in raw["output"]["metadata"]:
        if m not in {"xml", "sidecar-xml", "filename"}:
            raise ProfileError(f"unknown output.metadata mode {m!r}")
    if raw["output"]["size"] not in {"original", "compact"}:
        raise ProfileError("output.size must be 'original' or 'compact'")
    if not 30 <= int(raw["output"]["jpeg_quality"]) <= 95:
        raise ProfileError("output.jpeg_quality must be between 30 and 95")
    cdpi = int(raw["output"].get("compact_dpi") or 0)
    if cdpi and not 100 <= cdpi <= 600:
        raise ProfileError("output.compact_dpi must be 0 (keep) or between 100 and 600")
    if raw["output"]["package"] not in {"single", "sidecars"}:
        raise ProfileError("output.package must be 'single' or 'sidecars'")
    if raw["ocr"]["latin_search"] not in LATIN_SEARCH_MODES:
        raise ProfileError(f"ocr.latin_search must be one of {', '.join(LATIN_SEARCH_MODES)}")
    if raw["timestamp"]["mode"] not in {"openssl-local", "http", "none"}:
        raise ProfileError("timestamp.mode must be openssl-local, http or none")
    if raw["qc"]["mode"] is False or raw["qc"]["mode"] is None:  # YAML reads a bare `off` as false
        raw["qc"]["mode"] = "off"
    if raw["qc"]["mode"] not in {"off", "sample", "full"}:
        raise ProfileError("qc.mode must be off, sample or full")
    if not 1 <= int(raw["qc"]["sample_percent"]) <= 100:
        raise ProfileError("qc.sample_percent must be between 1 and 100")
    if not 0 <= float(raw["qc"]["max_skew_deg"]) <= 45:
        raise ProfileError("qc.max_skew_deg must be between 0 and 45")
    known = {"qr-separator", "blank-page", "text-rule", "fixed-count", "barcode"}
    for p in raw["split"]["proposals"]:
        if p not in known:
            raise ProfileError(f"unknown split proposal {p!r}")

    rules = []
    for i, r in enumerate(raw["split"]["rules"] or []):
        if not isinstance(r, dict) or "expr" not in r:
            raise ProfileError(f"split.rules[{i}] needs an 'expr'")
        meta = {k: str(v) for k, v in r.items() if k in {"doctype", "classification"} and v}
        rules.append(compile_rule(r.get("name") or f"rule-{i + 1}", r["expr"], meta))
    return Profile(raw=raw, rules=rules)
