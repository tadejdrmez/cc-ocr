"""Quality control (QC): an optional second person checks the documents before they are sealed.

The eIDAS 2.0 / ZVDAGA scanning process expects a check of the conversion by
someone other than the person who scanned and separated the batch ("four eyes").
CC OCR offers it per profile and keeps it **off by default**::

    qc:
      mode: "off"          # off | sample | full (quoted: a bare off is YAML false)
      sample_percent: 10   # sample mode: share of each batch's documents checked
      max_skew_deg: 2.0    # automatic check: pages skewed more than this are flagged
      require_colour: false  # automatic check: flag pages scanned without colour

Flow with QC on::

    scan -> analysis (automatic checks) -> separation (operator, unless auto-accepted)
         -> QC queue (reviewer: pass / fail with a reason, per document)
         -> pass: revision log + timestamp + output folder (eArchive)
         -> fail: back to separation, or rescan (batch to error/ for "Process again")

*Sample* mode checks ``sample_percent`` of the documents of each batch (at least
one), always including every document with a flagged page. One failed document
in the sample sends the whole batch to full review, unless the reviewer sends it
straight back to separation or to rescan.

The console writes the reviewer's decision to ``review/<job>/qc.json``; the
watcher applies it (see ``watcher.Watcher.release_qc``). This module holds the
rules both sides use, so the console and the watcher cannot disagree.
"""

from __future__ import annotations

import math
import random
from typing import Any

from . import revlog

MODES = ("off", "sample", "full")
ROUTES = ("separation", "rescan")
DEFAULTS: dict[str, Any] = {"mode": "off", "sample_percent": 10, "max_skew_deg": 2.0, "require_colour": False}

DECISION = "qc.json"
TAKEN = "qc.taken.json"


def settings(profile_raw: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULTS, **(profile_raw.get("qc") or {})}


def enabled(profile_raw: dict[str, Any]) -> bool:
    return settings(profile_raw)["mode"] in ("sample", "full")


def validate_settings(cfg: dict[str, Any]) -> None:
    if cfg.get("mode") not in MODES:
        raise ValueError("qc.mode must be off, sample or full")
    if not 1 <= int(cfg.get("sample_percent", 10)) <= 100:
        raise ValueError("qc.sample_percent must be between 1 and 100")
    if not 0 <= float(cfg.get("max_skew_deg", 2.0)) <= 45:
        raise ValueError("qc.max_skew_deg must be between 0 and 45")


# -- automatic checks -----------------------------------------------------------
def page_flags(page: Any, profile_raw: dict[str, Any]) -> list[str]:
    """Automatic checks on one analysed page (a ``pipeline.PageResult``).

    These only point the reviewer at pages worth a closer look; they never pass or
    fail a document on their own."""
    cfg = settings(profile_raw)
    flags: list[str] = []
    opt, o = page.opt, page.ocr
    if page.facts.separator is None and page.facts.is_blank:
        flags.append("blank page")
    skew = abs(float(getattr(opt, "skew_deg", 0.0) or 0.0))
    if skew > float(cfg["max_skew_deg"]):
        flags.append(f"skewed {skew:.1f}°")
    if opt.low_dpi:
        flags.append(f"low resolution ({page.source.dpi:.0f} dpi)")
    min_conf = float((profile_raw.get("ocr") or {}).get("min_confidence", 60))
    if o is not None and o.words and o.confidence < min_conf:
        flags.append(f"low OCR confidence ({o.confidence:.0f})")
    if o is not None and not o.words and not page.facts.is_blank:
        flags.append("no text found")
    if cfg["require_colour"] and page.source.image.mode in ("1", "L", "LA", "I", "I;16"):
        flags.append("scanned without colour (signature and stamp colours cannot be checked)")
    return flags


