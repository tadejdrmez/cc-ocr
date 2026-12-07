"""Batch pipeline: import -> optimise -> split proposals -> OCR -> PDF/A -> output.

Order (spec chapter 8, steps 1-5, 9, 12): every page is OCR'd once, before
splitting, so that text rules can see its text; the same per-page text layer
is reused when documents are assembled. With auto-accept off, the watcher
stops after the analysis (see ``review.py``), the operator confirms the split
in the console, and the batch is finished with the operator's decision.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__, revlog
from .assemble import AssemblyPage, PdfaWarning, build_pdf, ocrmypdf_version, source_as_pdf
from .ingest import SourcePage, load_batch, sha256_file
from .naming import NamingError, build_name, input_name, unique_path
from .ocr import OsdResult, PageOcr, detect_osd, ocr_page, rotate_upright, tesseract_version
from .optimiser import OPTIMISER_VERSION, OptimisedPage, optimise
from .pades import add_document_timestamp, embed_files, verify_pdf
from .output import SidecarInput, build_manifest, build_sidecar, check_manifest, sha256_bytes, write_atomic
from .profile import Profile
from .rules import PageContext
from .separators import DocumentPlan, PageFacts, Proposal, SplitPlan, parse_payload, plan_split, read_barcodes
from .timestamp import TimestampError, timestamp, verify

Log = Callable[[str], None]


@dataclass
class PageResult:
    source: SourcePage
    opt: OptimisedPage
    facts: PageFacts
    osd: OsdResult | None = None
    rotation: int = 0
    ocr: PageOcr | None = None
    pdf_image: Any = None
    notes: list[str] = field(default_factory=list)


def _page_ranges(pages: list[int]) -> str:
    """0-based indexes -> '3-5,7' (1-based)."""
    out, start, prev = [], None, None
    for p in pages:
        n = p + 1
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ",".join(out)


def _analyse_page(sp: SourcePage, profile: Profile, n_pages: int, force_rotation: int | None = None) -> PageResult:
    """Optimise, read codes and OCR one page. ``force_rotation`` (degrees clockwise) replaces
    the OSD orientation, for pages the operator turned on the separation screen."""
    opt_cfg, ocr_cfg, split_cfg = profile["optimiser"], profile["ocr"], profile["split"]
    opt = optimise(sp.image, sp.dpi, opt_cfg)
    facts = PageFacts(index=sp.index, is_blank=opt.is_blank, ink_ratio=opt.ink_ratio)
    pr = PageResult(source=sp, opt=opt, facts=facts, pdf_image=opt.pdf_image)

    wants_codes = {"qr-separator", "barcode"} & set(split_cfg["proposals"])
    if wants_codes and not opt.is_blank:
        for fmt, text in read_barcodes(sp.image):
            code = parse_payload(text)
            if code is not None:
                facts.separator = code
            else:
                facts.barcodes.append((fmt, text))
    if facts.separator is not None or opt.is_blank:
        return pr  # separator sheets and blank pages are not OCR'd

    ocr_img = opt.ocr_image
    if force_rotation is not None:
        pr.rotation = force_rotation % 360
        if pr.rotation:
            ocr_img = rotate_upright(ocr_img, pr.rotation)
            pr.pdf_image = rotate_upright(opt.pdf_image, pr.rotation)
        pr.notes.append(f"rotated {pr.rotation} deg clockwise by the operator")
        if ocr_cfg.get("osd", True):
            pr.osd = detect_osd(ocr_img, opt.ocr_dpi)  # script only; the page is upright now
    elif ocr_cfg.get("osd", True):
        pr.osd = detect_osd(ocr_img, opt.ocr_dpi)
        if pr.osd and pr.osd.rotate and pr.osd.orientation_conf >= 1.5:
            pr.rotation = pr.osd.rotate
            ocr_img = rotate_upright(ocr_img, pr.rotation)
            pr.pdf_image = rotate_upright(opt.pdf_image, pr.rotation)
            pr.notes.append(f"rotated {pr.rotation} deg clockwise (OSD confidence {pr.osd.orientation_conf:.1f})")
        elif pr.osd is None:
            pr.notes.append("OSD unreliable (little text): default language set used")
    script = pr.osd.script if (pr.osd and pr.osd.script_conf >= 1.0) else None
    zone = float(split_cfg.get("zone", 0.25))
    pr.ocr = ocr_page(ocr_img, opt.ocr_dpi, script, ocr_cfg, zone)
    facts.context = PageContext(
        text=pr.ocr.text, top=pr.ocr.top, bottom=pr.ocr.bottom, page=sp.index + 1,
        words=pr.ocr.words, confidence=pr.ocr.confidence, first_page=sp.index == 0,
    )
    return pr


def analyse_batch(
    batch: Path, profile: Profile, *, workers: int | None = None, job_id: str = "", log: Log = lambda m: None,
    pages: list[SourcePage] | None = None,
) -> list[PageResult]:
    """Steps 1-3: load, optimise, read codes and OCR every page (no output yet)."""
    if pages is None:
        log(f"[{job_id}] {batch.name}: loading")
        pages = load_batch(batch)
    log(f"[{job_id}] {len(pages)} page(s); optimising and reading")
    workers = workers or max(1, min(len(pages), os.cpu_count() or 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda sp: _analyse_page(sp, profile, len(pages)), pages))


def split_plan(results: list[PageResult], profile: Profile, *, auto: bool) -> SplitPlan:
    known = {str(d).lower() for d in profile.raw.get("document_types", []) or []} or None
    return plan_split([r.facts for r in results], {**profile["split"], "auto_accept": auto}, profile.rules, known)


def apply_decision(plan: SplitPlan, decision: dict[str, Any], n_pages: int) -> SplitPlan:
    """Replace the proposed documents with the operator's (spec 3.2).

    ``decision["documents"]`` is a list of ``{"pages": [0-based...], "doctype", "classification"}``;
    pages in no document are removed. Proposals are marked accepted when the operator kept a
    split at that place and rejected otherwise.
    """
    by = str(decision.get("by") or "operator")
    docs: list[DocumentPlan] = []
    seen: set[int] = set()
    old_by_page = {p: d for d in plan.documents for p in d.pages}
    for d in decision.get("documents") or []:
        pages = [int(p) for p in d.get("pages") or []]
        if not pages:
            continue
        if any(p < 0 or p >= n_pages or p in seen for p in pages):
            raise ValueError("operator decision lists a page twice or a page outside the batch")
        seen.update(pages)
        old = old_by_page.get(pages[0])
        meta = dict(old.metadata) if old else {}
        for k in ("doctype", "classification"):
            if d.get(k):
                meta[k] = str(d[k])
        flags = sorted({f for p in pages if (o := old_by_page.get(p)) for f in o.review_flags})
        docs.append(DocumentPlan(pages=pages, metadata=meta, review_flags=flags, started_by=f"operator {by}"))
    if not docs:
        raise ValueError("operator decision has no documents")
    starts = {d.pages[0] for d in docs[1:]}
    proposals = [Proposal(p.before_page, p.source, p.reason, p.before_page in starts, by) for p in plan.proposals]
    removed = [{"page": p + 1, "why": f"removed by {by}"} for p in range(n_pages) if p not in seen]
    return SplitPlan(proposals=proposals, documents=docs, removed_pages=removed)


def analysed_event(results: list[PageResult], actor: dict[str, str], at: str | None = None) -> dict[str, Any]:
    ocrd = [r for r in results if r.ocr]
    return revlog.event(
        revlog.ANALYSED, actor,
        f"{len(results)} page(s) optimised and read; {len(ocrd)} OCR'd", at=at,
        pages=len(results), ocrPages=len(ocrd), blank=sum(1 for r in results if r.opt.is_blank),
        separators=sum(1 for r in results if r.facts.separator is not None),
        rotated=",".join(str(r.source.index + 1) for r in results if r.rotation) or None,
        engine=f"CC OCR {__version__}; optimiser {OPTIMISER_VERSION}; {tesseract_version()}",
    )


def split_event(plan: SplitPlan, profile: Profile, actor: dict[str, str]) -> dict[str, Any]:
    return revlog.event(
        revlog.SPLIT_PROPOSED, actor,
        f"{len(plan.documents)} document(s) proposed from {len(plan.proposals)} split proposal(s)",
        documents=len(plan.documents), proposals=len(plan.proposals), removedPages=len(plan.removed_pages),
        profile=profile.name, profileVersion=profile.raw.get("config_version"),
    )


def confirmed_event(decision: dict[str, Any], n_docs: int, n_removed: int) -> dict[str, Any]:
    rotated = ",".join(str(int(k) + 1) for k in sorted((decision.get("rotate") or {}), key=int))
    detail = f"separation confirmed on the separation screen: {n_docs} document(s)"
    if n_removed:
        detail += f", {n_removed} page(s) removed"
    return revlog.event(
        revlog.CONFIRMED, revlog.user_from_decision(decision), detail, at=decision.get("at") or None,
        documents=n_docs, proposedDocuments=decision.get("proposed_documents"), removedPages=n_removed,
        rotatedPages=rotated or None, note=decision.get("note"),
    )


def auto_accepted_event(profile: Profile, actor: dict[str, str]) -> dict[str, Any]:
    pv = profile.raw.get("config_version")
    return revlog.event(
        revlog.AUTO_ACCEPTED, actor,
        f"split accepted automatically as allowed by profile {profile.name}"
        + (f" v{pv}" if pv else "") + "; no operator confirmed this batch",
        profile=profile.name, profileVersion=pv, profilePublishedBy=profile.raw.get("config_published_by"))


def process_batch(
    batch: Path,
    profile: Profile,
    out_dir: Path,
    *,
    job_id: str | None = None,
    batch_name: str | None = None,
    workers: int | None = None,
    confirmed_by: str | None = None,
    reports_dir: Path | None = None,
    results: list[PageResult] | None = None,
    decision: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    actor: dict[str, str] | None = None,
    capture: dict[str, Any] | None = None,
    qc_docs: list[dict[str, Any]] | None = None,
    qc_summary: dict[str, Any] | None = None,
    log: Log = lambda m: None,
) -> dict[str, Any]:
    """Process one batch. ``results`` (from :func:`analyse_batch`) skips the analysis;
    ``decision`` (from the operator separation screen) replaces the automatic split.

    ``events`` are revision-log entries recorded before this call (batch received, analysis
    and operator steps of a held batch); ``actor`` is the CC OCR service running the job.
    Each document's metadata XML carries the whole log (see ``revlog.py``).

    ``capture`` holds who scanned the batch (and when, on which scanner) and who did the
    OCR (and when), as entered by a person; the operator's decision may carry it too
    (``decision["capture"]``). See :func:`revlog.clean_capture`.

    ``qc_docs`` (quality control, see ``qc.py``) has one record per planned document, in
    order: its QC result and the log entries that go into that document only."""
    started = datetime.now(timezone.utc).astimezone()
    job_id = job_id or started.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    out_dir.mkdir(parents=True, exist_ok=True)
    batch_name = batch_name or batch.name
    batch_stem = Path(batch_name).stem
    batch_sha = sha256_file(batch)
    svc = actor or revlog.service()
    events = list(events or [])
    if not any(e["action"] == revlog.RECEIVED for e in events):
        events.append(revlog.event(revlog.RECEIVED, svc, f"batch {batch_name}", at=started.isoformat(timespec="seconds"),
                                   file=batch_name, sha256=batch_sha, bytes=batch.stat().st_size, job=job_id))
    if results is None:
        results = analyse_batch(batch, profile, workers=workers, job_id=job_id, log=log)
        events.append(analysed_event(results, svc))

    plan = split_plan(results, profile, auto=confirmed_by is None)
    if not any(e["action"] == revlog.SPLIT_PROPOSED for e in events):
        events.append(split_event(plan, profile, svc))
    if decision is not None:
        plan = apply_decision(plan, decision, len(results))
        if not any(e["action"] == revlog.CONFIRMED for e in events):
            events.append(confirmed_event(decision, len(plan.documents), len(plan.removed_pages)))
    elif confirmed_by is not None:
        events.append(revlog.event(revlog.CONFIRMED, revlog.user(confirmed_by), "separation confirmed"))
    elif not any(e["action"] == revlog.AUTO_ACCEPTED for e in events):
        events.append(auto_accepted_event(profile, svc))
    if capture is None and decision is not None:
        capture = decision.get("capture")
    capture = revlog.clean_capture(capture) if capture else {}
    if capture and not any(e["action"] in (revlog.SCANNED, revlog.OCR_DONE) for e in events):
        declared_by = str((decision or {}).get("by") or confirmed_by or svc.get("hostUser") or svc.get("id") or "")
        scanned, ocr = revlog.capture_events(capture, declared_by=declared_by)
        events = scanned + events + ocr
    log(f"[{job_id}] {len(plan.documents)} document(s) from {len(plan.proposals)} split proposal(s)")

    versions = {
        "cc-ocr": __version__,
        "optimiser": OPTIMISER_VERSION,
        "tesseract": tesseract_version(),
        "ocrmypdf": ocrmypdf_version(),
    }
    out_cfg, ts_cfg, ocr_cfg = profile["output"], profile["timestamp"], profile["ocr"]
    min_conf = float(ocr_cfg.get("min_confidence", 60))
    package = out_cfg.get("package", "single")
    single = package == "single"
    want_xml = bool({"xml", "sidecar-xml"} & set(out_cfg.get("metadata", [])))
    pdfa = ocr_cfg.get("output") or "auto"
    if pdfa == "auto" or (single and want_xml and pdfa != "pdfa-3"):
        # Embedding the metadata XML needs PDF/A-3 (associated files).
        pdfa = "pdfa-3" if single else "pdfa-2"
    # Without an operator decision (confirmed_by) the proposals are applied as they are,
    # and every report and XML says so ("auto-accepted").
    auto = confirmed_by is None
    documents_report: list[dict[str, Any]] = []
    # One document and no separator sheet: the output keeps the scanned file's name.
    keep_name = (
        bool(out_cfg.get("keep_input_name", True))
        and len(plan.documents) == 1
        and not any(r.facts.separator is not None for r in results)
    )
    warnings: list[str] = []

    # Documents are written to a staging folder and moved into out/ only when the whole
    # batch succeeded. A failure (e.g. TSA unreachable) leaves nothing half-done in out/;
    # the watcher retries the batch later and finally moves it to error/.
    required_ts = bool(ts_cfg.get("required", True)) and ts_cfg.get("mode") != "none"
    stage = out_dir / f".staging-{job_id}"
    stage.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="ccocr-src-"))
    # Reuse the scan's own pages (no re-encoding) where the page keeps its original image:
    # every page with 'original', the signed/stamped pages with 'mixed'.
    source_pdf = (
        source_as_pdf(batch, workdir, len(results))
        if profile["optimiser"].get("pdf_image", "original") in ("original", "mixed") else None
    )
    try:
        for seq, doc in enumerate(plan.documents, start=1):
            doc_pages = [results[i] for i in doc.pages]
            meta: dict[str, str] = {
                "doctype": doc.metadata.get("doctype") or profile["document_type"],
                "classification": doc.metadata.get("classification") or profile["classification"] or "",
                "profile": profile.name,
                "batch": batch_stem,
                "seq": f"{seq:03d}",
                "date": started.strftime(out_cfg.get("date_format", "%Y-%m-%d")),
                "pages": str(len(doc_pages)),
                **{k: v for k, v in doc.metadata.items() if k not in {"doctype", "classification"}},
            }
            flags = list(doc.review_flags)
            low = [r.source.index + 1 for r in doc_pages if r.ocr and r.ocr.words and r.ocr.confidence < min_conf]
            if low:
                flags.append(f"low OCR confidence on batch page(s) {', '.join(map(str, low))}")
            lowdpi = [r.source.index + 1 for r in doc_pages if r.opt.low_dpi]
            if lowdpi:
                flags.append(f"resolution below minimum on batch page(s) {', '.join(map(str, lowdpi))}")

            naming = out_cfg.get("naming", "{doctype}_{batch}_{seq}")
            base = input_name(batch_name, max_length=int(out_cfg.get("max_length", 120))) if keep_name else ""
            name_source = "input file" if base else "pattern"
            if not base:
                try:
                    base = build_name(naming, meta, max_length=int(out_cfg.get("max_length", 120)))
                except NamingError as e:
                    flags.append(f"naming: {e}; fallback name used")
                    base = build_name("{doctype}_{batch}_{seq}", meta)
            exts = (".pdf",) if single else (".pdf", ".xml", ".manifest.xml", ".tsr")
            base = unique_path(out_dir, base, exts, out_cfg.get("on_collision", "suffix"))

            pdf_path = stage / f"{base}.pdf"
            tmp_pdf = stage / f".{base}.pdf.part"
            asm = [
                # Pages without OCR (blank pages kept because drop_blank_pages is off) get no text layer.
                AssemblyPage(image=r.pdf_image, dpi=r.opt.pdf_dpi, text_pdf=r.ocr.text_pdf if r.ocr else b"",
                             source_pdf=source_pdf if r.opt.pdf_is_original else None,
                             source_index=r.source.index, rotation=r.rotation)
                for r in doc_pages
            ]
            if not any(r.ocr is not None for r in doc_pages):
                warnings.append(f"document {seq} has no OCR'd pages; skipped")
                continue
            langs = sorted({r.ocr.languages for r in doc_pages if r.ocr})
            images: list = []
            try:
                images = build_pdf(asm, tmp_pdf, title=base, pdfa=pdfa, size=out_cfg.get("size", "original"),
                                   jpeg_quality=int(out_cfg.get("jpeg_quality", 50)),
                                   compact_dpi=float(out_cfg.get("compact_dpi", 0) or 0))
                pdfa_status = "converted"
            except PdfaWarning as w:
                pdfa_status = "written; PDF/A validity not confirmed"
                flags.append(f"PDF/A conversion warning: {w}")
            qc_rec = qc_docs[seq - 1] if qc_docs and seq - 1 < len(qc_docs) else None
            doc_events = list(qc_rec["events"]) if qc_rec else []
            doc_events += [revlog.event(
                revlog.ASSEMBLED, svc, f"searchable {pdfa.upper()} with {len(asm)} page(s) from batch pages {_page_ranges(doc.pages)}",
                pdfa=pdfa, status=pdfa_status, pages=len(asm), batchPages=_page_ranges(doc.pages),
                pageImage=profile["optimiser"]["pdf_image"], size=out_cfg.get("size", "original"),
                rotated=",".join(str(r.source.index + 1) for r in doc_pages if r.rotation) or None,
                # mixed: batch pages that kept the original scan (signature or stamp found)
                originalScanPages=(_page_ranges([r.source.index for r in doc_pages if r.opt.pdf_is_original]) or "none")
                if profile["optimiser"]["pdf_image"] == "mixed" else None,
            )]
            if want_xml:
                doc_events.append(revlog.event(
                    revlog.METADATA, svc,
                    "metadata XML embedded in the PDF (associated file)" if single
                    else "metadata XML written next to the PDF and listed in the hash manifest"))
            if ts_cfg.get("mode") != "none":
                doc_events.append(revlog.event(
                    revlog.TS_REQUESTED, svc,
                    "PAdES document timestamp over the whole PDF" if single else "RFC 3161 timestamp over the hash manifest",
                    tsa=ts_cfg.get("url") or ts_cfg.get("mode"), qualified=str(bool(ts_cfg.get("qualified"))).lower()))
            doc_log = events + doc_events
            confs = [r.ocr.confidence for r in doc_pages if r.ocr and r.ocr.words]
            mean_conf = round(sum(confs) / len(confs), 1) if confs else None
            scripts = sorted({(r.osd.script if r.osd else "unknown") for r in doc_pages})

            sidecar: bytes | None = None
            if want_xml:
                fields = [
                    {"name": k, "type": "text", "value": v, "source": "separator" if k in doc.metadata else "default"}
                    for k, v in meta.items()
                    if k not in {"profile", "seq", "pages", "batch"} and v
                ]
                sidecar = build_sidecar(
                    SidecarInput(
                        pdf_name=pdf_path.name,
                        # In single-file mode the XML lives inside the PDF, so it cannot carry
                        # the PDF's own hash; the document timestamp protects both instead.
                        pdf_sha256=None if single else sha256_bytes(tmp_pdf.read_bytes()),
                        page_count=len(asm), profile=profile.name,
                        validation_status="auto-accepted" if auto else "confirmed", validated_by="" if auto else confirmed_by,
                        validated_at=datetime.now(timezone.utc).astimezone(), doctype=meta["doctype"],
                        classification=meta["classification"], batch_name=batch_name, batch_sha256=batch_sha,
                        batch_pages=_page_ranges(doc.pages), fields=fields,
                        ocr_engine=f"OCRmyPDF {versions['ocrmypdf']} / {versions['tesseract']}",
                        languages=";".join(langs), scripts=",".join(scripts),
                        image=profile["optimiser"]["pdf_image"], pdfa=pdfa, mean_confidence=mean_conf,
                        revision_log=doc_log, profile_version=str(profile.raw.get("config_version") or ""),
                        profile_published_by=str(profile.raw.get("config_published_by") or ""),
                    )
                )

            ts_report: dict[str, Any] = {"mode": ts_cfg.get("mode")}
            xml_name = None
            manifest_name = None
            integrity: Any = "ok"
            if single:
                if sidecar is not None:
                    xml_name = f"{base}.xml"
                    embed_files(tmp_pdf, [(xml_name, sidecar, "application/xml", "CC OCR document metadata (urn:cc:ocr:metadata:1)")])
                if ts_cfg.get("mode") != "none":
                    try:
                        info = add_document_timestamp(tmp_pdf, ts_cfg)
                        ok, detail = verify_pdf(tmp_pdf, ts_cfg)
                        ts_report.update(kind="PAdES document timestamp (ETSI.RFC3161)", **info, verified=ok, verify_detail=detail)
                        if not info.get("qualified"):
                            ts_report["note"] = "NON-QUALIFIED timestamp (test/pilot)"
                    except Exception as e:  # noqa: BLE001
                        if required_ts:
                            raise TimestampError(f"document {seq}: timestamp failed: {e}") from e
                        flags.append(f"timestamp failed: {e}")
                        ts_report["error"] = str(e)
                    if required_ts and not ts_report.get("verified"):
                        raise TimestampError(f"document {seq}: timestamp did not verify: {ts_report.get('verify_detail')}")
                os.replace(tmp_pdf, pdf_path)
                pdf_sha = sha256_bytes(pdf_path.read_bytes())
            else:
                os.replace(tmp_pdf, pdf_path)
                pdf_bytes = pdf_path.read_bytes()
                pdf_sha = sha256_bytes(pdf_bytes)
                entries: list[tuple[str, str, bytes]] = [(pdf_path.name, "document", pdf_bytes)]
                if sidecar is not None:
                    xml_name = f"{base}.xml"
                    write_atomic(stage / xml_name, sidecar)
                    entries.append((xml_name, "metadata", sidecar))
                manifest = build_manifest(job_id, profile.name, datetime.now(timezone.utc).astimezone(), entries)
                manifest_path = stage / f"{base}.manifest.xml"
                manifest_name = manifest_path.name
                write_atomic(manifest_path, manifest)
                try:
                    ts = timestamp(manifest, ts_cfg)
                    if ts is not None:
                        tsr_path = stage / f"{base}.tsr"
                        write_atomic(tsr_path, ts.token)
                        ok, detail = verify(manifest_path, tsr_path, ts_cfg)
                        ts_report.update(
                            kind="RFC 3161 token over the hash manifest", file=tsr_path.name, gen_time=ts.gen_time,
                            serial=ts.serial, tsa=ts.tsa, qualified=ts.qualified, verified=ok, verify_detail=detail,
                        )
                        if not ts.qualified:
                            ts_report["note"] = "NON-QUALIFIED timestamp (test/pilot)"
                except (TimestampError, OSError) as e:
                    if required_ts:
                        raise TimestampError(f"document {seq}: timestamp failed: {e}") from e
                    flags.append(f"timestamp failed: {e}")
                    ts_report["error"] = str(e)
                if required_ts and ts_cfg.get("mode") != "none" and not ts_report.get("verified"):
                    raise TimestampError(f"document {seq}: timestamp did not verify: {ts_report.get('verify_detail')}")
                problems = check_manifest(manifest_path)
                integrity = "ok" if not problems else problems

            if ts_report.get("verified") or ts_report.get("gen_time"):
                doc_log = doc_log + [revlog.event(
                    revlog.TS_APPLIED, svc, "timestamp token received and verified" if ts_report.get("verified")
                    else "timestamp token received; verification failed",
                    genTime=ts_report.get("gen_time"), serial=ts_report.get("serial"), tsa=ts_report.get("tsa"),
                    verified=str(bool(ts_report.get("verified"))).lower())]
            documents_report.append(
                {
                    "seq": seq,
                    "file": pdf_path.name,
                    "name_from": name_source,
                    "package": package,
                    "metadata_xml": (f"embedded: {xml_name}" if single else xml_name) if xml_name else None,
                    "manifest": manifest_name,
                    "sha256": pdf_sha,
                    "batch_pages": _page_ranges(doc.pages),
                    "page_count": len(asm),
                    "started_by": doc.started_by,
                    "metadata": meta,
                    "languages": langs,
                    "scripts": scripts,
                    "mean_confidence": mean_conf,
                    "pdfa": {"type": pdfa, "status": pdfa_status},
                    # compact size: per page colour/grey decision and image size
                    "images": [i.note() for i in images],
                    "timestamp": ts_report,
                    "integrity": integrity,
                    "review_flags": flags,
                    "validation": "auto-accepted" if auto else f"confirmed by {confirmed_by}",
                    "qc": ({k: v for k, v in qc_rec.items() if k != "events"} if qc_rec else None),
                    # the embedded log plus the timestamp result (server-side copy, spec 9.1)
                    "revision_log": doc_log,
                    "operators": revlog.operators(doc_log),
                }
            )
            log(f"[{job_id}]   {pdf_path.name}  pages {_page_ranges(doc.pages)}  {'REVIEW: ' + '; '.join(flags) if flags else 'ok'}")

    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    for f in sorted(stage.iterdir()):
        if not f.name.startswith("."):
            os.replace(f, out_dir / f.name)
    shutil.rmtree(stage, ignore_errors=True)

    report = {
        "job_id": job_id,
        "batch": {"file": batch_name, "sha256": batch_sha, "pages": len(results), **({"capture": capture} if capture else {})},
        "profile": profile.name,
        "profile_version": profile.raw.get("config_version"),  # set when the admin console published it
        "profile_published_by": profile.raw.get("config_published_by"),
        "versions": versions,
        "started": started.isoformat(timespec="seconds"),
        "finished": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "pages": [
            {
                "page": r.source.index + 1,
                "dpi": r.source.dpi,
                "ink_ratio": r.opt.ink_ratio,
                "blank": r.opt.is_blank,
                "separator": r.facts.separator.raw if r.facts.separator else None,
                "barcodes": [t for _, t in r.facts.barcodes],
                "rotation": r.rotation,
                "script": r.osd.script if r.osd else None,
                "languages": r.ocr.languages if r.ocr else None,
                "confidence": r.ocr.confidence if r.ocr else None,
                "words": r.ocr.words if r.ocr else 0,
                "latin_search_words": r.ocr.search_twins if r.ocr else 0,
                "ocr_attempts": r.ocr.attempts if r.ocr else [],
                "optimiser": r.opt.steps,
                "page_image": "original" if r.opt.pdf_is_original else "black-and-white",
                "marks": r.opt.marks,
                "notes": r.notes,
            }
            for r in results
        ],
        "split": {
            "proposals": [asdict(p) for p in plan.proposals],
            "removed_pages": plan.removed_pages,
            "auto_accepted": auto,
            "operator": ({k: v for k, v in decision.items() if k != "documents"} if decision else None),
        },
        "documents": documents_report,
        "qc": qc_summary,
        "warnings": warnings,
    }
    again = next((e for e in events if e["action"] == revlog.REPROCESSED), None)
    if again:  # this job processes a batch again: link it to the earlier job (also in the revision log)
        report["reprocess_of"] = {**(again.get("params") or {}), "by": (again.get("actor") or {}).get("id", ""),
                                  "at": again["at"], "detail": again.get("detail", "")}
    reports = reports_dir or out_dir / "_reports"
    reports.mkdir(parents=True, exist_ok=True)
    report_path = reports / f"{batch_stem}.{job_id}.job-report.json"
    write_atomic(report_path, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    report["report_file"] = str(report_path)
    return report
