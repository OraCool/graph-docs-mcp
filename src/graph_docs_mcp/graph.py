"""Microsoft Graph drive client (app-only, managed identity).

Design rules:
- Creates never overwrite (conflictBehavior=fail); overwrites and moves need If-Match.
- There is no operation that removes items.
- Error messages carry only the error kind and the HTTP status: never paths, names or tokens.
- The bearer token is sent to Graph only (never to monitor, download or upload URLs).
- Only idempotent GETs are retried (429/503); a write may have happened, so it is not retried.
"""

import asyncio
import logging
import os
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlsplit

import httpx

from .errors import DocsError
from .paths import join_root

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_RESOURCE = "https://graph.microsoft.com"
SIMPLE_UPLOAD_MAX = 4_000_000  # Graph simple PUT limit is 4 MB
CHUNK = 16 * 320 * 1024  # 5 MiB, a multiple of 320 KiB
COPY_TIMEOUT = 60.0
MAX_RETRIES = 3
MAX_PAGES = 100
GRAPH_HOST = "graph.microsoft.com"
_CONFLICT = "@microsoft.graph.conflictBehavior"
_KINDS = {
    404: "not_found",
    409: "already_exists",
    412: "changed_since_read",
    423: "locked",
    403: "forbidden",
    413: "too_large",
}


@dataclass(frozen=True)
class Item:
    name: str
    rel_path: str
    is_folder: bool
    size: int
    modified: str
    etag: str
    web_url: str


def _graph_error(message: str) -> DocsError:
    return DocsError("graph_error", message)


def _check_status(status: int, code: str = "") -> None:
    if 200 <= status < 300:
        return
    log.warning("graph request failed status=%s", status)
    if status == 409:
        kind = "already_exists" if code == "nameAlreadyExists" else "graph_error"
    else:
        kind = _KINDS.get(status, "graph_error")
    raise DocsError(kind, f"Graph returned HTTP {status}")


