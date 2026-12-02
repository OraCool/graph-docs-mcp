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


# --- formulas and formatting (0.2.0) ---


def test_formulas_off_by_default_keep_text():
    wb = read(build_xlsx([SheetSpec.model_validate(sheet(rows=[["A"], ["=1+1"]]))]))
    c = wb["Summary"]["A2"]
    assert c.value == "=1+1" and c.data_type == "s"


def test_formulas_on_writes_formula():
    s = sheet(rows=[["A", "B"], [2, "=A2*3"], ["x", "=IF(N(A2)>0,\"ok\",\"no\")"]], formulas=True)
    ws = read(build_xlsx([SheetSpec.model_validate(s)]))["Summary"]
    assert ws["B2"].value == "=A2*3" and ws["B2"].data_type == "f"
    assert ws["B3"].data_type == "f"


def test_formula_cross_sheet_reference_allowed():
    s1 = sheet(name="Cond", rows=[["k"], [3]])
    s2 = sheet(name="G1", rows=[["v"], ["=Cond!A2*2"]], formulas=True)
    ws = read(build_xlsx([SheetSpec.model_validate(s1), SheetSpec.model_validate(s2)]))["G1"]
    assert ws["A2"].data_type == "f"


@pytest.mark.parametrize(
    "f",
    [
        "=WEBSERVICE(\"http://x\")",
        "=HYPERLINK(\"http://x\",\"a\")",
        "='C:\\[x.xlsx]S'!A1",
        "=[1]Sheet!A1",
        "=cmd|' /c calc'!A0",
        "=IMPORTDATA(\"x\")",
        "=CALL(\"a\")",
        "=_xll.Run(1)",
        "=_xlfn.WEBSERVICE(\"x\")",
        "=WEBSERVICE (\"x\")",
        "=" + "A" * 2000,
    ],
)
def test_dangerous_formulas_refused(f):
    from graph_docs_mcp.errors import DocsError

    with pytest.raises(DocsError) as e:
        build_xlsx([SheetSpec.model_validate(sheet(rows=[["A"], [f]], formulas=True))])
    assert e.value.kind == "fields_mismatch"
    assert "http" not in str(e.value) and "calc" not in str(e.value)


def test_styles_ranges_and_font():
    s = sheet(
        rows=[["Name", "Amount"], ["Alex", 10], ["Bo", 0]],
        font="Arial",
        font_size=10,
        styles=[
            {"range": "A3:B3", "font_color": "808080", "italic": True},
            {"range": "B2:B3", "number_format": '#,##0 "€";-#,##0 "€";-', "fill": "FFF2CC"},
            {"range": "A1", "bold": True, "wrap": True},
        ],
        autofilter="A1:B3",
    )
    ws = read(build_xlsx([SheetSpec.model_validate(s)]))["Summary"]
    assert ws["A2"].font.name == "Arial" and ws["A2"].font.sz == 10
    assert ws["A3"].font.color.rgb.endswith("808080") and ws["A3"].font.italic
    assert ws["B2"].number_format.startswith("#,##0") and ws["B2"].fill.fgColor.rgb.endswith("FFF2CC")
    assert ws["A1"].font.bold and ws["A1"].alignment.wrap_text
    assert ws.auto_filter.ref == "A1:B3"


def test_conditional_formatting():
    s = sheet(
        rows=[["Debt"], [5], [0]],
        conditional=[{"range": "A2:A3", "formula": "A2>0", "fill": "F8CBAD", "font_color": "9C0006"}],
    )
    ws = read(build_xlsx([SheetSpec.model_validate(s)]))["Summary"]
    rules = list(ws.conditional_formatting)
    assert len(rules) == 1 and rules[0].rules[0].formula == ["A2>0"]


@pytest.mark.parametrize(
    "bad",
    [
        {"styles": [{"range": "A1:B", "bold": True}]},
        {"styles": [{"range": "A1", "fill": "red"}]},
        {"autofilter": "A1;B2"},
        {"font": "Arial<script>"},
        {"conditional": [{"range": "A1", "formula": "WEBSERVICE(\"x\")", "fill": "FF0000"}]},
        {"styles": [{"range": "A1", "bold": True, "extra": 1}]},
    ],
)
async def test_invalid_formatting_refused(bad, tools):
    out = j(await tools.docs_write_xlsx("Out/x.xlsx", [sheet(**bad)]))
    assert out["error"] == "fields_mismatch"



async def test_huge_styled_range_is_too_large(tools):
    out = j(await tools.docs_write_xlsx("Out/x.xlsx", [sheet(styles=[{"range": "A1:XFD1048576", "bold": True}])]))
    assert out["error"] == "too_large"


async def test_formula_error_does_not_echo(tools):
    out = j(await tools.docs_write_xlsx("Out/f.xlsx", [sheet(rows=[["A"], ["=WEBSERVICE(\"ZZ-secret\")"]], formulas=True)]))
    assert out["error"] == "fields_mismatch" and "ZZ-secret" not in json.dumps(out)


async def test_reversed_range_cannot_bypass_style_cap(tools):
    styles = [{"range": "XFD1048576:A1", "bold": True}] + [{"range": "B5:A1", "bold": True}]
    out = j(await tools.docs_write_xlsx("Out/r.xlsx", [sheet(styles=styles)]))
    assert out["error"] == "too_large"


async def test_range_outside_sheet_refused(tools):
    out = j(await tools.docs_write_xlsx("Out/r.xlsx", [sheet(styles=[{"range": "A1:A9999999", "bold": True}])]))
    assert out["error"] == "fields_mismatch"


def test_reversed_small_range_is_normalised():
    ws = read(build_xlsx([SheetSpec.model_validate(sheet(styles=[{"range": "B2:A1", "italic": True}]))]))["Summary"]
    assert ws["A1"].font.italic and ws["B2"].font.italic


