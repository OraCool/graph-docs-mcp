"""Draw text fields onto a vector PDF background from a JSON layout (certificates and similar).

Coordinates are PDF points measured from the bottom-left corner of the target page's MediaBox;
`y` is the text baseline. Pages with /Rotate other than 0 are not supported: export the
background unrotated and convert the coordinates in the layout instead.

The overlay is drawn with reportlab (TrueType fonts, embedded as subsets) and merged onto the
background with pypdf. A result that would look wrong is refused (`StampError`, kind
`pdf_check_failed`) with problem codes and the affected field keys, never the values.
"""

import itertools
import io
import json
import math
import threading
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from .errors import DocsError
from .pdf_check import MAX_BYTES, MAX_CHARS, _normalize, pdf_text

MAX_FONTS = 10
MAX_FIELDS = 30
MAX_VALUE = 200
MAX_KEY = 64
MAX_LAYOUT_BYTES = 64 * 1024
MAX_FONT_BYTES = 15 * 1024 * 1024
MAX_TOTAL_FONT_BYTES = 40 * 1024 * 1024
MAX_BACKGROUND_PAGES = 20
FORBID_MARGIN = 0.02  # of the font size, added around the text box for forbid_box checks
MAX_PAGE = 999
MAX_SIZE = 1000.0
LAYOUT_EXTS = (".json",)
BACKGROUND_EXTS = (".pdf",)
FONT_EXTS = (".ttf", ".otf")

_BAD_CATEGORIES = {"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"}
_LOCK = threading.Lock()  # reportlab's font registry and subsetting state are process-global
_counter = itertools.count(1)

Key = Annotated[str, Field(min_length=1, max_length=MAX_KEY)]
RelRef = Annotated[str, Field(min_length=1, max_length=400)]
Coord = Annotated[float, Field(allow_inf_nan=False)]


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: Annotated[int, Field(ge=0, le=MAX_PAGE)] = 0
    x: Coord
    y: Coord
    font: Key
    size: Annotated[float, Field(gt=0, le=MAX_SIZE, allow_inf_nan=False)]
    color: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")] = "#000000"
    align: Literal["left", "center", "right"] = "left"
    max_width: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    shrink_to_fit: bool = True
    min_size: Annotated[float, Field(gt=0, le=MAX_SIZE, allow_inf_nan=False)]
    forbid_box: tuple[Coord, Coord, Coord, Coord] | None = None
    optional: bool = False

    @model_validator(mode="after")
    def _check(self) -> "FieldSpec":
        if self.min_size > self.size:
            raise ValueError("min_size must not exceed size")
        if self.forbid_box is not None:
            x0, y0, x1, y1 = self.forbid_box
            if not (x0 < x1 and y0 < y1):
                raise ValueError("forbid_box must be [x0, y0, x1, y1] with x0 < x1 and y0 < y1")
        return self


class Layout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    background: RelRef
    fonts: Annotated[dict[Key, RelRef], Field(min_length=1, max_length=MAX_FONTS)]
    fields: Annotated[dict[Key, FieldSpec], Field(max_length=MAX_FIELDS)]

    @model_validator(mode="after")
    def _aliases(self) -> "Layout":
        if any(f.font not in self.fonts for f in self.fields.values()):
            raise ValueError("a field uses a font alias that is not in fonts")
        return self


class StampError(DocsError):
    """pdf_check_failed with problem codes and field keys (never values)."""

    def __init__(self, problems: list[str], fields: list[str]) -> None:
        super().__init__("pdf_check_failed", "the stamped PDF failed the check; nothing was written")
        self.problems = list(dict.fromkeys(problems))
        self.fields = list(dict.fromkeys(fields))

    def payload(self) -> dict[str, Any]:
        return {"error": self.kind, "message": self.message, "problems": self.problems, "fields": self.fields}


class _Problems:
    def __init__(self) -> None:
        self.codes: list[str] = []
        self.keys: list[str] = []

    def add(self, code: str, key: str) -> None:
        self.codes.append(code)
        self.keys.append(key)

    def raise_if_any(self) -> None:
        if self.codes:
            raise StampError(self.codes, self.keys)


