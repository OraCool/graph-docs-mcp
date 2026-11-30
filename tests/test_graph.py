import json
import logging
import time
from urllib.parse import quote

import httpx
import pytest

from graph_docs_mcp.errors import DocsError
from graph_docs_mcp.graph import DriveClient

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN = "tok-SECRET-123"


@pytest.fixture(autouse=True)
def mi_env(monkeypatch):
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://mi.local/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "hdr-secret")


def make(handler, root="", sleep=None, clock=None):
    calls = []

    def wrapper(request):
        calls.append(request)
        if request.url.host == "mi.local":
            return httpx.Response(
                200,
                json={
                    "access_token": TOKEN,
                    "expires_on": str(int(time.time()) + 3600),
                    "token_type": "Bearer",
                },
            )
        return handler(request)

    async def no_sleep(_):
        return None

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapper))
    kw = {"sleep": sleep or no_sleep}
    if clock:
        kw["clock"] = clock
    return DriveClient("d1", root, "client-1", http=http, **kw), calls


def graph_calls(calls):
    return [c for c in calls if c.url.host != "mi.local"]


def item(name="f.pdf", parent="/drive/root:", size=3, folder=False, etag='"e1"', **extra):
    d = {
        "id": "i1",
        "name": name,
        "size": size,
        "eTag": etag,
        "lastModifiedDateTime": "2026-11-20T10:00:00Z",
        "webUrl": "https://example.test/x",
        "parentReference": {"path": parent},
    }
    if folder:
        d["folder"] = {"childCount": 0}
    d.update(extra)
    return d


async def test_path_url_encodes_specials():
    rel = "Папка/Группа 1/20261120-02 Иванова — копия #2.pdf"
    parent = "/drive/root:/Папка/Группа 1"
    client, calls = make(lambda r: httpx.Response(200, json=item("20261120-02 Иванова — копия #2.pdf", parent)))
    got = await client.get(rel)
    req = graph_calls(calls)[0]
    raw = req.url.raw_path.decode()
    for seg in rel.split("/"):
        assert quote(seg, safe="") in raw
    assert "%D0%98%D0%B2%D0%B0%D0%BD%D0%BE%D0%B2%D0%B0" in raw
    assert "%E2%80%94" in raw
    assert "%20%232.pdf" in raw
    assert raw.startswith("/v1.0/drives/d1/root:/") and raw.endswith(":")
    assert got.rel_path == rel
    assert got.etag == '"e1"' and not got.is_folder


async def test_specials_amp_plus_percent():
    rel = "a&b+c%d.txt"
    client, calls = make(lambda r: httpx.Response(200, json=item("a&b+c%d.txt", "/drive/root:")))
    got = await client.get(rel)
    raw = graph_calls(calls)[0].url.raw_path.decode()
    assert "a%26b%2Bc%25d.txt" in raw
    assert got.rel_path == rel


async def test_root_prefix_stripped_and_nfc():
    decomposed = "й.txt".replace("й", "й")
    client, calls = make(
        lambda r: httpx.Response(200, json=item(decomposed, "/drives/d1/root:/Base/Docs/Sub")),
        root="Base/Docs",
    )
    got = await client.get("Sub/й.txt")
    raw = graph_calls(calls)[0].url.raw_path.decode()
    assert "/root:/Base/Docs/Sub/" in raw
    assert got.rel_path == "Sub/й.txt"


async def test_create_uses_conflict_fail():
    def h(r):
        return httpx.Response(201, json=item("n.docx", "/drive/root:/Dir"))

    client, calls = make(h)
    got = await client.create_file("Dir/n.docx", b"abc")
    req = graph_calls(calls)[0]
    assert req.method == "PUT"
    assert req.url.path.endswith(":/content")
    assert req.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert req.content == b"abc"
    assert "if-match" not in req.headers
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert got.rel_path == "Dir/n.docx"


async def test_409_maps_to_already_exists():
    body = {"error": {"code": "nameAlreadyExists", "message": "secret-name exists"}}
    client, _ = make(lambda r: httpx.Response(409, json=body))
    with pytest.raises(DocsError) as ei:
        await client.create_file("Dir/secret-name.docx", b"x")
    assert ei.value.kind == "already_exists"
    assert "secret-name" not in ei.value.message and "Dir" not in ei.value.message


async def test_replace_sends_if_match_and_412_maps():
    seen = {}

    def h(r):
        seen["if_match"] = r.headers.get("if-match")
        return httpx.Response(412, json={"error": {"code": "preconditionFailed"}})

    client, calls = make(h)
    with pytest.raises(DocsError) as ei:
        await client.replace_file("Dir/a.docx", b"x", '"etag-1"')
    assert ei.value.kind == "changed_since_read"
    assert seen["if_match"] == '"etag-1"'
    assert len(graph_calls(calls)) == 1  # writes are not retried


