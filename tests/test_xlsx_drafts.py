import io
import json

import pytest
from fake_drive import FakeDrive
from openpyxl import load_workbook

from graph_docs_mcp import tools as tools_mod
from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.tools import DocsTools
from graph_docs_mcp.xlsx_writer import SheetSpec, build_xlsx, parse_sheets

OUT = "Out/Report.xlsx"


def j(s: str) -> dict:
    return json.loads(s)


def read(data: bytes):
    return load_workbook(io.BytesIO(data))


@pytest.fixture
def drive() -> FakeDrive:
    d = FakeDrive()
    d.mkdir("Out")
    return d


@pytest.fixture
def tools(drive) -> DocsTools:
    return DocsTools(DocsSettings(docs_drive_id="d", docs_protected_prefixes="TPL_"), drive)


# ---- column_formulas -----------------------------------------------------


def test_column_formulas_fill_data_rows():
    spec = SheetSpec(
        name="S",
        rows=[["a", "b", "sum"], [1, 2], [3, 4, "manual"], [], [5, 6]],
        column_formulas={"C": "=A{r}+B{r}"},
    )
    ws = read(build_xlsx([spec]))["S"]
    assert ws["C1"].value == "sum"
    assert ws["C2"].value == "=A2+B2" and ws["C2"].data_type == "f"
    assert ws["C3"].value == "manual"  # an explicit value wins
    assert ws["C4"].value is None  # empty row skipped
    assert ws["C5"].value == "=A5+B5"


def test_column_formulas_without_header_start_at_row_1():
    spec = SheetSpec(name="S", rows=[[1], [2]], header=False, column_formulas={"B": "=A{r}*2"})
    ws = read(build_xlsx([spec]))["S"]
    assert ws["B1"].value == "=A1*2" and ws["B2"].value == "=A2*2"


def test_column_formulas_may_reference_other_sheets():
    specs = [
        SheetSpec(name="Sum", rows=[["n", "v"], ["x"]], column_formulas={"B": "=Data!A{r}"}),
        SheetSpec(name="Data", rows=[[1], [2]]),
    ]
    ws = read(build_xlsx(specs))["Sum"]
    assert ws["B2"].value == "=Data!A2"


@pytest.mark.parametrize(
    "cf",
    [
        {"B": '=WEBSERVICE("http://x")'},
        {"B": "=Other!A{r}"},  # unknown sheet
        {"B": "A{r}"},  # not a formula
        {"b1": "=A{r}"},  # not a column letter
        {"ZZZZ": "=A{r}"},
        {"HA": "=A{r}"},  # beyond MAX_COLS (200)
        {"B": "=A{x}"},  # unknown placeholder
    ],
)
def test_bad_column_formulas_refused(cf):
    from graph_docs_mcp.errors import DocsError

    with pytest.raises(DocsError) as e:
        parse_sheets([{"name": "S", "rows": [["h"], [1]], "column_formulas": cf}])
    assert e.value.kind == "fields_mismatch"
    assert "WEBSERVICE" not in e.value.message and "Other" not in e.value.message


def test_column_formulas_count_towards_cell_cap(monkeypatch):
    from graph_docs_mcp import xlsx_writer
    from graph_docs_mcp.errors import DocsError

    monkeypatch.setattr(xlsx_writer, "MAX_CELLS", 10)
    rows = [["h"]] + [[i] for i in range(5)]  # 6 cells
    with pytest.raises(DocsError) as e:
        parse_sheets([{"name": "S", "rows": rows, "column_formulas": {"B": "=A{r}", "C": "=A{r}"}}])
    assert e.value.kind == "too_large"


async def test_write_xlsx_accepts_column_formulas(tools, drive):
    r = j(await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["a", "b"], [1]], "column_formulas": {"B": "=A{r}*2"}}]))
    assert r["created"] is True, r
    assert read(drive.data(OUT))["S"]["B2"].value == "=A2*2"


