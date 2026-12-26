"""Offline coverage for URL ingestion and read-only web research."""

import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from itertools import count
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest
from test_pipeline import ExampleEmbedding
from test_synthesis import _index_history, _note_payload

from xclaw.collectors.registry import create_default_registry, run_collection
from xclaw.config import Settings, load_effective_sources
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.pipeline import ingest
from xclaw.pipeline.ingest import IngestError, fetch_url_content, ingest_url, validate_public_url
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever
from xclaw.storage.vault import MarkdownVault
from xclaw.tools import web
from xclaw.tools.registry import ToolError, ToolRegistry
from xclaw.tools.web import fetch_github_repo_updates, web_search

ATOM = """<feed xmlns="http://www.w3.org/2005/Atom">
<entry><id>https://arxiv.org/abs/2612.00001v2</id>
<title> Durable   agent execution </title><summary> An abstract. </summary>
<author><name> Ada Example </name></author><published>2026-12-01T01:00:00Z</published>
</entry></feed>"""


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        github_token="",
        tavily_api_key="",
        bocha_api_key="",
        embed_model="offline",
    )


def answer(ip, port):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    address = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)


def public_dns(host, port, *, type):
    assert type == socket.SOCK_STREAM
    return [answer("93.184.216.34", port)]


def client_for(handler, **kwargs):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest",
        "http://10.0.0.5/",
        "http://172.16.0.5/",
        "http://192.168.1.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://224.0.0.1/",
        "http://0.0.0.0/",
        "file:///etc/passwd",
        "https://name:password@example.test/",
        "https://bad_host.test/",
    ],
)
@pytest.mark.parametrize("proxied", [False, True])
async def test_rejects_unsafe_urls(url, proxied, settings, monkeypatch):
    if proxied:
        respond = AsyncMock(side_effect=AssertionError("unexpected fetch"))
        monkeypatch.setattr(ingest, "_public_fetch_client", lambda _: client_for(respond))
        settings.outbound_proxy_url = "http://proxy.example.test"
        with pytest.raises(IngestError):
            await fetch_url_content(url, settings=settings, resolver=public_dns)
        respond.assert_not_awaited()
        return
    with pytest.raises(IngestError):
        validate_public_url(url, resolver=public_dns)


def test_rejects_mixed_dns_answers():
    def mixed_dns(host, port, *, type):
        return [*public_dns(host, port, type=type), answer("10.0.0.5", port)]

    with pytest.raises(IngestError, match="public IP"):
        validate_public_url("https://example.test", resolver=mixed_dns)


async def test_redirect_rechecks_private_destination_even_with_auto_redirect_client(settings):
    requested = []

    def redirect(request):
        requested.append(request.url.host)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    async with client_for(redirect, follow_redirects=True) as client:
        with pytest.raises(IngestError, match="public IP"):
            await fetch_url_content(
                "https://example.test", settings=settings, client=client, resolver=public_dns
            )
    assert requested == ["example.test"]


@pytest.mark.parametrize("redirect_count", [3, 4])
async def test_redirect_limit(settings, redirect_count):
    requested = []

    def redirect(request):
        requested.append(request.url.path)
        number = len(requested)
        if number <= redirect_count:
            return httpx.Response(302, headers={"Location": f"/step-{number}"})
        return httpx.Response(200, text="Done")

    async with client_for(redirect) as client:
        kwargs = dict(settings=settings, client=client, resolver=public_dns)
        if redirect_count == 3:
            page = await fetch_url_content("https://example.test", **kwargs)
            assert page.url == "https://example.test/step-3"
        else:
            with pytest.raises(IngestError, match="maximum 3"):
                await fetch_url_content("https://example.test", **kwargs)
    assert requested == ["/", "/step-1", "/step-2", "/step-3"]


async def test_owned_client_pins_public_address_and_preserves_tls_hostname(settings, monkeypatch):
    original_client = httpx.AsyncClient

    def respond(request):
        assert request.url.host == "93.184.216.34"
        assert request.url.port == 8443
        assert request.headers["host"] == "example.test:8443"
        assert request.extensions["sni_hostname"] == "example.test"
        return httpx.Response(200, text="Pinned")

    def mock_client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return original_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(ingest.httpx, "AsyncClient", mock_client)
    page = await fetch_url_content(
        "https://example.test:8443/page", settings=settings, resolver=public_dns
    )
    assert page.url == "https://example.test:8443/page"


@pytest.mark.parametrize("host", [
    "localhost", "napcat", "dashboard", "example.local", "example.internal",
    "example.localhost", "example.arpa", "example.home.arpa", "example.INTERNAL.",
    "127.1", "0177.1", "0x7f.0.0.1",
])
async def test_proxy_rejects_internal_hosts_on_cross_origin_redirect(settings, monkeypatch, host):
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"Location": f"https://{host}/"})

    def reject_dns(*args, **kwargs):
        pytest.fail("proxy mode resolved a target locally")

    monkeypatch.setattr(ingest, "_public_fetch_client", lambda _: client_for(respond))
    settings.outbound_proxy_url = "http://proxy.example.test"
    with pytest.raises(IngestError, match=r"public (hostname|IP addresses)"):
        await fetch_url_content("https://example.test", settings=settings, resolver=reject_dns)
    assert requested == ["https://example.test"]


@pytest.mark.parametrize("proxy_url", ["proxy.example.test", "ftp://proxy.example.test", "http://"])
async def test_invalid_proxy_url(settings, proxy_url):
    settings.outbound_proxy_url = proxy_url
    with pytest.raises(IngestError, match="^Invalid outbound proxy URL$"):
        await fetch_url_content("https://example.test", settings=settings)


