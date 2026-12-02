import json

import pytest
from fake_drive import FakeDrive

from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.docx_engine import extract_text
from graph_docs_mcp.tools import DocsTools

TPL = "Templates/TPL_Agreement.docx"
FIELDS = {"NAME": "Alex Example", "NUM": "A-1"}


@pytest.fixture
def drive(docx_with) -> FakeDrive:
    d = FakeDrive()
    d.mkdir("Templates")
    d.mkdir("Out")
    d.put(TPL, docx_with(["Agreement {{NUM}}", "Party: {{NAME}}"]))
    return d


@pytest.fixture
def tools(drive) -> DocsTools:
    s = DocsSettings(docs_drive_id="drive-x", docs_protected_prefixes="TPL_", max_text_chars=10_000)
    return DocsTools(s, drive)


def j(s: str) -> dict:
    return json.loads(s)


# ---- fill ---------------------------------------------------------------


async def test_fill_writes_docx_then_pdf(tools, drive):
    r = j(await tools.docs_fill_template(TPL, FIELDS, "Out/A-1 Alex"))
    assert "error" not in r, r
    assert r["docx"]["path"] == "Out/A-1 Alex.docx"
    assert r["pdf"]["path"] == "Out/A-1 Alex.pdf"
    assert r["pages"] == 1
    assert set(r["docx"]) == {"name", "path", "is_folder", "size", "modified", "etag", "web_url"}
    assert "Party: Alex Example" in extract_text(drive.data("Out/A-1 Alex.docx"))
    writes = [c for c in drive.calls if c in ("create_file", "download_pdf")]
    assert writes == ["create_file", "download_pdf", "create_file"]


async def test_fill_without_pdf(tools, drive):
    r = j(await tools.docs_fill_template(TPL, FIELDS, "Out/B", pdf=False))
    assert r["pdf"] is None and r["docx"]["path"] == "Out/B.docx"
    assert "Out/B.pdf" not in drive.entries


async def test_fill_refuses_existing_target(tools, drive):
    first = j(await tools.docs_fill_template(TPL, FIELDS, "Out/C"))
    before = drive.data("Out/C.docx")
    r = j(await tools.docs_fill_template(TPL, {"NAME": "Other", "NUM": "Z"}, "Out/C"))
    assert r["error"] == "already_exists"
    assert r["docx"]["etag"] == first["docx"]["etag"]
    assert r["pdf"]["etag"] == first["pdf"]["etag"]
    assert drive.data("Out/C.docx") == before


async def test_fill_target_with_extension_is_invalid(tools, drive):
    for target in ("Out/D.docx", "Out/D.PDF"):
        r = j(await tools.docs_fill_template(TPL, FIELDS, target))
        assert r["error"] == "invalid_path"
    r = j(await tools.docs_fill_template("Templates/x.pdf", FIELDS, "Out/D"))
    assert r["error"] == "invalid_path"


async def test_fill_fields_mismatch_writes_nothing(tools, drive):
    n = len(drive.entries)
    r = j(await tools.docs_fill_template(TPL, {"NAME": "x"}, "Out/E"))
    assert r["error"] == "fields_mismatch"
    assert len(drive.entries) == n


async def test_fill_partial_then_convert_recovers(tools, drive):
    drive.pdf_error = "graph_error"  # conversion fails
    r = j(await tools.docs_fill_template(TPL, FIELDS, "Out/F"))
    assert r["error"] == "partial"
    assert r["cause"] == "graph_error"
    docx_etag = r["docx"]["etag"]
    assert "Out/F.pdf" not in drive.entries

    # Retry: idempotent, nothing filled again, the docx etag is handed back.
    retry = j(await tools.docs_fill_template(TPL, FIELDS, "Out/F"))
    assert retry["error"] == "already_exists"
    assert retry["docx"]["etag"] == docx_etag
    assert retry["pdf"] is None

    drive.pdf_error = None
    conv = j(await tools.docs_convert_to_pdf(retry["docx"]["path"]))
    assert "error" not in conv, conv
    assert conv["pdf"]["path"] == "Out/F.pdf" and conv["pages"] == 1
    assert "Out/F.pdf" in drive.entries


async def test_fill_pdf_check_failure_leaves_no_pdf(tools, drive):
    drive.pdf_extra = ["leftover {{"]
    r = j(await tools.docs_fill_template(TPL, FIELDS, "Out/G"))
    assert r["error"] == "partial"
    assert r["cause"] == "pdf_check_failed"
    assert r["problems"] == ["unfilled_token"]
    assert "Out/G.docx" in drive.entries and "Out/G.pdf" not in drive.entries

    drive.pdf_extra = ["Error! Reference source not found."]
    c = j(await tools.docs_convert_to_pdf("Out/G.docx"))
    assert c["error"] == "pdf_check_failed" and c["problems"] == ["broken_reference"]
    assert "Out/G.pdf" not in drive.entries


