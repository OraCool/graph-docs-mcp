"""docs_stamp_pdf: layout-driven text on a vector PDF background (fonts from the reportlab package)."""

import io
import json
import os
from pathlib import Path

import pytest
import reportlab
from fake_drive import FakeDrive
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas

from graph_docs_mcp import stamp as st
from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.errors import DocsError
from graph_docs_mcp.pdf_check import pdf_text
from graph_docs_mcp.tools import DocsTools

FONT_DIR = Path(reportlab.__file__).parent / "fonts"
VERA = (FONT_DIR / "Vera.ttf").read_bytes()
VERA_BD = (FONT_DIR / "VeraBd.ttf").read_bytes()
CYRILLIC_TTF = "/System/Library/Fonts/Supplemental/Arial.ttf"
W, H = landscape(A4)


def background(pages: int = 1, rotate: int = 0) -> bytes:
    """Vector-only background (frame + line), no text."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    for _ in range(pages):
        c.setLineWidth(4)
        c.rect(20, 20, W - 40, H - 40)
        c.line(100, 150, W - 100, 150)
        c.showPage()
    c.save()
    data = buf.getvalue()
    if rotate:
        w = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
        for p in w.pages:
            p[NameObject("/Rotate")] = NumberObject(rotate)
        out = io.BytesIO()
        w.write(out)
        data = out.getvalue()
    return data


def layout(**over) -> st.Layout:
    raw = {
        "background": "bg.pdf",
        "fonts": {"main": "fonts/Vera.ttf", "bold": "fonts/VeraBd.ttf"},
        "fields": {
            "name": {"x": W / 2, "y": 300, "font": "bold", "size": 36, "align": "center",
                     "max_width": 400, "min_size": 18},
            "number": {"x": 100, "y": 100, "font": "main", "size": 12, "min_size": 8},
        },
    }
    raw.update(over)
    return st.Layout.model_validate(raw)


FONTS = {"main": VERA, "bold": VERA_BD}
VALUES = {"name": "Test Person", "number": "2026-001"}


def runs(data: bytes, page: int = 0) -> list[tuple[str, float, float, float]]:
    """(text, font size in user space, x, y) of each shown string."""
    out = []

    def visit(text, cm, tm, font_dict, font_size):
        if text.strip():
            # combined matrix: tm x cm
            a = tm[0] * cm[0] + tm[1] * cm[2]
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            out.append((text, font_size * a, x, y))

    PdfReader(io.BytesIO(data)).pages[page].extract_text(visitor_text=visit)
    return out


def problems(exc: pytest.ExceptionInfo) -> list[str]:
    return exc.value.problems


# ---- stamp() -------------------------------------------------------------


def test_stamped_text_extractable():
    out = st.stamp(background(), FONTS, layout(), VALUES)
    text = pdf_text(out, 10_000)
    assert "Test Person" in text and "2026-001" in text


def test_font_embedded():
    out = st.stamp(background(), FONTS, layout(), VALUES)
    page = PdfReader(io.BytesIO(out)).pages[0]
    fonts = page["/Resources"]["/Font"]
    used = st._used_fonts(page)  # fonts that show text (not merely declared)
    assert len(used) == 2
    for name in used:
        font = fonts[name].get_object()
        desc = font.get("/FontDescriptor")
        if desc is None and "/DescendantFonts" in font:
            desc = font["/DescendantFonts"][0].get_object()["/FontDescriptor"]
        desc = desc.get_object()
        assert any(k in desc for k in ("/FontFile2", "/FontFile3")), font.get("/BaseFont")


def test_alignment_and_mediabox_offset():
    lay = layout()
    out = st.stamp(background(), FONTS, lay, VALUES)
    r = {t: (s, x, y) for t, s, x, y in runs(out)}
    size, x, y = r["Test Person"]
    width = st.text_width("Test Person", VERA_BD, size)
    assert x == pytest.approx(W / 2 - width / 2, abs=0.05)
    assert y == pytest.approx(300, abs=0.01)
    assert r["2026-001"][1:] == pytest.approx((100, 100), abs=0.01)


def test_shrink_keeps_baseline():
    long = "Test Person Longer Double Name"
    out = st.stamp(background(), FONTS, layout(), {**VALUES, "name": long})
    (size, x, y), = [(s, x, y) for t, s, x, y in runs(out) if t == long]
    assert 18 <= size < 36
    assert y == pytest.approx(300, abs=0.01)
    assert st.text_width(long, VERA_BD, size) <= 400 + 0.01
    assert long in pdf_text(out, 10_000)


def test_too_wide_below_min_size():
    long = "Test Person " * 6
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {**VALUES, "name": long.strip()})
    assert problems(e) == ["too_wide"] and e.value.fields == ["name"]
    assert e.value.kind == "pdf_check_failed"


def test_too_wide_without_shrink():
    lay = layout()
    lay.fields["name"].shrink_to_fit = False
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, lay, {**VALUES, "name": "Test Person Longer Name Here"})
    assert problems(e) == ["too_wide"]


def test_forbid_box():
    lay = layout()
    # the line at y=150 must stay clear: a box around it, the number field drawn on it
    lay.fields["number"].forbid_box = (90, 140, 400, 160)
    lay.fields["number"].y = 145
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, lay, VALUES)
    assert problems(e) == ["overlaps_forbidden_box"] and e.value.fields == ["number"]
    # clear of the box (descent included): fine
    lay.fields["number"].y = 165
    st.stamp(background(), FONTS, lay, VALUES)
    # descender reaches into the box
    lay.fields["number"].y = 161
    with pytest.raises(st.StampError):
        st.stamp(background(), FONTS, lay, {**VALUES, "number": "gjpqy"})


def test_page_count_unchanged():
    lay = layout()
    lay.fields["number"].page = 1
    out = st.stamp(background(pages=3), FONTS, lay, VALUES)
    reader = PdfReader(io.BytesIO(out))
    assert len(reader.pages) == 3
    assert [t for t, *_ in runs(out, 1)] == ["2026-001"]
    assert [t for t, *_ in runs(out, 2)] == []


def test_page_count_check(monkeypatch):
    real = st._merge

    def extra_page(bg, overlay, pages):
        data = real(bg, overlay, pages)
        w = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
        w.add_blank_page(100, 100)
        buf = io.BytesIO()
        w.write(buf)
        return buf.getvalue()

    monkeypatch.setattr(st, "_merge", extra_page)
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), VALUES)
    assert "page_count_changed" in problems(e)


def test_font_not_embedded_check(monkeypatch):
    def plain(bg, overlay, pages):  # a standard-14 font, never embedded
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(W, H))
        c.setFont("Helvetica", 12)
        c.drawString(100, 100, "Test Person 2026-001")
        c.showPage()
        c.save()
        return buf.getvalue()

    monkeypatch.setattr(st, "_merge", plain)
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), VALUES)
    assert "font_not_embedded" in problems(e)


def test_fields_mismatch():
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {"name": "Test Person"})
    assert problems(e) == ["missing_field"] and e.value.fields == ["number"]
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {**VALUES, "extra": "x"})
    assert problems(e) == ["unknown_field"] and e.value.fields == ["extra"]
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {**VALUES, "number": ""})
    assert problems(e) == ["missing_field"]
    # optional field: may be empty or absent
    lay = layout()
    lay.fields["number"].optional = True
    out = st.stamp(background(), FONTS, lay, {"name": "Test Person", "number": ""})
    assert "Test Person" in pdf_text(out, 10_000)
    st.stamp(background(), FONTS, lay, {"name": "Test Person"})


@pytest.mark.parametrize("value", ["x" * 201, "Test\nPerson", "Test\x00", "Test‮"])
def test_invalid_values(value):
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {**VALUES, "name": value})
    assert problems(e) == ["invalid_value"] and e.value.fields == ["name"]
    assert value not in str(e.value)


def test_missing_glyph():
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, layout(), {**VALUES, "name": "Тест Персон"})  # Vera has no Cyrillic
    assert problems(e) == ["missing_glyph"]


def test_outside_page():
    lay = layout()
    lay.fields["number"].x = W - 10
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, lay, VALUES)
    assert problems(e) == ["outside_page"]


def test_rotated_background_unsupported():
    with pytest.raises(DocsError) as e:
        st.stamp(background(rotate=90), FONTS, layout(), VALUES)
    assert e.value.kind == "template_unsupported"


def test_bad_font_and_page_unsupported():
    with pytest.raises(DocsError) as e:
        st.stamp(background(), {"main": b"not a font", "bold": VERA_BD}, layout(), VALUES)
    assert e.value.kind == "template_unsupported"
    lay = layout()
    lay.fields["number"].page = 5
    with pytest.raises(DocsError) as e:
        st.stamp(background(), FONTS, lay, VALUES)
    assert e.value.kind == "template_unsupported"
    with pytest.raises(DocsError) as e:
        st.stamp(b"not a pdf", FONTS, layout(), VALUES)
    assert e.value.kind == "template_unsupported"


def test_layout_validation():
    with pytest.raises(DocsError) as e:
        st.parse_layout(b"{not json")
    assert e.value.kind == "template_unsupported"
    bad = [
        {"fonts": {"a": "a.ttf"}, "fields": {}},  # no background
        {"background": "b.pdf", "fonts": {"a": "a.ttf"},
         "fields": {"f": {"x": 1, "y": 1, "font": "zzz", "size": 10, "min_size": 5}}},  # unknown alias
        {"background": "b.pdf", "fonts": {"a": "a.ttf"},
         "fields": {"f": {"x": 1, "y": 1, "font": "a", "size": 10, "min_size": 12}}},  # min > size
        {"background": "b.pdf", "fonts": {"a": "a.ttf"},
         "fields": {"f": {"x": 1, "y": 1, "font": "a", "size": 10, "min_size": 5, "color": "red"}}},
        {"background": "b.pdf", "fonts": {"a": "a.ttf"},
         "fields": {"f": {"x": 1, "y": 1, "font": "a", "size": 10, "min_size": 5, "forbid_box": [5, 5, 1, 1]}}},
        {"background": "b.pdf", "fonts": {f"a{i}": "a.ttf" for i in range(11)}, "fields": {}},
        {"background": "b.pdf", "fonts": {"a": "a.ttf"},
         "fields": {f"f{i}": {"x": 1, "y": 1, "font": "a", "size": 10, "min_size": 5} for i in range(31)}},
        {"background": "b.pdf", "fonts": {"a": "a.ttf"}, "fields": {}, "extra": 1},
    ]
    for raw in bad:
        with pytest.raises(DocsError) as e:
            st.parse_layout(json.dumps(raw).encode())
        assert e.value.kind == "template_unsupported", raw


@pytest.mark.skipif(not os.path.exists(CYRILLIC_TTF), reason="no system TTF with Cyrillic")
def test_cyrillic_with_system_font():
    font = Path(CYRILLIC_TTF).read_bytes()
    lay = layout(fonts={"main": "a.ttf", "bold": "a.ttf"})
    value = "Тестовая Персона «Ёж» — №1"
    out = st.stamp(background(), {"main": font, "bold": font}, lay, {**VALUES, "name": value})
    text = "".join(pdf_text(out, 10_000).split())
    assert "".join(value.split()) in text


# ---- tool ----------------------------------------------------------------

LAY = "Certs/layout.json"


def layout_json() -> bytes:
    return json.dumps(layout().model_dump(mode="json")).encode()


@pytest.fixture
def drive() -> FakeDrive:
    d = FakeDrive()
    for f in ("Certs", "Certs/fonts", "Out"):
        d.mkdir(f)
    d.put(LAY, layout_json())
    d.put("Certs/bg.pdf", background())
    d.put("Certs/fonts/Vera.ttf", VERA)
    d.put("Certs/fonts/VeraBd.ttf", VERA_BD)
    return d


@pytest.fixture
def tools(drive) -> DocsTools:
    return DocsTools(DocsSettings(docs_drive_id="d", docs_protected_prefixes="TPL_"), drive)


def j(s: str) -> dict:
    return json.loads(s)


async def test_tool_stamps_and_creates(tools, drive):
    r = j(await tools.docs_stamp_pdf(LAY, VALUES, "Out/2026-001 Test Person.pdf"))
    assert "error" not in r, r
    assert r["item"]["path"] == "Out/2026-001 Test Person.pdf" and r["pages"] == 1
    assert "Test Person" in pdf_text(drive.data("Out/2026-001 Test Person.pdf"), 10_000)
    assert drive.data(LAY) == layout_json()  # inputs untouched


async def test_tool_create_only(tools, drive):
    first = j(await tools.docs_stamp_pdf(LAY, VALUES, "Out/a.pdf"))
    before = drive.data("Out/a.pdf")
    r = j(await tools.docs_stamp_pdf(LAY, {**VALUES, "name": "Other Person"}, "Out/a.pdf"))
    assert r["error"] == "already_exists" and r["item"]["etag"] == first["item"]["etag"]
    assert drive.data("Out/a.pdf") == before


async def test_tool_paths(tools, drive):
    assert j(await tools.docs_stamp_pdf(LAY, VALUES, "Out/a.docx"))["error"] == "invalid_path"
    assert j(await tools.docs_stamp_pdf("Certs/bg.pdf", VALUES, "Out/a.pdf"))["error"] == "invalid_path"
    assert j(await tools.docs_stamp_pdf("../x.json", VALUES, "Out/a.pdf"))["error"] == "invalid_path"
    for bg in ("../bg.pdf", "/bg.pdf", "bg.docx"):
        drive.put("Certs/l2.json", json.dumps({**json.loads(layout_json()), "background": bg}).encode())
        r = j(await tools.docs_stamp_pdf("Certs/l2.json", VALUES, "Out/a.pdf"))
        assert r["error"] == "invalid_path", bg
    drive.put("Certs/l3.json", json.dumps({**json.loads(layout_json()), "fonts": {"main": "fonts/x.woff", "bold": "fonts/VeraBd.ttf"}}).encode())
    assert j(await tools.docs_stamp_pdf("Certs/l3.json", VALUES, "Out/a.pdf"))["error"] == "invalid_path"
    assert "Out/a.pdf" not in drive.entries


async def test_tool_root_layout_resolves_relative(drive):
    drive.put("layout.json", json.dumps({**json.loads(layout_json()), "background": "Certs/bg.pdf",
                                         "fonts": {"main": "Certs/fonts/Vera.ttf", "bold": "Certs/fonts/VeraBd.ttf"}}).encode())
    t = DocsTools(DocsSettings(docs_drive_id="d"), drive)
    r = j(await t.docs_stamp_pdf("layout.json", VALUES, "Out/b.pdf"))
    assert "error" not in r, r


async def test_tool_check_failure_payload_has_keys_not_values(tools, drive):
    long = "Test Person " * 6
    r = j(await tools.docs_stamp_pdf(LAY, {**VALUES, "name": long}, "Out/c.pdf"))
    assert r["error"] == "pdf_check_failed" and r["problems"] == ["too_wide"] and r["fields"] == ["name"]
    assert "Test Person" not in json.dumps(r)
    assert "Out/c.pdf" not in drive.entries
    r = j(await tools.docs_stamp_pdf(LAY, {"name": "Test Person"}, "Out/c.pdf"))
    assert r["error"] == "pdf_check_failed" and r["problems"] == ["missing_field"]


async def test_tool_mismatch_before_downloads(tools, drive):
    drive.calls.clear()
    r = j(await tools.docs_stamp_pdf(LAY, {"name": "Test Person", "zzz": "1"}, "Out/d.pdf"))
    assert r["problems"] == ["missing_field", "unknown_field"]
    assert drive.calls.count("download") == 1  # the layout only


async def test_tool_layout_limits(tools, drive):
    drive.put("Certs/big.json", b" " * (64 * 1024 + 1))
    assert j(await tools.docs_stamp_pdf("Certs/big.json", VALUES, "Out/e.pdf"))["error"] == "too_large"
    drive.put("Certs/bad.json", b"[1,2]")
    assert j(await tools.docs_stamp_pdf("Certs/bad.json", VALUES, "Out/e.pdf"))["error"] == "template_unsupported"
    assert j(await tools.docs_stamp_pdf("Certs/none.json", VALUES, "Out/e.pdf"))["error"] == "not_found"


async def test_tool_bad_background(tools, drive):
    drive.put("Certs/bg.pdf", b"%PDF-1.4 garbage")
    r = j(await tools.docs_stamp_pdf(LAY, VALUES, "Out/f.pdf"))
    assert r["error"] == "template_unsupported"


def test_coordinates_relative_to_mediabox_origin():
    w = PdfWriter(clone_from=PdfReader(io.BytesIO(background())))
    from pypdf.generic import RectangleObject

    w.pages[0].mediabox = RectangleObject([10, 20, W + 10, H + 20])
    buf = io.BytesIO()
    w.write(buf)
    out = st.stamp(buf.getvalue(), FONTS, layout(), VALUES)
    r = {t: (x, y) for t, s, x, y in runs(out)}
    assert r["2026-001"] == pytest.approx((110, 120), abs=0.01)


# ---- fix round 1 -----------------------------------------------------------


def _with_boxes(data: bytes, crop: list[float]) -> bytes:
    from pypdf.generic import RectangleObject

    w = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    w.pages[0].cropbox = RectangleObject(crop)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_outside_cropbox():
    bg = _with_boxes(background(), [50, 50, W - 50, H - 50])
    st.stamp(bg, FONTS, layout(), VALUES)  # number at (100, 100) is inside the crop box
    lay = layout()
    lay.fields["number"].x = 30  # inside the MediaBox, outside the CropBox
    with pytest.raises(st.StampError) as e:
        st.stamp(bg, FONTS, lay, VALUES)
    assert problems(e) == ["outside_page"] and e.value.fields == ["number"]
    lay.fields["number"].x, lay.fields["number"].y = 100, 48
    with pytest.raises(st.StampError):
        st.stamp(bg, FONTS, lay, VALUES)


def _registry_sizes() -> tuple[int, ...]:
    from reportlab.lib import fonts as rl_fonts
    from reportlab.pdfbase import pdfmetrics

    return (
        len(pdfmetrics._fonts),
        len(pdfmetrics._typefaces),
        len(pdfmetrics._dynFaceNames),
        len(rl_fonts._tt2ps_map),
        len(rl_fonts._ps2tt_map),
    )


def test_font_registry_does_not_grow():
    variants = [(FONT_DIR / n).read_bytes() for n in ("Vera.ttf", "VeraBd.ttf", "VeraIt.ttf", "VeraBI.ttf")]
    st.stamp(background(), FONTS, layout(), VALUES)  # warm-up (standard fonts reportlab loads lazily)
    before = _registry_sizes()
    for i in range(12):
        f = variants[i % 4]
        st.stamp(background(), {"main": f, "bold": variants[(i + 1) % 4]}, layout(), VALUES)
        st.text_width("Test", f, 10)
    with pytest.raises(st.StampError):  # failures clean up too
        st.stamp(background(), FONTS, layout(), {**VALUES, "name": "Test Person " * 9})
    assert _registry_sizes() == before


def test_too_many_background_pages():
    with pytest.raises(DocsError) as e:
        st.stamp(background(pages=21), FONTS, layout(), VALUES)
    assert e.value.kind == "too_large"
    st.stamp(background(pages=20), FONTS, layout(), VALUES)


def test_render_exception_maps_to_template_unsupported(monkeypatch):
    def boom(*a):
        raise RuntimeError("library detail")

    monkeypatch.setattr(st, "_overlay", boom)
    with pytest.raises(DocsError) as e:
        st.stamp(background(), FONTS, layout(), VALUES)
    assert e.value.kind == "template_unsupported" and "library detail" not in e.value.message


def test_total_font_bytes_cap():
    big = [bytes([i]) * (14 * 1024 * 1024) for i in range(3)]
    lay = layout(fonts={"main": "a.ttf", "bold": "b.ttf", "extra": "c.ttf"})
    with pytest.raises(DocsError) as e:
        st.stamp(background(), {"main": big[0], "bold": big[1], "extra": big[2]}, lay, VALUES)
    assert e.value.kind == "too_large"


async def test_tool_total_font_bytes_cap(drive):
    lay = {**json.loads(layout_json()), "fonts": {"main": "fonts/a.ttf", "bold": "fonts/b.ttf", "extra": "fonts/c.ttf"}}
    drive.put("Certs/big.json", json.dumps(lay).encode())
    for i, n in enumerate("abc"):
        drive.put(f"Certs/fonts/{n}.ttf", bytes([i]) * (14 * 1024 * 1024))
    t = DocsTools(DocsSettings(docs_drive_id="d"), drive)
    r = j(await t.docs_stamp_pdf("Certs/big.json", VALUES, "Out/g.pdf"))
    assert r["error"] == "too_large"


def _background_with_text(text: str) -> bytes:
    """Background whose own text uses a standard, non-embedded font."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.rect(20, 20, W - 40, H - 40)
    c.setFont("Helvetica", 14)
    c.drawString(60, H - 60, text)
    c.showPage()
    c.save()
    return buf.getvalue()