async def test_423_maps_to_locked():
    client, calls = make(lambda r: httpx.Response(423, json={"error": {"code": "resourceLocked"}}))
    with pytest.raises(DocsError) as ei:
        await client.replace_file("a.docx", b"x", '"e"')
    assert ei.value.kind == "locked"
    assert len(graph_calls(calls)) == 1


@pytest.mark.parametrize(
    "status,kind",
    [(404, "not_found"), (403, "forbidden"), (413, "too_large"), (500, "graph_error"), (400, "graph_error")],
)
async def test_status_mapping(status, kind):
    client, _ = make(lambda r: httpx.Response(status, json={}))
    with pytest.raises(DocsError) as ei:
        await client.get("a.txt")
    assert ei.value.kind == kind
    assert str(status) in ei.value.message


async def test_download_refuses_over_cap_without_fetching_content():
    client, calls = make(lambda r: httpx.Response(200, json=item(size=100)))
    with pytest.raises(DocsError) as ei:
        await client.download("a.pdf", max_bytes=50)
    assert ei.value.kind == "too_large"
    assert not any("/content" in c.url.path for c in graph_calls(calls))


async def test_download_follows_redirect_without_bearer():
    def h(r):
        if r.url.host == "dl.example.test":
            return httpx.Response(200, content=b"data")
        if r.url.path.endswith(":/content"):
            return httpx.Response(302, headers={"Location": "https://dl.example.test/x?sig=1"})
        return httpx.Response(200, json=item(size=4))

    client, calls = make(h)
    data, meta = await client.download("a.pdf", max_bytes=100)
    assert data == b"data" and meta.size == 4
    dl = [c for c in calls if c.url.host == "dl.example.test"][0]
    assert "authorization" not in dl.headers


async def test_download_pdf_uses_format_param():
    def h(r):
        return httpx.Response(200, content=b"%PDF-1")

    client, calls = make(h)
    assert await client.download_pdf("a.docx", max_bytes=100) == b"%PDF-1"
    req = graph_calls(calls)[0]
    assert req.url.path.endswith(":/content") and req.url.params["format"] == "pdf"
    with pytest.raises(DocsError) as ei:
        await client.download_pdf("a.docx", max_bytes=3)
    assert ei.value.kind == "too_large"


async def test_create_folder_posts_to_parent_children():
    seen = {}

    def h(r):
        seen["req"] = r
        return httpx.Response(201, json=item("New", "/drive/root:/Dir", folder=True, size=0))

    client, _ = make(h)
    got = await client.create_folder("Dir/New")
    r = seen["req"]
    assert r.method == "POST" and r.url.path.endswith("/root:/Dir:/children")
    assert json.loads(r.content) == {
        "name": "New",
        "folder": {},
        "@microsoft.graph.conflictBehavior": "fail",
    }
    assert got.is_folder and got.rel_path == "Dir/New"

    client2, calls2 = make(h)
    await client2.create_folder("Top")
    assert graph_calls(calls2)[0].url.path.endswith("/drives/d1/root/children")


async def test_copy_polls_monitor_until_completed():
    states = iter(["inProgress", "inProgress", "completed"])
    slept = []

    async def sleep(d):
        slept.append(d)

    def h(r):
        if r.url.host == "monitor.example.test":
            return httpx.Response(200, json={"status": next(states)})
        if r.method == "POST":
            return httpx.Response(202, headers={"Location": "https://monitor.example.test/m/1"})
        if r.url.path.endswith("/root:/Dst:") and "select" in str(r.url):
            return httpx.Response(200, json={"id": "P1"})
        if r.url.path.endswith("/root:/Dst/b.docx:"):
            return httpx.Response(200, json=item("b.docx", "/drive/root:/Dst"))
        return httpx.Response(500)

    client, calls = make(h, sleep=sleep)
    got = await client.copy("Src/a.docx", "Dst/b.docx")
    post = [c for c in graph_calls(calls) if c.method == "POST"][0]
    assert post.url.path.endswith("/root:/Src/a.docx:/copy")
    assert post.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert json.loads(post.content) == {"parentReference": {"driveId": "d1", "id": "P1"}, "name": "b.docx"}
    mon = [c for c in calls if c.url.host == "monitor.example.test"]
    assert len(mon) == 3 and all("authorization" not in c.headers for c in mon)
    assert len(slept) == 2 and sum(slept) <= 60
    assert got.rel_path == "Dst/b.docx"


