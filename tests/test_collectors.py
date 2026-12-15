"""Tests for async arXiv, GitHub Releases, RSS collectors, and concurrent ingestion."""

from __future__ import annotations

import gzip
import json
import zlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from xclaw.collectors import arxiv, base
from xclaw.collectors.arxiv import ArxivCollector
from xclaw.collectors.github import GitHubReleasesCollector
from xclaw.collectors.registry import CollectorRegistry, run_collection
from xclaw.collectors.rss import RSSCollector
from xclaw.config import Settings
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault

ARXIV_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2611.12345v1</id>
    <published>2026-11-28T10:00:00Z</published>
    <title>  Durable Execution for Proactive   AI Agents  </title>
    <summary>A lightweight checkpointing engine for autonomous agents.</summary>
    <author><name>Jane Doe</name></author>
    <category term="cs.AI" />
    <link title="pdf" href="http://arxiv.org/pdf/2611.12345v1" type="application/pdf" />
  </entry>
</feed>
"""

GITHUB_FIXTURE = [
    {
        "id": 999,
        "tag_name": "v1.5.0",
        "name": "v1.5.0 - Streamable MCP Transport",
        "html_url": "https://github.com/modelcontextprotocol/python-sdk/releases/tag/v1.5.0",
        "body": "## Highlights\nAdded streamable HTTP transport and structured outputs.",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-11-27T08:30:00Z",
        "author": {"login": "mcp-bot"},
    },
    {
        "id": 1000,
        "tag_name": "v1.6.0-draft",
        "name": "Draft Release",
        "html_url": "https://github.com/modelcontextprotocol/python-sdk/releases/tag/v1.6.0-draft",
        "draft": True,
    },
]

RSS_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>AI Engineering Blog</title>
    <item>
      <title>Context Engineering in Practice</title>
      <link>https://example.com/blog/context-engineering</link>
      <guid>post-1</guid>
      <pubDate>Sat, 28 Nov 2026 09:00:00 GMT</pubDate>
      <description>
        &lt;p&gt;Folding long tool outputs reduces token bills by 40%.&lt;/p&gt;
      </description>
      <category>agents</category>
    </item>
  </channel>
</rss>
"""


