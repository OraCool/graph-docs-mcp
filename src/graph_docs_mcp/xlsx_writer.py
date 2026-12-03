"""Build an .xlsx from tables, with optional formatting.

Text is never a formula unless the sheet sets ``formulas: true``; then strings starting with "=" become
formulas after a safety check (no external references, no network/DDE/macro functions).
"""

import io
import math
import re
from typing import Annotated, Any

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import column_index_from_string, range_boundaries
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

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

MAX_FORMULA = 1_000
MAX_STYLES = 500
MAX_CONDITIONAL = 50
MAX_STYLED_CELLS = 200_000
COLUMN_PATTERN = r"^[A-Z]{1,3}$"
ROW_PLACEHOLDER = "{r}"
RANGE_PATTERN = r"^[A-Z]{1,3}[1-9][0-9]{0,6}(:[A-Z]{1,3}[1-9][0-9]{0,6})?$"
COLOR_PATTERN = r"^[0-9A-Fa-f]{6}$"
FONT_PATTERN = r"^[A-Za-z][A-Za-z0-9 ]{0,39}$"
EXCEL_MAX_COL = 16_384
EXCEL_MAX_ROW = 1_048_576
# Allowlist: only these functions may appear in formulas (arithmetic, logic, lookup, text, date).
ALLOWED_FUNCS = frozenset(
    """SUM SUMIF SUMIFS SUMPRODUCT COUNT COUNTA COUNTIF COUNTIFS COUNTBLANK AVERAGE AVERAGEIF AVERAGEIFS
    MIN MAX MINIFS MAXIFS ROUND ROUNDUP ROUNDDOWN INT ABS MOD IF IFS IFERROR IFNA AND OR NOT XOR N
    ISBLANK ISNUMBER ISTEXT ISERROR ISNA VLOOKUP HLOOKUP XLOOKUP INDEX MATCH XMATCH CHOOSE TEXT VALUE
    LEN LEFT RIGHT MID TRIM UPPER LOWER CONCAT CONCATENATE TEXTJOIN SUBSTITUTE FIND SEARCH EXACT REPT
    DATE TODAY YEAR MONTH DAY EDATE EOMONTH DATEDIF DATEVALUE WEEKDAY NETWORKDAYS ROWS COLUMNS ROW COLUMN
    TRUE FALSE""".split()
)
_CELL_REF = re.compile(
    r"^(\$?[A-Za-z]{1,3}\$?[0-9]{1,7}(:\$?[A-Za-z]{1,3}\$?[0-9]{1,7})?"  # A1, $A$1, A1:B2
    r"|\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}"  # A:C
    r"|\$?[0-9]{1,7}:\$?[0-9]{1,7})$"  # 1:3
)


def _sheet_ok(qualifier: str, sheet_names: frozenset[str] | None) -> bool:
    if qualifier.startswith("'"):
        if len(qualifier) < 2 or not qualifier.endswith("'"):
            return False
        qualifier = qualifier[1:-1].replace("''", "'")
    if sheet_names is None:  # sheets still being added (draft): only the shape is checked here
        return bool(qualifier) and not any(c in _BAD_NAME_CHARS or ord(c) < 32 for c in qualifier)
    return qualifier.casefold() in sheet_names


def _formula_ok(f: str, sheet_names: frozenset[str] | None = frozenset()) -> bool:
    """A formula body (without "="), parsed with Excel's tokenizer rules: allowlisted functions only,
    references only to cells of sheets in this workbook, no defined names, arrays or external links.
    sheet_names=None accepts any well-formed sheet qualifier (checked again when the workbook is complete)."""
    if len(f) > MAX_FORMULA or any(ord(c) < 32 for c in f):
        return False
    if any(ch in f for ch in "[]|{}\\") or "://" in f:
        return False  # external workbook links, DDE (cmd|...), arrays, paths, URLs — anywhere in the text
    try:
        items = Tokenizer("=" + f).items
    except Exception:
        return False
    for t in items:
        if t.type == Token.FUNC and t.subtype == Token.OPEN:
            name = t.value[:-1].upper()
            if name.startswith("_XLFN."):
                name = name[len("_XLFN.") :]
            if name not in ALLOWED_FUNCS:
                return False  # LAMBDA/LET, _xll./_xlws., WEBSERVICE, INDIRECT, defined-name calls, ...
        elif t.type == Token.OPERAND and t.subtype == Token.RANGE:
            ref = t.value
            if "!" in ref:
                qualifier, _, ref = ref.rpartition("!")
                if not _sheet_ok(qualifier, sheet_names):
                    return False
            if not _CELL_REF.match(ref) and ref.upper() not in ("TRUE", "FALSE"):
                return False  # defined names, bare function names, anything that is not a cell reference
        elif t.type == Token.OPERAND and t.subtype not in (Token.TEXT, Token.NUMBER, Token.LOGICAL, Token.ERROR):
            return False
        elif t.type not in (Token.FUNC, Token.OPERAND, Token.OP_PRE, Token.OP_IN, Token.OP_POST, Token.SEP, Token.PAREN, Token.WSPACE):
            return False
    return True


