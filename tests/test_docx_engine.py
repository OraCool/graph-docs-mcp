import io
import struct
import warnings
import zipfile

import pytest
from lxml import etree

from graph_docs_mcp.docx_engine import TOKEN_RE, extract_text, fill, placeholders, replace_text
from graph_docs_mcp.errors import DocsError

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def part(docx: bytes, name: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(docx)) as z:
        return z.read(name)


def test_token_re():
    assert TOKEN_RE.pattern == r"\{\{([^{}\r\n]{1,120})\}\}"


def test_placeholders_free_text_keys(docx_with):
    d = docx_with(["{{ROLE: lead / supervisor}} и {{50}}", "{{NUMBER}} {{— / указать}}"])
    assert placeholders(d) == ["ROLE: lead / supervisor", "50", "NUMBER", "— / указать"]


def test_placeholders_distinct_and_across_parts(docx_with):
    d = docx_with(["{{A}} {{B}} {{A}}"], header=["{{H}} {{A}}"], footer=["{{F}}"])
    assert placeholders(d) == ["A", "B", "H", "F"]


def test_placeholders_split_token(docx_split):
    assert placeholders(docx_split) == ["ИМЯ_RU"]


def test_fill_token_split_by_proof_err(docx_split):  # "{{ИМЯ_" | proofErr | "RU}}" in several runs
    out = fill(docx_split, {"ИМЯ_RU": "Тестовая Персона"})
    text = extract_text(out)
    assert "Тестовая Персона" in text and "{{" not in text
    assert text == "Имя: Тестовая Персона конец"
    root = etree.fromstring(part(out, "word/document.xml"))
    # non-text elements between runs are left in place
    assert len(root.findall(f".//{W}proofErr")) == 2
    assert len(root.findall(f".//{W}bookmarkStart")) == 1
    assert len(root.findall(f".//{W}lang")) == 2


def test_fill_escapes_and_preserves_spaces(docx_with):
    out = fill(docx_with(["[{{A}}]"]), {"A": '  R&D <x> "q"  '})
    assert '[  R&D <x> "q"  ]' in extract_text(out)
    root = etree.fromstring(part(out, "word/document.xml"))
    t = root.find(f".//{W}t")
    assert t.get("{http://www.w3.org/XML/1998/namespace}space") == "preserve"


def test_fill_newline_becomes_break(docx_with):
    out = fill(docx_with(["a {{A}} b"]), {"A": "line1\nline2"})
    root = etree.fromstring(part(out, "word/document.xml"))
    runs = root.findall(f".//{W}r")
    assert len(runs) == 1
    assert [c.tag for c in runs[0]] == [f"{W}rPr", f"{W}t", f"{W}br", f"{W}t"]
    text = extract_text(out)
    assert "a line1" in text and "line2 b" in text


def test_fill_mismatch_lists_both(docx_with):
    with pytest.raises(DocsError) as e:
        fill(docx_with(["{{A}} {{B}}"]), {"A": "1", "C": "3"})
    assert e.value.kind == "fields_mismatch" and "B" in e.value.message and "C" in e.value.message
    assert "1" not in e.value.message and "3" not in e.value.message


def test_fill_header_and_footer(docx_with_header):
    out = fill(docx_with_header, {"A": "X1", "H": "X2", "F": "X3"})
    assert b"X2" in part(out, "word/header1.xml") and b"{{" not in part(out, "word/header1.xml")
    assert b"X3" in part(out, "word/footer1.xml") and b"{{" not in part(out, "word/footer1.xml")
    text = extract_text(out)
    assert "Тело X1" in text and "Шапка X2" in text and "Подвал X3" in text


def test_fill_inside_hyperlink_smarttag_sdt_fldsimple(docx_hyperlink):
    assert placeholders(docx_hyperlink) == ["LINK", "TAG", "SDT", "FLD"]
    out = fill(docx_hyperlink, {"LINK": "L1", "TAG": "T1", "SDT": "S1", "FLD": "F1"})
    assert extract_text(out) == "См. L1T1S1F1"
    root = etree.fromstring(part(out, "word/document.xml"))
    assert root.find(f".//{W}hyperlink").xpath("string(.)") == "L1"


def test_fill_textbox_each_paragraph_once(docx_textbox):
    assert placeholders(docx_textbox) == ["OUT", "BOX"]
    out = fill(docx_textbox, {"OUT": "o", "BOX": "b"})
    xml = part(out, "word/document.xml").decode("utf-8")
    assert "{{" not in xml and xml.count(">b<") == 2  # text box and its fallback copy
    assert extract_text(out) == "До o  после\nb"