async def test_web_ingest_sends_request_to_local_http_proxy(settings):
    requested = []

    async def proxy(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            requested.append(headers.splitlines()[0])
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 7\r\n\r\nProxied"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(proxy, "localhost", 0, family=socket.AF_INET)
    async with server:
        settings.outbound_proxy_url = f"http://localhost:{server.sockets[0].getsockname()[1]}"
        page = await fetch_url_content("http://example.test/article", settings=settings)
    assert page.content == "Proxied"
    assert requested == [b"GET http://example.test/article HTTP/1.1"]


async def test_proxied_https_preserves_host_and_rejects_https_downgrade(monkeypatch):
    client = httpx.AsyncClient
    requested = []

    def respond(request):
        requested.append(str(request.url))
        assert request.headers["Host"] == "example.test"
        assert "sni_hostname" not in request.extensions
        if request.url.path == "/downgrade":
            return httpx.Response(302, headers={"Location": "http://other.example.test/"})
        return httpx.Response(200, content=b"bytes")

    def proxy_client(*, proxy, **kwargs):
        assert proxy == "http://proxy.example.test"
        assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
        return client(transport=httpx.MockTransport(respond), **kwargs)

    def reject_dns(*args, **kwargs):
        pytest.fail("proxy mode resolved a target locally")

    monkeypatch.setattr(ingest.httpx, "AsyncClient", proxy_client)
    monkeypatch.setattr(ingest.socket, "getaddrinfo", reject_dns)
    options = dict(timeout_seconds=1, max_bytes=100, proxy_url="http://proxy.example.test")
    assert await ingest.fetch_public_https_bytes("https://example.test/ok", **options) == b"bytes"
    with pytest.raises(IngestError, match="URL must use HTTPS"):
        await ingest.fetch_public_https_bytes("https://example.test/downgrade", **options)
    assert requested == ["https://example.test/ok", "https://example.test/downgrade"]


@pytest.mark.parametrize("private_redirect", [False, True])
@pytest.mark.parametrize("proxied", [False, True])
async def test_custom_rss_collection_checks_each_target(
    settings, monkeypatch, private_redirect, proxied,
):
    db = Database(settings.db_path)
    db.init_schema()
    path = settings.data_dir / "sources.yaml"
    path.write_text("sources: []\n", encoding="utf-8")
    db.upsert_custom_source(SourceConfig(
        id="custom", name="Custom feed", type="rss", params={"url": "https://example.test/feed"},
    ))
    requests = []
    original_client = httpx.AsyncClient
    settings.outbound_proxy_url = "http://proxy.example.test" if proxied else ""

    def respond(request):
        requests.append(request)
        if private_redirect:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/feed"})
        feed = ATOM.replace("</entry>", '<link href="https://example.test/paper"/></entry>')
        return httpx.Response(200, text=feed)

    def mock_client(*, proxy=None, **kwargs):
        if "trust_env" in kwargs:
            assert (proxy or "") == settings.outbound_proxy_url
        return original_client(transport=httpx.MockTransport(respond), **kwargs)

    def resolve(host, port, *, type):
        assert not proxied
        return public_dns(host, port, type=type)

    monkeypatch.setattr(ingest.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(ingest.httpx, "AsyncClient", mock_client)
    [stats] = await run_collection(
        load_effective_sources(path, db), db, MarkdownVault(settings.vault_dir),
        create_default_registry(settings), write_vault=False,
    )
    [request] = requests
    assert request.url.host == ("example.test" if proxied else "93.184.216.34")
    assert request.headers["host"] == "example.test"
    if private_redirect:
        assert "public IP" in stats.error
        assert not db.list_raw_items()
    else:
        assert stats.inserted == 1 and stats.error is None
        assert db.list_raw_items()[0]["source_id"] == "custom"


@pytest.mark.parametrize("path", ["abs/2612.00001v2", "pdf/2612.00001v2.pdf"])
async def test_arxiv_metadata(settings, path):
    def respond(request):
        assert request.url.host == "export.arxiv.org"
        assert request.url.params["id_list"] == "2612.00001v2"
        return httpx.Response(200, text=ATOM)

    async with client_for(respond) as client:
        page = await fetch_url_content(
            f"https://arxiv.org/{path}", settings=settings, client=client, resolver=public_dns
        )
    assert page.source_type == SourceType.ARXIV
    assert page.title == "Durable agent execution"
    assert page.summary == page.content == "An abstract."
    assert page.authors == ["Ada Example"]
    assert page.published_at == datetime(2026, 12, 1, 1, tzinfo=UTC)


async def test_github_release(settings):
    settings.github_token = "token"

    def respond(request):
        assert request.url.host == "api.github.com"
        assert request.url.raw_path == b"/repos/example/project/releases/tags/start%2Fv1"
        assert request.headers["authorization"] == "Bearer token"
        return httpx.Response(
            200,
            json={
                "name": "First release",
                "body": "Supports recovery.",
                "author": {"login": "maintainer"},
                "published_at": "2026-12-02T00:00:00Z",
            },
        )

    url = "https://github.com/example/project/releases/tag/start%2Fv1"
    async with client_for(respond) as client:
        page = await fetch_url_content(url, settings=settings, client=client, resolver=public_dns)
    assert page.url == url
    assert page.source_type == SourceType.GITHUB_RELEASES
    assert page.title == "First release"
    assert page.content == "Supports recovery."
    assert page.authors == ["maintainer"]
    assert page.published_at == datetime(2026, 12, 2, tzinfo=UTC)


@pytest.mark.parametrize("readme_exists", [True, False])
async def test_github_repo_readme_and_description_fallback(settings, readme_exists):
    def respond(request):
        assert request.url.host == "api.github.com"
        if request.url.path == "/repos/example/project/readme":
            assert request.headers["accept"] == "application/vnd.github.raw+json"
            return (
                httpx.Response(200, text="# Raw README") if readme_exists else httpx.Response(404)
            )
        assert request.url.path == "/repos/example/project"
        return httpx.Response(200, json={"full_name": "example/project", "description": "Overview"})

    async with client_for(respond) as client:
        page = await fetch_url_content(
            "https://github.com/example/project/",
            settings=settings,
            client=client,
            resolver=public_dns,
        )
    assert page.title == "example/project"
    assert page.summary == "Overview"
    assert page.content == ("# Raw README" if readme_exists else "Overview")


async def test_github_token_dropped_on_cross_origin_redirect(settings):
    settings.github_token = "token"

    def respond(request):
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer token"
            return httpx.Response(302, headers={"Location": "https://example.test/release"})
        assert request.url.host == "example.test"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"name": "Release"})

    async with client_for(respond) as client:
        await fetch_url_content(
            "https://github.com/example/project/releases/tag/v1",
            settings=settings,
            client=client,
            resolver=public_dns,
        )