def _mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "export.arxiv.org" in url:
            return httpx.Response(200, text=ARXIV_FIXTURE)
        if "api.github.com" in url:
            return httpx.Response(200, json=GITHUB_FIXTURE)
        if "example.com/rss.xml" in url:
            return httpx.Response(200, text=RSS_FIXTURE)
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_concurrent_collection_and_idempotent_rerun(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(arxiv, "ARXIV_REQUEST_INTERVAL", 0)
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")

    registry = CollectorRegistry()
    registry.register(SourceType.ARXIV, ArxivCollector())
    registry.register(SourceType.GITHUB_RELEASES, GitHubReleasesCollector())
    registry.register(SourceType.RSS, RSSCollector())

    sources = [
        SourceConfig(
            id="arxiv-1",
            name="arXiv",
            type=SourceType.ARXIV,
            params={"categories": ["cs.AI"], "query": "agent", "max_results": 5},
        ),
        SourceConfig(
            id="gh-1",
            name="GitHub",
            type=SourceType.GITHUB_RELEASES,
            params={"repos": ["modelcontextprotocol/python-sdk"], "max_per_repo": 5},
        ),
        SourceConfig(
            id="rss-1",
            name="Blog RSS",
            type=SourceType.RSS,
            params={"url": "https://example.com/rss.xml", "max_items": 5},
        ),
    ]

    async with httpx.AsyncClient(transport=_mock_transport()) as client:
        first_run = await run_collection(
            sources=sources,
            db=db,
            vault=vault,
            registry=registry,
            client=client,
        )
        assert all(s.error is None for s in first_run)
        assert sum(s.fetched for s in first_run) == 3
        assert sum(s.inserted for s in first_run) == 3
        assert sum(s.vault_written for s in first_run) == 3
        assert db.get_stats()["documents_count"] == 0
        assert len(list(vault.vault_dir.rglob("*.md"))) == 3

        # Second run must skip all duplicates cleanly
        second_run = await run_collection(
            sources=sources,
            db=db,
            vault=vault,
            registry=registry,
            client=client,
        )
        assert sum(s.inserted for s in second_run) == 0
        assert sum(s.skipped_duplicate for s in second_run) == 3
        assert sum(s.vault_written for s in second_run) == 0

        indexed = await run_collection(
            sources, db, vault, registry, client=client, index_inbox=True
        )
        assert sum(s.inserted for s in indexed) == 0
        assert len(list(vault.vault_dir.rglob("*.md"))) == 3

    for query in ("checkpointing", "streamable", "token bills"):
        assert db.search_fts(query) == []
        assert len(db.search_fts(query, include_inbox=True)) == 1


async def test_collection_skips_stale_before_persisting(tmp_path, monkeypatch):
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    cutoff = now - timedelta(days=30)
    offset = timezone(timedelta(hours=8))
    dates = {
        "stale-aware": (cutoff - timedelta(hours=1)).astimezone(offset),
        "stale-naive": (cutoff - timedelta(hours=1)).replace(tzinfo=None),
        "cutoff-aware": cutoff.astimezone(offset),
        "recent-naive": (cutoff + timedelta(hours=1)).replace(tzinfo=None),
        "dateless": None,
    }
    source = SourceConfig(id="rss", name="RSS", type=SourceType.RSS)
    items = {
        name: RawItem(
            source_id=source.id, source_type=source.type, external_id=name,
            url=f"https://example.test/{name}", title=name, published_at=published,
        )
        for name, published in dates.items()
    }
    collector = RSSCollector()
    monkeypatch.setattr(collector, "fetch", AsyncMock(return_value=list(items.values())))
    registry = CollectorRegistry()
    registry.register(source.type, collector)
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")

    [stats] = await run_collection(
        [source], db, vault, registry, index_inbox=True, max_age_days=30, now=now,
    )

    kept = {"cutoff-aware", "recent-naive", "dateless"}
    assert stats.error is None
    assert (stats.fetched, stats.inserted, stats.skipped_stale, stats.vault_written) == (5, 3, 2, 3)
    assert {row["external_id"] for row in db.list_raw_items()} == kept
    for name, item in items.items():
        assert vault.inbox_path(item).is_file() == (name in kept)
        assert db.has_document(vault.inbox_doc_id(item)) == (name in kept)
    with db.connect() as conn:
        [run] = conn.execute("SELECT status, stats_json FROM pipeline_runs").fetchall()
    assert run["status"] == "completed"
    assert json.loads(run["stats_json"])["skipped_stale"] == 2


@pytest.mark.parametrize(
    ("global_window", "params", "skipped"),
    [
        (30, {}, 1),
        (30, {"max_age_days": 60}, 0),
        (30, {"max_age_days": 0}, 0),
        (0, {}, 0),
        (0, {"max_age_days": 30}, 1),
    ],
)
async def test_collection_source_age_override(tmp_path, global_window, params, skipped):
    source = SourceConfig(
        id="rss", name="RSS", type=SourceType.RSS,
        params={"url": "https://example.com/rss.xml", **params},
    )
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    registry = CollectorRegistry()
    registry.register(source.type, RSSCollector())
    async with httpx.AsyncClient(transport=_mock_transport()) as client:
        [stats] = await run_collection(
            [source], db, MarkdownVault(tmp_path / "vault"), registry, client=client,
            max_age_days=global_window, now=datetime(2026, 12, 29),
        )

    assert stats.error is None
    assert stats.skipped_stale == skipped
    assert stats.inserted == 1 - skipped


@pytest.mark.parametrize("value", [-1, True, "30", 1.5, None])
async def test_collection_rejects_invalid_source_age(tmp_path, value):
    source = SourceConfig(
        id="rss", name="RSS", type=SourceType.RSS, params={"max_age_days": value},
    )
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    [stats] = await run_collection(
        [source], db, MarkdownVault(tmp_path / "vault"), CollectorRegistry(),
    )

    assert stats.error == "ValueError: params.max_age_days must be a non-negative integer"
    assert stats.skipped_stale == 0


async def test_heartbeat_passes_collection_age_setting(tmp_path, monkeypatch):
    pytest.importorskip("openai")
    from xclaw.pipeline import heartbeat

    sources_config = tmp_path / "sources.yaml"
    sources_config.write_text("sources: []\n", encoding="utf-8")
    settings = Settings(_env_file=None, sources_config=sources_config, collect_max_age_days=17)
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    db.record_pipeline_run("test-run", "heartbeat", "running")
    collect = AsyncMock(return_value=[])
    monkeypatch.setattr(heartbeat, "run_collection", collect)
    runner = heartbeat.Heartbeat(db, MarkdownVault(tmp_path / "vault"), settings)

    await runner._collect("test-run", None, "heartbeat")

    collect.assert_awaited_once()
    assert collect.call_args.kwargs["max_age_days"] == 17


@pytest.mark.parametrize("transient", [500, 503, "network"])
async def test_arxiv_keywords_retry_after_and_minimum_spacing(monkeypatch, transient) -> None:
    elapsed = 0.0
    attempts = []

    async def sleep(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay

    monkeypatch.setattr(arxiv, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(arxiv.asyncio, "sleep", sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"].startswith("xclaw/")
        assert request.url.params["search_query"] == (
            '(cat:cs.AI OR cat:cs.CL) AND (all:"agent" OR all:"tool-use" OR all:"RAG memory")'
        )
        attempts.append(elapsed)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        if len(attempts) == 2:
            if transient == "network":
                raise httpx.ReadError("connection reset", request=request)
            return httpx.Response(transient)
        return httpx.Response(200, text=ARXIV_FIXTURE)

    source = SourceConfig(
        id="arxiv-keywords",
        name="arXiv",
        type=SourceType.ARXIV,
        params={
            "categories": ["cs.AI", "cs.CL"],
            "keywords": ["agent", "tool-use", "RAG memory"],
        },
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        items = await ArxivCollector().fetch(source, client)
    assert len(items) == 1
    assert attempts == [0.0, 4.0, 7.0]


async def test_arxiv_preserves_legacy_fields_and_qualifies_bare_terms() -> None:
    source = SourceConfig(
        id="arxiv-legacy",
        name="arXiv",
        type=SourceType.ARXIV,
        params={"categories": [], "query": '(agent OR ti:"tools AND memory") ANDNOT tool-use'},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["search_query"] == (
            '(all:"agent" OR ti:"tools AND memory") ANDNOT all:"tool-use"'
        )
        return httpx.Response(200, text=ARXIV_FIXTURE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert len(await ArxivCollector().fetch(source, client)) == 1


async def test_arxiv_reports_bounded_403_diagnostics_without_retrying() -> None:
    source = SourceConfig(id="arxiv-forbidden", name="arXiv", type=SourceType.ARXIV)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert "https://github.com/Ditbr/Xclaw" in request.headers["User-Agent"]
        assert request.headers["Accept"].startswith("application/atom+xml")
        return httpx.Response(403, text=f"<h1>Forbidden</h1> {'x' * 2000} trailing body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError, match="arXiv API HTTP 403: Forbidden") as error:
            await ArxivCollector().fetch(source, client)
    assert attempts == 1
    assert error.value.response.status_code == 403
    assert "configured proxy" in str(error.value)
    assert "trailing body" not in str(error.value)
    assert len(str(error.value)) < 320


async def test_github_retries_timeout_on_conditional_request(monkeypatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(base.asyncio, "sleep", sleep)
    repo = "modelcontextprotocol/python-sdk"
    source = SourceConfig(
        id="github", name="GitHub", type=SourceType.GITHUB_RELEASES,
        params={"repos": [repo]},
    )
    sent_etags = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_etags.append(request.headers.get("If-None-Match"))
        if len(sent_etags) == 1:
            raise httpx.ConnectTimeout("connection timed out", request=request)
        return httpx.Response(304, headers={"ETag": '"refreshed"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await GitHubReleasesCollector().fetch_releases(
            source, client, etags={repo: '"cached"'},
        )

    assert sent_etags == ['"cached"', '"cached"']
    sleep.assert_awaited_once()
    assert batch.items == []
    assert batch.etags == {repo: '"refreshed"'}
    assert batch.repo_errors == {}


async def test_github_keeps_successes_and_reuses_etags_by_repo(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    source = SourceConfig(
        id="gh",
        name="GitHub",
        type=SourceType.GITHUB_RELEASES,
        params={"repos": ["test/denied", "test/cached", "test/updated"]},
    )
    current_run = 1
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        repo = request.url.path.split("/")[3]
        tag = request.headers.get("If-None-Match")
        requests.append((current_run, repo, tag))
        if repo == "denied":
            return httpx.Response(403)
        if repo == "cached":
            if tag:
                return httpx.Response(304, text="not JSON")
            return httpx.Response(200, json=[], headers={"ETag": '"cached"'})
        payload = GITHUB_FIXTURE if current_run == 2 else []
        return httpx.Response(200, json=payload, headers={"ETag": f'"updated-{current_run}"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for current_run in (1, 2):
            registry = CollectorRegistry()
            registry.register(SourceType.GITHUB_RELEASES, GitHubReleasesCollector())
            [stats] = await run_collection([source], db, vault, registry, client=client)
            assert stats.error is None
            assert "403" in stats.repo_errors["test/denied"]
            assert stats.fetched == stats.inserted == current_run - 1

    assert set(requests) == {
        (1, "denied", None),
        (1, "cached", None),
        (1, "updated", None),
        (2, "denied", None),
        (2, "cached", '"cached"'),
        (2, "updated", '"updated-1"'),
    }
    assert len(db.list_recent_items()) == 1
    assert len(list(vault.vault_dir.rglob("*.md"))) == 1
    with db.connect() as conn:
        runs = conn.execute("SELECT status, finished_at FROM pipeline_runs").fetchall()
    assert all(row["status"] == "completed_with_errors" and row["finished_at"] for row in runs)


async def test_github_retries_ingestion_before_caching_etag(tmp_path: Path, monkeypatch) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    registry = CollectorRegistry()
    registry.register(SourceType.GITHUB_RELEASES, GitHubReleasesCollector())
    source = SourceConfig(
        id="gh",
        name="GitHub",
        type=SourceType.GITHUB_RELEASES,
        params={"repos": ["test/retry"]},
    )
    sent_etags = []

    def handler(request: httpx.Request) -> httpx.Response:
        tag = request.headers.get("If-None-Match")
        sent_etags.append(tag)
        if tag:
            return httpx.Response(304)
        return httpx.Response(200, json=GITHUB_FIXTURE, headers={"ETag": '"retry"'})

    def fail_vault_write(*args, **kwargs):
        raise OSError("vault unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with monkeypatch.context() as blocked:
            blocked.setattr(vault, "write_inbox_note", fail_vault_write)
            [failed] = await run_collection([source], db, vault, registry, client=client)
        assert failed.inserted == 1
        assert failed.error == "OSError: vault unavailable"

        [recovered] = await run_collection([source], db, vault, registry, client=client)
        assert recovered.error is None
        assert recovered.skipped_duplicate == recovered.vault_written == 1

        [cached] = await run_collection([source], db, vault, registry, client=client)
        assert cached.error is None
        assert cached.fetched == 0

    assert sent_etags == [None, None, '"retry"']


async def test_github_refetches_when_collection_window_is_disabled(tmp_path):
    source = SourceConfig(
        id="github", name="GitHub", type=SourceType.GITHUB_RELEASES,
        params={"repos": ["modelcontextprotocol/python-sdk"]},
    )
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    registry = CollectorRegistry()
    registry.register(source.type, GitHubReleasesCollector())

    def handler(request):
        if request.headers.get("If-None-Match") == '"release"':
            return httpx.Response(304)
        return httpx.Response(200, json=GITHUB_FIXTURE, headers={"ETag": '"release"'})

    now = datetime(2026, 12, 29, tzinfo=UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        [filtered] = await run_collection(
            [source], db, vault, registry, client=client, max_age_days=30, now=now,
        )
        [cached] = await run_collection(
            [source], db, vault, registry, client=client, max_age_days=30, now=now,
        )
        [unfiltered] = await run_collection(
            [source], db, vault, registry, client=client, max_age_days=0, now=now,
        )

    assert filtered.skipped_stale == 1
    assert cached.fetched == 0
    assert unfiltered.inserted == 1
    assert len(list(vault.vault_dir.rglob("*.md"))) == 1


@pytest.mark.parametrize("transient", [httpx.ConnectTimeout, httpx.ReadTimeout, 502, 503])
async def test_rss_retries_transient_failures(monkeypatch, transient) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(base.asyncio, "sleep", sleep)
    source = SourceConfig(
        id="rss", name="Blog RSS", type=SourceType.RSS,
        params={"url": "https://example.com/rss.xml"},
    )
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            return httpx.Response(200, text=RSS_FIXTURE)
        if isinstance(transient, int):
            return httpx.Response(transient)
        raise transient("request timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        [item] = await RSSCollector().fetch(source, client)

    assert item.external_id == "post-1"
    assert attempts == 3
    assert sleep.await_count == 2


@pytest.mark.parametrize("collector", [RSSCollector, ArxivCollector])
@pytest.mark.parametrize("over_limit", ["content-length", "chunked"])
async def test_collectors_reject_oversized_feed_without_retry(collector, over_limit):
    source = SourceConfig(
        id="feed", name="Test Feed",
        type=SourceType.RSS if collector is RSSCollector else SourceType.ARXIV,
        params={"url": "https://example.test/feed.xml"},
    )
    attempts = 0
    reads = 0
    closed = False
    limit = base.MAX_FEED_BYTES

    class OversizedFeed(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal reads
            assert over_limit == "chunked"
            for chunk in (b" " * limit, b"x"):
                reads += 1
                yield chunk
            pytest.fail("Read past the byte limit")

        async def aclose(self):
            nonlocal closed
            closed = True

    def handler(request):
        nonlocal attempts
        attempts += 1
        assert attempts == 1
        headers = {"Content-Length": str(limit + 1)} if over_limit == "content-length" else {}
        return httpx.Response(200, headers=headers, stream=OversizedFeed())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match=f"Feed response exceeds the {limit} byte size limit"):
            await collector().fetch(source, client)

    assert attempts == 1 and closed
    assert reads == (2 if over_limit == "chunked" else 0)


async def test_feed_follows_redirect_without_buffering_its_body():
    closed = False

    class RedirectBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("Read the redirect response body")
            yield b""

        async def aclose(self):
            nonlocal closed
            closed = True

    def handler(request):
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "/rss.xml"}, stream=RedirectBody())
        assert closed and request.url.path == "/rss.xml"
        return httpx.Response(200, text=RSS_FIXTURE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        body = await base.fetch_bounded_bytes(
            client, "https://example.test/redirect", max_bytes=len(RSS_FIXTURE),
        )

    assert body == RSS_FIXTURE.encode()


@pytest.mark.parametrize(("encoding", "compress"), [
    ("gzip", gzip.compress), ("deflate", zlib.compress),
])
@pytest.mark.parametrize("oversized", [False, True])
async def test_feed_caps_decompressed_size(encoding, compress, oversized):
    limit = base.MAX_FEED_BYTES
    payload = b" " * (limit + 1) if oversized else RSS_FIXTURE.encode()
    wire = compress(payload)

    class CompressedFeed(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield wire

    def handler(request):
        assert encoding in request.headers["Accept-Encoding"]
        return httpx.Response(
            200, headers={"Content-Length": str(len(wire)), "Content-Encoding": encoding},
            stream=CompressedFeed(),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        url = "https://example.test/feed.xml"
        if oversized:
            with pytest.raises(ValueError, match="Feed response exceeds"):
                await base.fetch_bounded_bytes(client, url)
        else:
            assert await base.fetch_bounded_bytes(client, url) == payload


async def test_atom_prefers_alternate_url_and_skips_incomplete_entries():
    atom = """<feed xmlns="http://www.w3.org/2005/Atom">
      <title>Updates</title>
      <entry><title>Missing link</title></entry>
      <entry>
        <title> Agent &amp; retrieval </title>
        <id>urn:post:1</id>
        <link rel="self" href="https://example.test/feed/1"/>
        <link href="https://example.test/article"/>
        <content>&lt;p&gt;Full text&lt;/p&gt;</content>
        <summary>Short abstract</summary>
        <author><name>Jane Doe</name></author>
        <author><name> </name></author>
        <category term="rag"/>
        <category label="agents"/>
        <category/>
        <updated>2026-11-28T10:00:00Z</updated>
      </entry>
      <entry><title>After the limit</title><link href="https://example.test/later"/></entry>
    </feed>"""
    source = SourceConfig(
        id="atom", name="Atom", type="rss",
        params={"url": "https://example.test/feed", "max_items": 1},
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=atom))
    ) as client:
        [item] = await RSSCollector().fetch(source, client)

    assert item.external_id == "urn:post:1"
    assert item.url == "https://example.test/article"
    assert item.title == "Agent & retrieval"
    assert item.content == "Full text" and item.summary == "Short abstract"
    assert item.authors == ["Jane Doe"]
    assert item.tags == ["rag", "agents"]
    assert item.published_at.isoformat() == "2026-11-28T10:00:00+00:00"