async def test_copy_times_out_and_failed():
    t = [0.0]

    async def sleep(d):
        t[0] += d

    def h(r):
        if r.url.host == "monitor.example.test":
            return httpx.Response(200, json={"status": "inProgress"})
        if r.method == "POST":
            return httpx.Response(202, headers={"Location": "https://monitor.example.test/m/1"})
        return httpx.Response(200, json={"id": "P1"})

    client, _ = make(h, sleep=sleep, clock=lambda: t[0])
    with pytest.raises(DocsError) as ei:
        await client.copy("a.docx", "b.docx")
    assert ei.value.kind == "graph_error"
    assert t[0] <= 60

    def h2(r):
        if r.url.host == "monitor.example.test":
            return httpx.Response(200, json={"status": "failed"})
        return h(r)

    client2, _ = make(h2)
    with pytest.raises(DocsError) as ei2:
        await client2.copy("a.docx", "b.docx")
    assert ei2.value.kind == "graph_error"


async def test_move_patches_with_if_match():
    seen = {}

    def h(r):
        if r.method == "PATCH":
            seen["req"] = r
            return httpx.Response(200, json=item("n.docx", "/drive/root:/Dst"))
        return httpx.Response(200, json={"id": "P9"})

    client, _ = make(h)
    got = await client.move("Src/o.docx", "Dst/n.docx", '"e5"')
    r = seen["req"]
    assert r.url.path.endswith("/root:/Src/o.docx:")
    assert r.headers["if-match"] == '"e5"'
    assert r.url.params["@microsoft.graph.conflictBehavior"] == "fail"
    assert json.loads(r.content) == {"parentReference": {"id": "P9"}, "name": "n.docx"}
    assert got.rel_path == "Dst/n.docx"


async def test_list_follows_next_link():
    def h(r):
        if "skiptoken" in str(r.url):
            return httpx.Response(200, json={"value": [item("c.txt")]})
        return httpx.Response(
            200,
            json={
                "value": [item("a.txt"), item("b.txt")],
                "@odata.nextLink": f"{GRAPH}/drives/d1/items/xyz/children?$skiptoken=1",
            },
        )

    client, calls = make(h)
    items = await client.list_children("")
    assert [i.name for i in items] == ["a.txt", "b.txt", "c.txt"]
    first = graph_calls(calls)[0]
    assert first.url.path.endswith("/drives/d1/root/children")
    assert (await client.list_children("", limit=2)).__len__() == 2


async def test_list_recursive():
    def h(r):
        p = r.url.path
        if p.endswith("/root/children"):
            return httpx.Response(200, json={"value": [item("Sub", "/drive/root:", folder=True), item("a.txt")]})
        if p.endswith("/root:/Sub:/children"):
            return httpx.Response(200, json={"value": [item("z.txt", "/drive/root:/Sub")]})
        return httpx.Response(500)

    client, _ = make(h)
    items = await client.list_children("", recursive=True)
    assert sorted(i.rel_path for i in items) == ["Sub", "Sub/z.txt", "a.txt"]


async def test_get_retries_429_but_writes_do_not():
    n = {"get": 0}
    slept = []

    async def sleep(d):
        slept.append(d)

    def h(r):
        if r.method == "GET":
            n["get"] += 1
            if n["get"] < 3:
                return httpx.Response(429, headers={"Retry-After": "2"})
            return httpx.Response(200, json=item())
        return httpx.Response(503, headers={"Retry-After": "1"})

    client, calls = make(h, sleep=sleep)
    assert (await client.get("f.pdf")).name == "f.pdf"
    assert slept == [2, 2]
    with pytest.raises(DocsError) as ei:
        await client.create_file("g.pdf", b"x")
    assert ei.value.kind == "graph_error"
    assert len([c for c in graph_calls(calls) if c.method == "PUT"]) == 1


async def test_large_upload_uses_session_without_bearer_on_upload_url():
    size = 5 * 1024 * 1024 + 10
    data = b"x" * size
    chunk = 5 * 1024 * 1024

    def h(r):
        if r.url.host == "upload.example.test":
            if r.headers["content-range"].startswith("bytes 0-"):
                return httpx.Response(202, json={"nextExpectedRanges": [f"{chunk}-"]})
            return httpx.Response(201, json=item("big.bin", "/drive/root:/D", size=size))
        assert r.method == "POST" and r.url.path.endswith(":/createUploadSession")
        return httpx.Response(200, json={"uploadUrl": "https://upload.example.test/u/1"})

    client, calls = make(h)
    got = await client.create_file("D/big.bin", data)
    sess = graph_calls(calls)[0]
    assert json.loads(sess.content) == {"item": {"@microsoft.graph.conflictBehavior": "fail"}}
    ups = [c for c in calls if c.url.host == "upload.example.test"]
    assert [c.headers["content-range"] for c in ups] == [
        f"bytes 0-{chunk - 1}/{size}",
        f"bytes {chunk}-{size - 1}/{size}",
    ]
    assert all("authorization" not in c.headers for c in ups)
    assert got.rel_path == "D/big.bin"