_BEFORE_ROW = re.compile(r"(?:^|[^A-Za-z0-9_.$])\$?[A-Za-z]{1,3}$")
_AFTER_ROW_BAD = re.compile(r"^[A-Za-z0-9_.({!'$]")


def _row_placeholder_ok(f: str) -> bool:
    """{r} may only stand for a row number right after a column letter (A{r}, $B{r}, Data!C{r}); never in a
    sheet name, a function name or next to another {r}. Inside a "text literal" it is just text."""
    in_text = in_sheet = False
    i = 0
    while i < len(f):
        ch = f[i]
        if ch == '"' and not in_sheet:
            in_text = not in_text
        elif ch == "'" and not in_text:
            in_sheet = not in_sheet
        elif f.startswith(ROW_PLACEHOLDER, i) and not in_text:
            if in_sheet or not _BEFORE_ROW.search(f[:i]) or _AFTER_ROW_BAD.match(f[i + len(ROW_PLACEHOLDER) :]):
                return False
            i += len(ROW_PLACEHOLDER)
            continue
        i += 1
    return True


def _bounds(ref: str) -> tuple[int, int, int, int]:
    """Normalised (min_col, min_row, max_col, max_row) within Excel's limits, else ValueError."""
    c1, r1, c2, r2 = range_boundaries(ref)
    c1, c2 = sorted((c1, c2))
    r1, r2 = sorted((r1, r2))
    if c2 > EXCEL_MAX_COL or r2 > EXCEL_MAX_ROW:
        raise ValueError("range is outside the sheet")
    return c1, r1, c2, r2


def _range_cells(ref: str) -> int:
    c1, r1, c2, r2 = _bounds(ref)
    return (c2 - c1 + 1) * (r2 - r1 + 1)


def _range_valid(v: str | None) -> str | None:
    if v is not None:
        _bounds(v)
    return v


class RangeStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range: Annotated[str, Field(pattern=RANGE_PATTERN)]
    bold: bool | None = None
    italic: bool | None = None
    font_color: Annotated[str, Field(pattern=COLOR_PATTERN)] | None = None
    fill: Annotated[str, Field(pattern=COLOR_PATTERN)] | None = None
    number_format: Annotated[str, Field(max_length=MAX_FORMAT)] | None = None
    wrap: bool | None = None

    _r = field_validator("range")(_range_valid)


class ConditionalRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    range: Annotated[str, Field(pattern=RANGE_PATTERN)]
    formula: Annotated[str, Field(min_length=1, max_length=MAX_FORMULA)]
    fill: Annotated[str, Field(pattern=COLOR_PATTERN)] | None = None
    font_color: Annotated[str, Field(pattern=COLOR_PATTERN)] | None = None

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
    formulas: bool = False
    font: Annotated[str, Field(pattern=FONT_PATTERN)] | None = None
    font_size: Annotated[float, Field(ge=6, le=72)] | None = None
    styles: Annotated[list[RangeStyle], Field(max_length=MAX_STYLES)] | None = None
    conditional: Annotated[list[ConditionalRule], Field(max_length=MAX_CONDITIONAL)] | None = None
    autofilter: Annotated[str, Field(pattern=RANGE_PATTERN)] | None = None
    column_formulas: (
        Annotated[
            dict[Annotated[str, Field(pattern=COLUMN_PATTERN)], Annotated[str, Field(min_length=2, max_length=MAX_FORMULA)]],
            Field(max_length=MAX_COLS),
        ]
        | None
    ) = None

    _af = field_validator("autofilter")(_range_valid)

    @model_validator(mode="after")
    def _check(self) -> "SheetSpec":
        if self.name.strip() != self.name or self.name.startswith("'") or self.name.endswith("'"):
            raise ValueError("sheet name must not start/end with a space or apostrophe")
        if any(c in _BAD_NAME_CHARS or ord(c) < 32 for c in self.name):
            raise ValueError("sheet name has forbidden characters")
        if self.name.casefold() in RESERVED_NAMES:
            raise ValueError("sheet name is reserved")
        width = max((len(r) for r in self.rows), default=0)
        width = max([width] + [column_index_from_string(k) for k in self.column_formulas or {} if len(k) <= 3])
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
        for col, f in (self.column_formulas or {}).items():
            if column_index_from_string(col) > MAX_COLS:
                raise ValueError("column_formulas column is outside the allowed columns")
            if not f.startswith("=") or "{" in f.replace(ROW_PLACEHOLDER, "") or not _row_placeholder_ok(f):
                raise ValueError("column formula must start with = and use {r} only as a row number (A{r})")
        return self

    def formula_rows(self) -> list[int]:
        """1-based rows that get the column formulas: data rows (after the header) that are not empty."""
        first = 2 if self.header else 1
        return [i for i, r in enumerate(self.rows, 1) if i >= first and any(v is not None for v in r)]