def test_background_own_unembedded_font_is_not_judged():
    out = st.stamp(_background_with_text("Certificate"), FONTS, layout(), VALUES)
    assert "Test Person" in pdf_text(out, 10_000)


def test_extractable_checked_on_overlay_not_background(monkeypatch):
    real = st._overlay

    def without_name(reader, placements):
        return real(reader, [pl for pl in placements if pl.key != "name"])

    monkeypatch.setattr(st, "_overlay", without_name)
    # the background already shows the same text; the overlay does not draw it
    with pytest.raises(st.StampError) as e:
        st.stamp(_background_with_text("Test Person"), FONTS, layout(), VALUES)
    assert "text_not_extractable" in problems(e) and "name" in e.value.fields


def test_forbid_box_margin():
    from reportlab.pdfbase.ttfonts import TTFont

    descent = TTFont("probe", io.BytesIO(VERA)).face.descent * 12 / 1000  # negative
    lay = layout()
    top = 140.0
    lay.fields["number"].forbid_box = (90, 100, 400, top)
    lay.fields["number"].y = top - descent + 0.1  # 0.1 pt above the box: inside the 2% margin (0.24)
    with pytest.raises(st.StampError) as e:
        st.stamp(background(), FONTS, lay, VALUES)
    assert problems(e) == ["overlaps_forbidden_box"]
    lay.fields["number"].y = top - descent + 0.3  # beyond the margin
    st.stamp(background(), FONTS, lay, VALUES)