async def test_large_replace_session_sends_if_match():
    seen = {}

    def h(r):
        if r.url.host == "upload.example.test":
            return httpx.Response(200, json=item("big.bin", "/drive/root:", size=5_000_000))
        seen["if_match"] = r.headers.get("if-match")
        seen["body"] = json.loads(r.content)
        return httpx.Response(200, json={"uploadUrl": "https://upload.example.test/u/2"})

    client, _ = make(h)
    await client.replace_file("big.bin", b"y" * 5_000_000, '"e2"')
    assert seen["if_match"] == '"e2"'
    assert seen["body"]["item"]["@microsoft.graph.conflictBehavior"] == "replace"


def test_no_delete_method():
    assert not any("delete" in n.lower() for n in dir(DriveClient))


async def test_token_cached_and_never_logged(caplog):
    caplog.set_level(logging.DEBUG)

    def h(r):
        return httpx.Response(404, json={})

    client, calls = make(h)
    for _ in range(2):
        with pytest.raises(DocsError) as ei:
            await client.get("a.txt")
        assert TOKEN not in ei.value.message
    mi = [c for c in calls if c.url.host == "mi.local"]
    assert len(mi) == 1
    assert mi[0].headers["x-identity-header"] == "hdr-secret"
    p = mi[0].url.params
    assert p["resource"] == "https://graph.microsoft.com"
    assert p["api-version"] == "2019-08-01" and p["client_id"] == "client-1"
    assert TOKEN not in caplog.text and "hdr-secret" not in caplog.text


async def test_mi_failure_is_graph_error_without_token():
    def wrapper(request):
        return httpx.Response(500, text=TOKEN)

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapper))
    client = DriveClient("d1", "", "c", http=http)
    with pytest.raises(DocsError) as ei:
        await client.get("a.txt")
    assert ei.value.kind == "graph_error" and TOKEN not in ei.value.message


# ---- fix round 1 ------------------------------------------------------


async def test_next_link_to_foreign_host_is_refused_and_token_not_sent():
    def h(r):
        if r.url.host != "graph.microsoft.com":
            raise AssertionError("foreign host must not be contacted")
        return httpx.Response(
            200, json={"value": [item("a.txt")], "@odata.nextLink": "https://evil.example.test/steal"}
        )

    client, calls = make(h)
    with pytest.raises(DocsError) as ei:
        await client.list_children("")
    assert ei.value.kind == "graph_error"
    assert not any(c.url.host == "evil.example.test" for c in calls)


@pytest.mark.parametrize(
    "link",
    [
        "http://graph.microsoft.com/v1.0/x",
        "https://graph.microsoft.com.evil.test/v1.0/x",
        "https://graph.microsoft.com@evil.test/v1.0/x",
    ],
)
async def test_next_link_scheme_and_host_exact(link):
    client, calls = make(lambda r: httpx.Response(200, json={"value": [item("a.txt")], "@odata.nextLink": link}))
    with pytest.raises(DocsError) as ei:
        await client.list_children("")
    assert ei.value.kind == "graph_error"
    assert len(graph_calls(calls)) == 1


async def test_next_link_repeat_and_empty_page_and_page_cap():
    same = f"{GRAPH}/drives/d1/root/children?$top=200"
    client, _ = make(lambda r: httpx.Response(200, json={"value": [item("a.txt")], "@odata.nextLink": same}))
    with pytest.raises(DocsError) as ei:
        await client.list_children("")
    assert ei.value.kind == "graph_error"

    client2, _ = make(
        lambda r: httpx.Response(200, json={"value": [], "@odata.nextLink": f"{GRAPH}/drives/d1/items/x/children?$skiptoken=1"})
    )
    with pytest.raises(DocsError):
        await client2.list_children("")

    n = {"i": 0}

    def endless(r):
        n["i"] += 1
        return httpx.Response(
            200, json={"value": [item(f"f{n['i']}.txt")], "@odata.nextLink": f"{GRAPH}/drives/d1/items/x/children?$skiptoken={n['i']}"}
        )

    client3, calls3 = make(endless)
    with pytest.raises(DocsError):
        await client3.list_children("", limit=100_000)
    assert len(graph_calls(calls3)) == 100