def parse_sheets(raw: Any) -> list[SheetSpec]:
    """Accept SheetSpec objects or plain dicts; errors name the problem, never echo values."""
    out = validate_sheet_list(raw)
    _check_workbook(out)
    return out


def validate_sheet_list(raw: Any) -> list[SheetSpec]:
    """Per-sheet validation only (no workbook-wide limits)."""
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
    return out


def check_partial_workbook(sheets: list[SheetSpec]) -> None:
    """The workbook-wide checks for a draft that may still grow: sheet references are checked at commit."""
    _check_workbook(sheets, complete=False)


def _check_workbook(sheets: list[SheetSpec], complete: bool = True) -> None:
    if not sheets or len(sheets) > MAX_SHEETS:
        raise DocsError("fields_mismatch", f"between 1 and {MAX_SHEETS} sheets are required")
    names = [s.name.casefold() for s in sheets]
    if len(set(names)) != len(names):
        raise DocsError("fields_mismatch", "sheet names must be unique (case-insensitive)")
    if any(len(s.rows) > MAX_ROWS for s in sheets):
        raise DocsError("too_large", f"at most {MAX_ROWS} rows per sheet")
    generated = sum(len(s.column_formulas or {}) * len(s.formula_rows()) for s in sheets)
    if sum(len(r) for s in sheets for r in s.rows) + generated > MAX_CELLS:
        raise DocsError("too_large", f"at most {MAX_CELLS} cells in total")
    generated_chars = sum(
        len(f.replace(ROW_PLACEHOLDER, str(rows[-1]))) * len(rows)
        for s in sheets
        if (rows := s.formula_rows())
        for f in (s.column_formulas or {}).values()
    )
    if sum(len(v) for s in sheets for r in s.rows for v in r if isinstance(v, str)) + generated_chars > MAX_TOTAL_CHARS:
        raise DocsError("too_large", f"at most {MAX_TOTAL_CHARS} characters of text in total")
    styled = 0
    known: frozenset[str] | None = frozenset(names) if complete else None
    for i, s in enumerate(sheets, 1):
        rows = s.formula_rows() or [1]
        for f in (s.column_formulas or {}).values():
            for r in {rows[0], rows[-1]}:
                if not _formula_ok(f[1:].replace(ROW_PLACEHOLDER, str(r)), known):
                    raise DocsError("fields_mismatch", f"sheet {i}: a column formula is not allowed")
        for st in s.styles or []:
            styled += _range_cells(st.range)
        for cr in s.conditional or []:
            if not _formula_ok(cr.formula.removeprefix("="), known):
                raise DocsError("fields_mismatch", f"sheet {i}: a conditional formula is not allowed")
        if s.formulas:
            for r in s.rows:
                for v in r:
                    if isinstance(v, str) and v.startswith("=") and not _formula_ok(v[1:], known):
                        raise DocsError("fields_mismatch", f"sheet {i}: a formula is not allowed (external link or blocked function)")
    if styled > MAX_STYLED_CELLS:
        raise DocsError("too_large", f"at most {MAX_STYLED_CELLS} styled cells in total")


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
                    if spec.formulas and isinstance(v, str) and v.startswith("="):
                        cell.data_type = "f"
                    elif isinstance(v, str) and v.startswith(_FORMULA_PREFIXES):
                        cell.data_type = "s"  # text, never evaluated
                        cell.quotePrefix = True
                    if spec.font or spec.font_size:
                        cell.font = Font(name=spec.font, size=spec.font_size, bold=spec.header and r == 1)
                    elif spec.header and r == 1:
                        cell.font = bold
                    elif spec.number_formats and (c - 1) in spec.number_formats:
                        cell.number_format = spec.number_formats[c - 1]
            _write_column_formulas(ws, spec)
            for c, w in enumerate(spec.column_widths or [], 1):
                ws.column_dimensions[ws.cell(row=1, column=c).column_letter].width = w
            if spec.freeze:
                ws.freeze_panes = spec.freeze
            for st in spec.styles or []:
                _apply_style(ws, st, spec)
            for cr in spec.conditional or []:
                ws.conditional_formatting.add(
                    cr.range,
                    FormulaRule(
                        formula=[cr.formula.removeprefix("=")],
                        fill=PatternFill("solid", start_color=cr.fill, end_color=cr.fill) if cr.fill else None,
                        font=Font(color=cr.font_color) if cr.font_color else None,
                    ),
                )
            if spec.autofilter:
                ws.auto_filter.ref = spec.autofilter
            _fit_wrapped_rows(ws, spec)
        buf = io.BytesIO()
        wb.save(buf)
    except DocsError:
        raise
    except Exception as e:  # e.g. illegal control characters in a string
        raise DocsError("fields_mismatch", f"the table cannot be written ({type(e).__name__})") from None
    return buf.getvalue()


