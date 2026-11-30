"""Build an .xlsx from plain tables. Values only: nothing is ever written as a formula."""

import io
import math
from typing import Annotated, Any

from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .errors import DocsError

MAX_SHEETS = 20
MAX_ROWS = 20_000
MAX_COLS = 200
MAX_CELLS = 200_000
MAX_NAME = 31
MAX_FORMAT = 64
MAX_WIDTH = 255
FREEZE_PATTERN = r"^[A-Z]{1,3}[1-9][0-9]{0,6}$"
_BAD_NAME_CHARS = set("[]:*?/\\")
_FORMULA_PREFIXES = ("=", "+", "-", "@")

MAX_CELL_CHARS = 32_767
MAX_TOTAL_CHARS = 10_000_000
MAX_INT = 2**53
RESERVED_NAMES = ("history",)

Cell = Annotated[str, Field(max_length=MAX_CELL_CHARS)] | int | float | bool | None
Row = Annotated[list[Cell], Field(max_length=MAX_COLS)]


class SheetSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=MAX_NAME, pattern=r"^[^\[\]:*?/\\]+$")]
    rows: Annotated[list[Row], Field(max_length=MAX_ROWS)]
    header: bool = True
    column_widths: Annotated[list[Annotated[float, Field(gt=0, le=MAX_WIDTH)]], Field(max_length=MAX_COLS)] | None = None
    number_formats: dict[Annotated[int, Field(ge=0, lt=MAX_COLS)], Annotated[str, Field(max_length=MAX_FORMAT)]] | None = None
    freeze: Annotated[str, Field(pattern=FREEZE_PATTERN)] | None = None

    @model_validator(mode="after")
    def _check(self) -> "SheetSpec":
        if self.name.strip() != self.name or self.name.startswith("'") or self.name.endswith("'"):
            raise ValueError("sheet name must not start/end with a space or apostrophe")
        if any(c in _BAD_NAME_CHARS or ord(c) < 32 for c in self.name):
            raise ValueError("sheet name has forbidden characters")
        if self.name.casefold() in RESERVED_NAMES:
            raise ValueError("sheet name is reserved")
        width = max((len(r) for r in self.rows), default=0)
        for r in self.rows:
            for v in r:
                if isinstance(v, str) and len(v) > MAX_CELL_CHARS:
                    raise ValueError("text cell is too long")
                if isinstance(v, int) and not isinstance(v, bool) and abs(v) > MAX_INT:
                    raise ValueError("integer is outside the safe range")
                if isinstance(v, float) and not math.isfinite(v):
                    raise ValueError("NaN and infinity are not allowed")
        if self.number_formats:
            bad = [k for k in self.number_formats if k >= width]
            if bad:
                raise ValueError("number_formats column index is outside the rows")
        if self.column_widths is not None and len(self.column_widths) > MAX_COLS:
            raise ValueError("too many column widths")
        return self


def parse_sheets(raw: Any) -> list[SheetSpec]:
    """Accept SheetSpec objects or plain dicts; errors name the problem, never echo values."""
    if not isinstance(raw, list) or not raw:
        raise DocsError("fields_mismatch", "sheets must be a non-empty list")
    if len(raw) > MAX_SHEETS:
        raise DocsError("fields_mismatch", f"at most {MAX_SHEETS} sheets")
    out: list[SheetSpec] = []
    for i, s in enumerate(raw, 1):
        if isinstance(s, SheetSpec):
            out.append(s)
            continue
        try:
            out.append(SheetSpec.model_validate(s))
        except ValidationError as e:
            where = ".".join(str(p) for p in e.errors()[0]["loc"]) if e.errors() else ""
            kind = e.errors()[0]["type"] if e.errors() else "invalid"
            raise DocsError("fields_mismatch", f"sheet {i} is invalid ({kind} at {where})") from None
    _check_workbook(out)
    return out


def _check_workbook(sheets: list[SheetSpec]) -> None:
    if not sheets or len(sheets) > MAX_SHEETS:
        raise DocsError("fields_mismatch", f"between 1 and {MAX_SHEETS} sheets are required")
    names = [s.name.casefold() for s in sheets]
    if len(set(names)) != len(names):
        raise DocsError("fields_mismatch", "sheet names must be unique (case-insensitive)")
    if sum(len(r) for s in sheets for r in s.rows) > MAX_CELLS:
        raise DocsError("too_large", f"at most {MAX_CELLS} cells in total")
    if sum(len(v) for s in sheets for r in s.rows for v in r if isinstance(v, str)) > MAX_TOTAL_CHARS:
        raise DocsError("too_large", f"at most {MAX_TOTAL_CHARS} characters of text in total")


def build_xlsx(sheets: list[SheetSpec]) -> bytes:
    sheets = parse_sheets(list(sheets))
    wb = Workbook()
    wb.properties.creator = ""
    wb.properties.lastModifiedBy = ""
    wb.remove(wb.active)
    bold = Font(bold=True)
    try:
        for spec in sheets:
            ws = wb.create_sheet(spec.name)
            for r, row in enumerate(spec.rows, 1):
                for c, v in enumerate(row, 1):
                    if v is None:
                        continue
                    cell = ws.cell(row=r, column=c)
                    cell.value = v
                    if isinstance(v, str) and v.startswith(_FORMULA_PREFIXES):
                        cell.data_type = "s"  # text, never evaluated
                        cell.quotePrefix = True
                    if spec.header and r == 1:
                        cell.font = bold
                    elif spec.number_formats and (c - 1) in spec.number_formats:
                        cell.number_format = spec.number_formats[c - 1]
            for c, w in enumerate(spec.column_widths or [], 1):
                ws.column_dimensions[ws.cell(row=1, column=c).column_letter].width = w
            if spec.freeze:
                ws.freeze_panes = spec.freeze
        buf = io.BytesIO()
        wb.save(buf)
    except DocsError:
        raise
    except Exception as e:  # e.g. illegal control characters in a string
        raise DocsError("fields_mismatch", f"the table cannot be written ({type(e).__name__})") from None
    return buf.getvalue()