async def test_extracts_clean_html_and_caps_text(settings):
    html = """
    <title> A &amp; B </title><meta name="Description" content="An &amp; example">
    <script>secret-script</script><style>secret-style</style>
    <noscript><p>secret-noscript</p></noscript>
    <svg><text>secret-svg</text></svg>
    <p>Hello <b>world</b>!</p><p>Next&nbsp; para.</p>
    """ + (" z" * 10_000)
    async with client_for(
        lambda _: httpx.Response(
            200, text=html, headers={"content-type": "text/html; charset=utf-8"}
        )
    ) as client:
        page = await fetch_url_content(
            "https://example.test/guide", settings=settings, client=client, resolver=public_dns
        )
    assert page.title == "A & B"
    assert page.summary == "An & example"
    assert page.content.startswith("Hello world! Next para.")
    assert "secret-" not in page.content
    assert len(page.content) == 12_000


@pytest.mark.parametrize("media_type", ["application/octet-stream", "image/png", "video/mp4"])
async def test_rejects_binary_content(settings, media_type):
    async with client_for(
        lambda _: httpx.Response(200, content=b"binary", headers={"content-type": media_type})
    ) as client:
        with pytest.raises(IngestError, match="HTML or text"):
            await fetch_url_content(
                "https://example.test/file", settings=settings, client=client, resolver=public_dns
            )


class OversizeStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"a" * (2 * 1024 * 1024)
        yield b"b"
        pytest.fail("Stream should close as soon as the size limit is exceeded")


@pytest.mark.parametrize("declared", [True, False])
async def test_enforces_2_mib_cap(settings, declared):
    headers = {"content-type": "text/plain"}
    if declared:
        headers["content-length"] = str(2 * 1024 * 1024 + 1)

    async with client_for(
        lambda _: httpx.Response(200, headers=headers, stream=OversizeStream())
    ) as client:
        with pytest.raises(IngestError, match="2 MiB"):
            await fetch_url_content(
                "https://example.test/large", settings=settings, client=client, resolver=public_dns
            )


async def test_fetch_timeout(settings):
    settings.http_timeout_seconds = 0.01

    async def respond(request):
        await asyncio.sleep(1)
        pytest.fail("Expected fetch to time out")

    async with client_for(respond) as client:
        with pytest.raises(IngestError, match="timed out"):
            await fetch_url_content(
                "https://example.test/slow", settings=settings, client=client, resolver=public_dns
            )


class SynthesisRouter:
    def __init__(self):
        self.requests = []

    async def complete_structured(self, messages, schema, **options):
        assert options["tier"] == "strong"
        self.requests.append(json.loads(messages[-1]["content"]))
        return schema.model_validate(_note_payload(["doc-A"]))


async def test_ingest_publishes_indexes_and_deduplicates(settings):
    db = Database(settings.db_path)
    db.init_schema()
    _index_history(db, settings.vault_dir)
    router = SynthesisRouter()
    provider = ExampleEmbedding()
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(
            200,
            text="<title>Durable agent execution checkpoints</title><p>Cursor replay.</p>",
            headers={"content-type": "text/html"},
        )

    async with client_for(respond) as client:
        kwargs = dict(
            db=db,
            settings=settings,
            router=router,
            embed_provider=provider,
            client=client,
            resolver=public_dns,
        )
        first, second = await asyncio.gather(
            ingest_url("https://example.test/guide/?utm_source=email#top", **kwargs),
            ingest_url("https://example.test/guide", **kwargs),
        )
    assert len(requested) == len(router.requests) == 1
    assert not first.already_exists and first.indexed_vectors > 0
    assert second.already_exists and second.indexed_vectors == 0
    assert second.doc == first.doc == db.get_document_record(first.doc.doc_id)
    assert first.doc.source_url == "https://example.test/guide"
    assert router.requests[0]["representative"]["content"] == "Cursor replay."
    assert router.requests[0]["historical_notes"][0]["doc_id"] == "doc-A"
    assert "[[doc-A]]" in (settings.vault_dir / first.doc.vault_path).read_text(encoding="utf-8")
    with db.connect() as conn:
        source = conn.execute("SELECT enabled FROM sources WHERE id = 'manual-ingest'").fetchone()
    assert source["enabled"] == 0
    assert db.list_raw_items()[0]["status"] == "synthesized"
    hits = await HybridRetriever(db, settings).search(
        "durable", mode="vector", provider=provider, distinct_documents=True
    )
    assert first.doc.doc_id in {hit.doc_id for hit in hits}


async def test_ingest_reuses_note_linked_by_raw_hash(settings):
    db = Database(settings.db_path)
    db.init_schema()
    db.upsert_source(SourceConfig(id="rss", name="RSS", type="rss"))
    item = RawItem(
        source_id="rss",
        source_type="rss",
        external_id="one",
        url="https://example.test/guide?utm_source=news",
        title="Guide",
    )
    raw_id, _ = db.insert_raw_item(item)
    _index_history(db, settings.vault_dir)
    doc = db.get_document_record("doc-A").model_copy(
        update={"doc_id": "linked-note", "raw_item_id": raw_id, "vault_path": "notes/linked.md"}
    )
    db.upsert_document_with_chunks(doc, ["Existing note"])
    router = SynthesisRouter()

    def unexpected(request):
        pytest.fail("Existing notes must skip fetching")

    async with client_for(unexpected) as client:
        result = await ingest_url(
            "https://example.test/guide", db=db, settings=settings, router=router, client=client,
            resolver=public_dns,
        )
    assert result.already_exists and result.doc == doc
    assert router.requests == []


async def test_ingest_refreshes_an_existing_unsynthesized_item(settings):
    db = Database(settings.db_path)
    db.init_schema()
    db.upsert_source(SourceConfig(id="rss", name="RSS", type="rss"))
    url = "https://example.test/replay"
    raw_id, _ = db.insert_raw_item(
        RawItem(
            source_id="rss", source_type="rss", external_id="replay", url=url,
            title="Feed title", summary="Feed excerpt", authors=["Feed author"],
        )
    )
    router = SynthesisRouter()
    async with client_for(lambda _: httpx.Response(200, text="Full article")) as client:
        result = await ingest_url(
            url, db=db, settings=settings, router=router, client=client, resolver=public_dns
        )
    representative = router.requests[0]["representative"]
    assert representative["content"] == "Full article"
    assert representative["authors"] == ["Feed author"]
    assert result.doc.raw_item_id == raw_id
    [raw] = db.list_raw_items()
    assert raw["source_id"] == "rss"
    assert raw["status"] == "synthesized"