# ---- convert ------------------------------------------------------------


async def test_convert_requires_if_match_when_pdf_exists(tools, drive):
    j(await tools.docs_fill_template(TPL, FIELDS, "Out/H"))
    old = drive.entries["Out/H.pdf"].etag
    r = j(await tools.docs_convert_to_pdf("Out/H.docx"))
    assert r["error"] == "already_exists"
    assert r["pdf"]["etag"] == old
    assert drive.entries["Out/H.pdf"].etag == old

    stale = j(await tools.docs_convert_to_pdf("Out/H.docx", if_match_pdf='"stale"'))
    assert stale["error"] == "changed_since_read"

    ok = j(await tools.docs_convert_to_pdf("Out/H.docx", if_match_pdf=old))
    assert "error" not in ok, ok
    assert drive.entries["Out/H.pdf"].etag != old


async def test_convert_needs_docx(tools, drive):
    r = j(await tools.docs_convert_to_pdf("Out/H.pdf"))
    assert r["error"] == "invalid_path"


# ---- replace ------------------------------------------------------------


@pytest.fixture
def doc(drive, docx_with) -> str:
    drive.put("Out/K.docx", docx_with(["Price 100 per hour", "Total 100"]))
    return "Out/K.docx"


async def test_replace_ok(tools, drive, doc):
    etag = drive.entries[doc].etag
    r = j(await tools.docs_replace_text(doc, [{"find": "100", "replace": "120", "expected_count": 2}], etag))
    assert "error" not in r, r
    assert r["counts"] == [2]
    assert r["item"]["etag"] != etag
    assert "Total 120" in extract_text(drive.data(doc))


async def test_replace_requires_etag_match(tools, drive, doc):
    before = drive.data(doc)
    r = j(await tools.docs_replace_text(doc, [{"find": "100", "replace": "1", "expected_count": 2}], '"stale"'))
    assert r["error"] == "changed_since_read"
    assert drive.data(doc) == before
    assert "replace_file" not in drive.calls


async def test_replace_count_mismatch_writes_nothing(tools, drive, doc):
    etag = drive.entries[doc].etag
    r = j(await tools.docs_replace_text(doc, [{"find": "100", "replace": "1", "expected_count": 1}], etag))
    assert r["error"] == "count_mismatch"
    assert drive.entries[doc].etag == etag


async def test_replace_locked(tools, drive, doc):
    etag = drive.entries[doc].etag
    before = drive.data(doc)
    drive.locked.add(doc)
    r = j(await tools.docs_replace_text(doc, [{"find": "100", "replace": "1", "expected_count": 2}], etag))
    assert r["error"] == "locked"
    assert drive.data(doc) == before and drive.entries[doc].etag == etag
    assert drive.calls.count("replace_file") == 1  # no retry loop


async def test_replace_validates_items(tools, drive, doc):
    etag = drive.entries[doc].etag
    bad = [
        [],
        [{"find": "1", "replace": "2"}],
        [{"find": "1", "replace": "2", "expected_count": -1}],
        [{"find": "1", "replace": "2", "expected_count": True}],
        [{"find": "1", "replace": "2", "expected_count": 0}] * 51,
    ]
    for reps in bad:
        r = j(await tools.docs_replace_text(doc, reps, etag))
        assert r["error"] == "fields_mismatch", reps
    assert drive.calls == []


async def test_protected_needs_confirm(tools, drive):
    etag = drive.entries[TPL].etag
    reps = [{"find": "Agreement", "replace": "Contract", "expected_count": 1}]
    r = j(await tools.docs_replace_text(TPL, reps, etag))
    assert r["error"] == "protected"
    assert drive.calls == []
    # Case-insensitive prefix match on the file name.
    r = j(await tools.docs_move(TPL, "Templates/tpl_old.docx", etag))
    assert r["error"] == "protected"
    # Moving something INTO a protected name also needs confirmation.
    drive.put("Out/plain.docx", b"x")
    r = j(await tools.docs_move("Out/plain.docx", "Templates/TPL_new.docx", drive.entries["Out/plain.docx"].etag))
    assert r["error"] == "protected"
    assert "move" not in drive.calls

    # Case folding: a lower-case variant of the prefix is protected as a source...
    drive.put("Templates/tpl_lower.docx", drive.data(TPL))
    r = j(await tools.docs_replace_text("Templates/tpl_lower.docx", reps, drive.entries["Templates/tpl_lower.docx"].etag))
    assert r["error"] == "protected"
    # ...and as a target, with an unprotected source.
    r = j(await tools.docs_move("Out/plain.docx", "Out/Tpl_X.docx", drive.entries["Out/plain.docx"].etag))
    assert r["error"] == "protected"
    assert "Out/plain.docx" in drive.entries

    ok = j(await tools.docs_replace_text(TPL, reps, etag, confirm_template_change=True))
    assert "error" not in ok, ok
    # Copy from a protected template is allowed.
    c = j(await tools.docs_copy(TPL, "Out/copy.docx"))
    assert c["item"]["path"] == "Out/copy.docx"


