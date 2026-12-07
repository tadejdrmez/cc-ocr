"""Revision log: who and what produced each output document (spec 3.2, 6.3, 9.1, 9.2).

Every output document carries the list of steps that made it, in order, with
the time and the *actor* of each step. The log is written into the document's
metadata XML (``<revisionLog>``, urn:cc:ocr:metadata:1, schema 1.1) before the
timestamp is applied, so the PAdES document timestamp (single-file package) or
the manifest timestamp (sidecar package) covers it. A copy, extended with the
timestamp result, is kept in the job report on the server.

Actors
------
``user``     a person signed in to the CC OCR console (local account now; LDAP/AD
             in version 2, recorded as ``auth="ldap"``). Login, display name,
             role(s), sign-in method, sign-in time and a console session reference
             are recorded; the same session reference is in the console audit log
             ("Sign in"), so both records can be joined.
``person``   someone named by the operator, not a console account: the person who
             scanned the batch and the person who did the OCR, entered on the
             separation screen (or given to ``ccocr process``). ``declaredBy`` names
             the signed-in console user (or CLI account) who entered it, so the log
             says the name is a declaration, not a sign-in (schema 1.2).
``service``  CC OCR itself (watcher, CLI). Used for automatic steps, and for the
             whole job when nobody confirms it (watched folder with automatic split
             acceptance). Such documents name no operator; the log then records the
             published profile version and who published it, because that person
             authorised processing without an operator.

Events are plain dicts (JSON-friendly, stored in ``plan.json`` while a batch waits
for separation)::

    {"at": "2026-12-01T11:02:03+01:00", "action": "separation-confirmed",
     "actor": {"type": "user", "id": "ana", "name": "Ana Novak", "role": "Operator",
               "auth": "local", "signedInAt": "...", "session": "3f9a..."},
     "detail": "2 document(s); 1 page removed", "params": {"documents": "2"}}
"""

from __future__ import annotations

import getpass
from datetime import datetime, timezone
from typing import Any

# Actions, in the order they normally occur.
SCANNED = "scanned"                   # declared: who scanned, when, on which scanner (first entry)
REPROCESSED = "reprocessed"           # batch processed again: "Process again" in the console, or a
                                      # folder that processes repeated files again; names the earlier job
RECEIVED = "received"                 # batch picked up from a watched folder / given to the CLI
ANALYSED = "analysed"                 # pages optimised, codes read, OCR'd
SPLIT_PROPOSED = "split-proposed"     # separation proposals computed
HELD = "held-for-separation"          # waits for an operator on the separation screen
CONFIRMED = "separation-confirmed"    # operator confirmed (or changed) the separation
AUTO_ACCEPTED = "split-auto-accepted" # profile allows automatic acceptance; no operator
OCR_DONE = "ocr-performed"            # declared: who did the OCR and when
PAGES_REREAD = "pages-reread"         # pages turned by the operator were OCR'd again
# Quality control (optional per profile, see qc.py)
QC_CHECKS = "qc-checks"               # automatic page checks (blank, skew, resolution, OCR confidence, colour)
QC_HELD = "held-for-qc"               # waits for a QC reviewer; which documents are in the sample
QC_ESCALATED = "qc-escalated"         # a sampled document failed: the whole batch goes to full review
QC_PASSED = "qc-passed"               # per document: checked and passed, or covered by a passed sample
QC_FAILED = "qc-failed"               # per document, when QC sends the batch back
QC_RETURNED = "qc-returned-to-separation"
QC_REJECTED = "qc-rejected-for-rescan"  # batch moved to error/ for "Process again" (QC report only)
ASSEMBLED = "document-assembled"      # searchable PDF/A written
METADATA = "metadata-embedded"        # metadata XML attached to the PDF (single-file package)
TS_REQUESTED = "timestamp-requested"  # last step inside the document; the token's genTime follows
TS_APPLIED = "timestamp-applied"      # job report copy only (cannot be inside what it covers)

ACTOR_TYPES = ("user", "person", "service")
CAPTURE_KEYS = ("scanned_by", "scanned_at", "scanner", "ocr_by", "ocr_at")
AUTH_METHODS = ("local", "ldap", "sso")


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def service(name: str = "cc-ocr", **extra: str) -> dict[str, str]:
    """The CC OCR process itself. ``host_user`` names the OS account for CLI runs."""
    return {"type": "service", "id": name, **{k: str(v) for k, v in extra.items() if v}}


def cli_service() -> dict[str, str]:
    try:
        who = getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry in some containers
        who = ""
    return service("cc-ocr-cli", hostUser=who)


