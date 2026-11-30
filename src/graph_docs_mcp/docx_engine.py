"""Fill {{FIELD}} placeholders, literal find/replace and text extraction for .docx bytes.

Pure functions, no network. Word often splits a token over several runs (proofErr, bookmarks,
language changes); each `w:p` is treated as the concatenation of its own `w:t` texts, and the
matched span is moved into the first `w:t` it touches. Formatting of that run wins; non-text
elements between runs stay where they are. Parts other than the text parts are copied unchanged.
"""

import io
import re
import zipfile
import zlib
from collections.abc import Callable

from lxml import etree

from .errors import DocsError

TOKEN_RE = re.compile(r"\{\{([^{}\r\n]{1,120})\}\}")

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = "{%s}" % _W_NS
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_P, _T = _W + "p", _W + "t"
# Elements that contribute a character to the paragraph text but cannot hold moved text.
_FIXED_CHARS = {_W + "tab": "\t", _W + "br": "\n", _W + "cr": "\n", _W + "noBreakHyphen": "-", _W + "sym": "￼"}
# Subtrees whose text is not visible document text.
_SKIP = {_W + "rPr", _W + "pPr", _W + "instrText", _W + "delText"}

_PART_RE = re.compile(r"^word/(header|footer)(\d*)\.xml$")
# Decompression limits (zip bomb guard).
MAX_TOTAL_UNCOMPRESSED = 200 * 1024 * 1024
MAX_XML_PART = 50 * 1024 * 1024
MAX_ENTRIES = 2000

_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

_Segment = tuple[etree._Element | None, str]


def _parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)


def _text_parts(names: list[str]) -> list[str]:
    """Text-bearing parts in a stable order: body, headers, footers, footnotes, endnotes."""
    hf_keys = []
    for n in names:
        m = _PART_RE.match(n)
        if m is not None:
            hf_keys.append(((m.group(1) != "header", int(m.group(2) or 0)), n))
    hf = [n for _, n in sorted(hf_keys)]
    ordered = ["word/document.xml", *hf, "word/footnotes.xml", "word/endnotes.xml"]
    return [n for n in ordered if n in names]


def _open(docx: bytes) -> zipfile.ZipFile:
    try:
        z = zipfile.ZipFile(io.BytesIO(docx))
    except zipfile.BadZipFile:
        raise DocsError("template_unsupported", "the file is not a .docx (zip) document") from None
    infos = z.infolist()
    if len(infos) > MAX_ENTRIES:
        z.close()
        raise DocsError("too_large", f"the file has more than {MAX_ENTRIES} zip entries")
    if sum(i.file_size for i in infos) > MAX_TOTAL_UNCOMPRESSED:
        z.close()
        raise DocsError("too_large", "the file's uncompressed size exceeds 200 MB")
    names = [i.filename for i in infos]
    if len(set(names)) != len(names):
        z.close()
        raise DocsError("template_unsupported", "the file has duplicate zip entry names")
    if "word/document.xml" not in names:
        z.close()
        raise DocsError("template_unsupported", "the file has no word/document.xml part")
    return z