# ---- drafts --------------------------------------------------------------


async def test_draft_round_trip_in_chunks(tools, drive):
    b = j(await tools.docs_xlsx_begin(OUT))
    did = b["draft_id"]
    assert len(did) >= 20
    head = {"name": "Data", "rows": [["n", "v", "x2"], [1, 10]], "column_formulas": {"C": "=B{r}*2"}, "freeze": "A2"}
    a1 = j(await tools.docs_xlsx_append(did, [head, {"name": "Sum", "rows": [["total"], ["=SUM(Data!B:B)"]], "formulas": True}]))
    assert a1["sheets"] == [{"name": "Data", "rows": 2}, {"name": "Sum", "rows": 2}]
    a2 = j(await tools.docs_xlsx_append(did, [{"name": "Data", "rows": [[2, 20], [3, 30]]}]))
    assert a2["sheets"][0] == {"name": "Data", "rows": 4}
    c = j(await tools.docs_xlsx_commit(did))
    assert c["created"] is True and c["item"]["path"] == OUT
    wb = read(drive.data(OUT))
    assert wb.sheetnames == ["Data", "Sum"]
    ws = wb["Data"]
    assert [ws.cell(row=i, column=2).value for i in range(1, 5)] == ["v", 10, 20, 30]
    assert ws["C4"].value == "=B4*2" and ws.freeze_panes == "A2"
    assert wb["Sum"]["A2"].value == "=SUM(Data!B:B)"
    # the draft is gone after a successful commit
    gone = j(await tools.docs_xlsx_commit(did))
    assert gone["error"] == "not_found"


async def test_draft_replaces_existing_with_if_match(tools, drive):
    first = j(await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["old"]]}]))
    etag = first["item"]["etag"]
    exists = j(await tools.docs_xlsx_begin(OUT))
    assert exists["error"] == "already_exists" and exists["item"]["etag"] == etag
    did = j(await tools.docs_xlsx_begin(OUT, if_match=etag))["draft_id"]
    await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["new"]]}])
    c = j(await tools.docs_xlsx_commit(did))
    assert c["created"] is False
    assert read(drive.data(OUT))["S"]["A1"].value == "new"


async def test_commit_conflict_keeps_draft_and_retry_with_new_etag(tools, drive):
    etag = j(await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["v1"]]}]))["item"]["etag"]
    did = j(await tools.docs_xlsx_begin(OUT, if_match=etag))["draft_id"]
    await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["mine"]]}])
    newer = j(await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["v2"]]}], if_match=etag))["item"]["etag"]
    conflict = j(await tools.docs_xlsx_commit(did))
    assert conflict["error"] == "changed_since_read"
    ok = j(await tools.docs_xlsx_commit(did, if_match=newer))
    assert ok["created"] is False
    assert read(drive.data(OUT))["S"]["A1"].value == "mine"


async def test_begin_checks_path_and_protection(tools, drive):
    assert j(await tools.docs_xlsx_begin("Out/x.docx"))["error"] == "invalid_path"
    assert j(await tools.docs_xlsx_begin("../x.xlsx"))["error"] == "invalid_path"
    assert j(await tools.docs_xlsx_begin("Out/missing.xlsx", if_match="e1"))["error"] == "not_found"
    etag = j(await tools.docs_write_xlsx("Out/TPL_a.xlsx", [{"name": "S", "rows": [["t"]]}]))["item"]["etag"]
    assert j(await tools.docs_xlsx_begin("Out/TPL_a.xlsx", if_match=etag))["error"] == "protected"
    assert "draft_id" in j(await tools.docs_xlsx_begin("Out/TPL_a.xlsx", if_match=etag, confirm_template_change=True))


async def test_later_chunk_may_only_add_rows(tools):
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["h"], [1]]}])
    r = j(await tools.docs_xlsx_append(did, [{"name": "s", "rows": [[2]], "freeze": "A2"}]))
    assert r["error"] == "fields_mismatch" and "first chunk" in r["message"]


