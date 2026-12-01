"""Black and white output except signed or stamped pages (optimiser.pdf_image: mixed)."""

import io
import shutil

import cv2
import img2pdf
import numpy as np
import pikepdf
import pytest
from PIL import Image, ImageDraw, ImageFont

from ccocr.marks import find_marks
from ccocr.optimiser import optimise
from ccocr.profile import ProfileError, load_profile
from ccocr.sheets import payload, sheet_image
from synth import A4, FONT, FONT_B, LOREM_SL, scanned, signature, stamp, text_page

BLUE, RED = (20, 40, 160), (200, 30, 40)


def colour_scan(img: Image.Image, seed: int = 1) -> Image.Image:
    """Colour scan: paper tint, blur, colour noise and a 1 px colour fringe along black text."""
    rng = np.random.default_rng(seed)
    a = np.asarray(img.convert("RGB"), dtype=np.float32) * np.array([0.97, 0.955, 0.925], dtype=np.float32)
    a = cv2.GaussianBlur(a, (0, 0), 0.8) + rng.normal(0, 3.5, a.shape).astype(np.float32)
    a[..., 0] = np.roll(a[..., 0], 1, axis=1)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), "RGB")


def page() -> Image.Image:
    return text_page("RAČUN št. 2026-001", LOREM_SL, footer="Podpis: ____________________")


def table_page() -> Image.Image:
    img = text_page("Specifikacija", LOREM_SL, paragraphs=1)
    d, f = ImageDraw.Draw(img), ImageFont.truetype(FONT, 40)
    for r in range(12):
        d.line((200, 1200 + r * 120, 2280, 1200 + r * 120), fill=0, width=4)
        if r < 11:
            d.text((230, 1230 + r * 120), f"Postavka {r} - 12,50 EUR", font=f, fill=0)
    for x in (200, 900, 1500, 2280):
        d.line((x, 1200, x, 2520), fill=0, width=4)
    return img


def headings_and_logo() -> Image.Image:
    img = page().convert("RGB")
    d = ImageDraw.Draw(img)
    d.rectangle((1900, 120, 2250, 380), fill=(0, 90, 200))  # solid logo
    d.text((200, 140), "Modra glava d.o.o.", font=ImageFont.truetype(FONT_B, 60), fill=(0, 90, 200))
    d.text((200, 2900), "POGODBA", font=ImageFont.truetype(FONT_B, 140), fill=0)
    return img


@pytest.mark.parametrize("name,img", [
    ("grey text", lambda: scanned(page())),
    ("colour text", lambda: colour_scan(page())),
    ("table", lambda: colour_scan(table_page())),
    ("coloured letterhead, logo and big heading", lambda: colour_scan(headings_and_logo())),
    ("separator sheet", lambda: colour_scan(sheet_image(payload("CONTRACT", "4.2.1", "demo"), "CONTRACT"))),
    ("blank", lambda: scanned(Image.new("L", A4, 255))),
])
def test_no_marks_on_printed_pages(name, img):
    assert find_marks(img(), 300) == [], name


@pytest.mark.parametrize("name,img,kind", [
    ("blue signature", lambda: colour_scan(signature(page().convert("RGB"), 1500, 3050, colour=BLUE)), "colour-ink"),
    ("thin blue signature", lambda: colour_scan(signature(page().convert("RGB"), 1500, 3050, colour=BLUE, width=3, seed=2)), "colour-ink"),
    ("red stamp", lambda: colour_scan(stamp(page().convert("RGB"), 1700, 2700, colour=RED)), "colour-ink"),
    ("black signature, grey scan", lambda: scanned(signature(page(), 1500, 3050)), "handwriting"),
    ("black signature, colour scan", lambda: colour_scan(signature(page(), 1500, 3050, width=3, seed=3)), "handwriting"),
    ("black stamp", lambda: scanned(stamp(page(), 1700, 2700)), "handwriting"),
    ("signature on a table page", lambda: scanned(signature(table_page(), 1000, 2900)), "handwriting"),
])
def test_signatures_and_stamps_are_found(name, img, kind):
    marks = find_marks(img(), 300)
    assert kind in {m.kind for m in marks}, name
    m = next(m for m in marks if m.kind == kind)
    assert m.y_mm > 200  # where it was drawn: the lower part of the page