# ---- move / copy / folder / list / read ---------------------------------


async def test_move_never_overwrites(tools, drive):
    drive.put("Out/a.docx", b"a")
    drive.put("Out/b.docx", b"b")
    r = j(await tools.docs_move("Out/a.docx", "Out/b.docx", drive.entries["Out/a.docx"].etag))
    assert r["error"] == "already_exists"
    assert drive.data("Out/b.docx") == b"b" and "Out/a.docx" in drive.entries

    ok = j(await tools.docs_move("Out/a.docx", "Out/c.docx", drive.entries["Out/a.docx"].etag))
    assert ok["item"]["path"] == "Out/c.docx"


async def test_move_locked(tools, drive):
    drive.put("Out/a.docx", b"a")
    drive.locked.add("Out/a.docx")
    r = j(await tools.docs_move("Out/a.docx", "Out/z.docx", drive.entries["Out/a.docx"].etag))
    assert r["error"] == "locked"
    assert "Out/a.docx" in drive.entries and "Out/z.docx" not in drive.entries


async def test_copy_never_overwrites(tools, drive):
    drive.put("Out/a.docx", b"a")
    drive.put("Out/b.docx", b"b")
    r = j(await tools.docs_copy("Out/a.docx", "Out/b.docx"))
    assert r["error"] == "already_exists"
    assert drive.data("Out/b.docx") == b"b"


async def test_create_folder(tools, drive):
    r = j(await tools.docs_create_folder("Out/2026"))
    assert r["item"]["is_folder"] is True
    assert j(await tools.docs_create_folder("Out/2026"))["error"] == "already_exists"


async def test_list(tools, drive):
    r = j(await tools.docs_list())
    assert r["count"] == 2 and {i["path"] for i in r["items"]} == {"Templates", "Out"}
    r = j(await tools.docs_list("Templates"))
    assert [i["path"] for i in r["items"]] == [TPL]
    r = j(await tools.docs_list(recursive=True))
    assert r["count"] == 3


async def test_read_text_docx_and_pdf(tools, drive):
    r = j(await tools.docs_read_text(TPL))
    assert r["placeholders"] == ["NUM", "NAME"]
    assert "Agreement {{NUM}}" in r["text"] and r["truncated"] is False
    assert r["etag"] == drive.entries[TPL].etag and r["chars"] == len(r["text"])

    j(await tools.docs_fill_template(TPL, FIELDS, "Out/R"))
    p = j(await tools.docs_read_text("Out/R.pdf"))
    assert "Party: Alex Example" in p["text"] and "placeholders" not in p

    drive.put("Out/n.exe", b"MZ")
    assert j(await tools.docs_read_text("Out/n.exe"))["error"] == "invalid_path"


async def test_read_text_plain_files(tools, drive):
    drive.put("Out/n.txt", "строка 1\r\nстрока 2".encode())
    r = j(await tools.docs_read_text("Out/n.txt"))
    assert r["text"] == "строка 1\r\nстрока 2" and r["etag"] == drive.entries["Out/n.txt"].etag
    assert "placeholders" not in r and r["truncated"] is False

    drive.put("Out/t.md", b"\xef\xbb\xbf# T\n<a href=\"https://x.example\">pay</a>")
    assert j(await tools.docs_read_text("Out/t.md"))["text"] == '# T\n<a href="https://x.example">pay</a>'

    drive.put("Out/s.HTML", b"<p>Hi</p>")
    assert j(await tools.docs_read_text("Out/s.HTML"))["text"] == "<p>Hi</p>"
    drive.put("Out/s.htm", b"<p>Hi</p>")
    assert j(await tools.docs_read_text("Out/s.htm"))["text"] == "<p>Hi</p>"


async def test_read_text_rejects_non_utf8(tools, drive):
    drive.put("Out/bad.txt", b"\xff\xfe\x00b")
    r = j(await tools.docs_read_text("Out/bad.txt"))
    assert r["error"] == "template_unsupported" and "UTF-8" in r["message"]