async def test_append_checks_running_limits(tools, monkeypatch):
    from graph_docs_mcp import xlsx_writer

    monkeypatch.setattr(xlsx_writer, "MAX_ROWS", 3)
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    assert "error" not in j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["h"], [1]]}]))
    r = j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [[2], [3]]}]))
    assert r["error"] == "too_large"
    # the failed chunk was not applied
    assert j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [[2]]}]))["sheets"][0]["rows"] == 3


async def test_append_rejects_bad_formula_early_but_allows_forward_sheet_refs(tools):
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    fwd = j(await tools.docs_xlsx_append(did, [{"name": "Sum", "rows": [["t"], ["=Later!A1"]], "formulas": True}]))
    assert "error" not in fwd, fwd
    bad = j(await tools.docs_xlsx_append(did, [{"name": "X", "rows": [['=WEBSERVICE("http://x")']], "formulas": True}]))
    assert bad["error"] == "fields_mismatch"
    # the forward reference is resolved at commit: without the sheet, commit refuses
    r = j(await tools.docs_xlsx_commit(did))
    assert r["error"] == "fields_mismatch"
    await tools.docs_xlsx_append(did, [{"name": "Later", "rows": [[1]]}])
    assert j(await tools.docs_xlsx_commit(did))["created"] is True


async def test_unknown_and_expired_drafts(tools, monkeypatch):
    assert j(await tools.docs_xlsx_append("nope", [{"name": "S", "rows": [[1]]}]))["error"] == "not_found"
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    now = [1000.0]
    monkeypatch.setattr(tools_mod.time, "monotonic", lambda: now[0])
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    now[0] += tools_mod.DRAFT_TTL_SECONDS + 1
    assert j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [[1]]}]))["error"] == "not_found"


async def test_commit_of_empty_draft_refused(tools):
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    assert j(await tools.docs_xlsx_commit(did))["error"] == "fields_mismatch"


async def test_draft_count_is_capped(tools):
    ids = [j(await tools.docs_xlsx_begin(f"Out/r{i}.xlsx"))["draft_id"] for i in range(tools_mod.MAX_DRAFTS)]
    assert len(set(ids)) == tools_mod.MAX_DRAFTS
    r = j(await tools.docs_xlsx_begin("Out/one-more.xlsx"))
    assert r["error"] == "too_large"


async def test_draft_errors_do_not_echo_values(tools):
    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    r = await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["secret-value", float("nan")]]}])
    assert "secret-value" not in r and json.loads(r)["error"] == "fields_mismatch"


async def test_draft_tools_through_the_server(drive):
    from graph_docs_mcp.server import build_server

    srv = build_server(DocsSettings(docs_drive_id="d"), client=drive)

    async def call(name, args):
        res = await srv.call_tool(name, args)
        return json.loads(res.content[0].text)

    did = (await call("docs_xlsx_begin", {"path": OUT}))["draft_id"]
    rows = [[i, i * 2] for i in range(150)]
    for k in range(0, 150, 50):
        chunk = {"name": "S", "rows": rows[k : k + 50]}
        if k == 0:
            chunk = {"name": "S", "rows": [["a", "b"]] + rows[:50], "column_formulas": {"C": "=A{r}+B{r}"}}
        assert "error" not in await call("docs_xlsx_append", {"draft_id": did, "sheets": [chunk]})
    later = await call("docs_xlsx_append", {"draft_id": did, "sheets": [{"name": "S", "rows": [[1, 2]], "freeze": "A2"}]})
    assert later["error"] == "fields_mismatch"  # options set on a later chunk are refused through the SDK too
    r = await call("docs_xlsx_commit", {"draft_id": did})
    assert r["created"] is True
    ws = read(drive.data(OUT))["S"]
    assert ws.max_row == 151 and ws["C151"].value == "=A151+B151"


