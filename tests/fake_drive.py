"""In-memory stand-in for graph.DriveClient (same method signatures) with a fake PDF converter."""

import io
from dataclasses import dataclass

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from graph_docs_mcp.docx_engine import extract_text
from graph_docs_mcp.errors import DocsError
from graph_docs_mcp.graph import Item


def text_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 11)
    y = 800
    for line in lines or [""]:
        c.drawString(40, y, line)
        y -= 16
        if y < 40:
            c.showPage()
            c.setFont("Helvetica", 11)
            y = 800
    c.showPage()
    c.save()
    return buf.getvalue()


@dataclass
class _Entry:
    data: bytes
    etag: str
    is_folder: bool = False


class FakeDrive:
    """Etags change on every write. `locked` paths answer writes with 423.

    Converter: download_pdf renders the docx text; `pdf_extra` lines are appended (to inject
    `{{` or a broken-reference marker); `pdf_error` makes the conversion fail with that kind.
    copy_conflict: how a copy onto an existing name fails, as Graph may report it either way:
    "409" (rejected up front) or "monitor" (accepted, then the copy monitor reports failure).
    """

    def __init__(self) -> None:
        self.entries: dict[str, _Entry] = {}
        self.calls: list[str] = []
        self.locked: set[str] = set()
        self.pdf_extra: list[str] = []
        self.pdf_error: str | None = None
        self.copy_conflict: str = "409"
        self._n = 0

    # ---- helpers for tests ----
    def _etag(self) -> str:
        self._n += 1
        return f'"{{FAKE}},{self._n}"'

    def put(self, rel: str, data: bytes) -> Item:
        self.entries[rel] = _Entry(data, self._etag())
        return self._item(rel)

    def mkdir(self, rel: str) -> None:
        self.entries[rel] = _Entry(b"", self._etag(), True)

    def data(self, rel: str) -> bytes:
        return self.entries[rel].data

    def _item(self, rel: str) -> Item:
        e = self.entries[rel]
        return Item(
            name=rel.rsplit("/", 1)[-1],
            rel_path=rel,
            is_folder=e.is_folder,
            size=len(e.data),
            modified="2026-01-01T00:00:00Z",
            etag=e.etag,
            web_url="https://example.invalid/item",
        )

    def _need(self, rel: str) -> _Entry:
        if rel not in self.entries:
            raise DocsError("not_found", "Graph returned HTTP 404")
        return self.entries[rel]

    def _writable(self, rel: str) -> None:
        if rel in self.locked:
            raise DocsError("locked", "Graph returned HTTP 423")

    # ---- DriveClient surface ----
    async def aclose(self) -> None:
        pass

    async def get(self, rel: str) -> Item:
        self.calls.append("get")
        self._need(rel)
        return self._item(rel)

    async def list_children(self, rel: str, recursive: bool = False, limit: int = 500) -> list[Item]:
        self.calls.append("list_children")
        if rel and (rel not in self.entries or not self.entries[rel].is_folder):
            raise DocsError("not_found", "Graph returned HTTP 404")
        prefix = f"{rel}/" if rel else ""
        out = []
        for p in sorted(self.entries):
            if not p.startswith(prefix):
                continue
            rest = p[len(prefix):]
            if recursive or "/" not in rest:
                out.append(self._item(p))
        return out[:limit]

    async def download(self, rel: str, max_bytes: int) -> tuple[bytes, Item]:
        self.calls.append("download")
        e = self._need(rel)
        if e.is_folder:
            raise DocsError("invalid_path", "path is a folder, not a file")
        if len(e.data) > max_bytes:
            raise DocsError("too_large", "file is larger than the allowed size")
        return e.data, self._item(rel)

    async def download_pdf(self, rel: str, max_bytes: int) -> bytes:
        self.calls.append("download_pdf")
        e = self._need(rel)
        if self.pdf_error:
            raise DocsError(self.pdf_error, "Graph returned HTTP 500")
        lines = extract_text(e.data).split("\n") + list(self.pdf_extra)
        return text_pdf(lines)

    async def create_file(self, rel: str, data: bytes) -> Item:
        self.calls.append("create_file")
        if rel in self.entries:
            raise DocsError("already_exists", "Graph returned HTTP 409")
        return self.put(rel, data)

    async def replace_file(self, rel: str, data: bytes, if_match: str) -> Item:
        self.calls.append("replace_file")
        if not if_match:
            raise DocsError("changed_since_read", "If-Match is required")
        e = self._need(rel)
        self._writable(rel)
        if e.etag != if_match:
            raise DocsError("changed_since_read", "Graph returned HTTP 412")
        return self.put(rel, data)

    async def create_folder(self, rel: str) -> Item:
        self.calls.append("create_folder")
        if rel in self.entries:
            raise DocsError("already_exists", "Graph returned HTTP 409")
        self.mkdir(rel)
        return self._item(rel)

    async def copy(self, src_rel: str, dst_rel: str) -> Item:
        self.calls.append("copy")
        e = self._need(src_rel)
        if dst_rel in self.entries:
            if self.copy_conflict == "monitor":
                raise DocsError("graph_error", "copy failed")
            raise DocsError("already_exists", "Graph returned HTTP 409")
        return self.put(dst_rel, e.data)

    async def move(self, src_rel: str, dst_rel: str, if_match: str) -> Item:
        self.calls.append("move")
        if not if_match:
            raise DocsError("changed_since_read", "If-Match is required")
        e = self._need(src_rel)
        self._writable(src_rel)
        if e.etag != if_match:
            raise DocsError("changed_since_read", "Graph returned HTTP 412")
        if dst_rel in self.entries:
            raise DocsError("already_exists", "Graph returned HTTP 409")
        for p in [p for p in self.entries if p.startswith(src_rel + "/")]:  # folder contents move too
            self.entries[dst_rel + p[len(src_rel):]] = self.entries.pop(p)
        del self.entries[src_rel]
        self.entries[dst_rel] = _Entry(e.data, self._etag(), e.is_folder)
        return self._item(dst_rel)