def _unsupported(why: str) -> DocsError:
    return DocsError("template_unsupported", why)


def parse_layout(raw: bytes) -> Layout:
    """Parse the layout file; errors name the place, never echo values."""
    if len(raw) > MAX_LAYOUT_BYTES:
        raise DocsError("too_large", "the layout file is too large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise _unsupported("the layout file is not valid UTF-8 JSON") from None
    try:
        return Layout.model_validate(data)
    except ValidationError as e:
        err = e.errors()[0] if e.errors() else {}
        where = ".".join(str(p) for p in err.get("loc", ()))
        raise _unsupported(f"the layout file is invalid ({err.get('type', 'invalid')} at {where})") from None


def check_values(layout: Layout, values: Any) -> None:
    """Keys must match the layout; values are short single-line text. Raises StampError."""
    if not isinstance(values, dict):
        raise StampError(["missing_field"], list(layout.fields))
    p = _Problems()
    for key, spec in layout.fields.items():
        v = values.get(key)
        if v is None or v == "":
            if not spec.optional:
                p.add("missing_field", key)
    for key in values:
        if key not in layout.fields:
            p.add("unknown_field", str(key)[:MAX_KEY])
    for key, v in values.items():
        if key not in layout.fields or v is None:
            continue
        if (
            not isinstance(v, str)
            or len(v) > MAX_VALUE
            or any(unicodedata.category(ch) in _BAD_CATEGORIES for ch in v)
        ):
            p.add("invalid_value", key)
    p.raise_if_any()


def _check_font_sizes(fonts: dict[str, bytes]) -> None:
    distinct = {id(d): d for d in fonts.values()}.values()
    if any(len(d) > MAX_FONT_BYTES for d in distinct):
        raise DocsError("too_large", "a font file is too large")
    if sum(len(d) for d in distinct) > MAX_TOTAL_FONT_BYTES:
        raise DocsError("too_large", "the font files are too large in total")


class _Fonts:
    """Untrusted fonts, visible to reportlab only for the duration of one call.

    Fonts go straight into the name -> font table that canvas and stringWidth look up
    (`pdfmetrics._fonts`) under a unique name, and are removed on exit. `registerFont` is not
    used: it would also fill the face-name and family caches, which never shrink and are keyed
    by the name inside the font file. Caller holds _LOCK.
    """

    def __init__(self) -> None:
        self.names: list[str] = []
        self._by_id: dict[int, str] = {}

    def add(self, data: bytes) -> str:
        if id(data) in self._by_id:
            return self._by_id[id(data)]
        name = f"Stamp{next(_counter)}"
        try:
            font = TTFont(name, io.BytesIO(data))
        except Exception:  # e.g. CFF (PostScript) outlines, broken files
            raise _unsupported("a font cannot be loaded (TrueType outlines are required)") from None
        pdfmetrics._fonts[name] = font
        self.names.append(name)
        self._by_id[id(data)] = name
        return name

    def __enter__(self) -> "_Fonts":
        return self

    def __exit__(self, *exc: Any) -> None:
        for name in self.names:
            pdfmetrics._fonts.pop(name, None)
        self.names.clear()
        self._by_id.clear()


def text_width(text: str, font: bytes, size: float) -> float:
    with _LOCK, _Fonts() as reg:
        return pdfmetrics.stringWidth(text, reg.add(font), size)


@dataclass
class _Placement:
    key: str
    page: int
    text: str
    font: str
    size: float
    x: float  # absolute, left edge
    y: float  # absolute baseline
    color: str


def _open(background: bytes) -> PdfReader:
    try:
        reader = PdfReader(io.BytesIO(background))
        if reader.is_encrypted:
            raise _unsupported("the background PDF is encrypted")
        if len(reader.pages) > MAX_BACKGROUND_PAGES:
            raise DocsError("too_large", f"the background has more than {MAX_BACKGROUND_PAGES} pages")
        return reader
    except DocsError:
        raise
    except Exception:
        raise _unsupported("the background is not a readable PDF") from None


def _plan(reader: PdfReader, fonts: dict[str, str], layout: Layout, values: dict[str, str]) -> list[_Placement]:
    """Measure and place each field. Caller holds _LOCK. Raises StampError / template_unsupported."""
    pages = len(reader.pages)
    p = _Problems()
    out: list[_Placement] = []
    for key, spec in layout.fields.items():
        text = values.get(key) or ""
        if not text:
            continue
        if spec.page >= pages:
            raise _unsupported("a layout field refers to a page the background does not have")
        page = reader.pages[spec.page]
        if int(page.get("/Rotate", 0) or 0) % 360 != 0:
            raise _unsupported("rotated background pages are not supported; export the page unrotated")
        box, crop = page.mediabox, page.cropbox  # cropbox defaults to the mediabox
        llx, lly = float(box.left), float(box.bottom)
        vx0 = max(llx, float(crop.left))
        vy0 = max(lly, float(crop.bottom))
        vx1 = min(float(box.right), float(crop.right))
        vy1 = min(float(box.top), float(crop.top))

        name = fonts[spec.font]
        face = pdfmetrics.getFont(name).face
        if any(ord(ch) not in face.charToGlyph for ch in text if not ch.isspace()):
            p.add("missing_glyph", key)
            continue
        size = spec.size
        width = pdfmetrics.stringWidth(text, name, size)
        if spec.max_width is not None and width > spec.max_width:
            if not spec.shrink_to_fit:
                p.add("too_wide", key)
                continue
            size = math.floor(size * spec.max_width / width * 100) / 100
            width = pdfmetrics.stringWidth(text, name, size)
            if size < spec.min_size or width > spec.max_width:
                p.add("too_wide", key)
                continue
        x0 = {"left": spec.x, "center": spec.x - width / 2, "right": spec.x - width}[spec.align]
        x1 = x0 + width
        y0 = spec.y + face.descent * size / 1000
        y1 = spec.y + face.ascent * size / 1000
        # visible area = MediaBox ∩ CropBox, in absolute coordinates
        if llx + x0 < vx0 or lly + y0 < vy0 or llx + x1 > vx1 or lly + y1 > vy1:
            p.add("outside_page", key)
            continue
        if spec.forbid_box is not None:
            bx0, by0, bx1, by1 = spec.forbid_box
            m = FORBID_MARGIN * size
            if x0 - m < bx1 and bx0 < x1 + m and y0 - m < by1 and by0 < y1 + m:
                p.add("overlaps_forbidden_box", key)
                continue
        out.append(_Placement(key, spec.page, text, name, size, llx + x0, lly + spec.y, spec.color))
    p.raise_if_any()
    return out


def _overlay(reader: PdfReader, placements: list[_Placement]) -> bytes:
    """One overlay page per background page (blank where nothing is drawn). Caller holds _LOCK."""
    buf = io.BytesIO()
    # The initial font is declared on every page; use one that is embedded anyway.
    first = placements[0].font if placements else None
    c = canvas.Canvas(buf, pagesize=(1, 1), invariant=1, initialFontName=first)
    for i, page in enumerate(reader.pages):
        box = page.mediabox
        c.setPageSize((float(box.right), float(box.top)))
        for pl in (pl for pl in placements if pl.page == i):
            c.setFillColor(HexColor(pl.color))
            c.setFont(pl.font, pl.size)
            c.drawString(pl.x, pl.y, pl.text)
        c.showPage()
    c.save()
    return buf.getvalue()


def _merge(background: bytes, overlay: bytes, pages: set[int]) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(background)))
    ov = PdfReader(io.BytesIO(overlay))
    for i in sorted(pages):
        writer.pages[i].merge_page(ov.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _font_embedded(font: Any) -> bool:
    font = font.get_object()
    if font.get("/Subtype") == "/Type3":  # glyphs are content streams in the file
        return True
    if font.get("/Subtype") == "/Type0":
        desc_fonts = font.get("/DescendantFonts")
        if not desc_fonts:
            return False
        font = desc_fonts.get_object()[0].get_object()
    desc = font.get("/FontDescriptor")
    if desc is None:
        return False
    desc = desc.get_object()
    return any(k in desc for k in ("/FontFile", "/FontFile2", "/FontFile3"))


def _used_fonts(page: Any) -> set[str]:
    """Font resource names that show text in the page's own content stream.

    Fonts that are declared or selected but never show a glyph (e.g. a default font a
    generator always sets) are ignored; fonts used only inside form XObjects are not inspected.
    """
    contents = page.get_contents()
    if contents is None:
        return set()
    used: set[str] = set()
    current: str | None = None
    stack: list[str | None] = []
    for ops, op in contents.operations:
        if op == b"q":
            stack.append(current)
        elif op == b"Q":
            current = stack.pop() if stack else current
        elif op == b"Tf" and ops:
            current = str(ops[0])
        elif op in (b"Tj", b"TJ", b"'", b'"') and current is not None:
            used.add(current)
    return used


def _page_fonts(page: Any) -> dict[str, Any]:
    res = page.get("/Resources")
    fonts = res.get_object().get("/Font") if res is not None else None
    return dict(fonts.get_object()) if fonts is not None else {}


def _base_font(font: Any) -> str:
    return str(font.get_object().get("/BaseFont", ""))


def _verify(overlay: bytes, out: bytes, pages: int, placements: list[_Placement]) -> None:
    """Check what this call added; the background's own fonts and text are not judged."""
    p = _Problems()
    stamped = sorted({pl.page for pl in placements})
    try:
        ov = PdfReader(io.BytesIO(overlay))
        ours: dict[int, set[str]] = {}
        for i in stamped:
            page, fonts = ov.pages[i], _page_fonts(ov.pages[i])
            used = _used_fonts(page)
            ok = bool(used) and all(u in fonts and _font_embedded(fonts[u]) for u in used)
            ours[i] = {_base_font(fonts[u]) for u in used if u in fonts}
            if not ok:
                for pl in placements:
                    if pl.page == i:
                        p.add("font_not_embedded", pl.key)

        reader = PdfReader(io.BytesIO(out))
        if len(reader.pages) != pages:
            raise StampError(["page_count_changed"], [pl.key for pl in placements])
        for i in stamped:
            page, fonts = reader.pages[i], _page_fonts(reader.pages[i])
            merged = {}
            for u in _used_fonts(page):
                if u in fonts:
                    merged.setdefault(_base_font(fonts[u]), []).append(fonts[u])
            # every overlay font must show text in the result, and stay embedded there
            if not all(b in merged and all(_font_embedded(f) for f in merged[b]) for b in ours[i]):
                for pl in placements:
                    if pl.page == i:
                        p.add("font_not_embedded", pl.key)
    except DocsError:
        raise
    except Exception:
        raise StampError(["unreadable_result"], [pl.key for pl in placements]) from None
    text = "".join(_normalize(pdf_text(overlay, MAX_CHARS, max(MAX_BYTES, len(overlay)))).split())
    for pl in placements:
        if "".join(_normalize(pl.text).split()) not in text:
            p.add("text_not_extractable", pl.key)
    p.raise_if_any()


def stamp_with_pages(
    background: bytes, fonts: dict[str, bytes], layout: Layout, values: dict[str, str]
) -> tuple[bytes, int]:
    check_values(layout, values)
    if any(a not in fonts for a in layout.fonts):
        raise _unsupported("a font named in the layout was not supplied")
    _check_font_sizes({a: fonts[a] for a in layout.fonts})
    reader = _open(background)
    pages = len(reader.pages)
    with _LOCK, _Fonts() as reg:
        try:
            names = {alias: reg.add(fonts[alias]) for alias in layout.fonts}
            placements = _plan(reader, names, layout, values)
            overlay = _overlay(reader, placements)
        except DocsError:
            raise
        except Exception:  # anything reportlab or pypdf raises on untrusted fonts / pages
            raise _unsupported("the fonts or the background cannot be rendered") from None
    try:
        out = _merge(background, overlay, {pl.page for pl in placements})
    except Exception:
        raise _unsupported("the background PDF cannot be merged") from None
    _verify(overlay, out, pages, placements)
    return out, pages


def stamp(background: bytes, fonts: dict[str, bytes], layout: Layout, values: dict[str, str]) -> bytes:
    return stamp_with_pages(background, fonts, layout, values)[0]