async def test_ingest_retry_repairs_vault_and_indexes_without_synthesizing_again(settings):
    class FlakyVault(MarkdownVault):
        failed = False

        def write_note(self, doc):
            if not self.failed:
                self.failed = True
                raise OSError("Vault write failed")
            return super().write_note(doc)

    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    vault = FlakyVault(settings.vault_dir)
    async with client_for(lambda _: httpx.Response(200, text="Cursor replay.")) as client:
        kwargs = dict(
            db=db,
            settings=settings,
            router=router,
            vault=vault,
            client=client,
            resolver=public_dns,
            embed_provider=ExampleEmbedding(),
        )
        with pytest.raises(OSError, match="Vault write failed"):
            await ingest_url("https://example.test/replay", **kwargs)
        result = await ingest_url("https://example.test/replay", **kwargs)
    assert result.already_exists and result.indexed_vectors
    assert len(router.requests) == 1
    assert (settings.vault_dir / result.doc.vault_path).is_file()
    assert db.list_raw_items()[0]["status"] == "synthesized"


def test_tavily_api_keys(monkeypatch):
    monkeypatch.setenv(
        "XCLAW_TAVILY_API_KEY",
        " test-key-b, ,your_api_key_here,test-key-a, test-key-b, your_embedding_api_key_here,",
    )
    settings = Settings(_env_file=None)
    assert settings.tavily_api_keys == ("test-key-b", "test-key-a")
    assert "tavily_api_key" not in repr(settings)


@pytest.mark.parametrize("time_range", [None, "day", "week", "month", "year"])
async def test_tavily_takes_priority(settings, time_range):
    settings.tavily_api_key = "tavily"
    settings.bocha_api_key = "bocha"

    def respond(request):
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer tavily"
        payload = {"query": "test query", "max_results": 1}
        if time_range is not None:
            payload["time_range"] = time_range
        assert json.loads(request.content) == payload
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Test",
                        "url": "https://example.test/one",
                        "content": "Example result",
                    },
                    {"title": "Other", "url": "https://example.test/two", "content": "Second"},
                ]
            },
        )

    async with client_for(respond) as client:
        result = await web_search(
            "test query", settings=settings, client=client, max_results=1, time_range=time_range
        )
    assert result.provider == "tavily"
    assert [hit.snippet for hit in result.hits] == ["Example result"]


async def test_tavily_keys_rotate(settings, monkeypatch):
    settings.tavily_api_key = "test-key-a,test-key-b,test-key-c"
    monkeypatch.setattr(web, "_TAVILY_ROTATION", count())
    attempted = []

    def respond(request):
        assert request.url.host == "api.tavily.com"
        attempted.append(request.headers["authorization"])
        return httpx.Response(
            200, json={"results": [{"title": "Test", "url": "https://example.test/"}]}
        )

    async with client_for(respond) as client:
        for _ in range(4):
            result = await web_search("agents", settings=settings, client=client)
            assert result.provider == "tavily"

    assert attempted == [
        "Bearer test-key-a",
        "Bearer test-key-b",
        "Bearer test-key-c",
        "Bearer test-key-a",
    ]


@pytest.mark.parametrize("failure", [429, 432, "invalid-json", "network", "timeout"])
async def test_tavily_key_failover(settings, monkeypatch, failure):
    settings.tavily_api_key = "test-key-a,test-key-b"
    settings.web_search_timeout_seconds = 0.05
    monkeypatch.setattr(web, "_TAVILY_ROTATION", count())
    attempted = []

    async def respond(request):
        assert request.url.host == "api.tavily.com"
        authorization = request.headers["authorization"]
        attempted.append(authorization)
        if authorization == "Bearer test-key-a":
            if failure == "timeout":
                await asyncio.sleep(1)
                pytest.fail("The request should time out before returning")
            if failure == "network":
                raise httpx.ConnectError("offline", request=request)
            if failure == "invalid-json":
                return httpx.Response(200, text="invalid JSON")
            return httpx.Response(failure)
        return httpx.Response(
            200, json={"results": [{"title": "Test", "url": "https://example.test/"}]}
        )

    async with client_for(respond) as client:
        result = await web_search("agents", settings=settings, client=client)

    assert result.provider == "tavily"
    assert [hit.url for hit in result.hits] == ["https://example.test/"]
    assert attempted == ["Bearer test-key-a", "Bearer test-key-b"]


@pytest.mark.parametrize(
    ("tavily_fails", "time_range", "freshness"),
    [
        (False, None, None),
        (True, "day", "oneDay"),
        (False, "week", "oneWeek"),
        (False, "month", "oneMonth"),
        (False, "year", "oneYear"),
    ],
)
async def test_bocha_search(settings, monkeypatch, tavily_fails, time_range, freshness):
    settings.tavily_api_key = "test-key-a,test-key-b" if tavily_fails else "your_api_key_here, ,"
    settings.bocha_api_key = "bocha"
    monkeypatch.setattr(web, "_TAVILY_ROTATION", count())
    requested = []

    def respond(request):
        requested.append(request.headers["authorization"])
        if request.url.host == "api.tavily.com":
            assert json.loads(request.content)["time_range"] == time_range
            return httpx.Response(429)
        assert str(request.url) == "https://api.bochaai.com/v1/web-search"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer bocha"
        payload = {"query": "技术", "summary": True, "count": 5}
        if freshness is not None:
            payload["freshness"] = freshness
        assert json.loads(request.content) == payload
        return httpx.Response(
            200,
            json={
                "data": {
                    "webPages": {
                        "value": [
                            {
                                "name": "技术资料",
                                "url": "https://example.test/",
                                "summary": "网页摘要",
                            },
                        ]
                    }
                }
            },
        )

    async with client_for(respond) as client:
        result = await web_search("技术", settings=settings, client=client, time_range=time_range)
    assert result.provider == "bocha"
    assert result.hits[0].snippet == "网页摘要"
    tavily_attempts = ["Bearer test-key-a", "Bearer test-key-b"] if tavily_fails else []
    assert requested == [*tavily_attempts, "Bearer bocha"]