def _read(z: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    """Read one entry via ZipExtFile (enforces the declared size and CRC), never more than `limit` bytes."""
    if info.file_size > limit:
        raise DocsError("too_large", "a document part exceeds the size limit")
    try:
        with z.open(info) as f:
            data = f.read(limit + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        raise DocsError("template_unsupported", "a zip entry is corrupt or uses an unsupported compression") from None
    if len(data) > limit:
        raise DocsError("too_large", "a document part exceeds the size limit")
    return data


def _load(z: zipfile.ZipFile) -> dict[str, etree._ElementTree]:
    trees = {}
    for name in _text_parts(z.namelist()):
        try:
            data = _read(z, z.getinfo(name), MAX_XML_PART)
            trees[name] = etree.ElementTree(etree.fromstring(data, _parser()))
        except etree.XMLSyntaxError:
            raise DocsError("template_unsupported", "a document part is not well-formed XML") from None
    return trees


def _segments(p: etree._Element) -> list[_Segment]:
    """Text pieces of this paragraph in order; nested paragraphs (text boxes) are not descended into."""
    out: list[_Segment] = []

    def walk(el: etree._Element) -> None:
        for child in el:
            tag = child.tag
            if not isinstance(tag, str) or tag == _P or tag in _SKIP:
                continue
            if tag == _T:
                out.append((child, child.text or ""))
            elif tag in _FIXED_CHARS:
                out.append((None, _FIXED_CHARS[tag]))
            else:
                walk(child)

    walk(p)
    return out


def _paragraphs(tree: etree._ElementTree):
    return tree.getroot().iter(_P)


def _in_fallback(p: etree._Element) -> bool:
    return any(a.tag == _MC_FALLBACK for a in p.iterancestors())


def _apply_spans(segs: list[_Segment], spans: list[tuple[int, int, str]], changed: set) -> None:
    """Replace [start, end) spans of the concatenated paragraph text with new strings.

    Spans must be sorted and non-overlapping. Each span's text goes into the first `w:t` it
    touches; the rest of the span is removed from the following `w:t` nodes.
    """
    offsets, pos = [], 0
    for _, text in segs:
        offsets.append(pos)
        pos += len(text)
    for start, end, new in reversed(spans):
        touched = [i for i, (_, text) in enumerate(segs)
                   if offsets[i] < end and offsets[i] + len(text) > start]
        if any(segs[i][0] is None for i in touched):
            raise DocsError("template_unsupported",
                            "a match spans a tab, line break or symbol and cannot be made contiguous")
        first, last = touched[0], touched[-1]
        nodes = [segs[i][0] for i in touched]
        node = segs[first][0]
        assert node is not None and all(n is not None for n in nodes)
        cur = node.text or ""
        s = start - offsets[first]
        if first == last:
            node.text = cur[:s] + new + cur[end - offsets[first]:]
        else:
            node.text = cur[:s] + new
            for mid in nodes[1:-1]:
                assert mid is not None
                mid.text = ""
                changed.add(mid)
            lnode = nodes[-1]
            assert lnode is not None
            lnode.text = (lnode.text or "")[end - offsets[last]:]
            changed.add(lnode)
        changed.add(node)


def _finish(changed: set) -> None:
    """Mark changed w:t as space-preserving; turn newlines/tabs into w:br/w:tab inside the run."""
    for t in changed:
        t.set(_XML_SPACE, "preserve")
        text = t.text or ""
        if "\n" not in text and "\t" not in text:
            continue
        pieces = re.split(r"(\n|\t)", text)
        t.text = pieces[0]
        cursor = t
        for piece in pieces[1:]:
            if piece in ("\n", "\t"):
                el = etree.Element(_W + ("br" if piece == "\n" else "tab"))
            elif piece:
                el = etree.Element(_T)
                el.set(_XML_SPACE, "preserve")
                el.text = piece
            else:
                continue
            cursor.addnext(el)
            cursor = el


def _serialize(tree: etree._ElementTree) -> bytes:
    standalone = tree.docinfo.standalone
    return etree.tostring(tree, xml_declaration=True, encoding="UTF-8",
                          standalone=True if standalone else None)


def _rebuild(z: zipfile.ZipFile, new_parts: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for info in z.infolist():
            data = new_parts.get(info.filename)
            out.writestr(info, data if data is not None else _read(z, info, MAX_TOTAL_UNCOMPRESSED))
    return buf.getvalue()


def _transform(docx: bytes, per_paragraph: Callable[[list[_Segment], etree._Element, set], None]) -> bytes:
    with _open(docx) as z:
        trees = _load(z)
        new_parts = {}
        for name, tree in trees.items():
            changed: set = set()
            for p in _paragraphs(tree):
                per_paragraph(_segments(p), p, changed)
            if changed:
                _finish(changed)
                new_parts[name] = _serialize(tree)
        return _rebuild(z, new_parts)


def placeholders(docx: bytes) -> list[str]:
    """Distinct `{{KEY}}` keys in document order across body, headers, footers, notes."""
    with _open(docx) as z:
        trees = _load(z)
    keys: dict[str, None] = {}
    for tree in trees.values():
        for p in _paragraphs(tree):
            text = "".join(t for _, t in _segments(p))
            for m in TOKEN_RE.finditer(text):
                keys.setdefault(m.group(1), None)
    return list(keys)


def fill(docx: bytes, fields: dict[str, str]) -> bytes:
    """Replace every `{{KEY}}` with fields[KEY]. The field set must match the template's keys exactly."""
    found = placeholders(docx)
    missing = [k for k in found if k not in fields]
    unknown = [k for k in fields if k not in set(found)]
    if missing or unknown:
        parts = []
        if missing:
            parts.append("missing fields: " + ", ".join(missing))
        if unknown:
            parts.append("unknown fields: " + ", ".join(unknown))
        raise DocsError("fields_mismatch", "; ".join(parts))
    for key, value in fields.items():
        if not isinstance(value, str) or _INVALID_XML_CHARS.search(value):
            raise DocsError("fields_mismatch", f"value of field {key} is not text allowed in a document")
        if TOKEN_RE.search(value):
            raise DocsError("fields_mismatch", f"value of field {key} contains a {{{{...}}}} placeholder")

    def per_paragraph(segs: list[_Segment], _p: etree._Element, changed: set) -> None:
        text = "".join(t for _, t in segs)
        spans = [(m.start(), m.end(), fields[m.group(1)]) for m in TOKEN_RE.finditer(text)]
        if spans:
            _apply_spans(segs, spans, changed)

    return _transform(docx, per_paragraph)


def replace_text(docx: bytes, replacements: list[tuple[str, str, int]]) -> tuple[bytes, list[int]]:
    """Literal find/replace within paragraph text, applied in order.

    Each (find, replace, expected) must match exactly `expected` times (counted outside VML
    fallback copies of text boxes); otherwise `count_mismatch` is raised and nothing is returned.
    """
    for i, (find, repl, _) in enumerate(replacements, 1):
        if not find:
            raise DocsError("fields_mismatch", f"replacement {i} has an empty find text")
        if _INVALID_XML_CHARS.search(repl):
            raise DocsError("fields_mismatch", f"replacement {i} has characters not allowed in a document")

    counts = [0] * len(replacements)

    def per_paragraph(segs: list[_Segment], p: etree._Element, changed: set) -> None:
        counted = not _in_fallback(p)
        for i, (find, repl, _) in enumerate(replacements):
            text = "".join(t for _, t in segs)
            spans, pos = [], text.find(find)
            while pos != -1:
                spans.append((pos, pos + len(find), repl))
                pos = text.find(find, pos + len(find))
            if not spans:
                continue
            if counted:
                counts[i] += len(spans)
            _apply_spans(segs, spans, changed)
            # Re-read the paragraph so the next replacement sees the updated text.
            segs[:] = _segments(p)

    out = _transform(docx, per_paragraph)
    mismatched = [(i, exp, got) for i, ((_, _, exp), got) in enumerate(zip(replacements, counts), 1) if exp != got]
    if mismatched:
        detail = "; ".join(f"replacement {i}: expected {exp}, found {got}" for i, exp, got in mismatched)
        raise DocsError("count_mismatch", detail + "; nothing was changed")
    return out, counts


def extract_text(docx: bytes) -> str:
    """Text of all paragraphs (including table cells, headers, footers, notes), one per line."""
    with _open(docx) as z:
        trees = _load(z)
    lines = []
    for tree in trees.values():
        for p in _paragraphs(tree):
            if not _in_fallback(p):
                lines.append("".join(t for _, t in _segments(p)))
    return "\n".join(lines)