# ---- review fixes ----------------------------------------------------------


@pytest.mark.parametrize(
    "f",
    [
        "=Sheet{r}!A1",  # {r} inside a sheet name
        "='x{r}'!A1",
        "='Data A{r}'!B1",
        "=A{r}{r}{r}",
        "={r}+1",  # not after a column letter
        "=SUM{r}(A1)",
        "=ABCD{r}",
    ],
)
def test_row_placeholder_only_as_a_row_number(f):
    from graph_docs_mcp.errors import DocsError

    specs = [{"name": "Sheet1", "rows": [[1]]}, {"name": "S", "header": False, "rows": [[1], [2]], "column_formulas": {"B": f}}]
    with pytest.raises(DocsError) as e:
        parse_sheets(specs)
    assert e.value.kind == "fields_mismatch"


@pytest.mark.parametrize(
    "f",
    ["=A{r}+$B{r}", "=Data!A{r}*2", "='Pay (€)'!$C{r}", '=IF(A{r}="","x{r}",SUM(A{r}:C{r}))', "=$A$1*A{r}"],
)
def test_row_placeholder_valid_uses(f):
    specs = [
        {"name": "Data", "rows": [[1]]},
        {"name": "Pay (€)", "rows": [[1]]},
        {"name": "S", "rows": [["h"], [1]], "column_formulas": {"D": f}},
    ]
    parse_sheets(specs)


def test_digits_after_row_placeholder_refused(monkeypatch):
    from graph_docs_mcp import xlsx_writer
    from graph_docs_mcp.errors import DocsError

    # a reference that is valid at row 1 but past Excel's row limit at the last row
    monkeypatch.setattr(xlsx_writer, "EXCEL_MAX_ROW", 3)
    with pytest.raises(DocsError):
        parse_sheets([{"name": "S", "header": False, "rows": [[1], [2], [3]], "column_formulas": {"B": "=A{r}9"}}])


def test_generated_formula_text_counts_towards_char_cap(monkeypatch):
    from graph_docs_mcp import xlsx_writer
    from graph_docs_mcp.errors import DocsError

    monkeypatch.setattr(xlsx_writer, "MAX_TOTAL_CHARS", 1000)
    long_f = "=" + "+".join(["A{r}"] * 40)  # ~200 chars per generated cell
    with pytest.raises(DocsError) as e:
        parse_sheets([{"name": "S", "header": False, "rows": [[1]] * 10, "column_formulas": {"B": long_f}}])
    assert e.value.kind == "too_large"


async def test_append_refused_while_commit_in_progress(tools, drive, monkeypatch):
    import asyncio

    did = j(await tools.docs_xlsx_begin(OUT))["draft_id"]
    await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["h"], [1]]}])
    gate = asyncio.Event()
    real_create = drive.create_file

    async def slow_create(rel, data):
        await gate.wait()
        return await real_create(rel, data)

    monkeypatch.setattr(drive, "create_file", slow_create)
    commit = asyncio.create_task(tools.docs_xlsx_commit(did))
    await asyncio.sleep(0.05)
    r = j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [[2]]}]))
    assert r["error"] == "locked" and "commit" in r["message"]
    gate.set()
    assert j(await commit)["created"] is True


async def test_failed_commit_unlocks_the_draft(tools, drive):
    etag = j(await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["v1"]]}]))["item"]["etag"]
    did = j(await tools.docs_xlsx_begin(OUT, if_match=etag))["draft_id"]
    await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["a"]]}])
    await tools.docs_write_xlsx(OUT, [{"name": "S", "rows": [["v2"]]}], if_match=etag)
    assert j(await tools.docs_xlsx_commit(did))["error"] == "changed_since_read"
    assert "error" not in j(await tools.docs_xlsx_append(did, [{"name": "S", "rows": [["b"]]}]))
