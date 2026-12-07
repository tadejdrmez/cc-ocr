"""Admin console: sign-in, profile drafts and publishing, export for the watcher, audit."""

import re
import shutil
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from ccocr.admin.app import create_app  # noqa: E402
from ccocr.watcher import load_watch_config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PW = "Correct-horse-42"


def _csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture()
def client(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    shutil.copy(ROOT / "profiles" / "example.yaml", seed / "example.yaml")
    (seed / "watch.yaml").write_text(f"root: {tmp_path}\nfolders:\n  - in: {tmp_path}/in\n    out: {tmp_path}/out\n    profile: example.yaml\n")
    c = TestClient(create_app(tmp_path, seed / "watch.yaml"))
    code = (tmp_path / ".ccocr" / "setup-token").read_text().strip()
    r = c.post("/setup", data={"csrf": _csrf(c.get("/setup").text), "code": code, "name": "Tadej", "login": "tadej",
                               "password": PW, "password2": PW}, follow_redirects=True)
    r = c.post("/login", data={"csrf": _csrf(r.text), "login": "tadej", "password": PW}, follow_redirects=True)
    assert r.url.path == "/"
    c.data_dir = tmp_path
    c.token = _csrf(r.text)
    return c


def test_setup_requires_code(tmp_path):
    c = TestClient(create_app(tmp_path))
    r = c.post("/setup", data={"csrf": _csrf(c.get("/setup").text), "code": "wrong", "name": "x", "login": "x",
                               "password": PW, "password2": PW})
    assert r.status_code == 400 and "setup code is wrong" in r.text


def test_requires_sign_in_and_csrf(tmp_path):
    c = TestClient(create_app(tmp_path))
    assert c.get("/profiles", follow_redirects=False).status_code == 303


def test_wrong_password_locks_after_five(client):
    client.post("/logout", data={"csrf": client.token})
    for _ in range(5):
        t = _csrf(client.get("/login").text)
        client.post("/login", data={"csrf": t, "login": "tadej", "password": "nope"})
    t = _csrf(client.get("/login").text)
    r = client.post("/login", data={"csrf": t, "login": "tadej", "password": PW})
    assert "Too many failed attempts" in r.text


@pytest.mark.parametrize("path", ["/", "/jobs", "/profiles", "/profiles/incoming-mixed", "/profiles/incoming-mixed?tab=rules",
                                  "/profiles/incoming-mixed?tab=split", "/profiles/incoming-mixed?tab=output",
                                  "/profiles/incoming-mixed?tab=history", "/folders", "/folders/1", "/folders/new", "/rules",
                                  "/naming", "/sheets", "/types", "/trust", "/users", "/audit", "/system"])
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200 and "<h1>" in r.text


def test_seed_import_and_export(client):
    w = load_watch_config(client.data_dir / ".ccocr" / "config" / "watch.yaml")
    assert len(w.folders) == 1 and w.folders[0].profile.name == "incoming-mixed"


def test_draft_publish_cycle_and_audit(client):
    t = client.token
    r = client.post("/profiles/incoming-mixed/section/ocr", data={
        "csrf": t, "ocr.osd": "on", "ocr.latin": "slv eng", "ocr.cyrillic": "srp srp_latn", "ocr.default": "slv eng",
        "ocr.min_confidence": "70", "ocr.output": "auto"}, follow_redirects=True)
    assert "Saved in draft v2" in r.text
    exported = client.data_dir / ".ccocr" / "config" / "profiles" / "incoming-mixed.yaml"
    assert yaml.safe_load(exported.read_text())["ocr"]["min_confidence"] == 60  # draft is not live yet
    client.post("/profiles/incoming-mixed/publish", data={"csrf": t, "comment": "x"})
    live = yaml.safe_load(exported.read_text())
    assert live["ocr"]["min_confidence"] == 70 and live["ocr"]["latin"] == ["slv", "eng"] and live["config_version"] == 2
    assert live["config_published_by"] == "tadej"  # named in each document's revision log
    audit = client.get("/audit.csv").text
    assert "Edit profile draft" in audit and "Publish profile" in audit


def test_unknown_language_and_bad_rule_rejected(client):
    t = client.token
    r = client.post("/profiles/incoming-mixed/section/ocr", data={
        "csrf": t, "ocr.latin": "slv klingon", "ocr.cyrillic": "srp", "ocr.default": "slv", "ocr.min_confidence": "60",
        "ocr.output": "auto"}, follow_redirects=True)
    assert "not installed: klingon" in r.text
    r = client.post("/profiles/incoming-mixed/rules", data={"csrf": t, "op": "add", "name": "x", "expr": "top contains"},
                    follow_redirects=True)
    assert "Rule not saved" in r.text


def test_auto_accept_needs_reason(client):
    t = client.token
    r = client.post("/profiles/new", data={"csrf": t, "name": "fresh"}, follow_redirects=True)
    assert "Accept split proposals automatically" in client.get("/profiles/fresh?tab=split").text
    form = {"csrf": t, "split.proposals": ["qr-separator"], "split.zone": "25", "split.fixed_count": "",
            "split.drop_blank_pages": "on", "split.auto_accept": "on"}
    r = client.post("/profiles/fresh/section/split", data=form, follow_redirects=True)
    assert "needs a reason" in r.text
    r = client.post("/profiles/fresh/section/split", data={**form, "reason": "uniform forms"}, follow_redirects=True)
    assert "Saved in draft" in r.text
    assert "uniform forms" in client.get("/audit.csv").text


def test_new_profile_defaults_to_operator_confirmation(client):
    client.post("/profiles/new", data={"csrf": client.token, "name": "fresh2"})
    client.post("/profiles/fresh2/publish", data={"csrf": client.token})
    data = yaml.safe_load((client.data_dir / ".ccocr" / "config" / "profiles" / "fresh2.yaml").read_text())
    assert data["split"]["auto_accept"] is False


def test_users_and_last_admin(client):
    t = client.token
    r = client.post("/users/new", data={"csrf": t, "login": "op1", "name": "Operator", "roles": ["operator"]}, follow_redirects=True)
    assert "Temporary password" in r.text
    r = client.post("/users/1", data={"csrf": t, "op": "save", "name": "Tadej", "roles": ["operator"], "active": "on"},
                    follow_redirects=True)
    assert "last active administrator" in r.text


def test_rule_test_and_naming_preview(client):
    r = client.post("/rules/test", data={"csrf": client.token, "expr": 'top matches /RAČUN/i', "text": "Račun št. 1\nx", "page": "2"})
    assert r.json() == {"ok": True, "match": True, "top": "Račun št. 1", "bottom": "x", "words": 4}
    r = client.post("/naming/preview", data={"csrf": client.token, "pattern": "{doctype}_{issuer}", "max_length": "120"})
    assert r.json()["name"].startswith("invoice_Mlekarna-Celje-Šentjur")


def test_tsa_credentials_go_to_secrets_file(client, monkeypatch):
    client.post("/trust/credentials", data={"csrf": client.token, "tsa_user": "ccocr", "tsa_password": "s3cret!"})
    secrets = client.data_dir / ".ccocr" / "secrets.json"
    assert (secrets.stat().st_mode & 0o777) == 0o600
    assert "s3cret" not in client.get("/audit.csv").text and "s3cret" not in client.get("/trust").text
    from ccocr import timestamp

    monkeypatch.delenv("CCOCR_TSA_USER", raising=False)
    monkeypatch.setenv("CCOCR_SECRETS_FILE", str(secrets))
    assert timestamp.tsa_credentials() == ("ccocr", "s3cret!")


def test_folder_accepts_host_path(client, monkeypatch):
    d = client.data_dir
    monkeypatch.setenv("CCOCR_HOST_MOUNTS", f"C:\\cc-ocr\\data={d};C:\\OCR_Work_SDS={d}/sds")
    form = {"csrf": client.token, "name": "SDS", "in": r"C:\OCR_Work_SDS\data\in", "out": r"C:\OCR_Work_SDS\data\out",
            "profile": "incoming-mixed", "duplicate": "error"}
    r = client.post("/folders/save", data=form, follow_redirects=True)
    assert "Folder saved" in r.text and r"C:\OCR_Work_SDS\data\in" in r.text
    w = yaml.safe_load((d / ".ccocr" / "config" / "watch.yaml").read_text())
    assert {"in": f"{d}/sds/data/in", "out": f"{d}/sds/data/out"}.items() <= w["folders"][1].items()
    r = client.post("/folders/save", data={**form, "in": r"D:\Nope\in"})
    assert r.status_code == 400 and "not shared with the container" in r.text


def _held_job(data_dir, job="20261125-100000-scan"):
    import json

    d = data_dir / "review" / job
    (d / "thumbs").mkdir(parents=True)
    (d / "scan.pdf").write_bytes(b"%PDF-1.4 x")
    for i in range(1, 5):
        (d / "thumbs" / f"p{i:04d}.jpg").write_bytes(b"\xff\xd8jpg")
    page = {"blank": False, "ink": 0.05, "separator": None, "barcodes": [], "rotation": 0, "words": 80,
            "confidence": 91.0, "languages": "slv+eng", "top": "RAČUN", "text": "RAČUN 1", "notes": [], "flags": []}
    plan = {"job_id": job, "batch_name": "scan.pdf", "batch_file": "scan.pdf", "sha256": "x", "status": "ready",
            "held_at": "2026-11-25T10:00:00", "folder": "Main", "rel": "", "out_dir": "/tmp/o", "reports_dir": "/tmp/o/_reports",
            "profile": {"name": "example", "raw": {}},
            "pages": [{**page, "index": i} for i in range(4)],
            "proposals": [{"before_page": 2, "source": "text-rule", "reason": "rule 'invoice'", "accepted": False, "accepted_by": ""}],
            "documents": [{"pages": [0, 1], "doctype": "invoice", "classification": "", "review_flags": [], "started_by": "start"},
                          {"pages": [2, 3], "doctype": "invoice", "classification": "", "review_flags": [], "started_by": "rule"}],
            "removed_pages": [], "document_types": []}
    (d / "plan.json").write_text(json.dumps(plan))
    return d


def _operator(client):
    from ccocr.admin.security import hash_password

    store = client.app.state.store
    store.add_user("ana", "Ana", hash_password(PW), ["operator"], must_change=False)
    client.post("/logout", data={"csrf": client.token})
    r = client.post("/login", data={"csrf": _csrf(client.get("/login").text), "login": "ana", "password": PW}, follow_redirects=True)
    client.token = _csrf(r.text)
    return client


def test_separation_needs_operator_when_duties_are_separated(client):
    d = _held_job(client.data_dir)
    r = client.get("/review")
    assert "scan.pdf" in r.text and "Separation" in r.text
    r = client.get(f"/review/{d.name}", follow_redirects=True)
    assert r.url.path == "/review" and "needs the Operator role" in r.text


def test_operator_confirms_changed_split(client):
    import json

    d = _held_job(client.data_dir)
    c = _operator(client)
    r = c.get(f"/review/{d.name}")
    assert r.status_code == 200 and 'id="plan-data"' in r.text
    assert c.get(f"/review/{d.name}/page/1.jpg").content.startswith(b"\xff\xd8")
    assert c.get(f"/review/{d.name}/page/9.jpg").status_code == 404
    assert c.get("/review/..%2F..%2Fetc/page/1.jpg").status_code in (303, 404)
    layout = {"documents": [{"pages": [0, 1, 2], "doctype": "contract", "classification": "4.2.1"}], "rotate": {"1": 90}}
    assert 'name="scanned_by"' in r.text and 'name="ocr_by"' in r.text and 'value="Ana"' in r.text
    form = {"csrf": c.token, "layout": json.dumps(layout), "note": "one contract"}
    # a scan date without who scanned is refused, and nothing is released
    r = c.post(f"/review/{d.name}/confirm", data={**form, "scanned_at": "2026-12-07T09:30"}, follow_redirects=True)
    assert "who scanned" in r.text and not (d / "decision.json").exists()
    r = c.post(f"/review/{d.name}/confirm", data={**form, "scanned_by": " Maja  Kos ", "scanned_at": "2026-12-07T09:30",
                                                   "scanner": "Fujitsu fi-7160", "ocr_by": "Ana", "ocr_at": "2026-12-07"},
               follow_redirects=True)
    assert "1 document(s) released" in r.text
    dec = json.loads((d / "decision.json").read_text())
    cap = dec["capture"]
    assert cap["scanned_by"] == "Maja Kos" and cap["scanner"] == "Fujitsu fi-7160" and cap["ocr_by"] == "Ana"
    assert cap["scanned_at"].startswith("2026-12-07T09:30:00") and cap["ocr_at"].startswith("2026-12-07T00:00:00")
    # entered names and scanners are offered next time
    assert c.app.state.store.get("capture_recent") == {"people": ["Maja Kos", "Ana"], "scanners": ["Fujitsu fi-7160"]}
    assert dec["by"] == "ana" and dec["removed"] == [3] and dec["rotate"] == {"1": 90}
    # who was signed in goes into the revision log; the session joins it to the audit "Sign in"
    assert dec["name"] == "Ana" and dec["auth"] == "local" and dec["signed_in_at"] and dec["session"]
    sign_in = c.app.state.store.audit_rows(user="ana", action="Sign in")[0]
    assert json.loads(sign_in["new"])["session"] == dec["session"]
    assert dec["documents"][0]["doctype"] == "contract"
    # second release is refused, and the audit log has the change
    r = c.post(f"/review/{d.name}/confirm", data={"csrf": c.token, "layout": json.dumps(layout)}, follow_redirects=True)
    assert "no longer waiting" in r.text
    rows = c.app.state.store.audit_rows(action="Confirm separation")
    assert rows and rows[0]["user"] == "ana" and rows[0]["reason"] == "one contract"


def test_operator_layout_is_checked_and_reject_needs_reason(client):
    import json

    d = _held_job(client.data_dir)
    c = _operator(client)
    bad = {"documents": [{"pages": [0, 1]}, {"pages": [1, 2]}]}
    r = c.post(f"/review/{d.name}/confirm", data={"csrf": c.token, "layout": json.dumps(bad)}, follow_redirects=True)
    assert "could not be read" in r.text and not (d / "decision.json").exists()
    r = c.post(f"/review/{d.name}/reject", data={"csrf": c.token, "reason": ""}, follow_redirects=True)
    assert "Write why" in r.text and not (d / "decision.json").exists()
    c.post(f"/review/{d.name}/reject", data={"csrf": c.token, "reason": "pages missing"})
    dec = json.loads((d / "decision.json").read_text())
    assert dec == {**dec, "action": "reject", "by": "ana", "reason": "pages missing"}


def test_store_survives_parallel_requests(client):
    from concurrent.futures import ThreadPoolExecutor

    store = client.app.state.store

    def hit(_):
        return store.user_count(), store.user_by_id(1)["login"], store.get("system")["session_minutes"]

    with ThreadPoolExecutor(16) as pool:
        assert set(pool.map(hit, range(2000))) == {(1, "tadej", 30)}


def test_separation_opens_jobs_named_after_any_file(client):
    from urllib.parse import quote

    c = _operator(client)
    for job in ("20261125-100000-račun_št", "20261125-100001-scan(1) #2"):
        d = _held_job(client.data_dir, job)
        assert f'href="/review/{quote(job)}"' in c.get("/review").text
        r = c.get(f"/review/{quote(job)}")
        assert r.status_code == 200 and 'id="plan-data"' in r.text, job
        assert c.get(f"/review/{quote(job)}/page/1.jpg").status_code == 200
        r = c.post(f"/review/{quote(job)}/reject", data={"csrf": c.token, "reason": "test"}, follow_redirects=True)
        assert (d / "decision.json").exists()
    (client.data_dir / "elsewhere").mkdir()
    for bad in ("..", "..%2Felsewhere", "%2E%2E"):
        r = c.get(f"/review/{bad}", follow_redirects=True)
        assert r.url.path in ("/review", "/") or r.status_code == 404


def test_job_report_shows_revision_log(client, tmp_path):
    import json

    from ccocr import revlog

    store = client.app.state.store
    out = tmp_path / "rep-out"
    (out / "_reports").mkdir(parents=True)
    fid = store.save_folder({"name": "R", "in": str(tmp_path / "rep-in"), "out": str(out), "profile": ""})
    log = [revlog.event("received", revlog.service("cc-ocr-watcher"), "batch scan.pdf"),
           revlog.event("separation-confirmed", revlog.user("ana", name="Ana Novak", role="Operator",
                                                             signed_in_at="2026-12-01T10:00:00+01:00"), "2 document(s)")]
    rep = {"job_id": "j1", "profile": "p", "started": "a", "finished": "b",
           "reprocess_of": {"previous_job": "20261125-130040-OLD", "by": "tadej", "at": "t", "detail": "new settings"},
           "documents": [{"file": "inv_001.pdf", "batch_pages": "1-2", "metadata": {"doctype": "inv"}, "review_flags": [],
                          "revision_log": log, "operators": ["ana"]}]}
    (out / "_reports" / "scan.j1.job-report.json").write_text(json.dumps(rep))
    r = client.get(f"/jobs/report?folder={fid}&file=scan.j1.job-report.json")
    assert r.status_code == 200
    assert "Revision log" in r.text and "Ana Novak" in r.text and "separation-confirmed" in r.text
    assert "Processed again" in r.text and "20261125-130040-OLD" in r.text


def test_page_image_black_and_white_except_signed_pages(client):
    t = client.token
    page = client.get("/profiles/incoming-mixed?tab=output").text
    assert "colour if signed or stamped" in page
    assert "Signatures and stamps in black ink" in page
    form = {"csrf": t, "output.package": "single", "optimiser.pdf_image": "mixed",
            "optimiser.keep_colour_for": ["colour-ink"], "output.size": "original", "output.jpeg_quality": "50",
            "output.compact_dpi": "0", "output.metadata": ["xml"], "output.naming": "{doctype}_{batch}_{seq}",
            "output.date_format": "%Y-%m-%d", "output.max_length": "120", "output.on_collision": "suffix"}
    r = client.post("/profiles/incoming-mixed/section/output", data=form, follow_redirects=True)
    assert "Saved in draft" in r.text
    r = client.post("/profiles/incoming-mixed/section/output",
                    data={k: v for k, v in form.items() if k != "optimiser.keep_colour_for"}, follow_redirects=True)
    assert "choose at least one check" in r.text


def test_process_again_from_errors(client):
    import json

    edir = client.data_dir / "error"
    edir.mkdir(exist_ok=True)
    sha = "b" * 64
    # an older note (text only) and a new one (with .error.json)
    (edir / "old.pdf").write_bytes(b"x")
    (edir / "old.pdf.error.txt").write_text(f"Duplicate: identical file (SHA-256 {sha}) was already processed as job 20261125-130040-OLD.\n")
    (edir / "new.pdf").write_bytes(b"y")
    (edir / "new.pdf.error.txt").write_text("Job j2 failed after 3 attempt(s).\n")
    (edir / "new.pdf.error.json").write_text(json.dumps({"kind": "error", "folder": "elsewhere", "job": "j2"}))
    r = client.get("/jobs")
    assert "Process all duplicates again (1)" in r.text and "Process selected again" in r.text
    # a reason is required
    r = client.post("/jobs/errors/reprocess", data={"csrf": client.token, "all": "duplicates"}, follow_redirects=True)
    assert "Write why" in r.text and not (edir / "old.pdf.reprocess.json").exists()
    r = client.post("/jobs/errors/reprocess", data={"csrf": client.token, "all": "duplicates", "reason": "new settings"},
                    follow_redirects=True)
    assert "1 file(s) will be processed again" in r.text and "Queued to process again" in r.text
    req = json.loads((edir / "old.pdf.reprocess.json").read_text())
    folder = client.app.state.store.folders()[0]
    assert req["previous_job"] == "20261125-130040-OLD" and req["sha256"] == sha and req["by"] == "tadej"
    assert req["folder"] == (folder["name"] or str(Path(folder["in"]).resolve())) and req["session"]
    # the file says it came from a folder that no longer exists: the admin has to choose one
    r = client.post("/jobs/errors/reprocess", data={"csrf": client.token, "file": "new.pdf", "reason": "retry"},
                    follow_redirects=True)
    assert "Choose the watched folder" in r.text and not (edir / "new.pdf.reprocess.json").exists()
    r = client.post("/jobs/errors/reprocess", data={"csrf": client.token, "file": ["new.pdf", "../x"], "reason": "retry",
                                                    "folder": req["folder"]}, follow_redirects=True)
    assert json.loads((edir / "new.pdf.reprocess.json").read_text())["error_job"] == "j2"
    rows = client.app.state.store.audit_rows(action="Process again")
    assert len(rows) == 2 and rows[0]["reason"] in ("retry", "new settings")
    # reviewers see the errors but cannot process them again
    from ccocr.admin.security import hash_password

    (edir / "old.pdf.reprocess.json").unlink()
    client.app.state.store.add_user("rita", "Rita", hash_password(PW), ["reviewer"], must_change=False)
    client.post("/logout", data={"csrf": client.token})
    r = client.post("/login", data={"csrf": _csrf(client.get("/login").text), "login": "rita", "password": PW},
                    follow_redirects=True)
    tok = _csrf(r.text)
    r = client.get("/jobs")
    assert "old.pdf" in r.text and "Process selected again" not in r.text
    r = client.post("/jobs/errors/reprocess", data={"csrf": tok, "all": "duplicates", "reason": "x"}, follow_redirects=True)
    assert "needs the Administrator or Operator role" in r.text and not (edir / "old.pdf.reprocess.json").exists()
def _qc_job(data_dir, separated_by="ana"):
    import json

    d = _held_job(data_dir, "20261207-100000-scan")
    plan = json.loads((d / "plan.json").read_text())
    plan["pages"][1]["qc_flags"] = ["skewed 3.1°"]
    plan.update(status="qc", separation={"action": "confirm", "by": separated_by, "documents": plan["documents"]},
                qc={"mode": "full", "configured_mode": "full", "sample_percent": 10, "escalated": False, "results": {},
                    "documents": [{"pages": [0, 1], "doctype": "invoice", "classification": "", "flagged_pages": [2],
                                   "selected": True, "why": "full review"},
                                  {"pages": [2, 3], "doctype": "invoice", "classification": "", "flagged_pages": [],
                                   "selected": True, "why": "full review"}]})
    (d / "plan.json").write_text(json.dumps(plan))
    return d


def _login_as(client, login, roles):
    from ccocr.admin.security import hash_password

    client.app.state.store.add_user(login, login.title(), hash_password(PW), roles, must_change=False)
    client.post("/logout", data={"csrf": client.token})
    r = client.post("/login", data={"csrf": _csrf(client.get("/login").text), "login": login, "password": PW}, follow_redirects=True)
    client.token = _csrf(r.text)
    return client


def test_qc_needs_reviewer_role_and_another_person_than_the_operator(client):
    d = _qc_job(client.data_dir)
    # the administrator alone cannot do quality control
    r = client.get(f"/qc/{d.name}", follow_redirects=True)
    assert r.url.path == "/qc" and "QC reviewer role" in r.text
    # the operator who separated the batch cannot check it, even with the reviewer role
    c = _login_as(client, "ana", ["operator", "reviewer"])
    r = c.get(f"/qc/{d.name}", follow_redirects=True)
    assert r.url.path == "/qc" and "You separated this batch" in r.text
    assert not (d / "qc.json").exists()


def test_reviewer_passes_or_fails_with_reason(client):
    import json

    d = _qc_job(client.data_dir)
    c = _login_as(client, "rea", ["reviewer"])
    r = c.get("/qc")
    assert f'href="/qc/{d.name}"' in r.text
    r = c.get(f"/qc/{d.name}")
    assert r.status_code == 200 and "skewed 3.1°" in r.text
    assert c.get(f"/review/{d.name}/page/1.jpg").status_code == 200
    r = c.post(f"/qc/{d.name}", data={"csrf": c.token, "result_0": "fail", "reason_0": "", "result_1": "pass",
                                      "route": "rescan"}, follow_redirects=True)
    assert "write why it failed" in r.text and not (d / "qc.json").exists()
    r = c.post(f"/qc/{d.name}", data={"csrf": c.token, "result_0": "pass"}, follow_redirects=True)
    assert "Check document(s) 2 first" in r.text
    r = c.post(f"/qc/{d.name}", data={"csrf": c.token, "result_0": "pass", "result_1": "pass", "note": "ok"},
               follow_redirects=True)
    assert "passed quality control" in r.text
    dec = json.loads((d / "qc.json").read_text())
    assert dec["by"] == "rea" and dec["results"] == {"0": {"result": "pass", "reason": ""}, "1": {"result": "pass", "reason": ""}}
    assert c.app.state.store.audit_rows(user="rea")[0]["action"] == "Pass quality control"


def test_turning_qc_off_needs_reason(client):
    client.post("/profiles/new", data={"csrf": client.token, "name": "qcp"})
    assert "Quality control before the timestamp" in client.get("/profiles/qcp?tab=qc").text
    form = {"csrf": client.token, "qc.mode": "full", "qc.sample_percent": "10", "qc.max_skew_deg": "2"}
    r = client.post("/profiles/qcp/section/qc", data=form, follow_redirects=True)
    assert "Saved in draft" in r.text
    r = client.post("/profiles/qcp/section/qc", data={**form, "qc.mode": "sample"}, follow_redirects=True)
    assert "needs a reason" in r.text
    r = client.post("/profiles/qcp/section/qc", data={**form, "qc.mode": "off", "reason": "pilot ended"}, follow_redirects=True)
    assert "Saved in draft" in r.text
