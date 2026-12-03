import json

from fake_drive import FakeDrive

from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.server import INSTRUCTIONS, build_server

EXPECTED = {
    "docs_list",
    "docs_read_text",
    "docs_fill_template",
    "docs_convert_to_pdf",
    "docs_replace_text",
    "docs_write_xlsx",
    "docs_xlsx_begin",
    "docs_xlsx_append",
    "docs_xlsx_commit",
    "docs_copy",
    "docs_move",
    "docs_create_folder",
    "docs_stamp_pdf",
}
READ_ONLY = {"docs_list", "docs_read_text"}


def _server():
    return build_server(DocsSettings(docs_drive_id="d"), client=FakeDrive())


async def test_tool_list_is_exact_13():
    tools = await _server().list_tools()
    assert {t.name for t in tools} == EXPECTED
    assert len(tools) == 13


async def test_annotations():
    for t in await _server().list_tools():
        a = t.annotations
        assert a is not None and a.destructive_hint is False, t.name
        if t.name in READ_ONLY:
            assert a.read_only_hint is True, t.name
        else:
            assert a.read_only_hint is False and a.idempotent_hint is False, t.name
        assert t.description


def test_instructions_generic_and_small():
    assert len(INSTRUCTIONS.encode("utf-8")) <= 1024
    low = INSTRUCTIONS.lower()
    for needle in ("relative", "never overwrite", "etag", "partial", "docs_convert_to_pdf"):
        assert needle in low
    assert _server().instructions == INSTRUCTIONS


async def test_call_through_server_returns_json_text():
    drive = FakeDrive()
    drive.mkdir("A")
    srv = build_server(DocsSettings(docs_drive_id="d"), client=drive)
    res = await srv.call_tool("docs_list", {"folder": ""})
    text = res.content[0].text
    assert json.loads(text)["count"] == 1


def test_startup_log_lists_tool_names_only(caplog):
    with caplog.at_level("WARNING", logger="graph_docs_mcp"):
        _server()
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("graph_docs_mcp")]
    assert len(lines) == 1
    assert all(name in lines[0] for name in EXPECTED)


def test_log_level_never_below_warning():
    from graph_docs_mcp.server import _level_name

    assert _level_name("DEBUG") == "WARNING"
    assert _level_name("info") == "WARNING"
    assert _level_name("") == "WARNING"
    assert _level_name("error") == "ERROR"
    srv = build_server(DocsSettings(docs_drive_id="d", log_level="DEBUG"), client=FakeDrive())
    assert srv.settings.log_level == "WARNING"


async def test_schema_publishes_limits():
    tools = {t.name: t.input_schema for t in await _server().list_tools()}
    rep = tools["docs_replace_text"]
    reps = rep["properties"]["replacements"]
    assert reps["maxItems"] == 50 and reps["minItems"] == 1
    item = rep["$defs"]["Replacement"]["properties"]
    assert item["expected_count"]["minimum"] == 0
    assert tools["docs_fill_template"]["properties"]["fields"]["maxProperties"] == 200
    stamp = tools["docs_stamp_pdf"]["properties"]
    assert stamp["fields"]["maxProperties"] == 30
    assert stamp["fields"]["additionalProperties"]["maxLength"] == 200
    assert stamp["layout"]["maxLength"] == 400
    for name, schema in tools.items():
        for arg in ("path", "folder", "template", "target", "source"):
            if arg in schema["properties"]:
                assert schema["properties"][arg]["maxLength"] == 400, (name, arg)


async def test_schema_rejects_negative_expected_count():
    import pytest as _pytest

    srv = _server()
    with _pytest.raises(Exception):
        await srv.call_tool(
            "docs_replace_text",
            {"path": "a.docx", "replacements": [{"find": "x", "replace": "y", "expected_count": -1}], "if_match": "e"},
        )
