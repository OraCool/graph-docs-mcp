import io
import json

import pytest
from fake_drive import FakeDrive
from openpyxl import load_workbook

from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.server import build_server
from graph_docs_mcp.tools import DocsTools
from graph_docs_mcp.xlsx_writer import SheetSpec, build_xlsx


def j(s: str) -> dict:
    return json.loads(s)


def sheet(**kw) -> dict:
    base = {"name": "Summary", "rows": [["Name", "Amount"], ["Alex", 10]]}
    base.update(kw)
    return base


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


def test_round_trip_values_and_types():
    rows = [["Name", "Qty", "Price", "Ok"], ["Alex", 3, 2.5, True], [None, 0, -1.25, False]]
    wb = read(build_xlsx([SheetSpec(name="Data", rows=rows), SheetSpec(name="Second", rows=[["x"]])]))
    assert wb.sheetnames == ["Data", "Second"]
    ws = wb["Data"]
    assert [[c.value for c in r] for r in ws.iter_rows()] == rows
    assert ws["B2"].value == 3 and isinstance(ws["B2"].value, int)
    assert ws["C2"].value == 2.5 and ws["D2"].value is True
    assert wb.properties.creator in (None, "") and wb.properties.lastModifiedBy in (None, "")


@pytest.mark.parametrize("text", ["=1+1", "@SUM(A1)", "+5", "-5+1", '=HYPERLINK("http://x","y")'])
def test_formula_text_not_executed(text):
    wb = read(build_xlsx([SheetSpec(name="S", rows=[["h"], [text]])]))
    c = wb["S"]["A2"]
    assert c.value == text and c.data_type == "s"


def test_header_bold_and_freeze():
    spec = SheetSpec(name="S", rows=[["a", "b"], [1, 2]], freeze="A2", column_widths=[12, 30.5], number_formats={1: "0.00"})
    ws = read(build_xlsx([spec]))["S"]
    assert ws["A1"].font.b and ws["B1"].font.b and not ws["A2"].font.b
    assert ws.freeze_panes == "A2"
    assert ws.column_dimensions["A"].width == 12 and ws.column_dimensions["B"].width == 30.5
    assert ws["B2"].number_format == "0.00" and ws["A2"].number_format == "General"
    plain = read(build_xlsx([SheetSpec(name="S", rows=[["a"]], header=False)]))["S"]
    assert not plain["A1"].font.b


async def test_limits_enforced(tools):
    bad = [
        sheet(rows=[[1]] * 20_001),
        sheet(rows=[[1] * 201]),
        sheet(column_widths=[0]),
        sheet(column_widths=[256]),
        sheet(number_formats={5: "0"}),
        sheet(number_formats={0: "x" * 65}),
        sheet(freeze="a2"),
        sheet(freeze="A0"),
        sheet(freeze="A2; DROP"),
        sheet(rows=[[float("nan")]]),
        sheet(rows=[[float("inf")]]),
        sheet(rows=[["bad\x00control"]]),
    ]
    for s in bad:
        r = j(await tools.docs_write_xlsx("Out/a.xlsx", [s]))
        assert r["error"] == "fields_mismatch", s["rows"][:1]
    # total cells across sheets
    huge = [sheet(name=f"S{i}", rows=[[1] * 200] * 1000) for i in range(2)] + [
        sheet(name="T", rows=[[1] * 200] * 20_000)
    ]
    assert j(await tools.docs_write_xlsx("Out/a.xlsx", huge))["error"] == "too_large"
    many = [sheet(name=f"S{i}") for i in range(21)]
    assert j(await tools.docs_write_xlsx("Out/a.xlsx", many))["error"] == "fields_mismatch"
    assert j(await tools.docs_write_xlsx("Out/a.xlsx", []))["error"] == "fields_mismatch"
    assert "create_file" not in tools._c.calls


async def test_existing_needs_if_match(tools, drive):
    r = j(await tools.docs_write_xlsx("Out/t.xlsx", [sheet()]))
    assert r["created"] is True and r["item"]["path"] == "Out/t.xlsx"
    etag = r["item"]["etag"]
    again = j(await tools.docs_write_xlsx("Out/t.xlsx", [sheet(rows=[["new"]])]))
    assert again["error"] == "already_exists" and again["item"]["etag"] == etag
    assert read(drive.data("Out/t.xlsx"))["Summary"]["A1"].value == "Name"
    empty = j(await tools.docs_write_xlsx("Out/t.xlsx", [sheet()], if_match=""))
    assert empty["error"] == "changed_since_read"
    stale = j(await tools.docs_write_xlsx("Out/t.xlsx", [sheet()], if_match='"stale"'))
    assert stale["error"] == "changed_since_read"
    ok = j(await tools.docs_write_xlsx("Out/t.xlsx", [sheet(rows=[["new"]])], if_match=etag))
    assert ok["created"] is False and ok["item"]["etag"] != etag
    assert read(drive.data("Out/t.xlsx"))["Summary"]["A1"].value == "new"
    missing = j(await tools.docs_write_xlsx("Out/none.xlsx", [sheet()], if_match=etag))
    assert missing["error"] == "not_found"


