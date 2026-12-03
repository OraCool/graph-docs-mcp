"""Document tools. Each returns a compact JSON string; errors use the shape from `errors.error_json`.

Rules:
- Every path argument is validated (`normalize_rel_path`) before any Graph call.
- Creates never overwrite; overwrites and moves need the etag the caller read.
- Logs carry the tool name, the error kind and the duration only.
"""

import asyncio
import functools
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Annotated, Any, Awaitable, Callable, Protocol, TypedDict

from pydantic import Field

from . import docx_engine, pdf_check, stamp, xlsx_writer
from .config import DocsSettings
from .errors import DocsError, error_json
from .graph import Item
from .paths import MAX_PATH, is_protected, normalize_rel_path

log = logging.getLogger(__name__)

MAX_REPLACEMENTS = 50
LIST_LIMIT = 500
MAX_FIELDS = 200
# Workbook drafts (docs_xlsx_begin / append / commit) live in this process's memory.
DRAFT_TTL_SECONDS = 1800
MAX_DRAFTS = 4

# Limits published in the tool input schema; the code checks them again.
Path = Annotated[str, Field(max_length=MAX_PATH)]


class Replacement(TypedDict):
    find: str
    replace: str
    expected_count: Annotated[int, Field(ge=0)]


Replacements = Annotated[list[Replacement], Field(min_length=1, max_length=MAX_REPLACEMENTS)]
Fields = Annotated[dict[str, str], Field(max_length=MAX_FIELDS)]
StampFields = Annotated[
    dict[str, Annotated[str, Field(max_length=stamp.MAX_VALUE)]], Field(max_length=stamp.MAX_FIELDS)
]
DraftId = Annotated[str, Field(min_length=1, max_length=64)]
Sheets = Annotated[
    list[xlsx_writer.SheetSpec], Field(min_length=1, max_length=xlsx_writer.MAX_SHEETS)
]


class Drive(Protocol):
    async def get(self, rel: str) -> Item: ...
    async def list_children(self, rel: str, recursive: bool = False, limit: int = 500) -> list[Item]: ...
    async def download(self, rel: str, max_bytes: int) -> tuple[bytes, Item]: ...
    async def download_pdf(self, rel: str, max_bytes: int) -> bytes: ...
    async def create_file(self, rel: str, data: bytes) -> Item: ...
    async def replace_file(self, rel: str, data: bytes, if_match: str) -> Item: ...
    async def create_folder(self, rel: str) -> Item: ...
    async def copy(self, src_rel: str, dst_rel: str) -> Item: ...
    async def move(self, src_rel: str, dst_rel: str, if_match: str) -> Item: ...


@dataclass
class _Draft:
    rel: str
    if_match: str | None
    confirm_template_change: bool
    touched: float
    committing: bool = False
    sheets: list[xlsx_writer.SheetSpec] = field(default_factory=list)


