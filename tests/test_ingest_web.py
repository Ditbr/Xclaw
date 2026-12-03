"""Offline coverage for public URL ingestion and web search fallback."""

import asyncio
import json
import socket
from datetime import UTC, datetime

import httpx
import pytest
from test_pipeline import ExampleEmbedding
from test_synthesis import _index_history, _note_payload

from xclaw.config import Settings
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.pipeline import ingest
from xclaw.pipeline.ingest import IngestError, fetch_url_content, ingest_url, validate_public_url
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever
from xclaw.storage.vault import MarkdownVault
from xclaw.tools import web
from xclaw.tools.registry import ToolRegistry
from xclaw.tools.web import web_search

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
def test_rejects_unsafe_urls(url):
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


async def test_tavily_takes_priority(settings):
    settings.tavily_api_key = "tavily"
    settings.bocha_api_key = "bocha"

    def respond(request):
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer tavily"
        assert json.loads(request.content) == {"query": "test query", "max_results": 1}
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
        result = await web_search("test query", settings=settings, client=client, max_results=1)
    assert result.provider == "tavily"
    assert [hit.snippet for hit in result.hits] == ["Example result"]


@pytest.mark.parametrize("tavily_fails", [True, False])
async def test_bocha_search(settings, tavily_fails):
    settings.tavily_api_key = "tavily" if tavily_fails else "your_api_key_here"
    settings.bocha_api_key = "bocha"
    requested = []

    def respond(request):
        requested.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return httpx.Response(429)
        assert str(request.url) == "https://api.bochaai.com/v1/web-search"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer bocha"
        assert json.loads(request.content) == {"query": "技术", "summary": True, "count": 5}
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
        result = await web_search("技术", settings=settings, client=client)
    assert result.provider == "bocha"
    assert result.hits[0].snippet == "网页摘要"
    assert requested == (["api.tavily.com"] if tavily_fails else []) + ["api.bochaai.com"]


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


async def test_web_search_tool_bounds_results_and_truncates_snippets(settings, monkeypatch):
    snippet = "★1234 · 更新:2026-12-02 · " + "仓库描述" * 100
    hit = web.WebSearchHit("Repo", "https://github.com/agent/repo", snippet, "GitHub")
    counts = []

    async def search(query, *, settings, max_results):
        counts.append(max_results)
        return web.WebSearchResponse("zero-key", [hit])

    monkeypatch.setattr(web, "web_search", search)
    registry = ToolRegistry()
    web.register_web_tools(
        registry, db=Database(settings.data_dir / "test.db"), settings=settings, router=None
    )

    for args in ({}, {"max_results": 1}, {"max_results": 8}):
        result = await registry.call("web_search", {"query": "agents", **args})
        assert result["ok"] is True
        assert result["result"]["results"][0]["snippet"] == snippet[:260]
    for count in (0, 9):
        result = await registry.call("web_search", {"query": "agents", "max_results": count})
        assert result["ok"] is False
        assert "max_results" in result["error"]
    assert counts == [5, 1, 8]
