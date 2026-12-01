"""Mixed Latin/Cyrillic documents: a search typed in Latin finds both scripts."""

import shutil

import pytest

from ccocr.ocr import language_set
from ccocr.profile import ProfileError, load_profile
from ccocr.scripts import search_forms, to_latin, with_other_script


@pytest.mark.parametrize("cyr, lat", [
    ("Београд", "Beograd"),
    ("Чачак", "Čačak"),
    ("Ђорђе Џаковић", "Đorđe Džaković"),
    ("Љубљана", "Ljubljana"),
    ("ЉУБЉАНА", "LJUBLJANA"),
    ("Њ", "Nj"),
    ("УГОВОР бр. 12/2026", "UGOVOR br. 12/2026"),
])
def test_serbian_cyrillic_to_latin(cyr, lat):
    assert to_latin(cyr) == lat


def test_only_cyrillic_words_get_a_latin_twin():
    assert search_forms("Ужице:", "latin") == ["Užice:"]
    assert search_forms("Beograd", "latin") == []
    assert search_forms("2026", "latin") == []
    assert search_forms("Ужице", "off") == []


def test_every_language_set_reads_both_scripts():
    cfg = load_profile(None)["ocr"]
    assert language_set("Latin", cfg) == ["slv", "hrv", "srp_latn", "eng", "srp"]
    assert language_set("Cyrillic", cfg) == ["srp", "srp_latn"]  # already both
    assert language_set(None, cfg) == ["slv", "eng", "srp"]
    assert with_other_script(["srp"], ["slv", "srp_latn"]) == ["srp", "slv"]
    off = load_profile({"ocr": {"mixed_scripts": False}})["ocr"]
    assert language_set("Latin", off) == ["slv", "hrv", "srp_latn", "eng"]


def test_latin_search_mode_is_validated():
    with pytest.raises(ProfileError):
        load_profile({"ocr": {"latin_search": "cyrillic"}})


@pytest.mark.skipif(shutil.which("tesseract") is None or shutil.which("ocrmypdf") is None,
                    reason="tesseract/ocrmypdf not installed")
def test_mixed_page_found_by_latin_search(tmp_path):
    import pypdfium2 as pdfium
    from PIL import ImageDraw, ImageFont

    from ccocr.assemble import AssemblyPage, build_pdf
    from ccocr.ocr import ocr_page
    from synth import FONT, LOREM_SR_LAT, text_page

    img = text_page("UGOVOR o saradnji", LOREM_SR_LAT, paragraphs=2)
    d, f = ImageDraw.Draw(img), ImageFont.truetype(FONT, 46)
    d.text((200, 2200), "Београд, Чачак и Ужице: уговорне стране", font=f, fill=0)
    d.text((200, 2280), "Купац се обавезује да плати цену.", font=f, fill=0)

    cfg = load_profile(None)["ocr"]
    r = ocr_page(img, 300, "Latin", cfg, 0.25)  # OSD calls this page Latin
    assert "Београд" in r.text  # the Cyrillic lines are read, not lost as noise
    assert r.search_twins >= 5
    out = tmp_path / "mixed.pdf"
    build_pdf([AssemblyPage(image=img, dpi=300, text_pdf=r.text_pdf)], out, title="mixed")

    page = pdfium.PdfDocument(out)[0].get_textpage()

    def found(q):
        return page.search(q, match_case=False).get_next() is not None

    for q in ("Beograd", "Čačak", "Užice", "Kupac", "Ugovorne", "Београд", "Купац"):
        assert found(q), q
    assert r.text.count("Beograd") == 0  # the recognised text itself stays Cyrillic