async def test_read_text_plain_truncates(drive):
    drive.put("Out/long.md", b"y" * 500)
    t = DocsTools(DocsSettings(docs_drive_id="d", max_text_chars=100), drive)
    r = j(await t.docs_read_text("Out/long.md"))
    assert r["truncated"] is True and r["chars"] == 100


async def test_read_text_truncates(drive, docx_with):
    drive.put("Out/long.docx", docx_with(["x" * 500]))
    t = DocsTools(DocsSettings(docs_drive_id="d", max_text_chars=100), drive)
    r = j(await t.docs_read_text("Out/long.docx"))
    assert r["truncated"] is True and r["chars"] == 100 and len(r["text"]) == 100


async def test_invalid_path_never_calls_graph(tools, drive):
    bad = ["/abs.docx", "a/../b.docx", "a//b.docx", "a/b.docx.", 'a/"q".docx', ""]
    reps = [{"find": "a", "replace": "b", "expected_count": 1}]
    for p in bad:
        results = [
            await tools.docs_read_text(p),
            await tools.docs_fill_template(TPL, FIELDS, p or "x/"),
            await tools.docs_fill_template(p, FIELDS, "Out/ok"),
            await tools.docs_convert_to_pdf(p),
            await tools.docs_replace_text(p, reps, '"e"'),
            await tools.docs_copy(p, "Out/ok.docx"),
            await tools.docs_copy(TPL, p),
            await tools.docs_move(p, "Out/ok.docx", '"e"'),
            await tools.docs_move("Out/ok.docx", p, '"e"'),
            await tools.docs_create_folder(p),
        ]
        if p:
            results.append(await tools.docs_list(p))
        for res in results:
            assert j(res)["error"] == "invalid_path", (p, res)
    assert drive.calls == []


async def test_unexpected_exception_is_generic(tools, drive, caplog):
    raised = []

    async def boom(*a, **k):
        raised.append(1)
        raise RuntimeError("secret detail Out/K.docx")

    drive.download = boom
    r = j(await tools.docs_read_text("Out/K.docx"))
    assert raised == [1]  # the exception really happened inside the tool
    assert r == {"error": "graph_error", "message": "unexpected error"}
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


async def test_move_folder_needs_confirm(tools, drive):
    drive.mkdir("Templates/Old")
    drive.put("Templates/Old/TPL_inner.docx", b"t")
    drive.mkdir("Archive")
    etag = drive.entries["Templates/Old"].etag
    r = j(await tools.docs_move("Templates/Old", "Archive/Old", etag))
    assert r["error"] == "protected"
    assert "move" not in drive.calls and "Templates/Old/TPL_inner.docx" in drive.entries

    ok = j(await tools.docs_move("Templates/Old", "Archive/Old", etag, confirm_template_change=True))
    assert ok["item"]["path"] == "Archive/Old" and ok["item"]["is_folder"] is True
    assert "Archive/Old/TPL_inner.docx" in drive.entries


async def test_convert_protected_pdf_needs_confirm(tools, drive, docx_with):
    drive.put("Templates/TPL_Form.docx", docx_with(["Form"]))
    drive.put("Templates/TPL_Form.pdf", b"%PDF old")
    etag = drive.entries["Templates/TPL_Form.pdf"].etag
    r = j(await tools.docs_convert_to_pdf("Templates/TPL_Form.docx", if_match_pdf=etag))
    assert r["error"] == "protected"
    assert drive.data("Templates/TPL_Form.pdf") == b"%PDF old" and "download_pdf" not in drive.calls

    ok = j(await tools.docs_convert_to_pdf("Templates/TPL_Form.docx", if_match_pdf=etag, confirm_template_change=True))
    assert "error" not in ok, ok
    assert drive.data("Templates/TPL_Form.pdf") != b"%PDF old"


@pytest.mark.parametrize(("mode", "kind"), [("409", "already_exists"), ("monitor", "graph_error")])
async def test_copy_clash_both_graph_behaviours(tools, drive, mode, kind):
    drive.copy_conflict = mode
    drive.put("Out/a.docx", b"a")
    drive.put("Out/b.docx", b"b")
    etag = drive.entries["Out/b.docx"].etag
    r = j(await tools.docs_copy("Out/a.docx", "Out/b.docx"))
    assert r["error"] == kind
    assert drive.data("Out/b.docx") == b"b" and drive.entries["Out/b.docx"].etag == etag


async def test_fill_field_count_cap(tools, drive):
    r = j(await tools.docs_fill_template(TPL, {f"K{i}": "v" for i in range(201)}, "Out/many"))
    assert r["error"] == "fields_mismatch" and drive.calls == []