async def test_all_tavily_keys_fail_and_search_uses_zero_key_providers(settings, monkeypatch):
    settings.tavily_api_key = "test-key-a,test-key-b"
    monkeypatch.setattr(web, "_TAVILY_ROTATION", count())
    tavily_attempts = []
    public_providers = set()

    def respond(request):
        if request.url.host == "api.tavily.com":
            tavily_attempts.append(request.headers["authorization"])
            return httpx.Response(432)
        assert tavily_attempts == ["Bearer test-key-a", "Bearer test-key-b"]
        public_providers.add(request.url.host)
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=ATOM)
        return httpx.Response(503)

    async with client_for(respond) as client:
        result = await web_search("agents", settings=settings, client=client)

    assert result.provider == "zero-key"
    assert [hit.source for hit in result.hits] == ["arXiv"]
    assert public_providers == {"export.arxiv.org", "api.github.com", "hn.algolia.com"}


@pytest.mark.parametrize("failure", [None, "http", "timeout"])
async def test_zero_key_providers_run_concurrently_with_fault_isolation(settings, failure):
    providers_started = set()
    all_started = asyncio.Event()

    async def respond(request):
        host = request.url.host
        providers_started.add(host)
        if len(providers_started) == 3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1)
        if host == "export.arxiv.org":
            assert request.url.params["search_query"] == "all:agents"
            return httpx.Response(200, text=ATOM)
        if host == "api.github.com":
            assert dict(request.url.params) == {"q": "agents", "per_page": "5"}
            if failure == "http":
                return httpx.Response(503)
            if failure == "timeout":
                raise httpx.ReadTimeout("offline timeout", request=request)
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "agent/repo",
                            "html_url": "https://github.com/agent/repo",
                            "stargazers_count": 1234,
                            "pushed_at": "2026-12-02T15:42:01Z",
                            "description": "Agent tools",
                        },
                    ]
                },
            )
        assert host == "hn.algolia.com" and request.url.params["query"] == "agents"
        assert "numericFilters" not in request.url.params
        return httpx.Response(
            200,
            json={
                "hits": [
                    {"title": "Discussion", "objectID": "123", "story_text": "HN agent discussion"},
                    {"title": "Unsafe scheme", "url": "javascript:alert(1)"},
                ]
            },
        )

    async with client_for(respond) as client:
        result = await web_search("agents", settings=settings, client=client)
    assert result.provider == "zero-key"
    assert "XCLAW_TAVILY_API_KEY" in result.note and "XCLAW_BOCHA_API_KEY" in result.note
    assert [hit.source for hit in result.hits] == (
        ["arXiv", "Hacker News"] if failure else ["arXiv", "GitHub", "Hacker News"]
    )
    if failure is None:
        assert result.hits[1].snippet == "★1234 · 更新:2026-12-02 · Agent tools"
    assert result.hits[-1].url == "https://news.ycombinator.com/item?id=123"


@pytest.mark.parametrize(
    ("time_range", "days"), [("day", 1), ("week", 7), ("month", 30), ("year", 365)]
)
async def test_zero_key_search_uses_utc_cutoff(settings, monkeypatch, time_range, days):
    now = datetime(2026, 12, 3, 0, 30, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return now

    monkeypatch.setattr(web, "datetime", FrozenDateTime)
    requests = {}

    def respond(request):
        requests[request.url.host] = dict(request.url.params)
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=ATOM)
        return httpx.Response(200, json={})

    async with client_for(respond) as client:
        result = await web_search("agents", settings=settings, client=client, time_range=time_range)
    cutoff = now - timedelta(days=days)
    assert requests == {
        "api.github.com": {"q": f"agents pushed:>{cutoff.date()}", "per_page": "5"},
        "hn.algolia.com": {
            "query": "agents",
            "hitsPerPage": "5",
            "tags": "story",
            "numericFilters": f"created_at_i>{int(cutoff.timestamp())}",
        },
        "export.arxiv.org": {"search_query": "all:agents", "max_results": "5"},
    }
    assert result.provider == "zero-key"
    assert "时间筛选仅适用于 GitHub 和 Hacker News" in result.note


@pytest.mark.parametrize("pool", ["direct", "ldy"])
async def test_web_search_uses_selected_proxy_pool(settings, monkeypatch, pool):
    from xclaw.network_policy import NETWORK_POLICY_KEY

    db = Database(settings.db_path)
    db.init_schema()
    db.set_app_setting(NETWORK_POLICY_KEY, pool)
    settings.proxy_pool_ldy_url = "http://ldy.example.test:18082"
    monkeypatch.setenv("HTTP_PROXY", "http://invalid-environment-proxy.example.test")
    captured = {}
    original_client = web.httpx.AsyncClient

    def client(**kwargs):
        captured.update(kwargs)
        return original_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200)), **kwargs,
        )

    async def search(*args):
        return web.WebSearchResponse("zero-key", [])

    monkeypatch.setattr(web.httpx, "AsyncClient", client)
    monkeypatch.setattr(web, "_search", search)
    result = await web.web_search("agents", settings=settings, db=db)
    assert result.provider == "zero-key"
    assert captured["proxy"] == (settings.proxy_pool_ldy_url if pool == "ldy" else None)
    assert captured["trust_env"] is False


async def test_web_search_tool_bounds_results_and_truncates_snippets(settings, monkeypatch):
    snippet = "★1234 · 更新:2026-12-02 · " + "仓库描述" * 100
    hit = web.WebSearchHit("Repo", "https://github.com/agent/repo", snippet, "GitHub")
    searches = []

    async def search(query, *, settings, max_results, time_range, db=None):
        searches.append((max_results, time_range))
        return web.WebSearchResponse("zero-key", [hit])

    monkeypatch.setattr(web, "web_search", search)
    registry = ToolRegistry()
    web.register_web_tools(
        registry, db=Database(settings.data_dir / "test.db"), settings=settings, router=None
    )

    for args in ({}, {"max_results": 1}, {"max_results": 8, "time_range": "month"}):
        result = await registry.call("web_search", {"query": "agents", **args})
        assert result["ok"] is True
        assert result["result"]["results"][0]["snippet"] == snippet[:260]
    for field, value in (("max_results", 0), ("max_results", 9), ("time_range", "today")):
        result = await registry.call("web_search", {"query": "agents", field: value})
        assert result["ok"] is False
        assert field in result["error"]
    assert searches == [(5, None), (1, None), (8, "month")]