async def test_download_streams_and_aborts_over_cap():
    pulled = {"n": 0}

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(1000):
                pulled["n"] += 1
                yield b"x" * 1000

    def h(r):
        if r.url.path.endswith(":/content"):
            return httpx.Response(200, stream=Body())
        return httpx.Response(200, json=item(size=10))  # metadata lies about the size

    client, _ = make(h)
    with pytest.raises(DocsError) as ei:
        await client.download("a.bin", max_bytes=2500)
    assert ei.value.kind == "too_large"
    assert pulled["n"] < 10  # stopped early, did not read the whole body


async def test_download_pdf_content_length_and_running_cap():
    client, _ = make(lambda r: httpx.Response(200, content=b"x" * 50, headers={"Content-Length": "50"}))
    with pytest.raises(DocsError) as ei:
        await client.download_pdf("a.docx", max_bytes=10)
    assert ei.value.kind == "too_large"

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                yield b"x" * 100

    client2, _ = make(lambda r: httpx.Response(200, stream=Body()))
    with pytest.raises(DocsError) as ei2:
        await client2.download_pdf("a.docx", max_bytes=250)
    assert ei2.value.kind == "too_large"


@pytest.mark.parametrize("bad", ["", "   ", "\t\n"])
async def test_blank_if_match_rejected_before_any_request(bad):
    client, calls = make(lambda r: httpx.Response(200, json=item()))
    with pytest.raises(DocsError) as ei:
        await client.replace_file("a.docx", b"x", bad)
    assert ei.value.kind == "changed_since_read"
    with pytest.raises(DocsError) as ei2:
        await client.move("a.docx", "b.docx", bad)
    assert ei2.value.kind == "changed_since_read"
    assert calls == []


async def test_rel_path_is_callers_not_parent_reference():
    # parentReference.path points somewhere else entirely: it must be ignored.
    odd = item("x.txt", "/drive/root:/Completely/Other")
    client, _ = make(lambda r: httpx.Response(200, json=odd), root="Base")
    assert (await client.get("Sub/x.txt")).rel_path == "Sub/x.txt"
    assert (await client.create_file("Sub/x.txt", b"1")).rel_path == "Sub/x.txt"
    assert (await client.replace_file("Sub/x.txt", b"1", '"e"')).rel_path == "Sub/x.txt"
    assert (await client.create_folder("Sub/x.txt")).rel_path == "Sub/x.txt"


async def test_list_rel_built_from_folder_not_parent_reference():
    def h(r):
        if r.url.path.endswith("/root:/Base/Sub:/children"):
            return httpx.Response(
                200, json={"value": [item("c.txt", "/drive/root:/Wrong"), item("D", "/x", folder=True)]}
            )
        if r.url.path.endswith("/root:/Base/Sub/D:/children"):
            return httpx.Response(200, json={"value": [item("e.txt", "/y")]})
        return httpx.Response(500)

    client, _ = make(h, root="Base")
    items = await client.list_children("Sub", recursive=True)
    assert sorted(i.rel_path for i in items) == ["Sub/D", "Sub/D/e.txt", "Sub/c.txt"]


async def test_copy_monitor_429_counts_against_deadline():
    t = [0.0]
    polls = {"n": 0}

    async def sleep(d):
        t[0] += d

    def h(r):
        if r.url.host == "monitor.example.test":
            polls["n"] += 1
            return httpx.Response(429, headers={"Retry-After": "20"})
        if r.method == "POST":
            return httpx.Response(202, headers={"Location": "https://monitor.example.test/m/1"})
        return httpx.Response(200, json={"id": "P1"})

    client, _ = make(h, sleep=sleep, clock=lambda: t[0])
    with pytest.raises(DocsError) as ei:
        await client.copy("a.docx", "b.docx")
    assert ei.value.kind == "graph_error"
    assert t[0] <= 60 and polls["n"] <= 4


async def test_409_other_code_is_graph_error():
    client, _ = make(lambda r: httpx.Response(409, json={"error": {"code": "notAllowed"}}))
    with pytest.raises(DocsError) as ei:
        await client.create_file("a.txt", b"x")
    assert ei.value.kind == "graph_error"
    client2, _ = make(lambda r: httpx.Response(409, text="not json"))
    with pytest.raises(DocsError) as ei2:
        await client2.create_file("a.txt", b"x")
    assert ei2.value.kind == "graph_error"
