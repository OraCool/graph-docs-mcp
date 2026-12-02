"""MCP server entry point (streamable HTTP, stateless)."""

import logging
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from .config import DocsSettings
from .graph import DriveClient
from .tools import DRAFT_TTL_SECONDS, DocsTools, Drive

log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Documents in one document library. All paths are relative to the library root "
    "(no leading '/', no '..'). Creates never overwrite: an existing target returns already_exists. "
    "To change or move a file, pass the etag you read (docs_list / docs_read_text) as if_match; "
    "changed_since_read means read it again first. locked means the file is open elsewhere: retry later. "
    "docs_fill_template takes the target without extension and writes target.docx, then target.pdf "
    "after a check for unfilled placeholders and broken references. On error partial the .docx exists "
    "but the PDF does not: fix the cause, then call docs_convert_to_pdf on the .docx (do not fill again). "
    "Protected templates change only with confirm_template_change=true. Nothing is ever deleted."
)

_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)

_DESCRIPTIONS = {
    "docs_list": (
        "List files and folders in a library folder (folder='' is the root; recursive=true walks subfolders). "
        "Each item has path and etag.",
        _READ,
    ),
    "docs_read_text": (
        "Read the text of a .docx or .pdf. For .docx also returns the {{KEY}} placeholders. "
        "Returns the etag to pass to later changes.",
        _READ,
    ),
    "docs_fill_template": (
        "Fill a .docx template's {{KEY}} placeholders (fields must match the keys exactly) and write "
        "target.docx and, if pdf=true, target.pdf. target has no extension. Never overwrites. "
        "On 'partial' call docs_convert_to_pdf on the returned .docx.",
        _WRITE,
    ),
    "docs_convert_to_pdf": (
        "Convert a .docx to a PDF with the same name next to it; the PDF is checked before upload. "
        "If the PDF exists, pass its etag as if_match_pdf to replace it "
        "(a protected name also needs confirm_template_change=true).",
        _WRITE,
    ),
    "docs_replace_text": (
        "Literal find/replace in a .docx. Each item: find, replace, expected_count (exact number of matches; "
        "otherwise nothing is written). Max 50 items. if_match = the etag you read.",
        _WRITE,
    ),
    "docs_write_xlsx": (
        "Publish a workbook as an .xlsx file. "
        "sheets: up to 20, each {name (<=31 chars, none of []:*?/\\), rows (<=20000 rows x 200 columns, "
        "<=200000 cells in total; values are text, numbers, booleans or null; dates as text, or as =DATE(y,m,d) on a formulas sheet so formulas can use them), header (bold first row), "
        "column_widths, number_formats (0-based column index -> Excel format), freeze (e.g. 'A2'), "
        "formulas (default false: text starting with = + - @ stays text; true: strings starting with = are formulas, "
        "same-workbook references only, no external links or WEBSERVICE/HYPERLINK/INDIRECT-type functions), "
        "font (e.g. 'Arial'), font_size, styles [{range 'A2:C9', bold, italic, font_color 'RRGGBB', fill 'RRGGBB', "
        "number_format, wrap}], conditional [{range, formula without '=' (e.g. 'P2>0'), fill, font_color}], "
        "autofilter (e.g. 'A1:R40'), column_formulas {column letter: formula with {r} for the row number, "
        "e.g. {'D': '=B{r}*C{r}'}: written into every non-empty row after the header unless that cell has a value}}. "
        "Rows with wrapped text get their height set automatically (top-aligned). "
        "Writes the whole workbook in one call; for a large workbook use docs_xlsx_begin / docs_xlsx_append / "
        "docs_xlsx_commit instead. "
        "New path creates; an existing file needs if_match = its etag (already_exists returns it). "
        "A protected name also needs confirm_template_change=true.",
        _WRITE,
    ),
    "docs_xlsx_begin": (
        "Start an .xlsx draft for a large workbook, written in small calls: docs_xlsx_begin, then "
        "docs_xlsx_append (repeat), then docs_xlsx_commit. Same path rules as docs_write_xlsx: a new path creates; "
        "an existing file needs if_match = its etag (already_exists returns it); protected names need "
        "confirm_template_change=true. Returns draft_id. Nothing is written to the library until commit. "
        f"Drafts expire after {DRAFT_TTL_SECONDS // 60} idle minutes; not_found means start again.",
        _WRITE,
    ),
    "docs_xlsx_append": (
        "Add to a draft. sheets: same shape as in docs_write_xlsx. A sheet name new to the draft adds that sheet "
        "with all its options (header, widths, styles, column_formulas, ...); a name already in the draft appends "
        "rows only (send just name and rows). Send about 100-200 rows per call. Formulas may refer to sheets "
        "added later; references are checked at commit. A refused chunk changes nothing.",
        _WRITE,
    ),
    "docs_xlsx_commit": (
        "Write the draft to its path (create, or replace with the if_match given at begin). Pass if_match here "
        "to override it, e.g. after changed_since_read. On success the draft is removed; on error it is kept, "
        "so commit can be retried.",
        _WRITE,
    ),
    "docs_copy": (
        "Copy a file or folder (create-only; a name clash returns an error and nothing is overwritten).",
        _WRITE,
    ),
    "docs_move": (
        "Move or rename a file or folder (fails if the target exists). if_match = the etag you read. "
        "Folders and protected templates need confirm_template_change=true.",
        _WRITE,
    ),
    "docs_create_folder": ("Create a folder (fails if it exists).", _WRITE),
    "docs_stamp_pdf": (
        "Stamp text fields (e.g. a name and a number) onto a PDF background and create target (.pdf, "
        "never overwrites). layout = a .json file: {background, fonts {alias: .ttf}, fields {key: {page, x, y "
        "(baseline, points from the bottom-left), font, size, min_size, color, align, max_width, shrink_to_fit, "
        "forbid_box, optional}}}; its paths are relative to the layout's folder. fields must match the layout's "
        "keys (<=30, each <=200 chars, one line). pdf_check_failed lists problems and field keys "
        "(too_wide: shorten the text). Rotated pages are not supported.",
        _WRITE,
    ),
}