def test_fill_leaves_other_parts_identical(docx_with_header):
    out = fill(docx_with_header, {"A": "X1", "H": "X2", "F": "X3"})
    with zipfile.ZipFile(io.BytesIO(docx_with_header)) as a, zipfile.ZipFile(io.BytesIO(out)) as b:
        assert a.namelist() == b.namelist()
        for ia, ib in zip(a.infolist(), b.infolist()):
            assert ia.compress_type == ib.compress_type
            if ia.filename not in ("word/document.xml", "word/header1.xml", "word/footer1.xml"):
                assert a.read(ia) == b.read(ib)


def test_fill_token_across_tab_is_unsupported(docx_tab_in_token):
    with pytest.raises(DocsError) as e:
        fill(docx_tab_in_token, {"A\tB": "x"})
    assert e.value.kind == "template_unsupported"


def test_extract_text_includes_table_cells(docx_table):
    assert extract_text(docx_table) == "Перед таблицей\nЯчейка {{C1}}\nЯчейка 2\nПосле таблицы"


def test_replace_counts_enforced(docx_with):
    d = docx_with(["180 EUR", "180 EUR"])
    with pytest.raises(DocsError) as e:
        replace_text(d, [("180 EUR", "200 EUR", 1)])
    assert e.value.kind == "count_mismatch"
    assert "2" in e.value.message and "EUR" not in e.value.message
    out, counts = replace_text(d, [("180 EUR", "200 EUR", 2)])
    assert counts == [2]
    assert extract_text(out) == "200 EUR\n200 EUR"


def test_replace_across_runs_and_several(docx_split):
    out, counts = replace_text(docx_split, [("{{ИМЯ_RU}}", "N", 1), ("конец", "end", 1)])
    assert counts == [1, 1] and extract_text(out) == "Имя: N end"


def test_replace_mismatch_changes_nothing(docx_with):
    d = docx_with(["aaa"])
    with pytest.raises(DocsError):
        replace_text(d, [("a", "b", 3), ("zzz", "y", 1)])


# --- fix round 1 ---------------------------------------------------------------------------

def _patch_declared_size(docx: bytes, name: str, size: int) -> bytes:
    """Rewrite the uncompressed size of `name` in the central directory (what zipfile trusts)."""
    data = bytearray(docx)
    enc = name.encode()
    pos = 0
    while True:
        pos = data.index(b"PK\x01\x02", pos)
        n_len = struct.unpack_from("<H", data, pos + 28)[0]
        if bytes(data[pos + 46:pos + 46 + n_len]) == enc:
            struct.pack_into("<I", data, pos + 24, size)
            return bytes(data)
        pos += 4


def test_declared_huge_total_is_too_large(docx_with):
    d = _patch_declared_size(docx_with(["x"]), "word/styles.xml", 0xFFFFFFF0)
    for fn in (placeholders, extract_text, lambda b: fill(b, {}), lambda b: replace_text(b, [])):
        with pytest.raises(DocsError) as e:
            fn(d)
        assert e.value.kind == "too_large"


def test_declared_huge_xml_part_is_too_large(docx_with):
    d = _patch_declared_size(docx_with(["x"]), "word/document.xml", 60 * 1024 * 1024)
    with pytest.raises(DocsError) as e:
        placeholders(d)
    assert e.value.kind == "too_large"


def test_understated_size_is_rejected_not_truncated(docx_with):
    # header says 10 bytes, real content is longer: ZipExtFile stops at 10 and the CRC check fails
    d = _patch_declared_size(docx_with(["x"]), "word/document.xml", 10)
    with pytest.raises(DocsError) as e:
        extract_text(d)
    assert e.value.kind == "template_unsupported"


def test_many_entries_is_too_large(build_docx):
    base = zipfile.ZipFile(io.BytesIO(build_docx("")))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for info in base.infolist():
            z.writestr(info, base.read(info))
        for i in range(2001):
            z.writestr(f"customXml/item{i}.xml", b"")
    with pytest.raises(DocsError) as e:
        placeholders(buf.getvalue())
    assert e.value.kind == "too_large"


def test_duplicate_entry_names_unsupported(build_docx):
    buf = io.BytesIO(build_docx(""))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "a") as z:
            z.writestr("word/document.xml", b"<x/>")
    with pytest.raises(DocsError) as e:
        placeholders(buf.getvalue())
    assert e.value.kind == "template_unsupported"


def test_not_a_zip_unsupported():
    with pytest.raises(DocsError) as e:
        extract_text(b"not a zip")
    assert e.value.kind == "template_unsupported"


def test_value_containing_token_rejected(docx_with):
    with pytest.raises(DocsError) as e:
        fill(docx_with(["{{A}}"]), {"A": "secret {{B}} tail"})
    assert e.value.kind == "fields_mismatch" and "A" in e.value.message
    assert "secret" not in e.value.message and "tail" not in e.value.message


def test_replace_empty_find_rejected(docx_with):
    with pytest.raises(DocsError) as e:
        replace_text(docx_with(["abc"]), [("", "x", 1)])
    assert e.value.kind == "fields_mismatch"