def user(login: str, *, name: str = "", role: str = "", auth: str = "local",
         signed_in_at: str = "", session: str = "") -> dict[str, str]:
    a = {"type": "user", "id": login, "name": name, "role": role, "auth": auth if auth in AUTH_METHODS else "local",
         "signedInAt": signed_in_at, "session": session}
    return {k: v for k, v in a.items() if v}


def user_from_decision(decision: dict[str, Any]) -> dict[str, str]:
    """Actor of an operator decision written by the console (``decision.json``)."""
    return user(str(decision.get("by") or "operator"), name=str(decision.get("name") or ""),
                role=str(decision.get("role") or ""), auth=str(decision.get("auth") or "local"),
                signed_in_at=str(decision.get("signed_in_at") or ""), session=str(decision.get("session") or ""))


def person(name: str, *, declared_by: str = "") -> dict[str, str]:
    """A person named by the operator (not signed in). ``declared_by`` is who entered the name."""
    a = {"type": "person", "id": name, "name": name, "declaredBy": declared_by}
    return {k: v for k, v in a.items() if v}


def _iso(value: str, *, end_of_day: bool = False) -> str:
    """Accept ``YYYY-MM-DD``, ``YYYY-MM-DDTHH:MM[:SS]`` (local time) or a full ISO date-time."""
    v = value.strip().replace(" ", "T")
    if not v:
        return ""
    if len(v) == 10:
        v += "T23:59:59" if end_of_day else "T00:00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.isoformat(timespec="seconds")


def clean_capture(raw: dict[str, Any] | None) -> dict[str, str]:
    """Scan and OCR details as entered (names, dates, scanner), checked and trimmed.

    Keys: ``scanned_by``, ``scanned_at``, ``scanner``, ``ocr_by``, ``ocr_at``. Dates become
    ISO 8601 with the local offset. Raises ``ValueError`` for a date that cannot be read
    or a date given without the person it belongs to."""
    raw = raw or {}
    out: dict[str, str] = {}
    for k in ("scanned_by", "scanner", "ocr_by"):
        v = " ".join(str(raw.get(k) or "").split())[:120]
        if v:
            out[k] = v
    for k, label in (("scanned_at", "scan date"), ("ocr_at", "OCR date")):
        v = str(raw.get(k) or "").strip()
        if v:
            try:
                out[k] = _iso(v)
            except ValueError:
                raise ValueError(f"the {label} '{v[:40]}' is not a date (use YYYY-MM-DD or YYYY-MM-DD HH:MM)") from None
    if ("scanned_at" in out or "scanner" in out) and "scanned_by" not in out:
        raise ValueError("enter who scanned the batch together with the scan date or scanner")
    if "ocr_at" in out and "ocr_by" not in out:
        raise ValueError("enter who did the OCR together with the OCR date")
    return out


def capture_events(capture: dict[str, str], *, declared_by: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Revision-log entries for the scan and OCR details: (scanned, ocr).

    The "scanned" entry goes first in the log (the scan happened before CC OCR received
    the batch); the "ocr-performed" entry goes after the separation step. Each entry's
    time is the date that was entered, or the time of entry when none was given."""
    scanned, ocr = [], []
    if capture.get("scanned_by"):
        detail = f"batch scanned by {capture['scanned_by']}"
        if capture.get("scanner"):
            detail += f" on {capture['scanner']}"
        scanned.append(event(SCANNED, person(capture["scanned_by"], declared_by=declared_by), detail,
                             at=capture.get("scanned_at") or None, scanner=capture.get("scanner"),
                             scanDate=capture.get("scanned_at") or "not given", source="declared"))
    if capture.get("ocr_by"):
        ocr.append(event(OCR_DONE, person(capture["ocr_by"], declared_by=declared_by),
                         f"OCR done by {capture['ocr_by']}", at=capture.get("ocr_at") or None,
                         ocrDate=capture.get("ocr_at") or "not given", source="declared"))
    return scanned, ocr


def event(action: str, actor: dict[str, str], detail: str = "", *, at: str | None = None,
          **params: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {"at": at or now(), "action": action, "actor": dict(actor)}
    if detail:
        ev["detail"] = detail
    p = {k: str(v) for k, v in params.items() if v not in (None, "")}
    if p:
        ev["params"] = p
    return ev


def operators(events: list[dict[str, Any]]) -> list[str]:
    """Logins of the people who acted on a document (for the report summary)."""
    seen: list[str] = []
    for e in events:
        a = e.get("actor") or {}
        if a.get("type") == "user" and a.get("id") not in seen:
            seen.append(a["id"])
    return seen