@pytest.mark.parametrize("is_paper", [False, True])
async def test_read_url_extracts_without_archiving(settings, monkeypatch, is_paper):
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    vault = MarkdownVault(settings.vault_dir)
    with db.connect() as conn:
        before = list(conn.iterdump())
    registry = ToolRegistry()
    web.register_web_tools(registry, db=db, settings=settings, router=router, vault=vault)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(ingest.socket, "getaddrinfo", public_dns)
    summary = "Summary " * 100
    content = "Readable text. " * 400
    url = "https://arxiv.org/abs/2612.00001v2" if is_paper else "https://example.test/page"

    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "93.184.216.34"
        if is_paper:
            assert request.headers["host"] == "export.arxiv.org"
            return httpx.Response(200, text=ATOM)
        assert request.headers["host"] == "example.test"
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=(
                f'<title> Guide </title><meta name="description" content="{summary}">'
                f"<p>{content}</p><script>hidden</script>"
            ),
        )

    def offline_client(**kwargs):
        return original_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(ingest.httpx, "AsyncClient", offline_client)
    result = await registry.call("read_url", {"url": url})
    assert result["ok"] is True
    if is_paper:
        assert result["result"] == {
            "url": url,
            "title": "Durable agent execution",
            "summary": "An abstract.",
            "content": "An abstract.",
            "authors": ["Ada Example"],
            "published_at": "2026-12-01T01:00:00+00:00",
        }
    else:
        assert result["result"] == {
            "url": url,
            "title": "Guide",
            "summary": summary[:600],
            "content": content[:4000],
            "authors": [],
            "published_at": None,
        }
    with db.connect() as conn:
        assert list(conn.iterdump()) == before
    assert not list(settings.vault_dir.rglob("*.md"))
    assert not router.requests


async def test_read_url_blocks_private_urls(settings, monkeypatch):
    def reject_network(*args, **kwargs):
        pytest.fail("Private URLs must be rejected before DNS lookup or HTTP requests")

    monkeypatch.setattr(ingest.socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(httpx.AsyncClient, "stream", reject_network)
    db = Database(settings.db_path)
    registry = ToolRegistry()
    web.register_web_tools(registry, db=db, settings=settings, router=None)
    result = await registry.call("read_url", {"url": "http://127.0.0.1/"})
    assert result == {"ok": False, "error": "URL must resolve only to public IP addresses"}
    assert not settings.db_path.exists()


REPO_METADATA = {
    "full_name": "example/agent.tools",
    "html_url": "https://github.com/example/agent.tools",
    "stargazers_count": 42,
    "pushed_at": "2026-12-02T22:00:00Z",
    "description": "Agent tools " * 30,
}


@pytest.mark.parametrize("use_registry", [False, True])
async def test_github_repo_updates_fetches_metadata_and_releases_concurrently(
    settings, monkeypatch, use_registry
):
    paths = set()
    both_started = asyncio.Event()
    limit = 5 if use_registry else 1
    settings.github_token = " test-token " if use_registry else ""
    release = {
        "tag_name": "v2.0.0-rc1",
        "name": "Release candidate",
        "published_at": "2026-12-02T20:00:00Z",
        "prerelease": True,
        "html_url": f"{REPO_METADATA['html_url']}/releases/tag/v2.0.0-rc1",
        "body": " <p>Fast &amp; reliable.</p>\n" + "More details. " * 40,
    }

    async def respond(request):
        assert request.method == "GET" and request.url.host == "api.github.com"
        assert request.headers["accept"] == "application/vnd.github+json"
        expected_auth = "Bearer test-token" if use_registry else None
        assert request.headers.get("authorization") == expected_auth
        paths.add(request.url.path)
        if len(paths) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1)
        if request.url.path == "/repos/example/agent.tools":
            assert not request.url.params
            return httpx.Response(200, json=REPO_METADATA)
        assert request.url.path == "/repos/example/agent.tools/releases"
        assert dict(request.url.params) == {"per_page": str(limit)}
        releases = [release] if use_registry else [release, {"tag_name": "v1.0.0"}]
        return httpx.Response(200, json=releases)

    db = Database(settings.db_path)
    if use_registry:
        original_client = httpx.AsyncClient

        def offline_client(**kwargs):
            return original_client(transport=httpx.MockTransport(respond), **kwargs)

        monkeypatch.setattr(web.httpx, "AsyncClient", offline_client)
        registry = ToolRegistry()
        web.register_web_tools(registry, db=db, settings=settings, router=None)
        response = await registry.call("github_repo_updates", {"repo": "example/agent.tools"})
        assert response["ok"] is True
        result = response["result"]
    else:
        async with client_for(respond) as client:
            result = await fetch_github_repo_updates(
                "example/agent.tools", settings=settings, limit=limit, client=client
            )
    assert result == {
        "repo": REPO_METADATA["full_name"],
        "url": REPO_METADATA["html_url"],
        "stars": 42,
        "pushed_at": REPO_METADATA["pushed_at"],
        "description": REPO_METADATA["description"][:300],
        "releases": [
            {
                "tag": "v2.0.0-rc1",
                "name": "Release candidate",
                "published_at": "2026-12-02T20:00:00Z",
                "prerelease": True,
                "url": release["html_url"],
                "notes": ("Fast & reliable. " + "More details. " * 40)[:500],
            }
        ],
    }
    assert not settings.db_path.exists()


@pytest.mark.parametrize(
    "repo", ["", "project", "owner/name/path", "owner/..", "./name", "owner/na me", "owner/%2e"]
)
async def test_github_repo_updates_rejects_invalid_repo(settings, repo):
    def respond(request):
        pytest.fail("Invalid repositories must be rejected before making HTTP requests")

    async with client_for(respond) as client:
        with pytest.raises(ToolError, match="owner/name"):
            await fetch_github_repo_updates(repo, settings=settings, client=client)


@pytest.mark.parametrize("status", [403, 404])
async def test_github_repo_updates_reports_repo_http_error(settings, status):
    def respond(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[])
        return httpx.Response(status)

    async with client_for(respond) as client:
        with pytest.raises(ToolError, match=f"HTTP {status} for example/agent.tools"):
            await fetch_github_repo_updates("example/agent.tools", settings=settings, client=client)