TOOL_NAMES = tuple(_DESCRIPTIONS)


def build_server(settings: DocsSettings, client: Drive | None = None) -> MCPServer:
    if client is None:
        client = DriveClient(settings.docs_drive_id, settings.docs_root, settings.azure_client_id)
    tools = DocsTools(settings, client)
    _quiet_libraries()
    # The SDK configures logging and uvicorn from this level; never below WARNING.
    mcp = MCPServer(name="graph-docs-mcp", instructions=INSTRUCTIONS, log_level=_level_name(settings.log_level))
    for name, (description, annotations) in _DESCRIPTIONS.items():
        mcp.add_tool(
            getattr(tools, name),
            name=name,
            description=description,
            annotations=annotations,
            structured_output=False,
        )
    # WARNING so it stays visible at the default level; names only.
    log.warning("registered tools: %s", ", ".join(TOOL_NAMES))
    return mcp


def _level_name(raw: str) -> Literal["WARNING", "ERROR", "CRITICAL"]:
    """WARNING+ only: lower levels could carry request details."""
    name = (raw or "").strip().upper()
    return name if name in ("ERROR", "CRITICAL") else "WARNING"  # type: ignore[return-value]


def _quiet_libraries() -> None:
    # httpx logs full request URLs (paths) at INFO; pypdf warnings can quote document objects.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    pypdf_log = logging.getLogger("pypdf")
    pypdf_log.setLevel(logging.ERROR)
    pypdf_log.propagate = False


def _configure_logging(raw_level: str) -> None:
    level = getattr(logging, _level_name(raw_level))
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger().setLevel(level)
    _quiet_libraries()


def main() -> None:
    settings = DocsSettings()
    _configure_logging(settings.log_level)
    mcp = build_server(settings)
    mcp.run(
        transport="streamable-http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        stateless_http=True,
    )


if __name__ == "__main__":
    main()