# -- preparing the QC queue -------------------------------------------------------
def prepare(documents: list[dict[str, Any]], pages: list[dict[str, Any]], profile_raw: dict[str, Any],
            job_id: str) -> dict[str, Any]:
    """The QC part of ``plan.json``: which documents the reviewer must check.

    ``documents`` are ``{"pages": [0-based], "doctype", "classification"}`` in output
    order (the operator's layout, or the automatic split); ``pages`` are the page views
    of ``plan.json`` with their ``qc_flags``."""
    cfg = settings(profile_raw)
    docs = []
    for d in documents:
        if not d.get("pages"):
            continue
        flagged = [p + 1 for p in d["pages"] if p < len(pages) and pages[p].get("qc_flags")]
        docs.append({"pages": list(d["pages"]), "doctype": d.get("doctype", ""),
                     "classification": d.get("classification", ""), "flagged_pages": flagged,
                     "selected": False, "why": ""})
    n = len(docs)
    if cfg["mode"] == "full":
        for d in docs:
            d["selected"], d["why"] = True, "full review"
    else:
        want = max(1, math.ceil(n * int(cfg["sample_percent"]) / 100)) if n else 0
        for d in docs:
            if d["flagged_pages"]:
                d["selected"], d["why"] = True, "flagged by automatic checks"
        rest = [i for i, d in enumerate(docs) if not d["selected"]]
        picked = sum(1 for d in docs if d["selected"])
        # Seeded by the job id: the same batch always gives the same sample (reproducible
        # for an auditor), different batches give different samples.
        for i in sorted(random.Random(job_id).sample(rest, max(0, min(len(rest), want - picked)))):
            docs[i]["selected"], docs[i]["why"] = True, "random sample"
    return {"mode": cfg["mode"], "configured_mode": cfg["mode"], "sample_percent": int(cfg["sample_percent"]),
            "documents": docs, "results": {}, "escalated": False}


def selection_text(q: dict[str, Any]) -> str:
    docs = q["documents"]
    sel = sum(1 for d in docs if d["selected"])
    if q["mode"] == "full":
        return f"all {len(docs)} document(s) to be checked" + (" (escalated after a failed sample)" if q.get("escalated") else "")
    flagged = sum(1 for d in docs if d["why"] == "flagged by automatic checks")
    return (f"{sel} of {len(docs)} document(s) to be checked: {q['sample_percent']}% sample"
            + (f", including {flagged} with flagged pages" if flagged else ""))


def held_event(q: dict[str, Any], actor: dict[str, str], profile_name: str) -> dict[str, Any]:
    flagged = sorted({p for d in q["documents"] for p in d["flagged_pages"]})
    return revlog.event(
        revlog.QC_HELD, actor, f"waiting for quality control: {selection_text(q)}",
        mode=q["mode"], samplePercent=q["sample_percent"] if q["mode"] == "sample" else None,
        documents=len(q["documents"]), selected=sum(1 for d in q["documents"] if d["selected"]),
        flaggedPages=",".join(map(str, flagged)) or None, profile=profile_name)


def checks_event(pages: list[dict[str, Any]], actor: dict[str, str]) -> dict[str, Any]:
    flagged = [(p["index"] + 1, p["qc_flags"]) for p in pages if p.get("qc_flags")]
    detail = (f"automatic checks flagged {len(flagged)} of {len(pages)} page(s)" if flagged
              else f"automatic checks found nothing on {len(pages)} page(s)")
    return revlog.event(revlog.QC_CHECKS, actor, detail,
                        flags="; ".join(f"p{n}: {', '.join(f)}" for n, f in flagged) or None)


# -- the reviewer's decision ---------------------------------------------------------
def validate_decision(q: dict[str, Any], decision: dict[str, Any]) -> None:
    """Raise ValueError unless the decision can be applied to this QC state."""
    results = decision.get("results") or {}
    n = len(q["documents"])
    for k, r in results.items():
        if not str(k).isdigit() or int(k) >= n:
            raise ValueError(f"unknown document {k}")
        if r.get("result") not in ("pass", "fail"):
            raise ValueError("each checked document must pass or fail")
        if r["result"] == "fail" and not str(r.get("reason") or "").strip():
            raise ValueError(f"document {int(k) + 1}: write why it failed")
    missing = [i + 1 for i, d in enumerate(q["documents"]) if d["selected"] and str(i) not in results]
    fails = [k for k, r in results.items() if r["result"] == "fail"]
    route = decision.get("route") or ""
    if route and route not in ROUTES:
        raise ValueError("route must be separation or rescan")
    if fails:
        if not route and (q["mode"] == "full"):
            raise ValueError("a document failed: choose 'back to separation' or 'rescan'")
        return  # in sample mode a failure without a route escalates to full review
    if missing:
        raise ValueError(f"check document(s) {', '.join(map(str, missing))} first")