@pytest.mark.parametrize("release_result", ["empty", "http_error", "invalid_json", "timeout"])
async def test_github_repo_updates_returns_metadata_when_releases_unavailable(
    settings, release_result
):
    def respond(request):
        if not request.url.path.endswith("/releases"):
            return httpx.Response(200, json={**REPO_METADATA, "description": None})
        if release_result == "http_error":
            return httpx.Response(503)
        if release_result == "invalid_json":
            return httpx.Response(200, text="invalid JSON")
        if release_result == "timeout":
            raise httpx.ReadTimeout("offline timeout", request=request)
        return httpx.Response(200, json=[])

    async with client_for(respond) as client:
        result = await fetch_github_repo_updates(
            "example/agent.tools", settings=settings, client=client
        )
    assert result == {
        "repo": REPO_METADATA["full_name"],
        "url": REPO_METADATA["html_url"],
        "stars": REPO_METADATA["stargazers_count"],
        "pushed_at": REPO_METADATA["pushed_at"],
        "description": "",
        "releases": [],
    }


def make_pdf(*pages, title="PDF metadata title", encrypted=False):
    pdf = pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pdf.PdfWriter()
    if title is not None:
        writer.add_metadata({"/Title": title})
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    for text in pages:
        page = writer.add_blank_page(width=200, height=200)
        if text:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            })
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode("ascii"))
            page[NameObject("/Contents")] = writer._add_object(stream)
    if encrypted:
        writer.encrypt("password")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_extract_pdf_metadata_and_bounds():
    data = make_pdf("First page", "Second page")
    assert ingest.extract_pdf_text(data) == ("PDF metadata title", "First page\n\nSecond page")
    assert ingest.extract_pdf_text(data, max_pages=1)[1] == "First page"
    assert ingest.extract_pdf_text(data, max_chars=16)[1] == "First page\n\nSeco"
    assert ingest.extract_pdf_text(make_pdf("No title", title=None)) == ("", "No title")


@pytest.mark.parametrize("bad_input", ["empty", "corrupt", "oversize", "blank", "encrypted"])
async def test_pdf_validation_errors(settings, bad_input):
    if bad_input == "blank":
        data, error = make_pdf(""), "未检测到可提取文字或内嵌图片"
    elif bad_input == "encrypted":
        data, error = make_pdf("Secret", encrypted=True), "Encrypted"
    elif bad_input == "oversize":
        data, error = b"x" * (ingest._MAX_PDF_BYTES + 1), "10 MiB"
    elif bad_input == "corrupt":
        data, error = b"not a PDF", "Could not read"
    else:
        data, error = b"", "empty"
    pytest.importorskip("pypdf")
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    with pytest.raises(IngestError, match="no extractable text" if bad_input == "blank" else error):
        ingest.extract_pdf_text(data)
    if bad_input == "blank":
        assert ingest.extract_pdf_images(data) == []
    else:
        with pytest.raises(IngestError, match=error):
            ingest.extract_pdf_images(data)
    with pytest.raises(IngestError, match=error):
        await ingest.ingest_pdf_bytes(
            data, "attachment.pdf", db=db, settings=settings, router=router
        )
    assert not db.list_raw_items() and not router.requests


async def test_ingest_pdf_publishes_indexes_and_deduplicates_by_content(settings):
    data = make_pdf("Cursor replay and durable checkpoints.")
    db = Database(settings.db_path)
    db.init_schema()
    router, provider = SynthesisRouter(), ExampleEmbedding()
    kwargs = dict(db=db, settings=settings, router=router, embed_provider=provider)
    first = await ingest.ingest_pdf_bytes(data, r"C:\folder\a report.pdf", **kwargs)
    second = await ingest.ingest_pdf_bytes(data, "renamed.pdf", **kwargs)
    digest = sha256(data).hexdigest()
    assert first.doc.source_url == f"feishu://file/{digest[:16]}/a%20report.pdf"
    assert second.doc == first.doc == db.get_document_record(first.doc.doc_id)
    assert not first.already_exists and first.indexed_vectors > 0
    assert second.already_exists and second.indexed_vectors == 0
    assert (settings.vault_dir / first.doc.vault_path).is_file()
    [request] = router.requests
    assert request["representative"]["title"] == "PDF metadata title"
    assert request["representative"]["content"] == "Cursor replay and durable checkpoints."
    [item] = db.list_raw_items()
    assert item["source_id"] == "manual-ingest"
    assert item["status"] == "synthesized"
    hits = await HybridRetriever(db, settings).search("cursor", mode="vector", provider=provider)
    assert first.doc.doc_id in {hit.doc_id for hit in hits}


def scanned_page(size, *, title=None, mode="RGB"):
    from PIL import Image, ImageDraw

    output = BytesIO()
    with Image.new(mode, size, "white") as image:
        ImageDraw.Draw(image).text((4, 4), "Replay -> Checkpoint", fill="black")
        image.save(output, format="PDF", title=title)
    return output.getvalue()


@pytest.mark.parametrize("mode", ["RGBA", "P"])
def test_pdf_image_encoding_flattens_transparency_and_accepts_raw_fallback(mode, monkeypatch):
    from PIL import Image

    with Image.new(mode, (64, 96)) as source:
        if mode == "P":
            source.info["transparency"] = 0
        output = BytesIO()
        source.save(output, format="PNG")
        png = output.getvalue()
        area = 64 * 96
        assert ingest._encode_pdf_image(None, png, 64) == (area, png)
        assert ingest._encode_pdf_image(None, png, 65) is None
        assert ingest._encode_pdf_image(None, b"not an image", 64) is None
        rank, encoded = ingest._encode_pdf_image(source, png, 64)
        assert rank == area
        with Image.open(BytesIO(encoded)) as image:
            assert image.format == "JPEG" and image.getpixel((0, 0)) == (255, 255, 255)

        def fail_conversion(mode):
            raise OSError("conversion failed")

        monkeypatch.setattr(source, "convert", fail_conversion)
        assert ingest._encode_pdf_image(source, png, 64) == (area, png)