def _write_column_formulas(ws: Any, spec: SheetSpec) -> None:
    if not spec.column_formulas:
        return
    cols = [(column_index_from_string(k), f) for k, f in spec.column_formulas.items()]
    for r in spec.formula_rows():
        row = spec.rows[r - 1]
        for c, f in cols:
            if c <= len(row) and row[c - 1] is not None:
                continue  # an explicit value (even "") wins
            cell = ws.cell(row=r, column=c)
            cell.value = f.replace(ROW_PLACEHOLDER, str(r))
            cell.data_type = "f"
            if spec.font or spec.font_size:
                cell.font = Font(name=spec.font, size=spec.font_size)
            elif spec.number_formats and (c - 1) in spec.number_formats:
                cell.number_format = spec.number_formats[c - 1]


MAX_ROW_HEIGHT = 409.0  # Excel's limit, points
_DEFAULT_COL_WIDTH = 8.43


def _wrapped_lines(text: str, chars_per_line: int) -> int:
    """Greedy word wrap estimate; errs on the side of more lines so text is not cut off."""
    lines = 0
    for para in text.split("\n"):
        n, cur = 1, 0
        for word in para.split():
            w = len(word)
            if cur and cur + 1 + w > chars_per_line:
                n, cur = n + 1, 0
            if w > chars_per_line:
                n += (cur + w - 1) // chars_per_line
                cur = (cur + w) % chars_per_line or chars_per_line
            else:
                cur = cur + 1 + w if cur else w
        lines += n
    return lines


def _fit_wrapped_rows(ws: Any, spec: SheetSpec) -> None:
    """Excel keeps the default row height for generated files, so wrapped text shows only one line.
    Size each row to its longest wrapped text cell and align that row's cells to the top."""
    base = spec.font_size or 11.0
    # Only cells that exist (values and styled ranges, both capped); iter_rows() would create every
    # cell of the bounding box, which two far-apart one-cell styles make enormous.
    by_row: dict[int, list[Any]] = {}
    for (r, _c), cell in sorted(ws._cells.items()):
        by_row.setdefault(r, []).append(cell)
    for row in by_row.values():
        lines, size = 1, base
        for cell in row:
            v = cell.value
            if not isinstance(v, str) or cell.data_type == "f" or not cell.alignment.wrap_text:
                continue
            sz = float(cell.font.sz or base)
            width = ws.column_dimensions[cell.column_letter].width or _DEFAULT_COL_WIDTH
            per_line = max(1, int(width * 10.0 / sz * (0.9 if cell.font.b else 1.0)))
            n = _wrapped_lines(v, per_line)
            if n > lines or (n == lines and sz > size):
                lines, size = n, sz
        if lines < 2:
            continue
        ws.row_dimensions[row[0].row].height = min(MAX_ROW_HEIGHT, round(lines * size * 1.3 + 2, 1))
        for cell in row:
            if cell.value is not None or cell.has_style:
                a = cell.alignment
                cell.alignment = Alignment(horizontal=a.horizontal, vertical="top", wrap_text=a.wrap_text)


def _apply_style(ws: Any, st: RangeStyle, spec: SheetSpec) -> None:
    c1, r1, c2, r2 = _bounds(st.range)
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            cell = ws.cell(row=r, column=c)
            if st.bold is not None or st.italic is not None or st.font_color:
                f = cell.font
                cell.font = Font(
                    name=f.name or spec.font,
                    size=f.sz or spec.font_size,
                    bold=f.bold if st.bold is None else st.bold,
                    italic=f.italic if st.italic is None else st.italic,
                    color=st.font_color or f.color,
                )
            if st.fill:
                cell.fill = PatternFill("solid", start_color=st.fill, end_color=st.fill)
            if st.number_format:
                cell.number_format = st.number_format
            if st.wrap is not None:
                cell.alignment = Alignment(horizontal=cell.alignment.horizontal, wrap_text=st.wrap)