class _Result(Exception):
    """Carries an error result that has more keys than `error_json` (already_exists, partial)."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(payload.get("error", ""))
        self.payload = payload


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def item_dict(it: Item | None) -> dict[str, Any] | None:
    if it is None:
        return None
    d = asdict(it)
    return {
        "name": d["name"],
        "path": d["rel_path"],
        "is_folder": d["is_folder"],
        "size": d["size"],
        "modified": d["modified"],
        "etag": d["etag"],
        "web_url": d["web_url"],
    }


def _ext(rel: str) -> str:
    name = rel.rsplit("/", 1)[-1]
    return "." + name.rsplit(".", 1)[-1].casefold() if "." in name else ""


def _need_ext(rel: str, ext: str) -> None:
    if _ext(rel) != ext:
        raise DocsError("invalid_path", f"path must end with {ext}")


def _tool(fn: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    name = fn.__name__

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        start = time.monotonic()
        try:
            return await fn(*args, **kwargs)
        except _Result as r:
            kind = r.payload.get("error", "")
            out = _dumps(r.payload)
        except DocsError as e:
            kind = e.kind
            out = error_json(e.kind, e.message)
        except Exception as e:  # never leak details: type name only, never args
            kind = "graph_error"
            log.warning("tool=%s unexpected exception type=%s", name, type(e).__name__)
            out = error_json("graph_error", "unexpected error")
        ms = int((time.monotonic() - start) * 1000)
        log.warning("tool=%s outcome=error errorKind=%s durationMs=%d", name, kind, ms)
        return out

    return wrapper


class DocsTools:
    def __init__(self, settings: DocsSettings, client: Drive) -> None:
        self._s = settings
        self._c = client
        self._drafts: dict[str, _Draft] = {}

    # ---- helpers ----------------------------------------------------------

    def _protected(self, rel: str) -> bool:
        return is_protected(rel, self._s.protected_prefixes)

    async def _maybe_get(self, rel: str) -> Item | None:
        try:
            return await self._c.get(rel)
        except DocsError as e:
            if e.kind == "not_found":
                return None
            raise

    async def _existing_pair(self, docx_rel: str, pdf_rel: str) -> dict[str, Any]:
        docx = await self._maybe_get(docx_rel)
        pdf = await self._maybe_get(pdf_rel)
        return {
            "error": "already_exists",
            "message": "the target .docx already exists; nothing was written. "
            "If its PDF is missing, call docs_convert_to_pdf on it.",
            "docx": item_dict(docx),
            "pdf": item_dict(pdf),
        }

    async def _checked_pdf(self, docx_rel: str) -> tuple[bytes, int]:
        """Convert and check. Raises DocsError, or _Result(pdf_check_failed) with problem codes."""
        max_bytes = self._s.max_file_bytes
        data = await self._c.download_pdf(docx_rel, max_bytes)
        check = await asyncio.to_thread(pdf_check.check_pdf, data, max_bytes)
        if check.problems:
            raise _Result(
                {
                    "error": "pdf_check_failed",
                    "message": "the converted PDF failed the check; nothing was uploaded",
                    "problems": list(check.problems),
                }
            )
        return data, check.pages

    # ---- tools ------------------------------------------------------------

    @_tool
    async def docs_list(self, folder: Path = "", recursive: bool = False) -> str:
        """List files and folders in a folder of the library ("" = the root)."""
        rel = normalize_rel_path(folder) if folder != "" else ""
        items = await self._c.list_children(rel, recursive=bool(recursive), limit=LIST_LIMIT)
        return _dumps(
            {"items": [item_dict(i) for i in items], "count": len(items), "truncated": len(items) >= LIST_LIMIT}
        )

    @_tool
    async def docs_read_text(self, path: Path) -> str:
        """Text of a .docx (with its {{placeholders}}) or a .pdf, plus the etag."""
        rel = normalize_rel_path(path)
        ext = _ext(rel)
        if ext not in (".docx", ".pdf"):
            raise DocsError("invalid_path", "only .docx and .pdf files can be read")
        cap = self._s.max_text_chars
        data, item = await self._c.download(rel, self._s.max_file_bytes)
        out: dict[str, Any] = {}
        if ext == ".docx":
            text = await asyncio.to_thread(docx_engine.extract_text, data)
            out["placeholders"] = await asyncio.to_thread(docx_engine.placeholders, data)
        else:
            text = await asyncio.to_thread(pdf_check.pdf_text, data, cap + 1, self._s.max_file_bytes)
        truncated = len(text) > cap
        text = text[:cap]
        return _dumps({"text": text, "chars": len(text), "truncated": truncated, "etag": item.etag, **out})

    @_tool
    async def docs_fill_template(self, template: Path, fields: Fields, target: Path, pdf: bool = True) -> str:
        """Fill a .docx template into target.docx (+ target.pdf); target is given without extension."""
        tpl = normalize_rel_path(template)
        _need_ext(tpl, ".docx")
        tgt = normalize_rel_path(target)
        if _ext(tgt) in (".docx", ".pdf"):
            raise DocsError("invalid_path", "target must be given without the .docx/.pdf extension")
        docx_rel = normalize_rel_path(tgt + ".docx")
        pdf_rel = normalize_rel_path(tgt + ".pdf")
        if not isinstance(fields, dict):
            raise DocsError("fields_mismatch", "fields must be an object of text values")
        if len(fields) > MAX_FIELDS:
            raise DocsError("fields_mismatch", f"at most {MAX_FIELDS} fields per call")

        if await self._maybe_get(docx_rel) is not None:
            raise _Result(await self._existing_pair(docx_rel, pdf_rel))
        data, _ = await self._c.download(tpl, self._s.max_file_bytes)
        filled = await asyncio.to_thread(docx_engine.fill, data, fields)
        try:
            docx = await self._c.create_file(docx_rel, filled)
        except DocsError as e:
            if e.kind == "already_exists":  # created concurrently
                raise _Result(await self._existing_pair(docx_rel, pdf_rel)) from None
            raise
        if not pdf:
            return _dumps({"docx": item_dict(docx), "pdf": None, "pages": None})

        try:
            pdf_data, pages = await self._checked_pdf(docx_rel)
            pdf_item = await self._c.create_file(pdf_rel, pdf_data)
        except Exception as e:  # docx exists: report partial, never roll back
            if isinstance(e, _Result):
                cause, problems = "pdf_check_failed", e.payload.get("problems", [])
            elif isinstance(e, DocsError):
                cause, problems = e.kind, []
            else:
                log.warning("tool=docs_fill_template unexpected exception type=%s", type(e).__name__)
                cause, problems = "graph_error", []
            raise _Result(
                {
                    "error": "partial",
                    "message": "the .docx was created but its PDF was not; "
                    "fix the cause, then call docs_convert_to_pdf on the .docx",
                    "docx": item_dict(docx),
                    "cause": cause,
                    "problems": problems,
                }
            ) from None
        return _dumps({"docx": item_dict(docx), "pdf": item_dict(pdf_item), "pages": pages})

    @_tool
    async def docs_convert_to_pdf(
        self, path: Path, if_match_pdf: str | None = None, confirm_template_change: bool = False
    ) -> str:
        """Convert a .docx to a PDF next to it (checked before upload)."""
        rel = normalize_rel_path(path)
        _need_ext(rel, ".docx")
        pdf_rel = normalize_rel_path(rel[: -len(".docx")] + ".pdf")
        existing = await self._maybe_get(pdf_rel)
        if existing is not None and not if_match_pdf:
            raise _Result(
                {
                    "error": "already_exists",
                    "message": "the PDF already exists; pass its etag as if_match_pdf to replace it",
                    "pdf": item_dict(existing),
                }
            )
        if existing is not None and self._protected(pdf_rel) and not confirm_template_change:
            raise DocsError("protected", "the PDF is a protected template; set confirm_template_change to replace it")
        data, pages = await self._checked_pdf(rel)
        if existing is not None:
            item = await self._c.replace_file(pdf_rel, data, if_match_pdf or "")
        else:
            item = await self._c.create_file(pdf_rel, data)
        return _dumps({"pdf": item_dict(item), "pages": pages})

    @_tool
    async def docs_replace_text(
        self,
        path: Path,
        replacements: Replacements,
        if_match: str,
        confirm_template_change: bool = False,
    ) -> str:
        """Literal find/replace in a .docx; each item must match exactly expected_count times."""
        rel = normalize_rel_path(path)
        _need_ext(rel, ".docx")
        reps = _parse_replacements(replacements)
        if not isinstance(if_match, str) or not if_match:
            raise DocsError("changed_since_read", "if_match is required: pass the etag you read")
        if self._protected(rel) and not confirm_template_change:
            raise DocsError("protected", "this is a protected template; set confirm_template_change to change it")
        data, item = await self._c.download(rel, self._s.max_file_bytes)
        if item.etag != if_match:
            raise DocsError("changed_since_read", "the file changed since it was read; read it again")
        out, counts = await asyncio.to_thread(docx_engine.replace_text, data, reps)
        new = await self._c.replace_file(rel, out, if_match)
        return _dumps({"item": item_dict(new), "counts": counts})

    @_tool
    async def docs_write_xlsx(
        self,
        path: Path,
        sheets: Sheets,
        if_match: str | None = None,
        confirm_template_change: bool = False,
    ) -> str:
        """Write a table as an .xlsx. New file, or replace with if_match."""
        rel = self._xlsx_target(path, if_match, confirm_template_change)
        specs = xlsx_writer.parse_sheets(sheets)
        return await self._publish_xlsx(rel, specs, if_match)

    @_tool
    async def docs_xlsx_begin(
        self, path: Path, if_match: str | None = None, confirm_template_change: bool = False
    ) -> str:
        """Start a workbook draft that is filled in chunks (docs_xlsx_append) and written by docs_xlsx_commit."""
        rel = self._xlsx_target(path, if_match, confirm_template_change)
        existing = await self._maybe_get(rel)
        if existing is None and if_match:
            raise DocsError("not_found", "the file does not exist; call without if_match to create it")
        if existing is not None and not if_match:
            raise _Result(
                {
                    "error": "already_exists",
                    "message": "the file already exists; pass its etag as if_match to replace it",
                    "item": item_dict(existing),
                }
            )
        self._purge_drafts()
        if len(self._drafts) >= MAX_DRAFTS:
            raise DocsError("too_large", f"at most {MAX_DRAFTS} open drafts; commit one or wait {DRAFT_TTL_SECONDS // 60} minutes")
        draft_id = secrets.token_urlsafe(16)
        self._drafts[draft_id] = _Draft(rel, if_match, bool(confirm_template_change), time.monotonic())
        return _dumps({"draft_id": draft_id, "expires_after_idle_seconds": DRAFT_TTL_SECONDS})

    @_tool
    async def docs_xlsx_append(self, draft_id: DraftId, sheets: Sheets) -> str:
        """Add sheets to a draft, or rows to a sheet already in it."""
        draft = self._draft(draft_id)
        if draft.committing:
            raise DocsError("locked", "a commit of this draft is in progress; nothing was added")
        chunk = xlsx_writer.validate_sheet_list(sheets)
        merged = list(draft.sheets)
        index = {s.name.casefold(): i for i, s in enumerate(merged)}
        for spec in chunk:
            i = index.get(spec.name.casefold())
            if i is None:
                index[spec.name.casefold()] = len(merged)
                merged.append(spec)
                continue
            if spec.model_fields_set - {"name", "rows"}:
                raise DocsError(
                    "fields_mismatch", "a sheet's options go in its first chunk; later chunks of it carry name and rows only"
                )
            merged[i] = merged[i].model_copy(update={"rows": merged[i].rows + spec.rows})
        xlsx_writer.check_partial_workbook(merged)
        draft.sheets = merged  # applied only after every check passed
        draft.touched = time.monotonic()
        return _dumps(
            {
                "draft_id": draft_id,
                "sheets": [{"name": s.name, "rows": len(s.rows)} for s in merged],
                "cells": sum(len(r) for s in merged for r in s.rows),
            }
        )

    @_tool
    async def docs_xlsx_commit(self, draft_id: DraftId, if_match: str | None = None) -> str:
        """Write the draft as the .xlsx file; on success the draft is removed."""
        draft = self._draft(draft_id)
        if not draft.sheets:
            raise DocsError("fields_mismatch", "the draft has no sheets; add them with docs_xlsx_append")
        if draft.committing:
            raise DocsError("locked", "a commit of this draft is already in progress")
        etag = draft.if_match if if_match is None else if_match
        self._xlsx_target(draft.rel, etag, draft.confirm_template_change)
        specs = xlsx_writer.parse_sheets(list(draft.sheets))
        draft.committing = True  # appends are refused until this commit ends; no await before this line
        try:
            out = await self._publish_xlsx(draft.rel, specs, etag)
        finally:
            draft.committing = False
            draft.touched = time.monotonic()
        self._drafts.pop(draft_id, None)
        return out

    def _xlsx_target(self, path: str, if_match: str | None, confirm_template_change: bool) -> str:
        rel = normalize_rel_path(path)
        _need_ext(rel, ".xlsx")
        if if_match is not None and not isinstance(if_match, str):
            raise DocsError("changed_since_read", "if_match must be the etag text you read")
        if if_match == "":
            raise DocsError("changed_since_read", "if_match is empty: pass the etag you read")
        if if_match and self._protected(rel) and not confirm_template_change:
            raise DocsError("protected", "this is a protected template; set confirm_template_change to replace it")
        return rel

    async def _publish_xlsx(self, rel: str, specs: list[xlsx_writer.SheetSpec], if_match: str | None) -> str:
        data = await asyncio.to_thread(xlsx_writer.build_xlsx, specs)
        if len(data) > self._s.max_file_bytes:
            raise DocsError("too_large", "the resulting file is too large")
        existing = await self._maybe_get(rel)
        if existing is None:
            if if_match:
                raise DocsError("not_found", "the file does not exist; call without if_match to create it")
            return _dumps({"item": item_dict(await self._c.create_file(rel, data)), "created": True})
        if not if_match:
            raise _Result(
                {
                    "error": "already_exists",
                    "message": "the file already exists; pass its etag as if_match to replace it",
                    "item": item_dict(existing),
                }
            )
        return _dumps({"item": item_dict(await self._c.replace_file(rel, data, if_match)), "created": False})

    def _purge_drafts(self) -> None:
        now = time.monotonic()
        for k in [k for k, d in self._drafts.items() if now - d.touched > DRAFT_TTL_SECONDS]:
            del self._drafts[k]

    def _draft(self, draft_id: str) -> _Draft:
        self._purge_drafts()
        d = self._drafts.get(draft_id) if isinstance(draft_id, str) else None
        if d is None:
            raise DocsError("not_found", "the draft is unknown or expired; start again with docs_xlsx_begin")
        return d

    @_tool
    async def docs_copy(self, source: Path, target: Path) -> str:
        """Copy a file or folder to a new path (create-only; never overwrites)."""
        src = normalize_rel_path(source)
        dst = normalize_rel_path(target)
        return _dumps({"item": item_dict(await self._c.copy(src, dst))})

    @_tool
    async def docs_move(self, path: Path, target: Path, if_match: str, confirm_template_change: bool = False) -> str:
        """Move or rename a file (never overwrites); needs the etag you read."""
        src = normalize_rel_path(path)
        dst = normalize_rel_path(target)
        if not isinstance(if_match, str) or not if_match:
            raise DocsError("changed_since_read", "if_match is required: pass the etag you read")
        if not confirm_template_change:
            if self._protected(src) or self._protected(dst):
                raise DocsError("protected", "a protected template is involved; set confirm_template_change to proceed")
            # A folder may contain protected templates; its contents are not inspected.
            if (await self._c.get(src)).is_folder:
                raise DocsError("protected", "moving a folder needs confirm_template_change")
        return _dumps({"item": item_dict(await self._c.move(src, dst, if_match))})

    @_tool
    async def docs_create_folder(self, path: Path) -> str:
        """Create a folder (fails if it exists)."""
        rel = normalize_rel_path(path)
        return _dumps({"item": item_dict(await self._c.create_folder(rel))})

    @_tool
    async def docs_stamp_pdf(self, layout: Path, fields: StampFields, target: Path) -> str:
        """Draw text fields onto a PDF background per a JSON layout; creates target.pdf (never overwrites)."""
        lay = normalize_rel_path(layout)
        _need_ext(lay, ".json")
        tgt = normalize_rel_path(target)
        _need_ext(tgt, ".pdf")
        if not isinstance(fields, dict):
            raise DocsError("fields_mismatch", "fields must be an object of text values")
        existing = await self._maybe_get(tgt)
        if existing is not None:
            raise _Result(_exists(existing))
        raw, _ = await self._c.download(lay, stamp.MAX_LAYOUT_BYTES)
        spec = stamp.parse_layout(raw)
        try:
            stamp.check_values(spec, fields)
            folder = lay.rsplit("/", 1)[0] if "/" in lay else ""
            bg_rel = _layout_ref(folder, spec.background, stamp.BACKGROUND_EXTS)
            font_rels = {alias: _layout_ref(folder, p, stamp.FONT_EXTS) for alias, p in spec.fonts.items()}
            background, _ = await self._c.download(bg_rel, self._s.max_file_bytes)
            files: dict[str, bytes] = {}
            total = 0
            for rel in dict.fromkeys(font_rels.values()):
                files[rel], _ = await self._c.download(rel, stamp.MAX_FONT_BYTES)
                total += len(files[rel])
                if total > stamp.MAX_TOTAL_FONT_BYTES:
                    raise DocsError("too_large", "the font files are too large in total")
            fonts = {alias: files[rel] for alias, rel in font_rels.items()}
            data, pages = await asyncio.to_thread(
                stamp.stamp_with_pages, background, fonts, spec, fields
            )
        except stamp.StampError as e:
            raise _Result(e.payload()) from None
        if len(data) > self._s.max_file_bytes:
            raise DocsError("too_large", "the resulting file is too large")
        try:
            item = await self._c.create_file(tgt, data)
        except DocsError as e:
            if e.kind == "already_exists":  # created concurrently
                raise _Result(_exists(await self._maybe_get(tgt))) from None
            raise
        return _dumps({"item": item_dict(item), "pages": pages})


def _exists(item: Item | None) -> dict[str, Any]:
    return {
        "error": "already_exists",
        "message": "the target already exists; nothing was written",
        "item": item_dict(item),
    }


def _layout_ref(folder: str, ref: str, exts: tuple[str, ...]) -> str:
    """A path inside the layout file, relative to the layout's folder; stays inside the root."""
    rel = normalize_rel_path(ref)
    full = normalize_rel_path(f"{folder}/{rel}" if folder else rel)
    if _ext(full) not in exts:
        raise DocsError("invalid_path", "a layout file reference has an unsupported extension")
    return full


def _parse_replacements(raw: Any) -> list[tuple[str, str, int]]:
    def bad(msg: str) -> DocsError:
        return DocsError("fields_mismatch", msg)

    if not isinstance(raw, list) or not raw:
        raise bad("replacements must be a non-empty list")
    if len(raw) > MAX_REPLACEMENTS:
        raise bad(f"at most {MAX_REPLACEMENTS} replacements per call")
    out = []
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            raise bad(f"replacement {i} must be an object")
        find, repl, exp = r.get("find"), r.get("replace"), r.get("expected_count")
        if not isinstance(find, str) or not isinstance(repl, str):
            raise bad(f"replacement {i} needs text find and replace")
        if not isinstance(exp, int) or isinstance(exp, bool) or exp < 0:
            raise bad(f"replacement {i} needs expected_count >= 0")
        out.append((find, repl, exp))
    return out
