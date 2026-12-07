"""Quality control (optional per profile): sample selection, decisions, watcher flow."""

import json
import shutil

import pytest

from ccocr import qc, review
from ccocr.profile import ProfileError, load_profile
from ccocr.watcher import WatchConfig, WatchedFolder, Watcher


def _docs(n, flagged=()):
    pages = [{"index": i, "qc_flags": ["blank page"] if i in flagged else []} for i in range(n)]
    return [{"pages": [i], "doctype": "invoice"} for i in range(n)], pages


def test_off_by_default_and_validated():
    assert load_profile(None).raw["qc"]["mode"] == "off"
    assert not qc.enabled(load_profile(None).raw)
    with pytest.raises(ProfileError):
        load_profile({"qc": {"mode": "sometimes"}})
    with pytest.raises(ProfileError):
        load_profile({"qc": {"mode": "sample", "sample_percent": 0}})


def test_sample_includes_flagged_documents_and_is_reproducible():
    docs, pages = _docs(30, flagged={7})
    raw = {"qc": {"mode": "sample", "sample_percent": 10}}
    q = qc.prepare(docs, pages, raw, "job-1")
    sel = [i for i, d in enumerate(q["documents"]) if d["selected"]]
    assert len(sel) == 3 and 7 in sel
    assert q["documents"][7]["why"] == "flagged by automatic checks"
    assert qc.prepare(docs, pages, raw, "job-1") == q
    assert "3 of 30" in qc.selection_text(q)
    # small batches still get one document checked
    d1, p1 = _docs(2)
    assert sum(d["selected"] for d in qc.prepare(d1, p1, raw, "j")["documents"]) == 1


def test_full_mode_selects_everything():
    docs, pages = _docs(4)
    q = qc.prepare(docs, pages, {"qc": {"mode": "full"}}, "j")
    assert all(d["selected"] for d in q["documents"])


def test_decision_rules():
    docs, pages = _docs(10)
    q = qc.prepare(docs, pages, {"qc": {"mode": "sample", "sample_percent": 20}}, "j")
    sel = [str(i) for i, d in enumerate(q["documents"]) if d["selected"]]
    with pytest.raises(ValueError, match="first"):
        qc.validate_decision(q, {"results": {sel[0]: {"result": "pass"}}})
    with pytest.raises(ValueError, match="why"):
        qc.validate_decision(q, {"results": {sel[0]: {"result": "fail", "reason": " "}}})
    ok = {"results": {k: {"result": "pass"} for k in sel}}
    qc.validate_decision(q, ok)
    assert qc.outcome(q, ok) == "release"
    # a failed sample escalates to full review, keeping the results given so far
    failed = {"by": "rev", "results": {sel[0]: {"result": "fail", "reason": "page cut off"}, sel[1]: {"result": "pass"}}}
    qc.validate_decision(q, failed)
    assert qc.outcome(q, failed) == "escalate"
    q2 = qc.escalate(q, failed)
    assert q2["mode"] == "full" and q2["escalated"] and all(d["selected"] for d in q2["documents"])
    assert q2["results"][sel[0]]["reason"] == "page cut off"
    # in full review a failure needs a route
    with pytest.raises(ValueError, match="separation"):
        qc.validate_decision(q2, {"results": {str(i): {"result": "fail" if i == 0 else "pass", "reason": "x"} for i in range(10)}})
    assert qc.outcome(q2, {"route": "rescan", "results": {"0": {"result": "fail", "reason": "x"}}}) == "rescan"


def test_document_records_name_reviewer_and_sample():
    docs, pages = _docs(3)
    q = qc.prepare(docs, pages, {"qc": {"mode": "sample", "sample_percent": 10}}, "j")
    k = next(str(i) for i, d in enumerate(q["documents"]) if d["selected"])
    recs = qc.document_records(q, {"by": "rev", "name": "Rea", "at": "2026-12-07T10:00:00+01:00",
                                   "results": {k: {"result": "pass"}}}, "ana")
    assert [r["checked"] for r in recs].count(True) == 1
    for r in recs:
        (ev,) = r["events"]
        assert ev["action"] == "qc-passed" and ev["actor"] == {"type": "user", "id": "rev", "name": "Rea", "auth": "local"}
        assert ev["params"]["separationBy"] == "ana"
    assert "not in the sample" in next(r for r in recs if not r["checked"])["events"][0]["detail"]


# -- watcher, with real analysis ------------------------------------------------------
needs_ocr = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")


def _watcher(tmp_path, *, auto_accept=True, mode="full", percent=10):
    prof = load_profile({"timestamp": {"mode": "none"}, "split": {"auto_accept": auto_accept},
                         "qc": {"mode": mode, "sample_percent": percent}})
    cfg = WatchConfig(root=tmp_path, folders=[WatchedFolder(tmp_path / "in", tmp_path / "out", prof)], stable_polls=3)
    return Watcher(cfg, log=lambda m: None)