async def test_scanned_pdf_ocr_publishes_indexes_and_deduplicates(settings, monkeypatch):
    from PIL import Image

    settings.vision_api_key = "offline-vision"
    data = scanned_page((320, 640), title="Mind map metadata", mode="CMYK")
    digest = sha256(data).hexdigest()
    with pytest.raises(IngestError, match="no extractable text"):
        ingest.extract_pdf_text(data)
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    content = "# 游标回放\n\n- 检查点"
    ocr = AsyncMock(return_value=content)
    monkeypatch.setattr(ingest, "analyze_image", ocr)

    kwargs = dict(db=db, settings=settings, router=router, embed_provider=ExampleEmbedding())
    first = await ingest.ingest_pdf_bytes(data, "diagram.pdf", **kwargs)
    second = await ingest.ingest_pdf_bytes(data, "renamed.pdf", **kwargs)

    (image_bytes,) = ocr.call_args.args
    with Image.open(BytesIO(image_bytes)) as image:
        assert (image.size, image.mode, image.format) == ((320, 640), "RGB", "JPEG")
    ocr.assert_awaited_once_with(
        image_bytes, prompt=ingest._PDF_OCR_PROMPT, settings=settings, db=db,
        run_id=f"pdf-ocr-{digest[:12]}-p1", max_tokens=1500, max_edge=2048,
    )
    assert first.doc == second.doc == db.get_document_record(first.doc.doc_id)
    assert not first.already_exists and first.indexed_vectors > 0
    assert second.already_exists and second.indexed_vectors == 0
    assert (settings.vault_dir / first.doc.vault_path).is_file()
    [request] = router.requests
    assert request["representative"]["title"] == "Mind map metadata"
    assert request["representative"]["content"] == content
    [item] = db.list_raw_items()
    assert item["external_id"] == f"pdf:{digest}"


async def test_scanned_pdf_uses_largest_images_first_and_keeps_page_numbers(settings, monkeypatch):
    from PIL import Image
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    page = writer.add_page(PdfReader(BytesIO(scanned_page((80, 80)))).pages[0])
    page.merge_page(PdfReader(BytesIO(scanned_page((120, 240)))).pages[0])
    page.merge_page(PdfReader(BytesIO(scanned_page((32, 128)))).pages[0])
    writer.add_page(PdfReader(BytesIO(scanned_page((240, 240)))).pages[0])
    output = BytesIO()
    writer.write(output)
    data = output.getvalue()

    images = ingest.extract_pdf_images(data)
    assert [page_no for page_no, _ in images] == [2, 2, 3]
    sizes = []
    for _, encoded in images:
        with Image.open(BytesIO(encoded)) as image:
            sizes.append(image.size)
    assert sizes == [(120, 240), (80, 80), (240, 240)]
    assert ingest.extract_pdf_images(data, max_pages=1) == []
    assert ingest.extract_pdf_images(data, max_images=1) == images[:1]

    settings.vision_api_key = "offline-vision"
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    ocr = AsyncMock(side_effect=["Main image", "Small image", "Last page that is too long"])
    expected = "## 第 2 页\nMain image\n\n## 第 2 页\nSmall image\n\n## 第 3 页\nLast page"
    monkeypatch.setattr(ingest, "analyze_image", ocr)
    monkeypatch.setattr(ingest, "_MAX_PDF_CHARS", len(expected))
    await ingest.ingest_pdf_bytes(
        data, r"C:\uploads\scanned.pdf", db=db, settings=settings, router=router,
    )
    [request] = router.requests
    assert request["representative"]["title"] == "scanned.pdf"
    assert request["representative"]["content"] == expected


async def test_scanned_pdf_without_vision_key_explains_ocr_setup(settings, monkeypatch):
    settings.vision_api_key = ""
    db = Database(settings.db_path)
    db.init_schema()
    ocr = AsyncMock()
    monkeypatch.setattr(ingest, "analyze_image", ocr)
    router = SynthesisRouter()
    with pytest.raises(IngestError, match="请配置 XCLAW_VISION_API_KEY 以启用视觉 OCR"):
        await ingest.ingest_pdf_bytes(
            scanned_page((120, 120)), "scan.pdf", db=db, settings=settings, router=router
        )
    ocr.assert_not_awaited()
    assert not db.list_raw_items() and not router.requests


@pytest.mark.parametrize(
    ("filename", "encoding", "content"),
    [
        ("Guide.MD", "utf-8-sig", "# 检查点\n\n- 回放游标"),
        ("Guide.CSV", "utf-8-sig", "名称,数量\n检查点,2"),
        ("suale (14).txt", "gb18030", "游标回放与检查点"),
        ("Guide.markdown", "utf-8", "# Title\n\n" + "x" * ingest._MAX_PDF_CHARS),
    ],
)
async def test_text_attachment_publishes_and_deduplicates(settings, filename, encoding, content):
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    data = (" \n" + content + "\n ").encode(encoding)
    digest = sha256(data).hexdigest()
    kwargs = dict(db=db, settings=settings, router=router, embed_provider=ExampleEmbedding())
    first = await ingest.ingest_file_bytes(data, f"uploads/{filename}", **kwargs)
    second = await ingest.ingest_text_bytes(data, "renamed.md", **kwargs)

    [item] = db.list_raw_items()
    assert item["external_id"] == f"text:{digest}"
    assert first.doc.source_url == f"feishu://file/{digest[:16]}/{quote(filename, safe='')}"
    assert first.doc == second.doc == db.get_document_record(first.doc.doc_id)
    assert not first.already_exists and first.indexed_vectors > 0
    assert second.already_exists and second.indexed_vectors == 0
    assert (settings.vault_dir / first.doc.vault_path).is_file()
    [request] = router.requests
    assert request["representative"]["title"] == filename
    assert request["representative"]["content"] == content[:ingest._MAX_PDF_CHARS]


@pytest.mark.parametrize(
    ("payload", "filename", "error"),
    [
        (b"", "empty.txt", "为空"),
        (b"\xef\xbb\xbf\t\r\n ", "blank.md", "为空"),
        (b"valid\x00text", "binary.md", "二进制"),
        (b"PK\x03\x04payload", "binary.txt", "二进制"),
        (b"\xff", "binary.txt", "编码无法识别"),
        (b"x" * (2 * 1024 * 1024 + 1), "large.txt", "超过 2 MiB"),
        (b"text", "file.docx", "须为 TXT、Markdown 或 CSV"),
    ],
)
async def test_text_attachment_validation(settings, payload, filename, error):
    db = Database(settings.db_path)
    db.init_schema()
    router = SynthesisRouter()
    with pytest.raises(IngestError, match=error):
        await ingest.ingest_text_bytes(payload, filename, db=db, settings=settings, router=router)
    assert not db.list_raw_items() and not router.requests
