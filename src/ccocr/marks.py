"""Find handwritten signatures and stamps/seals on a scanned page.

Used by ``optimiser.pdf_image: mixed`` (black and white, except signed or
stamped pages): a page where this finds a mark keeps its original scan in the
PDF (colour or grey as scanned), every other page gets the cleaned
black-and-white image.

Two checks, each can be switched off per profile (``optimiser.keep_colour_for``):

* ``colour-ink`` - stamps, seals and signatures in coloured ink (blue pen, red
  or blue stamp). A coloured region counts when it is at least the size of a
  short signature and made of strokes or rings. Solid colour areas (a filled
  logo, a highlighter mark, a photo) and tiny dots do not count.
* ``handwriting`` - signatures and stamps in black or grey ink. After long
  straight lines (tables, signature lines, borders) are removed, a mark is a
  large connected piece of ink that is much taller than printed text and made
  of thin strokes: a cursive signature, a scribble, a round stamp. Printed
  words and headings are short and dense, so they do not count.

Both checks are heuristics: they are meant to keep colour when in doubt. A
drawing or a line chart can also count as handwriting; the job report says
why each page kept its colour, so a profile can switch a check off.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from .compact import colour_mask

CHECKS = ("colour-ink", "handwriting")

WORK_DPI = 150.0  # the black-ink check works on a reduced copy of the page
# colour ink: smallest mark (mm), largest share of its box that may be solid colour
COLOUR_MIN_MM = 10.0
COLOUR_MIN_SIDE_MM = 6.0  # coloured printed text (letterhead) is lower than this
COLOUR_MAX_FILL = 0.45
COLOUR_MIN_INK_MM2 = 6.0
# black ink: a mark is at least this tall and long (mm); printed body text is about
# 3 to 4 mm and a 28 pt heading about 7 mm, but both are dense and split into words
INK_MIN_H_MM = 9.0
INK_MIN_W_MM = 15.0
INK_MAX_MM = 120.0
INK_MAX_FILL = 0.16
LINE_MM = 25.0  # straight lines at least this long are removed first


@dataclass
class Mark:
    kind: str  # colour-ink | handwriting
    x_mm: float
    y_mm: float
    w_mm: float
    h_mm: float

    def describe(self) -> str:
        what = "coloured ink" if self.kind == "colour-ink" else "handwriting or stamp"
        return f"{what} {self.w_mm:.0f} x {self.h_mm:.0f} mm at {self.x_mm:.0f}, {self.y_mm:.0f} mm"


def _components(mask: np.ndarray, close_px: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Connected components after closing small gaps; also the ink count per component."""
    joined = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((close_px, close_px), np.uint8)) if close_px > 1 else mask
    n, labels, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    ink = np.bincount(labels.ravel(), weights=mask.ravel().astype(np.float64), minlength=n)
    return stats, ink, labels


def colour_marks(img: Image.Image, dpi: float) -> list[Mark]:
    if img.mode not in ("RGB", "RGBA"):
        return []
    # at WORK_DPI a thin pen stroke is 2 px wide: a 2 px opening still removes the fringes
    mask, px_mm = colour_mask(img, dpi, max_dpi=WORK_DPI, min_open=2)
    if not mask.any():
        return []
    # pen strokes of one signature and the letters of a stamp are joined
    stats, ink, _ = _components(mask, max(3, int(round(2.0 * px_mm))))
    out: list[Mark] = []
    for i in range(1, len(stats)):
        x, y, w, h, _ = stats[i]
        w_mm, h_mm = w / px_mm, h / px_mm
        ink_mm2 = ink[i] / (px_mm * px_mm)
        if max(w_mm, h_mm) < COLOUR_MIN_MM or min(w_mm, h_mm) < COLOUR_MIN_SIDE_MM or ink_mm2 < COLOUR_MIN_INK_MM2:
            continue
        if ink[i] / float(w * h) > COLOUR_MAX_FILL:  # solid colour: logo, highlighter, photo
            continue
        out.append(Mark("colour-ink", x / px_mm, y / px_mm, w_mm, h_mm))
    return out


def ink_marks(img: Image.Image, dpi: float) -> list[Mark]:
    g = np.asarray(img.convert("L"))
    scale = min(1.0, WORK_DPI / dpi)
    if scale < 1.0:
        g = cv2.resize(g, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    px_mm = dpi * scale / 25.4
    _, binary = cv2.threshold(g, 0, 1, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if binary.mean() > 0.4:  # (nearly) all dark: photo or failed threshold
        return []
    h_img, w_img = binary.shape
    # remove table rules, signature lines and page borders
    line = max(15, int(round(LINE_MM * px_mm)))
    lines = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((1, line), np.uint8))
    lines |= cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((line, 1), np.uint8))
    lines = cv2.dilate(lines, np.ones((3, 3), np.uint8))
    ink = binary & (1 - lines)
    # join pen lifts inside a signature (about 0.7 mm), not separate printed words
    stats, counts, _ = _components(ink, max(2, int(round(0.7 * px_mm))))
    edge = 2.0 * px_mm
    out: list[Mark] = []
    for i in range(1, len(stats)):
        x, y, w, h, _ = stats[i]
        w_mm, h_mm = w / px_mm, h / px_mm
        if h_mm < INK_MIN_H_MM or w_mm < INK_MIN_W_MM or max(w_mm, h_mm) > INK_MAX_MM:
            continue
        if x < edge or y < edge or x + w > w_img - edge or y + h > h_img - edge:
            continue  # scanner border, punch hole, fold shadow
        if counts[i] / float(w * h) > INK_MAX_FILL:  # dense: logo, bold heading, QR code, photo
            continue
        out.append(Mark("handwriting", x / px_mm, y / px_mm, w_mm, h_mm))
    return out


def find_marks(img: Image.Image, dpi: float, checks: list[str] | tuple[str, ...] = CHECKS) -> list[Mark]:
    """Signatures and stamps on the page; empty when none were found."""
    marks: list[Mark] = []
    if "colour-ink" in checks:
        marks += colour_marks(img, dpi)
    if "handwriting" in checks:
        marks += ink_marks(img, dpi)
    return marks