def test_checks_can_be_switched_off():
    blue = colour_scan(signature(page().convert("RGB"), 1500, 3050, colour=BLUE))
    black = scanned(signature(page(), 1500, 3050))
    assert {m.kind for m in find_marks(blue, 300, ["colour-ink"])} == {"colour-ink"}
    assert find_marks(black, 300, ["colour-ink"]) == []
    assert find_marks(black, 300, ["handwriting"]) != []


def test_mixed_keeps_the_scan_only_on_signed_pages():
    settings = load_profile({"optimiser": {"pdf_image": "mixed"}})["optimiser"]
    signed = colour_scan(stamp(page().convert("RGB"), 1700, 2700, colour=RED))
    kept = optimise(signed, 300, settings)
    assert kept.pdf_is_original and kept.pdf_image is signed and kept.marks
    assert any("original scan kept" in s for s in kept.steps)
    assert not any(s.startswith("deskew:") and "not applied" not in s for s in kept.steps)

    plain = colour_scan(page())
    bw = optimise(plain, 300, settings)
    assert not bw.pdf_is_original and bw.marks == []
    assert bw.pdf_image is bw.ocr_image and set(np.unique(np.asarray(bw.pdf_image))) <= {0, 255}


def test_profile_validation():
    assert load_profile({"optimiser": {"pdf_image": "mixed"}})["optimiser"]["keep_colour_for"] == ["colour-ink", "handwriting"]
    with pytest.raises(ProfileError):
        load_profile({"optimiser": {"pdf_image": "mixed", "keep_colour_for": []}})
    with pytest.raises(ProfileError):
        load_profile({"optimiser": {"pdf_image": "mixed", "keep_colour_for": ["logos"]}})
    load_profile({"optimiser": {"pdf_image": "optimised", "keep_colour_for": []}})  # not used there


def _images(path):
    out = []
    with pikepdf.open(path) as pdf:
        for p in pdf.pages:
            (img,) = p.images.values()
            f = img.Filter
            names = [str(x) for x in f] if isinstance(f, pikepdf.Array) else [str(f)]
            out.append((int(img.get("/BitsPerComponent", 1)), names[-1]))
    return out


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_mixed_document_black_and_white_except_signed_page(tmp_path):
    from ccocr.pipeline import process_batch
    from ccocr.timestamp import init_test_tsa

    pages = [colour_scan(page(), 1), colour_scan(table_page(), 2),
             colour_scan(stamp(signature(page().convert("RGB"), 1500, 3050, colour=BLUE), 1700, 2650, colour=RED), 3)]
    data = []
    for p in pages:
        b = io.BytesIO()
        p.save(b, "JPEG", quality=90, dpi=(300, 300))
        data.append(b.getvalue())
    src = tmp_path / "scan.pdf"
    src.write_bytes(img2pdf.convert(data))
    init_test_tsa(tmp_path / "tsa")
    prof = load_profile({
        "timestamp": {"mode": "openssl-local", "openssl_dir": str(tmp_path / "tsa")},
        "optimiser": {"pdf_image": "mixed"},
        "split": {"proposals": [], "auto_accept": True},
    })
    report = process_batch(src, prof, tmp_path / "out")
    (doc,) = report["documents"]
    out = tmp_path / "out" / doc["file"]
    imgs = _images(out)
    assert [b for b, _ in imgs] == [1, 1, 8]  # black and white, black and white, the signed scan
    assert imgs[0][1] in ("/CCITTFaxDecode", "/JBIG2Decode") and imgs[2][1] == "/DCTDecode"
    assert [p["page_image"] for p in report["pages"]] == ["black-and-white", "black-and-white", "original"]
    assert report["pages"][2]["marks"] and not report["pages"][0]["marks"]
    assembled = next(e for e in doc["revision_log"] if e.get("params", {}).get("pageImage"))
    assert assembled["params"]["pageImage"] == "mixed" and assembled["params"]["originalScanPages"] == "3"
    assert out.stat().st_size < src.stat().st_size
    assert doc["timestamp"]["verified"] is True
