"""Tests for async arXiv, GitHub Releases, RSS collectors, and concurrent ingestion."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from xclaw.collectors.arxiv import ArxivCollector
from xclaw.collectors.github import GitHubReleasesCollector
from xclaw.collectors.registry import CollectorRegistry, run_collection
from xclaw.collectors.rss import RSSCollector
from xclaw.models import SourceConfig, SourceType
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
async def test_concurrent_collection_and_idempotent_rerun(tmp_path: Path) -> None:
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

    # Verify FTS5 indexed all 3 sources
    assert len(db.search_fts("checkpointing")) == 1
    assert len(db.search_fts("streamable")) == 1
    assert len(db.search_fts("token bills")) == 1
