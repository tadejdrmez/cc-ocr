"""Hot-folder watcher (spec 2.4-2.6, 2.10.4).

Network shares do not deliver reliable file events, so folders are polled. A
file is taken only when its size and modification time have not changed for
``stable_polls`` polls and it can be opened for writing (scanner software
usually keeps it locked while writing), or when its marker file exists.

Folders dropped into an input folder are processed too: every supported file in
them (and in their subfolders) is a batch of its own, and its documents are
written to the same relative subfolder of the output folder. Emptied
subfolders are removed from the input folder once they have been quiet for a
while.

Folders under ``root``::

    processing/   batches being processed (moved here atomically)
    archive/      original batches, unchanged, kept for traceability
    review/       batches waiting for operator separation or quality control, one folder per job
                  (see review.py and qc.py)
    error/        batches that failed or were rejected, with an .error.txt (the reason) and an
                  .error.json (folder, job, SHA-256) next to them. "Process again" in the console
                  writes <file>.reprocess.json there; the watcher then processes the file again
                  in its folder, even if the same file was processed before, and moves the notes
                  to error/_reprocessed/<date>/.
    .ccocr/       state database (SHA-256 of every processed batch)
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import yaml

from .ingest import SUPPORTED, sha256_file
from . import qc, review
from . import revlog
from .pipeline import process_batch
from .profile import Profile, load_profile

IGNORED_SUFFIXES = {".tmp", ".part", ".crdownload", ".partial"}

# Notes next to a file in error/ (see the module docstring); the console reads and writes them too.
ERROR_TEXT = ".error.txt"
ERROR_INFO = ".error.json"
REPROCESS = ".reprocess.json"
NOTE_SUFFIXES = (ERROR_TEXT, ERROR_INFO, REPROCESS)
REPROCESSED_DIR = "_reprocessed"


def folder_key(folder: "WatchedFolder") -> str:
    """How a watched folder is named in error notes and reprocess requests."""
    return folder.name or str(folder.inbox)


@dataclass
class WatchedFolder:
    inbox: Path
    out: Path
    profile: Profile
    name: str = ""
    paused: bool = False
    # Per-folder overrides; None = use the global value of the watch config.
    stable_polls: int | None = None
    marker_suffix: str | None = None
    require_marker: bool | None = None
    retries: int | None = None
    file_types: tuple[str, ...] = ()  # e.g. (".pdf", ".tif"); empty = all supported types
    max_mb: float = 0  # 0 = no limit
    duplicate: str = "error"  # error (move to error/) | skip (delete silently is never done: moved to archive/) | reprocess


@dataclass
class WatchConfig:
    root: Path
    folders: list[WatchedFolder]
    poll_interval: float = 10.0
    stable_polls: int = 3
    marker_suffix: str = ".done"
    require_marker: bool = False
    retries: int = 3
    retry_backoff: float = 30.0
    source: Path | None = None  # file the config was read from (reloaded when it changes)


def load_watch_config(path: Path) -> WatchConfig:
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = path.parent
    root = (base / raw.get("root", ".")).resolve()
    remote = bool(raw.get("remote", False))
    folders = []
    for f in raw.get("folders", []):
        dup = f.get("duplicate", "error")
        if dup not in {"error", "skip", "reprocess"}:
            raise ValueError(f"folder {f.get('name') or f['in']}: duplicate must be error, skip or reprocess")
        folders.append(
            WatchedFolder(
                inbox=(base / f["in"]).resolve(),
                out=(base / f["out"]).resolve(),
                profile=load_profile(base / f["profile"]) if f.get("profile") else load_profile(None),
                name=str(f.get("name") or ""),
                paused=bool(f.get("paused", False)),
                stable_polls=f.get("stable_polls"),
                marker_suffix=f.get("marker_suffix"),
                require_marker=f.get("require_marker"),
                retries=f.get("retries"),
                file_types=tuple("." + t.lower().lstrip(".") for t in (f.get("file_types") or [])),
                max_mb=float(f.get("max_mb") or 0),
                duplicate=dup,
            )
        )
    if not folders:
        raise ValueError("watch config has no folders")
    return WatchConfig(
        root=root,
        folders=folders,
        # Remote folders over a tunnel: longer interval, more stable polls (spec 2.10.4).
        poll_interval=float(raw.get("poll_interval", 30 if remote else 10)),
        stable_polls=int(raw.get("stable_polls", 4 if remote else 3)),
        marker_suffix=raw.get("marker_suffix", ".done"),
        require_marker=bool(raw.get("require_marker", False)),
        retries=int(raw.get("retries", 3)),
        retry_backoff=float(raw.get("retry_backoff", 30)),
        source=path,
    )


def _candidate(p: Path, marker_suffix: str, file_types: tuple[str, ...] = ()) -> bool:
    if not p.is_file() or p.name.startswith((".", "~")):
        return False
    if p.suffix.lower() in IGNORED_SUFFIXES or p.name.endswith(marker_suffix):
        return False
    if file_types and p.suffix.lower() not in file_types:
        return False
    return p.suffix.lower() in SUPPORTED


def _walk(inbox: Path) -> list[Path]:
    """All entries below ``inbox``, skipping hidden/temporary folders (``.x``, ``~x``)."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(inbox):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "~")))
        found.extend(Path(dirpath) / f for f in sorted(filenames))
    return found


