"""No paths, names, field values or etags in logs or on stdout/stderr, on success and on errors."""

import logging

import pytest
from fake_drive import FakeDrive

from graph_docs_mcp.config import DocsSettings
from graph_docs_mcp.server import build_server
from graph_docs_mcp.tools import DocsTools

NAME = "ZZ-Unikalnaya Familiya"
VALUE = "QQ-777"


async def test_logs_have_no_paths_or_values(caplog, capsys, docx_with):
    caplog.set_level(logging.DEBUG)
    drive = FakeDrive()
    drive.mkdir(NAME)
    tpl = f"{NAME}/TPL_{VALUE}.docx"
    drive.put(tpl, docx_with(["Name {{N}}", "Value {{V}}"]))
    build_server(DocsSettings(docs_drive_id="d"), client=drive)
    t = DocsTools(DocsSettings(docs_drive_id="d", docs_protected_prefixes="TPL_"), drive)
    fields = {"N": NAME, "V": VALUE}
    target = f"{NAME}/{VALUE} {NAME}"
    reps = [{"find": VALUE, "replace": NAME, "expected_count": 1}]

    await t.docs_list(NAME, recursive=True)
    await t.docs_read_text(tpl)
    await t.docs_fill_template(tpl, fields, target)  # success
    await t.docs_fill_template(tpl, fields, target)  # already_exists
    await t.docs_fill_template(tpl, {"N": VALUE}, f"{NAME}/x")  # fields_mismatch (names keys only)
    drive.pdf_extra = [f"{{{{{VALUE}"]
    await t.docs_fill_template(tpl, fields, f"{NAME}/{VALUE}-2")  # partial
    drive.pdf_error = "graph_error"
    await t.docs_convert_to_pdf(f"{NAME}/{VALUE}-2.docx")
    drive.pdf_error = None
    docx = f"{target}.docx"
    etag = drive.entries[docx].etag
    await t.docs_replace_text(docx, reps, '"stale"')
    await t.docs_replace_text(docx, [{"find": NAME, "replace": VALUE, "expected_count": 9}], etag)
    drive.locked.add(docx)
    await t.docs_replace_text(docx, [{"find": NAME, "replace": VALUE, "expected_count": 1}], etag)
    await t.docs_move(docx, f"{NAME}/{VALUE}.docx", etag)
    drive.locked.clear()
    await t.docs_move(tpl, f"{NAME}/{VALUE}.docx", drive.entries[tpl].etag)  # protected
    await t.docs_copy(tpl, f"{NAME}/{VALUE}.docx")
    await t.docs_copy(tpl, f"{NAME}/{VALUE}.docx")  # already_exists
    await t.docs_create_folder(f"{NAME}/{VALUE}")
    await t.docs_read_text(f"/{NAME}/{VALUE}")  # invalid_path

    async def boom(*a, **k):
        raise RuntimeError(f"{NAME} {VALUE}")

    drive.create_folder = boom
    await t.docs_create_folder(f"{NAME}/{VALUE}-3")

    out = capsys.readouterr()
    logged = "\n".join(r.getMessage() for r in caplog.records) + caplog.text + out.out + out.err
    assert caplog.records, "expected at least the startup and error lines"
    for secret in (NAME, VALUE, "Unikalnaya", "FAKE"):
        assert secret not in logged
