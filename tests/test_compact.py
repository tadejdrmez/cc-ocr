"""Compact size: per-page colour detection and JPEG re-encoding."""

import io
import shutil

import cv2
import img2pdf
import numpy as np
import pikepdf
import pytest
from PIL import Image, ImageDraw, ImageSequence

from ccocr.compact import colour_area_mm2, is_colour
from synth import demo_batch


def scanned(img: Image.Image, seed: int = 1) -> Image.Image:
    """Colour scan of ``img``: paper tint, blur, colour noise and a 1 px colour fringe."""
    rng = np.random.default_rng(seed)
    a = np.asarray(img.convert("RGB"), dtype=np.float32)
    a = a * np.array([0.97, 0.955, 0.925], dtype=np.float32)
    a = cv2.GaussianBlur(a, (0, 0), 0.8)
    a += rng.normal(0, 3.5, a.shape).astype(np.float32)
    a[..., 0] = np.roll(a[..., 0], 1, axis=1)  # red channel off by one pixel
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), "RGB")


def text_page(tmp_path) -> Image.Image:
    demo_batch(tmp_path / "demo.tif")
    return next(ImageSequence.Iterator(Image.open(tmp_path / "demo.tif"))).copy().convert("RGB")


def with_stamp(img: Image.Image) -> Image.Image:
    img = img.copy()
    ImageDraw.Draw(img).ellipse((1800, 3000, 2050, 3250), outline=(200, 30, 40), width=8)
    return img


def with_signature(img: Image.Image) -> Image.Image:
    img = img.copy()
    pts = [(1600 + t * 3, 3200 + 25 * np.sin(t / 6)) for t in range(80)]
    ImageDraw.Draw(img).line(pts, fill=(20, 40, 160), width=4)
    return img


def test_colour_detection_ignores_tint_noise_and_fringes(tmp_path):
    page = text_page(tmp_path)
    assert colour_area_mm2(scanned(page), 300) < 0.5
    assert not is_colour(scanned(page), 300)
    assert is_colour(scanned(with_stamp(page)), 300)
    assert is_colour(scanned(with_signature(page)), 300)
    assert not is_colour(page.convert("L"), 300)


def _jpeg_pdf(pages: list[Image.Image], path):
    data = []
    for p in pages:
        b = io.BytesIO()
        p.save(b, "JPEG", quality=90, dpi=(300, 300))
        data.append(b.getvalue())
    path.write_bytes(img2pdf.convert(data))


def _images(path):
    out = []
    with pikepdf.open(path) as pdf:
        for page in pdf.pages:
            (img,) = page.images.values()
            f = img.Filter
            names = [str(x) for x in f] if isinstance(f, pikepdf.Array) else [str(f)]
            out.append((str(img.ColorSpace), int(img.Width), names[-1]))
    return out


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_compact_decides_per_page_and_keeps_pdfa_and_timestamp(tmp_path):
    """Only the stamped last page stays colour; the others become grey, in one document."""
    import pypdfium2 as pdfium

    from ccocr.pipeline import process_batch
    from ccocr.profile import load_profile
    from ccocr.timestamp import init_test_tsa

    page = text_page(tmp_path)
    src = tmp_path / "scan.pdf"
    _jpeg_pdf([scanned(page, 1), scanned(page, 2), scanned(with_stamp(page), 3)], src)
    init_test_tsa(tmp_path / "tsa")
    prof = load_profile({
        "timestamp": {"mode": "openssl-local", "openssl_dir": str(tmp_path / "tsa")},
        "split": {"proposals": [], "auto_accept": True},
        "output": {"package": "single", "size": "compact", "compact_dpi": 200},
    })
    report = process_batch(src, prof, tmp_path / "out")
    (doc,) = report["documents"]
    out = tmp_path / "out" / doc["file"]
    images = _images(out)
    assert [cs for cs, _, _ in images] == ["/DeviceGray", "/DeviceGray", "/DeviceRGB"]
    assert all(f == "/DCTDecode" for _, _, f in images)
    assert all(abs(w - 2480 * 2 // 3) <= 2 for _, w, _ in images)  # 300 -> 200 dpi
    assert out.stat().st_size < src.stat().st_size / 2
    assert [n.split(":")[1].split()[0] for n in doc["images"]] == ["grey", "grey", "colour"]
    assert doc["timestamp"]["verified"] is True
    assert doc["pdfa"]["status"] == "converted"
    pdf = pdfium.PdfDocument(str(out))
    assert all("RAČUN" in pdf[i].get_textpage().get_text_range() for i in range(3))
    pdf.close()


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_original_size_keeps_colour_scan_untouched(tmp_path):
    from ccocr.pipeline import process_batch
    from ccocr.profile import load_profile

    page = text_page(tmp_path)
    src = tmp_path / "scan.pdf"
    _jpeg_pdf([scanned(page)], src)
    prof = load_profile({"timestamp": {"mode": "none"}, "split": {"proposals": [], "auto_accept": True}})
    process_batch(src, prof, tmp_path / "out")
    out = next((tmp_path / "out").glob("*.pdf"))
    assert _images(out) == [("/DeviceRGB", 2480, "/DCTDecode")]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_compact_leaves_black_and_white_pages_lossless(tmp_path):
    from ccocr.pipeline import process_batch
    from ccocr.profile import load_profile

    page = text_page(tmp_path).convert("L").point(lambda v: 255 if v > 128 else 0).convert("1")
    src = tmp_path / "bw.tif"
    page.save(src, compression="group4", dpi=(300, 300))
    prof = load_profile({"timestamp": {"mode": "none"}, "split": {"proposals": [], "auto_accept": True},
                         "output": {"size": "compact"}})
    process_batch(src, prof, tmp_path / "out")
    out = next((tmp_path / "out").glob("*.pdf"))
    ((cs, w, f),) = _images(out)
    assert f in ("/CCITTFaxDecode", "/JBIG2Decode") and w == 2480