def _can_open_exclusively(p: Path) -> bool:
    try:
        with open(p, "r+b"):
            return True
    except OSError:
        return False


@dataclass
class _Seen:
    size: int
    mtime: float
    stable: int = 0


@dataclass
class Watcher:
    config: WatchConfig
    log: Callable[[str], None] = print
    _seen: dict[Path, _Seen] = field(default_factory=dict)
    _failures: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        r = self.config.root
        for d in ("processing", "archive", "error", "review", ".ccocr"):
            (r / d).mkdir(parents=True, exist_ok=True)
        for f in self.config.folders:
            f.inbox.mkdir(parents=True, exist_ok=True)
            f.out.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(r / ".ccocr" / "state.sqlite")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS batches (sha256 TEXT PRIMARY KEY, name TEXT, job_id TEXT, status TEXT, at TEXT)"
        )
        self.db.commit()

    # -- per-folder settings ------------------------------------------------
    def _opt(self, folder: WatchedFolder, name: str):  # noqa: ANN202
        v = getattr(folder, name)
        return getattr(self.config, name) if v is None else v

    # -- detection ---------------------------------------------------------
    def ready_files(self, folder: WatchedFolder) -> list[Path]:
        ready = []
        present = set()
        marker_suffix = self._opt(folder, "marker_suffix")
        stable_polls = self._opt(folder, "stable_polls")
        for p in _walk(folder.inbox):
            if not _candidate(p, marker_suffix, folder.file_types):
                continue
            present.add(p)
            marker = p.with_name(p.name + marker_suffix)
            if marker.exists():
                ready.append(p)
                continue
            if self._opt(folder, "require_marker"):
                continue
            st = p.stat()
            s = self._seen.get(p)
            if s and s.size == st.st_size and s.mtime == st.st_mtime and st.st_size > 0:
                s.stable += 1
            else:
                self._seen[p] = s = _Seen(st.st_size, st.st_mtime, 0)
            if s.stable >= stable_polls - 1 and _can_open_exclusively(p):
                ready.append(p)
        for p in list(self._seen):
            if p.is_relative_to(folder.inbox) and p not in present:
                del self._seen[p]
        return ready

    def _prune_empty_dirs(self, folder: WatchedFolder) -> None:
        """Remove emptied subfolders of the input folder (never the input folder itself).

        A folder is removed only when it has been unchanged for a while, so a
        folder that is still being copied (created first, files later) is left alone.
        """
        quiet = max(60.0, self.config.poll_interval * self._opt(folder, "stable_polls") * 2)
        now = time.time()
        # mtimes before anything is removed: removing a child touches its parent
        mtimes = {Path(dp): Path(dp).stat().st_mtime for dp, _d, _f in os.walk(folder.inbox)}
        for dirpath, dirnames, filenames in os.walk(folder.inbox, topdown=False):
            d = Path(dirpath)
            if d == folder.inbox or filenames or any((d / n).exists() for n in dirnames):
                continue
            try:
                if now - mtimes.get(d, now) >= quiet:
                    d.rmdir()
            except OSError:
                pass

    # -- processing --------------------------------------------------------
    def _move(self, src: Path, dest_dir: Path, name: str | None = None) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / (name or src.name)
        n = 2
        while dest.exists():
            dest = dest_dir / f"{dest.stem}_{n}{dest.suffix}"
            n += 1
        try:
            src.rename(dest)
        except OSError:  # different file system (e.g. share -> local disk)
            shutil.copy2(src, dest)
            if sha256_file(src) != sha256_file(dest):
                raise OSError(f"copy of {src} could not be verified")
            src.unlink()
        return dest

    def _record(self, digest: str, name: str, job_id: str, status: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO batches VALUES (?,?,?,?,?)", (digest, name, job_id, status, datetime.now().isoformat()))
        self.db.commit()

    def _to_error(self, src: Path, name: str, text: str, *, folder: str = "", rel: str = "", job_id: str = "",
                  digest: str = "", kind: str = "error", previous_job: str = "") -> Path:
        """Move a batch to error/ with the reason (.error.txt) and what "Process again" needs (.error.json)."""
        dest = self._move(src, self.config.root / "error", name)
        dest.with_name(dest.name + ERROR_TEXT).write_text(text, encoding="utf-8")
        info = {"file": name, "folder": folder, "rel": "" if rel in (".", None) else rel, "job": job_id,
                "sha256": digest, "kind": kind, "previous_job": previous_job, "at": revlog.now()}
        dest.with_name(dest.name + ERROR_INFO).write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
        return dest

    def handle(self, folder: WatchedFolder, path: Path, *, rel: Path | None = None,
               again: dict[str, Any] | None = None) -> None:
        """Process one batch. ``again`` is a "Process again" request from the console (the batch then
        comes from error/, ``rel`` is its subfolder, and an earlier identical batch is not a duplicate)."""
        root = self.config.root
        if rel is None:
            rel = path.parent.relative_to(folder.inbox) if path.parent != folder.inbox else Path()
        shown = (rel / path.name).as_posix()
        marker = path.with_name(path.name + self._opt(folder, "marker_suffix"))
        job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + path.stem[:20].replace(" ", "_")
        if folder.max_mb and path.stat().st_size > folder.max_mb * 1024 * 1024:
            self._to_error(path, path.name, f"File is larger than the folder limit of {folder.max_mb:g} MB.\n",
                           folder=folder_key(folder), rel=rel.as_posix(), kind="too-large")
            if marker.exists():
                marker.unlink()
            self._seen.pop(path, None)
            self.log(f"too large, moved to error/: {shown}")
            return
        work = self._move(path, root / "processing", f"{job_id}__{path.name}")
        if marker.exists():
            marker.unlink()
        self._seen.pop(path, None)
        digest = sha256_file(work)
        row = self.db.execute("SELECT job_id, status FROM batches WHERE sha256 = ?", (digest,)).fetchone()
        if row and row[1] == "done" and folder.duplicate != "reprocess" and again is None:
            if folder.duplicate == "skip":
                self._move(work, root / "archive" / "duplicates" / rel, path.name)
                self.log(f"duplicate skipped and archived: {shown} (job {row[0]})")
                return
            self._to_error(work, path.name,
                           f"Duplicate: identical file (SHA-256 {digest}) was already processed as job {row[0]}.\n"
                           "An Administrator or Operator can process it again: Jobs & logs, Errors, Process again.\n",
                           folder=folder_key(folder), rel=rel.as_posix(), job_id=job_id, digest=digest,
                           kind="duplicate", previous_job=row[0])
            self.log(f"duplicate skipped: {shown} (job {row[0]})")
            return
        svc = revlog.service("cc-ocr-watcher")
        received = []
        if again is not None:
            # Who asked, why, and which job this replaces: in the documents' revision log and the job report.
            prev = str(again.get("previous_job") or (row[0] if row else ""))
            received.append(revlog.event(
                revlog.REPROCESSED, revlog.user_from_decision(again),
                f"processed again from the error folder: {again.get('reason', '')}".rstrip(": "),
                at=str(again.get("at") or "") or None, previous_job=prev,
                previous_status=row[1] if row else "", earlier_error=again.get("error_job") or "",
                trigger="console"))
        elif row and row[1] == "done":  # folder setting "Process again" for repeated files
            received.append(revlog.event(
                revlog.REPROCESSED, svc, f"identical batch processed again (folder {folder_key(folder)} "
                "processes repeated files again)", previous_job=row[0], previous_status=row[1],
                trigger="folder-setting"))
        received.append(revlog.event(
            revlog.RECEIVED, svc, f"batch {shown} " + ("taken from the error folder for watched folder "
                                                       if again is not None else "picked up from watched folder ")
            + folder_key(folder), file=shown, sha256=digest, bytes=work.stat().st_size, folder=folder_key(folder),
            job=job_id))
        split = folder.profile["split"]
        needs_operator = bool(split.get("proposals")) and not split.get("auto_accept", False)
        if needs_operator or qc.enabled(folder.profile.raw):
            # Split proposals must be confirmed by an operator (spec 3.2): the batch is analysed
            # once and waits in review/<job>/ for the separation screen. Nothing is written to
            # the output folder until the operator releases it.
            job_dir, n = root / "review" / job_id, 2
            while job_dir.exists():  # same file name twice in one second
                job_dir, n = root / "review" / f"{job_id}-{n}", n + 1
            job_id = job_dir.name
            received[-1]["params"]["job"] = job_id
            job_dir.mkdir(parents=True)
            held = self._move(work, job_dir, path.name)
            try:
                view = review.hold(job_dir, folder.profile, job_id=job_id, batch_name=path.name, sha256=digest,
                                   out_dir=folder.out / rel, reports_dir=folder.out / "_reports",
                                   folder=folder.name or str(folder.inbox), rel=rel.as_posix(), log=self.log,
                                   events=received, actor=svc, direct_qc=not needs_operator)
            except Exception as e:  # noqa: BLE001
                self._to_error(held, path.name, f"Job {job_id} could not be prepared for separation.\n\n"
                               f"{traceback.format_exc()}", folder=folder_key(folder), rel=rel.as_posix(),
                               job_id=job_id, digest=digest)
                review.remove(job_dir)
                self._record(digest, shown, job_id, "error")
                self.log(f"job {job_id} moved to error/: {e}")
                return
            if not needs_operator:
                self._record(digest, shown, job_id, "waiting-qc")
                self.log(f"job {job_id} waits for quality control: {qc.selection_text(view['qc'])} "
                         f"(profile {folder.profile.name})")
                return
            self._record(digest, shown, job_id, "waiting-separation")
            self.log(f"job {job_id} waits for operator separation: {len(view['pages'])} page(s), "
                     f"{len(view['documents'])} proposed document(s) (auto-accept is off in profile {folder.profile.name})")
            return
        try:
            report = process_batch(work, folder.profile, folder.out / rel, job_id=job_id, batch_name=path.name,
                                   reports_dir=folder.out / "_reports", log=self.log, events=received, actor=svc)
        except Exception as e:  # noqa: BLE001
            n = self._failures.get(digest, 0) + 1
            self._failures[digest] = n
            retries = self._opt(folder, "retries")
            if n < retries and again is None:
                self.log(f"job {job_id} failed (attempt {n}/{retries}), will retry: {e}")
                self._move(work, folder.inbox / rel, path.name)
                time.sleep(min(self.config.retry_backoff * n, 300))
                return
            self._failures.pop(digest, None)
            self._to_error(work, path.name, f"Job {job_id} failed after {n} attempt(s).\n\n{traceback.format_exc()}",
                           folder=folder_key(folder), rel=rel.as_posix(), job_id=job_id, digest=digest)
            if not (row and row[1] == "done"):  # never hide an earlier successful job
                self._record(digest, shown, job_id, "error")
            self.log(f"job {job_id} moved to error/: {e}")
            return
        archive = root / "archive" / datetime.now().strftime("%Y-%m-%d") / rel
        self._move(work, archive, path.name)
        self._record(digest, shown, job_id, "done")
        self.log(f"job {job_id} done: {len(report['documents'])} document(s) -> {folder.out / rel}")

    def release_reviewed(self) -> int:
        """Apply operator decisions written by the console (confirm or reject)."""
        root = self.config.root
        done = 0
        for job_dir in review.pending(root / "review"):
            taken = job_dir / review.TAKEN
            try:
                os.replace(job_dir / review.DECISION, taken)
                decision = review.read_json(taken)
                plan = review.read_json(job_dir / review.PLAN)
            except (OSError, ValueError) as e:
                self.log(f"review {job_dir.name}: decision not readable: {e}")
                continue
            batch = job_dir / plan["batch_file"]
            job_id, name, by = plan["job_id"], plan["batch_name"], str(decision.get("by") or "operator")
            shown = f"{plan['rel']}/{name}" if plan.get("rel") not in (None, "", ".") else name
            done += 1
            where = {"folder": str(plan.get("folder") or ""), "rel": str(plan.get("rel") or ""), "job_id": job_id,
                     "digest": str(plan.get("sha256") or "")}
            if decision.get("action") == "reject":
                self._to_error(batch, name, f"Job {job_id} was rejected on the separation screen by {by} at "
                               f"{decision.get('at', '')}.\nReason: {decision.get('reason', '')}\n", kind="rejected", **where)
                review.remove(job_dir)
                self._record(plan["sha256"], shown, job_id, "rejected")
                self.log(f"job {job_id} rejected by {by}")
                continue
            if qc.enabled(plan["profile"]["raw"]):
                # Quality control is on: nothing is written until a QC reviewer passes the batch.
                try:
                    plan = review.to_qc(job_dir, decision)
                except Exception as e:  # noqa: BLE001
                    self.log(f"job {job_id}: separation by {by} could not be queued for QC: {e}")
                    continue
                self._record(plan["sha256"], shown, job_id, "waiting-qc")
                self.log(f"job {job_id}: separation confirmed by {by}; waits for quality control: "
                         f"{qc.selection_text(plan['qc'])}")
                continue
            self.log(f"job {job_id}: separation confirmed by {by}, writing documents")
            self._write(job_dir, plan, decision, None, f"after the separation was confirmed by {by}",
                        {"Operator decision": decision})
        return done

    @staticmethod
    def _where(plan: dict[str, Any]) -> dict[str, str]:
        return {"folder": str(plan.get("folder") or ""), "rel": str(plan.get("rel") or ""), "job_id": plan["job_id"],
                "digest": str(plan.get("sha256") or "")}

    def _write(self, job_dir: Path, plan: dict[str, Any], decision: dict[str, Any] | None,
               qc_decision: dict[str, Any] | None, when: str, context: dict[str, Any]) -> None:
        """Write the documents of a held batch, archive the batch, drop its review folder."""
        root = self.config.root
        job_id, name = plan["job_id"], plan["batch_name"]
        shown = f"{plan['rel']}/{name}" if plan.get("rel") not in (None, "", ".") else name
        batch = job_dir / plan["batch_file"]
        try:
            report = review.release(job_dir, decision, qc_decision=qc_decision, log=self.log)
        except Exception as e:  # noqa: BLE001
            self._to_error(batch, name, f"Job {job_id} failed {when}.\n"
                           + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in context.items())
                           + f"\n{traceback.format_exc()}", **self._where(plan))
            review.remove(job_dir)
            self._record(plan["sha256"], shown, job_id, "error")
            self.log(f"job {job_id} moved to error/: {e}")
            return
        self._move(batch, root / "archive" / datetime.now().strftime("%Y-%m-%d") / (plan.get("rel") or ""), name)
        review.remove(job_dir)
        self._record(plan["sha256"], shown, job_id, "done")
        self.log(f"job {job_id} done: {len(report['documents'])} document(s) -> {plan['out_dir']}")

    def release_qc(self) -> int:
        """Apply quality-control decisions written by the console (see qc.py)."""
        root = self.config.root
        done = 0
        for job_dir in review.qc_pending(root / "review"):
            taken = job_dir / qc.TAKEN
            try:
                os.replace(job_dir / qc.DECISION, taken)
                decision = review.read_json(taken)
                plan = review.read_json(job_dir / review.PLAN)
                q = plan["qc"]
                qc.validate_decision(q, decision)
            except (OSError, ValueError, KeyError) as e:
                self.log(f"QC {job_dir.name}: decision not applied: {e}")
                taken.unlink(missing_ok=True)
                continue
            done += 1
            job_id, name, by = plan["job_id"], plan["batch_name"], str(decision.get("by") or "reviewer")
            shown = f"{plan['rel']}/{name}" if plan.get("rel") not in (None, "", ".") else name
            result = qc.outcome(q, decision)
            if result == "escalate":
                plan = review.qc_escalate(job_dir, decision)
                self._record(plan["sha256"], shown, job_id, "waiting-qc")
                self.log(f"job {job_id}: QC sample failed ({by}); whole batch goes to full review")
            elif result == "separation":
                review.qc_back_to_separation(job_dir, decision)
                self._record(plan["sha256"], shown, job_id, "waiting-separation")
                self.log(f"job {job_id}: QC by {by} sent the batch back to separation")
            elif result == "rescan":
                events = [*(plan.get("events") or []), *qc.returned_events(q, decision, "rescan")]
                reasons = [f"document {int(k) + 1}: {r.get('reason', '')}"
                           for k, r in sorted((decision.get("results") or {}).items(), key=lambda kv: int(kv[0]))
                           if r.get("result") == "fail"]
                # The rejected batch produces no document, so its QC record is kept as a report.
                reports = Path(plan["reports_dir"])
                reports.mkdir(parents=True, exist_ok=True)
                (reports / f"{Path(name).stem}.{job_id}.qc-rejected.json").write_text(json.dumps(
                    {"job_id": job_id, "batch": {"file": name, "sha256": plan["sha256"]}, "result": "rejected for rescan",
                     "qc": {**q, "decision": decision}, "revision_log": events}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                self._to_error(job_dir / plan["batch_file"], name,
                               f"Job {job_id} was rejected in quality control by {by} at {decision.get('at', '')}: rescan it.\n"
                               + "".join(f"Reason: {r}\n" for r in reasons)
                               + (f"Note: {decision.get('note')}\n" if decision.get("note") else ""),
                               kind="rejected", **self._where(plan))
                review.remove(job_dir)
                self._record(plan["sha256"], shown, job_id, "rejected-qc")
                self.log(f"job {job_id} rejected in QC by {by}: moved to error/ for rescanning")
            else:
                self.log(f"job {job_id}: quality control passed ({by}), writing documents")
                self._write(job_dir, plan, plan.get("separation"), decision, f"after quality control was passed by {by}",
                            {"QC decision": decision})
        return done

    def reprocess_requested(self) -> int:
        """Process again the files in error/ for which the console wrote a request (``<file>.reprocess.json``)."""
        edir = self.config.root / "error"
        done = 0
        for req in sorted(edir.glob("*" + REPROCESS)):
            name = req.name[: -len(REPROCESS)]
            batch = edir / name
            try:
                ask = json.loads(req.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                self.log(f"process again {name}: request not readable: {e}")
                continue
            parked = edir / REPROCESSED_DIR / datetime.now().strftime("%Y-%m-%d")
            folder = next((f for f in self.config.folders if folder_key(f) == ask.get("folder")), None)
            if folder is None or not batch.is_file():
                why = ("its file is no longer in the error folder" if not batch.is_file()
                       else f"watched folder {ask.get('folder')!r} no longer exists")
                with (edir / (name + ERROR_TEXT)).open("a", encoding="utf-8") as fh:
                    fh.write(f"\nProcess again requested by {ask.get('by', '?')} at {ask.get('at', '')} "
                             f"could not start: {why}.\n")
                req.unlink(missing_ok=True)
                self.log(f"process again {name}: not started, {why}")
                continue
            # The notes go aside (kept for traceability); the request is the record of who asked.
            for suffix in (ERROR_TEXT, ERROR_INFO, REPROCESS):
                note = edir / (name + suffix)
                if note.exists():
                    self._move(note, parked)
            rel = Path(str(ask.get("rel") or "")) if ask.get("rel") not in (None, "", ".") else Path()
            if rel.is_absolute() or ".." in rel.parts:
                rel = Path()
            self.log(f"process again {name} in folder {folder_key(folder)}, asked by {ask.get('by', '?')}")
            self.handle(folder, batch, rel=rel, again=ask)
            done += 1
        return done

    def poll_once(self) -> int:
        handled = self.release_reviewed() + self.release_qc() + self.reprocess_requested()
        for folder in self.config.folders:
            if folder.paused:
                continue
            try:
                files = self.ready_files(folder)
            except OSError as e:
                self.log(f"folder unavailable: {folder.inbox} ({e}); will retry")
                continue
            for p in files:
                self.handle(folder, p)
                handled += 1
            self._prune_empty_dirs(folder)
        return handled

    def _reload_if_changed(self, mtime: float | None) -> float | None:
        """Pick up a config written by the admin console without restarting the container."""
        src = self.config.source
        if src is None or not src.exists():
            return mtime
        now = src.stat().st_mtime
        if mtime is not None and now != mtime:
            try:
                new = load_watch_config(src)
            except Exception as e:  # noqa: BLE001 - keep running with the old config
                self.log(f"new configuration not loaded, keeping the previous one: {e}")
                return now
            for f in new.folders:
                f.inbox.mkdir(parents=True, exist_ok=True)
                f.out.mkdir(parents=True, exist_ok=True)
            self.config = new
            self._seen.clear()
            self.log(f"configuration reloaded: {len(new.folders)} folder(s)")
        return now

    def run(self, once: bool = False) -> None:
        active = sum(not f.paused for f in self.config.folders)
        self.log(f"watching {active} folder(s), every {self.config.poll_interval:.0f} s")
        mtime = self.config.source.stat().st_mtime if self.config.source and self.config.source.exists() else None
        while True:
            self.poll_once()
            if once:
                return
            time.sleep(self.config.poll_interval)
            mtime = self._reload_if_changed(mtime)
