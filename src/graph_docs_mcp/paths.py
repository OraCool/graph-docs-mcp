"""Rules for library-relative paths."""

import unicodedata

from .errors import DocsError

MAX_PATH = 400
MAX_SEGMENT = 255
_FORBIDDEN = set('"*:<>?\\|')
_BAD_CATEGORIES = {"Cc", "Cf", "Zl", "Zp"}


def _invalid(why: str) -> DocsError:
    return DocsError("invalid_path", why)


def normalize_rel_path(raw: str) -> str:
    """Validate a path relative to the configured root and return its NFC form.

    Whitespace is not trimmed: leading/trailing whitespace on a segment is
    itself invalid, and silently altering a path could address a different file.
    """
    if not isinstance(raw, str) or not raw:
        raise _invalid("path is empty")
    raw = unicodedata.normalize("NFC", raw)
    if len(raw) > MAX_PATH:
        raise _invalid(f"path is longer than {MAX_PATH} characters")
    if raw.startswith("/"):
        raise _invalid("path must be relative (no leading '/')")
    segments = raw.split("/")
    for seg in segments:
        if seg == "":
            raise _invalid("path has an empty segment")
        if seg in (".", ".."):
            raise _invalid("path must not contain '.' or '..' segments")
        if len(seg) > MAX_SEGMENT:
            raise _invalid(f"a segment is longer than {MAX_SEGMENT} characters")
        if seg.endswith("."):
            raise _invalid("a segment must not end with '.'")
        if seg[0].isspace() or seg[-1].isspace():
            raise _invalid("a segment must not start or end with whitespace")
        if any(ch in _FORBIDDEN or unicodedata.category(ch) in _BAD_CATEGORIES for ch in seg):
            raise _invalid("a segment contains a forbidden or control character")
    return "/".join(segments)


def join_root(root: str, rel: str) -> str:
    return f"{root}/{rel}" if root else rel


def is_protected(rel: str, prefixes: tuple[str, ...]) -> bool:
    """True if the file name (last segment) starts with any prefix.

    Expects a path already validated by `normalize_rel_path`. Comparison is
    case-insensitive and Unicode-normalized, as the library matches names.
    """
    def fold(x: str) -> str:
        return unicodedata.normalize("NFC", x).casefold()

    name = fold(rel.rsplit("/", 1)[-1])
    return any(p and name.startswith(fold(p)) for p in prefixes)
