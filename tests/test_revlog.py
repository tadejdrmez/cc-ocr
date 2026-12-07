from datetime import datetime

import pytest

from ccocr import revlog
from ccocr.output import SidecarInput, build_sidecar


def test_clean_capture_trims_and_reads_dates():
    c = revlog.clean_capture({"scanned_by": "  Maja   Kos ", "scanned_at": "2026-12-07 09:30", "scanner": "fi-7160",
                              "ocr_by": "Ana", "ocr_at": "2026-12-07", "other": "x"})
    assert c["scanned_by"] == "Maja Kos" and c["scanner"] == "fi-7160" and "other" not in c
    assert c["scanned_at"].startswith("2026-12-07T09:30:00") and c["ocr_at"].startswith("2026-12-07T00:00:00")
    assert revlog.clean_capture({"scanned_by": "", "ocr_by": None}) == {}


@pytest.mark.parametrize("raw, msg", [
    ({"scanned_by": "Maja", "scanned_at": "yesterday"}, "not a date"),
    ({"scanner": "fi-7160"}, "who scanned"),
    ({"ocr_at": "2026-12-07"}, "who did the OCR"),
])
def test_clean_capture_refuses(raw, msg):
    with pytest.raises(ValueError, match=msg):
        revlog.clean_capture(raw)


def test_capture_events_and_schema_1_2():
    scanned, ocr = revlog.capture_events(
        revlog.clean_capture({"scanned_by": "Maja", "scanner": "fi-7160", "ocr_by": "Ana"}), declared_by="ana")
    assert scanned[0]["action"] == "scanned" and scanned[0]["params"]["scanDate"] == "not given"
    assert scanned[0]["detail"] == "batch scanned by Maja on fi-7160"
    assert ocr[0]["action"] == "ocr-performed" and ocr[0]["actor"]["declaredBy"] == "ana"
    xml = build_sidecar(SidecarInput(
        pdf_name="a.pdf", pdf_sha256=None, page_count=1, profile="p", validation_status="confirmed",
        validated_by="ana", validated_at=datetime.now().astimezone(), doctype="INVOICE", classification="",
        batch_name="b.tif", batch_sha256="0" * 64, batch_pages="1", fields=[], ocr_engine="t", languages="slv",
        scripts="Latin", image="jpeg", pdfa="pdfa-2b", mean_confidence=None, revision_log=scanned + ocr))
    assert b'schemaVersion="1.2"' in xml and b'type="person"' in xml and b'declaredBy="ana"' in xml
