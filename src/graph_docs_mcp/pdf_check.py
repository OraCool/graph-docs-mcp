"""Check a converted PDF for leftovers that must never be sent out."""

import io
import re
import unicodedata
from dataclasses import dataclass, field

from pypdf import PdfReader

from .docx_engine import TOKEN_RE
from .errors import DocsError

BROKEN_MARKERS = (
    "Error! Reference source not found",
    "Ошибка! Источник ссылки не найден",
    "Error! Bookmark not defined",
    "Error! No text of specified style in document",
    "Error! Not a valid bookmark self-reference",
    "Ошибка! Закладка не определена",
    "Ошибка! Нет текста указанного стиля",
)

MAX_PAGES = 500
MAX_CHARS = 2_000_000
MAX_BYTES = 20 * 1024 * 1024

_WS_RE = re.compile(r"\s+")
_INVISIBLE_RE = re.compile("[\u00ad\u200b\u200c\u200d\u2060\ufeff]")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", _INVISIBLE_RE.sub("", text))
    return _WS_RE.sub(" ", text).strip()


_NORMALIZED_MARKERS = tuple(_normalize(m).casefold() for m in BROKEN_MARKERS)


class _Budget(Exception):
    """Internal: text budget exhausted."""


@dataclass
class PdfCheck:
    pages: int
    problems: list[str] = field(default_factory=list)


def _unreadable() -> DocsError:
    return DocsError("pdf_check_failed", "unreadable PDF")


def _extract(data: bytes, max_chars: int, max_bytes: int, *, strict: bool) -> tuple[int, str]:
    """Return (page count, text).

    strict: refuse (DocsError) when anything would be left unscanned.
    otherwise: silently truncate to max_chars. Never raises library errors.
    """
    if len(data) > max_bytes:
        raise DocsError("too_large", "PDF is too large")
    try:
        reader = PdfReader(io.BytesIO(data))
        total = len(reader.pages)
        if total > MAX_PAGES and strict:
            raise DocsError("pdf_check_failed", "too many pages to check")
        parts: list[str] = []
        size = 0
        for i in range(min(total, MAX_PAGES)):
            if size >= max_chars:
                if strict:  # pages remain unscanned: never pass silently
                    raise DocsError("pdf_check_failed", "too large to check")
                break
            pieces: list[str] = []
            used = [0]
            remaining = max_chars - size

            def visitor(text, cm, tm, font_dict, font_size, _p=pieces, _u=used, _r=remaining):
                if _u[0] + len(text) > _r:
                    if not strict:  # keep the part that still fits
                        _p.append(text[: _r - _u[0]])
                    raise _Budget
                _u[0] += len(text)
                _p.append(text)

            try:
                page_text = reader.pages[i].extract_text(visitor_text=visitor) or ""
            except _Budget:
                if strict:
                    raise DocsError("pdf_check_failed", "too large to check") from None
                page_text = "".join(pieces)
            parts.append(page_text)
            size += len(page_text) + 1
            if size > max_chars and strict:
                raise DocsError("pdf_check_failed", "too large to check")
        if strict and total > MAX_PAGES:
            raise DocsError("pdf_check_failed", "too many pages to check")
        return total, "\n".join(parts)[:max_chars]
    except DocsError:
        raise
    except Exception:  # untrusted input: never leak library exceptions
        raise _unreadable() from None


def check_pdf(data: bytes, max_bytes: int = MAX_BYTES) -> PdfCheck:
    pages, text = _extract(data, MAX_CHARS, max_bytes, strict=True)
    norm = _normalize(text)
    problems: list[str] = []
    if not norm:
        return PdfCheck(pages=pages, problems=["no_text"])
    # Extraction may break a token across lines; whitespace is collapsed first,
    # and any stray brace pair counts as unfilled too.
    if TOKEN_RE.search(norm) or "{{" in norm or "}}" in norm:
        problems.append("unfilled_token")
    folded = norm.casefold()
    if any(m in folded for m in _NORMALIZED_MARKERS):
        problems.append("broken_reference")
    return PdfCheck(pages=pages, problems=problems)


def pdf_text(data: bytes, max_chars: int, max_bytes: int = MAX_BYTES) -> str:
    """Extracted text, silently truncated to max_chars.

    May raise DocsError: too_large (over max_bytes) or pdf_check_failed (unreadable).
    """
    _, text = _extract(data, max(0, min(max_chars, MAX_CHARS)), max_bytes, strict=False)
    return text