def outcome(q: dict[str, Any], decision: dict[str, Any]) -> str:
    """release | escalate | separation | rescan"""
    fails = any(r["result"] == "fail" for r in (decision.get("results") or {}).values())
    if not fails:
        return "release"
    route = decision.get("route") or ""
    if route:
        return route
    return "escalate"


def escalate(q: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """A failed sample: every document must now be checked. Results so far are kept."""
    out = {**q, "mode": "full", "escalated": True,
           "results": {**q.get("results", {}), **_stamped(decision)}}
    out["documents"] = [{**d, "selected": True, "why": d["why"] or "full review after a failed sample"}
                        for d in q["documents"]]
    return out


def _stamped(decision: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(k): {"result": r["result"], "reason": str(r.get("reason") or "").strip(),
                     "by": decision.get("by", ""), "at": decision.get("at", "")}
            for k, r in (decision.get("results") or {}).items()}


def reviewer(decision: dict[str, Any]) -> dict[str, str]:
    return revlog.user_from_decision(decision)


def escalated_event(q: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    failed = [(int(k) + 1, r.get("reason", "")) for k, r in (decision.get("results") or {}).items() if r["result"] == "fail"]
    return revlog.event(
        revlog.QC_ESCALATED, reviewer(decision),
        "sample failed, the whole batch goes to full review: "
        + "; ".join(f"document {n}: {why}" for n, why in failed),
        at=decision.get("at") or None, failedDocuments=",".join(str(n) for n, _ in failed), note=decision.get("note"))


def returned_events(q: dict[str, Any], decision: dict[str, Any], route: str) -> list[dict[str, Any]]:
    """Batch-level log entries when QC sends a batch back (kept in plan.json / the QC report)."""
    who = reviewer(decision)
    evs = [revlog.event(revlog.QC_FAILED, who, f"document {int(k) + 1} failed quality control: {r.get('reason', '')}",
                        at=decision.get("at") or None, document=int(k) + 1, reason=r.get("reason"))
           for k, r in sorted((decision.get("results") or {}).items(), key=lambda kv: int(kv[0])) if r["result"] == "fail"]
    action = revlog.QC_RETURNED if route == "separation" else revlog.QC_REJECTED
    text = "sent back to the separation screen" if route == "separation" else "rejected for rescanning; batch moved to the error folder"
    evs.append(revlog.event(action, who, text, at=decision.get("at") or None, note=decision.get("note")))
    return evs


def document_records(q: dict[str, Any], decision: dict[str, Any], separation_by: str = "") -> list[dict[str, Any]]:
    """Per output document: its QC result and the log entry that goes into its PDF
    (after the separation steps, before assembly and the timestamp)."""
    results = {**q.get("results", {}), **_stamped(decision)}
    who = reviewer(decision)
    checked = [k for k in results if results[k]["result"] == "pass"]
    out = []
    for i, d in enumerate(q["documents"]):
        r = results.get(str(i))
        common = dict(mode=q["mode"], escalated="true" if q.get("escalated") else None,
                      flaggedPages=",".join(map(str, d["flagged_pages"])) or None,
                      separationBy=separation_by or None, note=decision.get("note"))
        if r is not None:
            ev = revlog.event(revlog.QC_PASSED, who, "checked against the paper original: passed"
                              + (f" ({d['why']})" if d["why"] else ""),
                              at=decision.get("at") or None, result="pass", checked="true", **common)
            rec = {"result": "pass", "checked": True, "by": r.get("by") or who.get("id", ""), "at": r.get("at", ""),
                   "why": d["why"]}
        else:
            ev = revlog.event(revlog.QC_PASSED, who,
                              f"not in the sample; batch passed on its sample of {len(checked)} of "
                              f"{len(q['documents'])} document(s) ({q['sample_percent']}%)",
                              at=decision.get("at") or None, result="pass", checked="false", **common)
            rec = {"result": "pass", "checked": False, "by": who.get("id", ""), "at": decision.get("at", ""),
                   "why": "not in the sample"}
        out.append({**rec, "mode": q["mode"], "flagged_pages": d["flagged_pages"], "events": [ev]})
    return out
