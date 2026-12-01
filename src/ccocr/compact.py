"""Compact size: re-encode colour and grey page images, one page at a time.

Used for ``output.size: compact`` before the PDF/A conversion. For every page
image (scanner JPEG, lossless colour/grey image, ...):

* colour detection - a page counts as colour only when it carries real colour
  (a stamp, a signature in blue ink, a logo). Paper tint, scanner noise and the
  thin colour fringes scanners leave along black text do not count. Pages
  without colour are stored as grey; pages with colour stay colour. This is
  decided per page, so in one document a stamped last page stays colour while
  the other pages become grey;
* resolution - optionally reduced to ``output.compact_dpi`` (0 = keep). The
  text layer is placed in page coordinates, so it still lines up;
* JPEG at ``output.jpeg_quality``. The new image is used only when it is
  smaller than the stored one.

Black-and-white images (1 bit, CCITT, JBIG2), masks and images with
transparency are never touched: text stays lossless (no lossy JBIG2, spec 2.3).
"""

from __future__ import annotations

import io
from dataclasses import dataclass

import cv2
import numpy as np
import pikepdf
from PIL import Image

# A pixel is coloured when, after correcting for the paper tint, its channels
# differ by more than this (0-255 scale). Scanner noise and fringes stay below.
CHROMA_THRESHOLD = 60
# Smallest coloured area that makes a page colour, in mm2 (a short pen stroke).
MIN_COLOUR_MM2 = 2.0
_KEEP_FILTERS = {"/CCITTFaxDecode", "/JBIG2Decode", "/JPXDecode"}


@dataclass
class PageImageResult:
    page: int  # 1-based page in the document
    action: str  # colour | grey | kept
    before: int  # bytes of the stored image stream
    after: int
    dpi: float

    def note(self) -> str:
        if self.action == "kept":
            return f"page {self.page}: image kept ({self.before // 1024} KB)"
        return (f"page {self.page}: {self.action} JPEG {self.dpi:.0f} dpi, "
                f"{self.before // 1024} KB -> {self.after // 1024} KB")


def colour_mask(img: Image.Image, dpi: float, max_dpi: float = 300.0, min_open: int = 3) -> tuple[np.ndarray, float]:
    """Mask of pixels with real colour, and its resolution in pixels per mm.

    Works at ``max_dpi`` at most. Paper tint and the 1-2 px colour fringes
    scanners leave along black text are removed.
    """
    a = np.asarray(img.convert("RGB"))
    scale = 1.0
    if dpi > max_dpi:
        scale = max_dpi / dpi
        a = cv2.resize(a, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    f = a.astype(np.float32)
    lum = f.sum(-1)
    bright = lum >= np.percentile(lum, 70)
    paper = np.median(f[bright], axis=0) if bright.any() else np.full(3, 255.0, np.float32)
    paper = np.maximum(paper, 1.0)
    f *= paper.mean() / paper  # remove the paper / scanner colour cast
    chroma = f.max(-1) - f.min(-1)
    mask = (chroma > CHROMA_THRESHOLD).astype(np.uint8)
    # thin colour fringes along black text are 1-2 px wide: opening removes them
    k = max(min_open, int(round(3 * dpi * scale / 300.0)))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    return mask, dpi * scale / 25.4


def colour_area_mm2(img: Image.Image, dpi: float) -> float:
    """Area in mm2 that carries real colour (0 for a grey image)."""
    if img.mode not in ("RGB", "RGBA"):
        return 0.0
    mask, px_mm = colour_mask(img, dpi)
    return float(mask.sum()) / (px_mm * px_mm)


def is_colour(img: Image.Image, dpi: float, min_mm2: float = MIN_COLOUR_MM2) -> bool:
    return colour_area_mm2(img, dpi) >= min_mm2


def _filters(obj: pikepdf.Object) -> list[str]:
    f = obj.get("/Filter")
    if f is None:
        return []
    return [str(x) for x in f] if isinstance(f, pikepdf.Array) else [str(f)]


def _candidate(obj: pikepdf.Object) -> bool:
    if obj.get("/Subtype") != pikepdf.Name.Image or obj.get("/ImageMask", False):
        return False
    if any(k in obj for k in ("/SMask", "/Mask", "/Decode")) or int(obj.get("/BitsPerComponent", 8)) != 8:
        return False
    if _KEEP_FILTERS & set(_filters(obj)):
        return False
    cs = obj.get("/ColorSpace")
    if cs in (pikepdf.Name.DeviceRGB, pikepdf.Name.DeviceGray):
        return True
    if isinstance(cs, pikepdf.Array) and len(cs) == 2 and cs[0] == pikepdf.Name.ICCBased:
        return int(cs[1].get("/N", 0)) in (1, 3)
    return False


def _page_dpi(page: pikepdf.Page, w: int, h: int) -> float:
    """Resolution of a full-page scan image on this page."""
    box = page.obj.get("/CropBox") or page.mediabox
    bw = abs(float(box[2]) - float(box[0])) / 72.0
    bh = abs(float(box[3]) - float(box[1])) / 72.0
    if bw <= 0 or bh <= 0:
        return 300.0
    if (w > h) != (bw > bh):  # image stored turned against the page box
        bw, bh = bh, bw
    return max(w / bw, h / bh)


def _jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def compact_pdf(pdf: pikepdf.Pdf, *, jpeg_quality: int, compact_dpi: float = 0,
                min_colour_mm2: float = MIN_COLOUR_MM2) -> list[PageImageResult]:
    """Re-encode page images of ``pdf`` in place; returns what happened per page."""
    results: list[PageImageResult] = []
    done: set[tuple[int, int]] = set()
    for pno, page in enumerate(pdf.pages, start=1):
        xobjs = page.obj.get("/Resources", {}).get("/XObject", {})
        for _, obj in list(xobjs.items()):
            if obj.objgen in done or not isinstance(obj, pikepdf.Stream):
                continue
            done.add(obj.objgen)
            if not _candidate(obj):
                continue
            before = len(obj.read_raw_bytes())
            try:
                img = pikepdf.PdfImage(obj).as_pil_image()
            except Exception:  # noqa: BLE001 - undecodable image: keep it
                results.append(PageImageResult(pno, "kept", before, before, 0))
                continue
            if img.mode not in ("L", "RGB"):
                img = img.convert("RGB")
            dpi = _page_dpi(page, img.width, img.height)
            colour = img.mode == "RGB" and is_colour(img, dpi, min_colour_mm2)
            if not colour:
                img = img.convert("L")
            if compact_dpi and dpi > compact_dpi * 1.05:
                f = compact_dpi / dpi
                img = img.resize((max(1, round(img.width * f)), max(1, round(img.height * f))), Image.LANCZOS)
                dpi = compact_dpi
            data = _jpeg(img, jpeg_quality)
            if len(data) >= before:
                results.append(PageImageResult(pno, "kept", before, before, dpi))
                continue
            obj.write(data, filter=pikepdf.Name.DCTDecode)
            obj.Width, obj.Height = img.width, img.height
            obj.BitsPerComponent = 8
            obj.ColorSpace = pikepdf.Name.DeviceRGB if colour else pikepdf.Name.DeviceGray
            for k in ("/DecodeParms", "/Intent"):
                if k in obj:
                    del obj[k]
            results.append(PageImageResult(pno, "colour" if colour else "grey", before, len(data), dpi))
    return results
