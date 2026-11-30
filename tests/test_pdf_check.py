import io
import os

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from graph_docs_mcp.errors import DocsError
from graph_docs_mcp.pdf_check import BROKEN_MARKERS, check_pdf, pdf_text

_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
]


def _unicode_font() -> str | None:
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            if "TestUni" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("TestUni", p))
            return "TestUni"
    return None


def make_pdf(pages: list[list[str]], font: str = "Helvetica") -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for lines in pages:
        c.setFont(font, 12)
        y = 780
        for line in lines:
            c.drawString(50, y, line)
            y -= 20
        c.showPage()
    c.save()
    return buf.getvalue()


def test_clean_pdf_has_no_problems():
    r = check_pdf(make_pdf([["Hello world", "Second line"], ["Page two"]]))
    assert r.pages == 2
    assert r.problems == []


def test_detects_unfilled_token():
    r = check_pdf(make_pdf([["Dear {{X}}, welcome"]]))
    assert r.problems == ["unfilled_token"]


def test_detects_token_with_inner_spaces_and_bare_braces():
    assert check_pdf(make_pdf([["a {{ Name }} b"]])).problems == ["unfilled_token"]
    assert check_pdf(make_pdf([["a {{ b"]])).problems == ["unfilled_token"]
    assert check_pdf(make_pdf([["a }} b"]])).problems == ["unfilled_token"]


def test_token_split_across_lines():
    r = check_pdf(make_pdf([["start {{Na", "me}} end"]]))
    assert "unfilled_token" in r.problems


def test_detects_broken_reference_en_and_ru():
    assert BROKEN_MARKERS[0] == "Error! Reference source not found"
    en = check_pdf(make_pdf([["see error!  reference SOURCE not found."]]))
    assert en.problems == ["broken_reference"]
    font = _unicode_font()
    if font is None:
        pytest.skip("no Cyrillic-capable TTF font available")
    ru = check_pdf(make_pdf([["Ошибка! Источник ссылки не найден."]], font=font))
    assert ru.problems == ["broken_reference"]


def test_image_only_pdf_flags_no_text():
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.rect(50, 50, 100, 100, fill=1)
    c.showPage()
    c.save()
    r = check_pdf(buf.getvalue())
    assert r.pages == 1
    assert r.problems == ["no_text"]


def test_text_truncated_to_cap():
    data = make_pdf([["abcdefghij" * 5]])
    assert len(pdf_text(data, 20)) == 20
    assert "abcdefghij" in pdf_text(data, 1000)


def test_unreadable_pdf_raises_docs_error():
    with pytest.raises(DocsError) as e:
        check_pdf(b"not a pdf")
    assert e.value.kind == "pdf_check_failed"
    assert e.value.message == "unreadable PDF"
    with pytest.raises(DocsError):
        pdf_text(b"", 10)


def test_page_cap_refuses_instead_of_passing_unchecked(monkeypatch):
    import graph_docs_mcp.pdf_check as m

    monkeypatch.setattr(m, "MAX_PAGES", 2)
    data = make_pdf([["p1"], ["p2"], ["{{X}}"]])
    with pytest.raises(DocsError) as e:
        check_pdf(data)
    assert e.value.kind == "pdf_check_failed"
    # pdf_text just stops at the cap
    assert "{{X}}" not in pdf_text(data, 1000)


def test_char_cap_refuses_instead_of_passing_unscanned(monkeypatch):
    import graph_docs_mcp.pdf_check as m

    monkeypatch.setattr(m, "MAX_CHARS", 1000)
    data = make_pdf([["x" * 100_000], ["{{X}}"]])  # one huge text run, then a token
    with pytest.raises(DocsError) as e:
        check_pdf(data)
    assert (e.value.kind, e.value.message) == ("pdf_check_failed", "too large to check")
    assert len(pdf_text(data, 5000)) <= 5000  # pdf_text still truncates silently


def test_char_cap_across_pages_refuses(monkeypatch):
    import graph_docs_mcp.pdf_check as m

    monkeypatch.setattr(m, "MAX_CHARS", 30)
    data = make_pdf([["a" * 20], ["b" * 20], ["{{X}}"]])
    with pytest.raises(DocsError):
        check_pdf(data)


def test_byte_cap_refuses_before_parsing():
    data = make_pdf([["hello"]])
    with pytest.raises(DocsError) as e:
        check_pdf(data, max_bytes=len(data) - 1)
    assert e.value.kind == "too_large"
    assert check_pdf(data, max_bytes=len(data)).problems == []
    with pytest.raises(DocsError):
        pdf_text(data, 10, max_bytes=5)


def test_invisible_chars_and_nfkc_normalized():
    from graph_docs_mcp.pdf_check import _normalize

    assert _normalize("Err­or!​ Reference⁠ source not found") == _normalize(
        "Error! Reference source not found"
    )
    assert "{{" in _normalize("｛｛")  # fullwidth braces fold to ASCII
    font = _unicode_font()
    if font is None:
        pytest.skip("no unicode TTF font available")
    r = check_pdf(make_pdf([["Err­or! Reference source not found"]], font=font))
    assert r.problems == ["broken_reference"]


@pytest.mark.parametrize(
    "line",
    [
        "Error! Bookmark not defined.",
        "Error! No text of specified style in document.",
        "Error! Not a valid bookmark self-reference.",
    ],
)
def test_other_word_field_errors_en(line):
    assert check_pdf(make_pdf([[line]])).problems == ["broken_reference"]


@pytest.mark.parametrize("line", ["Ошибка! Закладка не определена.", "Ошибка! Нет текста указанного стиля в документе."])
def test_other_word_field_errors_ru(line):
    font = _unicode_font()
    if font is None:
        pytest.skip("no Cyrillic-capable TTF font available")
    assert check_pdf(make_pdf([[line]], font=font)).problems == ["broken_reference"]


def test_cap_hit_exactly_then_later_page_refuses(monkeypatch):
    import graph_docs_mcp.pdf_check as m

    monkeypatch.setattr(m, "MAX_CHARS", 30)
    data = make_pdf([["a" * 29], ["{{X}}"]])  # page 1 + separator == cap exactly
    with pytest.raises(DocsError) as e:
        check_pdf(data)
    assert e.value.message == "too large to check"
    # a single page that fits is still fine
    assert check_pdf(make_pdf([["a" * 20]])).problems == []