@pytest.mark.parametrize(
    "f",
    ["=LAMBDA(x,x)(1)", "=LET(a,1,a)", "=MyName(1)", "=_xlws.FILTER(A1:A2,A1:A2)", "={1,2}", "=SUM(A1:A2)+FOO(1)"],
)
def test_non_allowlisted_functions_refused(f):
    from graph_docs_mcp.errors import DocsError

    with pytest.raises(DocsError):
        build_xlsx([SheetSpec.model_validate(sheet(rows=[["A"], [f]], formulas=True))])


@pytest.mark.parametrize(
    "f",
    [
        '=IF(F2="","нет договора",IF(G2<>"действует",G2,"ok"))',
        "=MAX(0,O2-I2)*'Оплаты (€)'!B2",
        "=_xlfn.XLOOKUP(A2,B:B,C:C)",
        '=IF(N(L2)>=Условия!C2,"оплачен","нет оплаты")',
    ],
)
def test_allowlisted_formulas_accepted(f):
    s1 = sheet(name="Условия", rows=[["k"], [1]])
    s2 = sheet(name="Оплаты (€)", rows=[["k"], [1]])
    s3 = sheet(name="G", rows=[["v"], [f]], formulas=True)
    build_xlsx([SheetSpec.model_validate(x) for x in (s1, s2, s3)])


@pytest.mark.parametrize(
    "f",
    [
        "='C:\\x\\Sheet'!A1",
        "='\\\\srv\\share'!A1",
        "='Other'!A1",
        "=Other!A1",
        "='http://x/a'!A1",
        "=SUM('Missing sheet'!A1:A3)",
    ],
)
def test_sheet_qualifier_must_be_in_workbook(f):
    from graph_docs_mcp.errors import DocsError

    with pytest.raises(DocsError):
        build_xlsx([SheetSpec.model_validate(sheet(name="G", rows=[["v"], [f]], formulas=True))])


def test_string_literal_with_quote_and_bang_is_fine():
    s = sheet(name="G", rows=[["v"], ['=IF(A1="it\'s!","a","b")']], formulas=True)
    build_xlsx([SheetSpec.model_validate(s)])


@pytest.mark.parametrize(
    "f",
    [
        "='x\"'!A1&WEBSERVICE(\"u\")&'\"y'!A1",
        "=SUM",
        "=MyName",
        "=SUM(MyRange)",
        "=A1:B2 WEBSERVICE(1)",
    ],
)
def test_tokenizer_level_bypasses_refused(f):
    from graph_docs_mcp.errors import DocsError

    with pytest.raises(DocsError):
        build_xlsx([SheetSpec.model_validate(sheet(name='x"', rows=[["v"], [f]], formulas=True))])


def test_quoted_sheet_with_double_quote_ok():
    s1 = sheet(name='Q"t', rows=[["k"], [1]])
    s2 = sheet(name="G", rows=[["v"], ["='Q\"t'!A2*2"]], formulas=True)
    build_xlsx([SheetSpec.model_validate(s1), SheetSpec.model_validate(s2)])


# --- automatic row height for wrapped text (0.2.1) ---------------------------------------------------------------


def test_wrapped_long_text_gets_taller_row_and_top_alignment():
    long = "word " * 60  # ~300 chars into a 30-wide column -> several lines
    wb = read(build_xlsx([sheet(header=False, rows=[["a", long], ["b", "short"]], column_widths=[10, 30],
                                styles=[{"range": "B1:B2", "wrap": True}])]))
    ws = wb["Summary"]
    assert ws.row_dimensions[1].height is not None and ws.row_dimensions[1].height >= 5 * 12
    assert ws["B1"].alignment.vertical == "top" and ws["B1"].alignment.wrap_text
    assert ws["A1"].alignment.vertical == "top"  # neighbours in the row align with it
    assert ws.row_dimensions[2].height is None  # one line: Excel default height kept


def test_wrapped_header_row_grows_for_narrow_columns():
    wb = read(build_xlsx([sheet(header=False, rows=[["Оплатили всё к дате", "x"]], column_widths=[9, 9],
                                styles=[{"range": "A1:B1", "wrap": True, "bold": True}])]))
    assert wb["Summary"].row_dimensions[1].height >= 2 * 12


def test_explicit_newlines_count_as_lines():
    wb = read(build_xlsx([sheet(header=False, rows=[["one\ntwo\nthree"]], column_widths=[40],
                                styles=[{"range": "A1", "wrap": True}])]))
    assert wb["Summary"].row_dimensions[1].height >= 3 * 12


def test_unwrapped_and_formula_cells_do_not_change_height():
    wb = read(build_xlsx([sheet(header=False, formulas=True, rows=[["x" * 500, "=SUM(1,2)"]], column_widths=[10, 5],
                                styles=[{"range": "B1", "wrap": True}])]))
    assert wb["Summary"].row_dimensions[1].height is None


def test_row_height_is_capped_at_excel_maximum():
    wb = read(build_xlsx([sheet(header=False, rows=[["x " * 10000]], column_widths=[2],
                                styles=[{"range": "A1", "wrap": True}])]))
    assert wb["Summary"].row_dimensions[1].height <= 409


def test_row_fitting_only_visits_existing_cells():
    # Two one-cell styles at opposite corners must not make the writer walk the whole sheet.
    styles = [{"range": "A1", "wrap": True}, {"range": "XFD1048576", "bold": True}]
    wb = read(build_xlsx([sheet(header=False, rows=[["word " * 40]], column_widths=[10], styles=styles)]))
    ws = wb["Summary"]
    assert ws.row_dimensions[1].height > 15
    assert ws["A1"].alignment.vertical == "top"
    assert len(ws._cells) <= 3