def _drop(tmp_path):
    from synth import demo_batch

    demo_batch(tmp_path / "in" / "batch.tif")
    (tmp_path / "in" / "batch.tif.done").write_bytes(b"")


def _plan(tmp_path):
    job = next((tmp_path / "review").iterdir())
    return job, review.read_json(job / review.PLAN)


def _status(w):
    return w.db.execute("SELECT status FROM batches").fetchone()[0]


@needs_ocr
def test_auto_accepted_batch_waits_for_qc_then_passes_with_qc_in_the_log(tmp_path):
    w = _watcher(tmp_path)
    _drop(tmp_path)
    w.poll_once()
    job, plan = _plan(tmp_path)
    assert plan["status"] == "qc" and len(plan["qc"]["documents"]) == 2 and _status(w) == "waiting-qc"
    assert not list((tmp_path / "out").glob("*.pdf"))
    acts = [e["action"] for e in plan["events"]]
    assert acts[-3:] == ["qc-checks", "split-auto-accepted", "held-for-qc"]
    review.write_json(job / qc.DECISION, {"by": "rea", "name": "Rea", "role": "QC reviewer", "at": "2026-12-07T10:00:00+01:00",
                                          "results": {"0": {"result": "pass"}, "1": {"result": "pass"}}})
    w.poll_once()
    assert not job.exists() and _status(w) == "done"
    assert len(list((tmp_path / "out").glob("*.pdf"))) == 2
    rep = json.loads(next((tmp_path / "out" / "_reports").glob("*.job-report.json")).read_text())
    assert rep["qc"]["reviewer"] == "rea" and rep["qc"]["checked"] == 2
    log = [e["action"] for e in rep["documents"][0]["revision_log"]]
    assert log.index("qc-passed") < log.index("document-assembled")
    assert log.count("split-auto-accepted") == 1
    assert "rea" in rep["documents"][0]["operators"]


@needs_ocr
def test_operator_confirmation_goes_to_qc_and_rescan_moves_batch_to_error(tmp_path):
    w = _watcher(tmp_path, auto_accept=False)
    _drop(tmp_path)
    w.poll_once()
    job, plan = _plan(tmp_path)
    assert plan["status"] == "ready" and _status(w) == "waiting-separation"
    docs = [{"pages": d["pages"], "doctype": d["doctype"]} for d in plan["documents"]]
    review.write_json(job / review.DECISION, {"action": "confirm", "by": "ana", "documents": docs})
    w.poll_once()
    _, plan = _plan(tmp_path)
    assert plan["status"] == "qc" and plan["separation"]["by"] == "ana" and _status(w) == "waiting-qc"
    assert [e["action"] for e in plan["events"]][-2:] == ["separation-confirmed", "held-for-qc"]
    assert not (job / review.TAKEN).exists()
    review.write_json(job / qc.DECISION, {"by": "rea", "route": "rescan",
                                          "results": {"0": {"result": "fail", "reason": "page 2 is cut off"}}})
    w.poll_once()
    assert not job.exists() and _status(w) == "rejected-qc"
    txt = (tmp_path / "error" / "batch.tif.error.txt").read_text()
    assert "quality control" in txt and "page 2 is cut off" in txt
    rej = json.loads(next((tmp_path / "out" / "_reports").glob("*.qc-rejected.json")).read_text())
    assert rej["revision_log"][-1]["action"] == "qc-rejected-for-rescan"
    assert not list((tmp_path / "out").glob("*.pdf"))


@needs_ocr
def test_failed_sample_escalates_and_back_to_separation(tmp_path):
    w = _watcher(tmp_path, auto_accept=False, mode="sample", percent=10)
    _drop(tmp_path)
    w.poll_once()
    job, plan = _plan(tmp_path)
    docs = [{"pages": d["pages"], "doctype": d["doctype"]} for d in plan["documents"]]
    review.write_json(job / review.DECISION, {"action": "confirm", "by": "ana", "documents": docs})
    w.poll_once()
    _, plan = _plan(tmp_path)
    k = next(str(i) for i, d in enumerate(plan["qc"]["documents"]) if d["selected"])
    review.write_json(job / qc.DECISION, {"by": "rea", "results": {k: {"result": "fail", "reason": "blurred"}}})
    w.poll_once()
    _, plan = _plan(tmp_path)
    assert plan["qc"]["mode"] == "full" and plan["qc"]["escalated"] and plan["status"] == "qc"
    assert "qc-escalated" in [e["action"] for e in plan["events"]]
    review.write_json(job / qc.DECISION, {"by": "rea", "route": "separation", "results": {
        "0": {"result": "fail", "reason": "wrong type"}, "1": {"result": "pass"}}})
    w.poll_once()
    _, plan = _plan(tmp_path)
    assert plan["status"] == "ready" and "qc" not in plan and plan["qc_returned"]["reasons"] == ["wrong type"]
    assert [e["action"] for e in plan["events"]][-1] == "qc-returned-to-separation"
    assert _status(w) == "waiting-separation"
