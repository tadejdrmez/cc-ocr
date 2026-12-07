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
RECEIVED = "received"                 # batch picked up from a watched folder / given to the CLI
ANALYSED = "analysed"                 # pages optimised, codes read, OCR'd
SPLIT_PROPOSED = "split-proposed"     # separation proposals computed
HELD = "held-for-separation"          # waits for an operator on the separation screen
CONFIRMED = "separation-confirmed"    # operator confirmed (or changed) the separation
AUTO_ACCEPTED = "split-auto-accepted" # profile allows automatic acceptance; no operator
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

ACTOR_TYPES = ("user", "service")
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