async def test_path_and_protected(tools, drive):
    assert j(await tools.docs_write_xlsx("Out/t.csv", [sheet()]))["error"] == "invalid_path"
    assert j(await tools.docs_write_xlsx("../t.xlsx", [sheet()]))["error"] == "invalid_path"
    assert j(await tools.docs_write_xlsx("Out/UP.XLSX", [sheet()]))["created"] is True
    first = j(await tools.docs_write_xlsx("Out/TPL_x.xlsx", [sheet()]))
    etag = first["item"]["etag"]
    r = j(await tools.docs_write_xlsx("Out/TPL_x.xlsx", [sheet()], if_match=etag))
    assert r["error"] == "protected"
    r = j(await tools.docs_write_xlsx("Out/TPL_x.xlsx", [sheet()], if_match=etag, confirm_template_change=True))
    assert "error" not in r


async def test_sheet_name_rules(tools):
    for name in ["a[b", "a]b", "a:b", "a*b", "a?b", "a/b", "a\\b", "x" * 32, "", " lead", "'q"]:
        r = j(await tools.docs_write_xlsx("Out/n.xlsx", [sheet(name=name)]))
        assert r["error"] == "fields_mismatch", name
    r = j(await tools.docs_write_xlsx("Out/n.xlsx", [sheet(name="Sum"), sheet(name="sum")]))
    assert r["error"] == "fields_mismatch"
    ok = j(await tools.docs_write_xlsx("Out/n.xlsx", [sheet(name="x" * 31), sheet(name="Группа 1")]))
    assert "error" not in ok


async def test_error_messages_do_not_echo_values(tools):
    secret = "ZZ-secret-value"
    r = j(await tools.docs_write_xlsx("Out/e.xlsx", [sheet(name=secret + "[", rows=[[secret]])]))
    assert r["error"] == "fields_mismatch" and secret not in json.dumps(r)


async def test_schema_publishes_limits_and_call_through_server(drive):
    srv = build_server(DocsSettings(docs_drive_id="d"), client=drive)
    schema = {t.name: t.input_schema for t in await srv.list_tools()}["docs_write_xlsx"]
    assert schema["properties"]["path"]["maxLength"] == 400
    assert schema["properties"]["sheets"]["maxItems"] == 20 and schema["properties"]["sheets"]["minItems"] == 1
    props = schema["$defs"]["SheetSpec"]["properties"]
    assert props["name"]["maxLength"] == 31 and props["rows"]["maxItems"] == 20_000
    res = await srv.call_tool("docs_write_xlsx", {"path": "Out/s.xlsx", "sheets": [sheet()]})
    assert j(res.content[0].text)["created"] is True
    with pytest.raises(Exception):
        await srv.call_tool("docs_write_xlsx", {"path": "Out/s2.xlsx", "sheets": [sheet(column_widths=[0])]})


def test_formula_text_has_quote_prefix():
    ws = read(build_xlsx([SheetSpec(name="S", rows=[["h"], ["=1+1"], ["plain"]])]))["S"]
    assert ws["A2"].quotePrefix is True and not ws["A3"].quotePrefix


async def test_cell_text_and_total_chars_caps(tools):
    long = "x" * 32_768
    r = j(await tools.docs_write_xlsx("Out/c.xlsx", [sheet(rows=[[long]])]))
    assert r["error"] == "fields_mismatch"
    ok = j(await tools.docs_write_xlsx("Out/c.xlsx", [sheet(rows=[["x" * 32_767]])]))
    assert "error" not in ok
    # 320 cells of 32 767 chars > 10 000 000 total
    rows = [["x" * 32_767] * 20] * 16
    r = j(await tools.docs_write_xlsx("Out/c2.xlsx", [sheet(rows=rows)]))
    assert r["error"] == "too_large"
    srv_schema = SheetSpec.model_json_schema()
    assert "32767" in json.dumps(srv_schema)


async def test_history_reserved_and_big_ints(tools):
    for name in ("History", "history", "HISTORY"):
        assert j(await tools.docs_write_xlsx("Out/h.xlsx", [sheet(name=name)]))["error"] == "fields_mismatch"
    for v in (2**53 + 1, -(2**53) - 1, 10**30):
        r = j(await tools.docs_write_xlsx("Out/h.xlsx", [sheet(rows=[[v]])]))
        assert r["error"] == "fields_mismatch" and str(v) not in json.dumps(r)
    assert "error" not in j(await tools.docs_write_xlsx("Out/h.xlsx", [sheet(rows=[[2**53, -(2**53)]])]))


async def test_cheap_checks_run_before_build(tools, monkeypatch):
    from graph_docs_mcp import xlsx_writer

    def boom(*a, **k):
        raise AssertionError("built")

    monkeypatch.setattr(xlsx_writer, "build_xlsx", boom)
    assert j(await tools.docs_write_xlsx("Out/a.csv", [sheet()]))["error"] == "invalid_path"
    assert j(await tools.docs_write_xlsx("Out/a.xlsx", [sheet()], if_match=""))["error"] == "changed_since_read"
    assert j(await tools.docs_write_xlsx("Out/TPL_a.xlsx", [sheet()], if_match='"e"'))["error"] == "protected"