def _error_code(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        return ""


def _check(resp: httpx.Response) -> None:
    status = resp.status_code
    _check_status(status, _error_code(resp) if status == 409 else "")


def _retry_wait(resp: httpx.Response) -> float:
    try:
        return min(max(float(resp.headers.get("Retry-After", "1")), 0.0), 30.0)
    except ValueError:
        return 1.0


def _require_if_match(if_match: str) -> None:
    if not isinstance(if_match, str) or not if_match.strip():
        raise DocsError("changed_since_read", "an etag from a previous read is required")


def _graph_url(url: Any) -> str:
    """A server-supplied link that will get the bearer token must point at Graph over https."""
    try:
        parts = urlsplit(str(url))
        host = parts.hostname
    except ValueError:
        raise _graph_error("Graph returned an invalid link") from None
    if parts.scheme != "https" or host != GRAPH_HOST:
        raise _graph_error("Graph returned a link to an unexpected host")
    return str(url)


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise _graph_error("Graph returned an unreadable response") from None
    if not isinstance(data, dict):
        raise _graph_error("Graph returned an unexpected response")
    return data


class _ManagedIdentityToken:
    """Fetches and caches a Graph token from the managed identity endpoint."""

    def __init__(self, client_id: str, http: httpx.AsyncClient) -> None:
        self._client_id = client_id
        self._http = http
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._token = ""
        self._expires = 0.0

    async def get(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._expires - 300:
                return self._token
            endpoint = os.environ.get("IDENTITY_ENDPOINT", "")
            header = os.environ.get("IDENTITY_HEADER", "")
            if not endpoint or not header:
                raise _graph_error("managed identity endpoint is not configured")
            params = {"resource": GRAPH_RESOURCE, "api-version": "2019-08-01"}
            if self._client_id:
                params["client_id"] = self._client_id
            try:
                resp = await self._http.get(endpoint, params=params, headers={"X-IDENTITY-HEADER": header})
            except httpx.HTTPError as e:
                raise _graph_error(f"token request failed ({type(e).__name__})") from None
            if resp.status_code != 200:
                raise _graph_error(f"token request failed with HTTP {resp.status_code}")
            try:
                data = resp.json()
                token = data["access_token"]
            except (ValueError, KeyError, TypeError):
                raise _graph_error("token response was unreadable") from None
            now = time.time()
            try:
                expires = float(data["expires_on"])
            except (KeyError, TypeError, ValueError):
                try:
                    expires = now + float(data["expires_in"])
                except (KeyError, TypeError, ValueError):
                    expires = now + 600
            self._token, self._expires = token, expires
            return token


class DriveClient:
    def __init__(
        self,
        drive_id: str,
        root: str,
        client_id: str,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._drive = drive_id
        self._root = unicodedata.normalize("NFC", root).strip("/")
        self._http = http or httpx.AsyncClient(timeout=60.0)
        self._token = _ManagedIdentityToken(client_id, self._http)
        self._sleep = sleep
        self._clock = clock

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- addressing -------------------------------------------------

    @staticmethod
    def _enc(full: str) -> str:
        return "/".join(quote(seg, safe="") for seg in full.split("/"))

    def _addr(self, rel: str, suffix: str = "") -> str:
        full = join_root(self._root, rel) if rel else self._root
        base = f"{GRAPH}/drives/{quote(self._drive, safe='')}"
        if not full:
            return f"{base}/root{suffix}"
        return f"{base}/root:/{self._enc(full)}:{suffix}"

    @staticmethod
    def _item(d: dict[str, Any], rel: str) -> Item:
        """`rel` is the caller-known path (never derived from parentReference)."""
        return Item(
            name=unicodedata.normalize("NFC", str(d.get("name", ""))),
            rel_path=unicodedata.normalize("NFC", rel),
            is_folder="folder" in d,
            size=int(d.get("size") or 0),
            modified=str(d.get("lastModifiedDateTime", "")),
            etag=str(d.get("eTag", "")),
            web_url=str(d.get("webUrl", "")),
        )

    # ---- transport --------------------------------------------------

    async def _send(
        self,
        method: str,
        url: str,
        *,
        auth: bool = True,
        retry: bool = False,
        headers: dict[str, str] | None = None,
        **kw: Any,
    ) -> httpx.Response:
        attempt = 0
        while True:
            hdrs = dict(headers or {})
            if auth:
                hdrs["Authorization"] = f"Bearer {await self._token.get()}"
            try:
                resp = await self._http.request(method, url, headers=hdrs, **kw)
            except httpx.HTTPError as e:
                raise _graph_error(f"request failed ({type(e).__name__})") from None
            if resp.status_code in (429, 503) and retry and attempt < MAX_RETRIES:
                attempt += 1
                await self._sleep(_retry_wait(resp))
                continue
            if resp.status_code == 401 and auth:
                self._token.invalidate()
            return resp

    async def _call(self, method: str, url: str, **kw: Any) -> httpx.Response:
        resp = await self._send(method, url, **kw)
        _check(resp)
        return resp

    # ---- reads ------------------------------------------------------

    async def get(self, rel: str) -> Item:
        resp = await self._call("GET", self._addr(rel), retry=True)
        return self._item(_json(resp), rel)

    async def list_children(self, rel: str, recursive: bool = False, limit: int = 500) -> list[Item]:
        out: list[Item] = []
        queue = [rel]
        pages = 0
        seen: set[str] = set()
        while queue and len(out) < limit:
            folder = queue.pop(0)
            url: str | None = self._addr(folder, "/children") + "?$top=200"
            while url and len(out) < limit:
                pages += 1
                if pages > MAX_PAGES or url in seen:
                    raise _graph_error("Graph paging did not terminate")
                seen.add(url)
                data = _json(await self._call("GET", url, retry=True))
                values = data.get("value", [])
                next_link = data.get("@odata.nextLink")
                if next_link and not values:
                    raise _graph_error("Graph paging did not terminate")
                for d in values:
                    name = unicodedata.normalize("NFC", str(d.get("name", "")))
                    it = self._item(d, f"{folder}/{name}" if folder else name)
                    out.append(it)
                    if recursive and it.is_folder:
                        queue.append(it.rel_path)
                    if len(out) >= limit:
                        break
                url = _graph_url(next_link) if next_link else None
        return out[:limit]

    async def _stream_get(self, url: str, *, auth: bool, max_bytes: int) -> tuple[int, httpx.Headers, bytes]:
        """GET with a running size cap: aborts as soon as more than max_bytes arrive."""
        attempt = 0
        while True:
            hdrs: dict[str, str] = {}
            if auth:
                hdrs["Authorization"] = f"Bearer {await self._token.get()}"
            try:
                async with self._http.stream("GET", url, headers=hdrs) as resp:
                    status = resp.status_code
                    if status in (429, 503) and attempt < MAX_RETRIES:
                        wait = _retry_wait(resp)
                    elif 200 <= status < 300:
                        length = resp.headers.get("Content-Length", "")
                        if length.isdigit() and int(length) > max_bytes:
                            raise DocsError("too_large", "file is larger than the allowed size")
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf += chunk
                            if len(buf) > max_bytes:
                                raise DocsError("too_large", "file is larger than the allowed size")
                        return status, resp.headers, bytes(buf)
                    else:
                        if status == 401 and auth:
                            self._token.invalidate()
                        return status, resp.headers, b""
            except httpx.HTTPError as e:
                raise _graph_error(f"request failed ({type(e).__name__})") from None
            attempt += 1
            await self._sleep(wait)

    async def _fetch_bytes(self, url: str, max_bytes: int) -> bytes:
        status, headers, body = await self._stream_get(url, auth=True, max_bytes=max_bytes)
        if status in (301, 302, 303, 307, 308):
            location = headers.get("Location", "")
            if not location.startswith("https://"):
                raise _graph_error("Graph redirect had no usable location")
            # Pre-authenticated download URL: no bearer token.
            status, headers, body = await self._stream_get(location, auth=False, max_bytes=max_bytes)
        _check_status(status)
        return body

    async def download(self, rel: str, max_bytes: int) -> tuple[bytes, Item]:
        meta = await self.get(rel)
        if meta.is_folder:
            raise DocsError("invalid_path", "path is a folder, not a file")
        if meta.size > max_bytes:
            raise DocsError("too_large", "file is larger than the allowed size")
        return await self._fetch_bytes(self._addr(rel, "/content"), max_bytes), meta

    async def download_pdf(self, rel: str, max_bytes: int) -> bytes:
        return await self._fetch_bytes(self._addr(rel, "/content") + "?format=pdf", max_bytes)

    # ---- writes -----------------------------------------------------

    async def create_file(self, rel: str, data: bytes) -> Item:
        if len(data) > SIMPLE_UPLOAD_MAX:
            return await self._upload_session(rel, data, "fail", {})
        url = self._addr(rel, "/content") + f"?{_CONFLICT}=fail"
        resp = await self._call(
            "PUT", url, content=data, headers={"Content-Type": "application/octet-stream"}
        )
        return self._item(_json(resp), rel)

    async def replace_file(self, rel: str, data: bytes, if_match: str) -> Item:
        _require_if_match(if_match)
        if len(data) > SIMPLE_UPLOAD_MAX:
            return await self._upload_session(rel, data, "replace", {"If-Match": if_match})
        resp = await self._call(
            "PUT",
            self._addr(rel, "/content"),
            content=data,
            headers={"Content-Type": "application/octet-stream", "If-Match": if_match},
        )
        return self._item(_json(resp), rel)

    async def _upload_session(self, rel: str, data: bytes, behavior: str, headers: dict[str, str]) -> Item:
        resp = await self._call(
            "POST",
            self._addr(rel, "/createUploadSession"),
            json={"item": {_CONFLICT: behavior}},
            headers=headers,
        )
        upload_url = _json(resp).get("uploadUrl")
        if not isinstance(upload_url, str) or not upload_url:
            raise _graph_error("Graph returned no upload session")
        total = len(data)
        pos = 0
        while pos < total:
            end = min(pos + CHUNK, total)
            part = await self._send(
                "PUT",
                upload_url,
                auth=False,
                content=data[pos:end],
                headers={"Content-Range": f"bytes {pos}-{end - 1}/{total}"},
            )
            _check(part)
            pos = end
            if pos == total:
                if part.status_code in (200, 201):
                    return self._item(_json(part), rel)
                raise _graph_error("upload did not complete")
        raise _graph_error("upload did not complete")

    async def create_folder(self, rel: str) -> Item:
        parent, _, name = rel.rpartition("/")
        resp = await self._call(
            "POST",
            self._addr(parent, "/children"),
            json={"name": name, "folder": {}, _CONFLICT: "fail"},
        )
        return self._item(_json(resp), rel)

    async def _parent_id(self, rel: str) -> str:
        parent = rel.rpartition("/")[0]
        resp = await self._call("GET", self._addr(parent) + "?$select=id", retry=True)
        pid = _json(resp).get("id")
        if not isinstance(pid, str) or not pid:
            raise _graph_error("Graph returned no folder id")
        return pid

    async def copy(self, src_rel: str, dst_rel: str) -> Item:
        pid = await self._parent_id(dst_rel)
        resp = await self._call(
            "POST",
            self._addr(src_rel, "/copy") + f"?{_CONFLICT}=fail",
            json={"parentReference": {"driveId": self._drive, "id": pid}, "name": dst_rel.rpartition("/")[2]},
        )
        monitor = resp.headers.get("Location")
        if not monitor:
            raise _graph_error("Graph returned no copy monitor")
        deadline = self._clock() + COPY_TIMEOUT
        delay = 0.5
        while True:
            # The monitor URL is absolute and pre-authenticated: no bearer token.
            # 429/503 mean "not done yet": the wait counts against the deadline.
            mresp = await self._send("GET", monitor, auth=False)
            if mresp.status_code == 303:
                break
            if mresp.status_code in (429, 503):
                delay = max(delay, _retry_wait(mresp))
            else:
                if not 200 <= mresp.status_code < 300:
                    raise _graph_error(f"copy monitor returned HTTP {mresp.status_code}")
                status = _json(mresp).get("status")
                if status == "completed":
                    break
                if status == "failed":
                    raise _graph_error("copy failed")
            if self._clock() + delay > deadline:
                raise _graph_error("copy did not finish in time")
            await self._sleep(delay)
            delay = min(delay * 2, 5.0)
        return await self.get(dst_rel)

    async def move(self, src_rel: str, dst_rel: str, if_match: str) -> Item:
        _require_if_match(if_match)
        # Parent is addressed by id (resolved first) rather than by path.
        pid = await self._parent_id(dst_rel)
        resp = await self._call(
            "PATCH",
            self._addr(src_rel) + f"?{_CONFLICT}=fail",
            json={"parentReference": {"id": pid}, "name": dst_rel.rpartition("/")[2]},
            headers={"If-Match": if_match},
        )
        return self._item(_json(resp), dst_rel)
