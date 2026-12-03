"""Pluggable web search and URL ingestion tools for AgentLoop."""

from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from itertools import zip_longest
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from pydantic import Field

from xclaw.collectors.arxiv import ARXIV_API_URL, ArxivCollector
from xclaw.collectors.base import USER_AGENT, clean_text
from xclaw.config import Settings, has_api_key
from xclaw.pipeline.ingest import IngestError, ingest_url
from xclaw.tools.knowledge import ToolArguments
from xclaw.tools.registry import ToolError, ToolRegistry

if TYPE_CHECKING:
    from xclaw.llm.embeddings import EmbeddingProvider
    from xclaw.llm.router import ModelRouter
    from xclaw.storage.db import Database
    from xclaw.storage.vault import MarkdownVault

MAX_WEB_RESULTS = 8
MAX_TOOL_SNIPPET_LENGTH = 260
_ZERO_KEY_NOTE = (
    "当前使用 arXiv、GitHub 和 Hacker News 技术搜索。"
    "配置 XCLAW_TAVILY_API_KEY 或 XCLAW_BOCHA_API_KEY 可启用通用网页搜索。"
)


@dataclass(frozen=True)
class WebSearchHit:
    title: str
    url: str
    snippet: str
    source: str


@dataclass(frozen=True)
class WebSearchResponse:
    provider: str
    hits: list[WebSearchHit]
    note: str = ""


def _text(value: Any) -> str:
    return clean_text(value) if isinstance(value, str) else ""


def _hit(title: Any, url: Any, snippet: Any, source: str) -> WebSearchHit | None:
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return None
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.host
        or parsed.userinfo
        or not (label := _text(title))
    ):
        return None
    return WebSearchHit(label[:300], str(parsed), _text(snippet)[:1000], source)


def _objects(value: Any) -> Iterable[dict]:
    if isinstance(value, list):
        yield from (entry for entry in value if isinstance(entry, dict))


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _unique(hits: Iterable[WebSearchHit | None], limit: int) -> list[WebSearchHit]:
    results = {}
    for hit in hits:
        if hit is not None:
            results.setdefault(hit.url, hit)
            if len(results) == limit:
                break
    return list(results.values())


async def web_search(
    query: str,
    *,
    settings: Settings,
    max_results: int = 5,
    client: httpx.AsyncClient | None = None,
) -> WebSearchResponse:
    """Try configured general search providers, then independent public tech APIs."""
    query = query.strip()
    if not query:
        raise ValueError("Enter a web search query")
    if not 1 <= max_results <= MAX_WEB_RESULTS:
        raise ValueError(f"max_results must be between 1 and {MAX_WEB_RESULTS}")
    if client is not None:
        return await _search(query, settings, max_results, client)
    async with httpx.AsyncClient(follow_redirects=False) as owned_client:
        return await _search(query, settings, max_results, owned_client)


async def _search(
    query: str,
    settings: Settings,
    count: int,
    client: httpx.AsyncClient,
) -> WebSearchResponse:
    timeout = settings.web_search_timeout_seconds

    async def request(method: str, url: str, *, token: str = "", **kwargs: Any) -> httpx.Response:
        headers = {"User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token.strip()}"
        response = await client.request(
            method, url, headers=headers, timeout=timeout, follow_redirects=False, **kwargs
        )
        response.raise_for_status()
        return response

    async def tavily() -> list[WebSearchHit]:
        response = await request(
            "POST",
            "https://api.tavily.com/search",
            token=settings.tavily_api_key,
            json={"query": query, "max_results": count},
        )
        return _unique(
            (
                _hit(row.get("title"), row.get("url"), row.get("content"), "Tavily")
                for row in _objects(_object(response.json()).get("results"))
            ),
            count,
        )

    async def bocha() -> list[WebSearchHit]:
        response = await request(
            "POST",
            "https://api.bochaai.com/v1/web-search",
            token=settings.bocha_api_key,
            json={"query": query, "summary": True, "count": count},
        )
        data = _object(_object(response.json()).get("data"))
        pages = _object(data.get("webPages"))
        return _unique(
            (
                _hit(
                    row.get("name"),
                    row.get("url"),
                    row.get("summary") or row.get("snippet"),
                    "Bocha",
                )
                for row in _objects(pages.get("value"))
            ),
            count,
        )

    async def arxiv() -> list[WebSearchHit]:
        response = await request(
            "GET", ARXIV_API_URL, params={"search_query": f"all:{query}", "max_results": count}
        )
        return _unique(
            (
                _hit(item.title, item.url, item.summary, "arXiv")
                for item in ArxivCollector._parse_atom("web-search", response.text)
            ),
            count,
        )

    async def github() -> list[WebSearchHit]:
        response = await request(
            "GET",
            "https://api.github.com/search/repositories",
            token=settings.github_token if has_api_key(settings.github_token) else "",
            params={"q": query, "per_page": count},
        )
        hits = []
        for row in _objects(_object(response.json()).get("items")):
            stars = row.get("stargazers_count", 0)
            pushed_date = _text(row.get("pushed_at"))[:10] or "未知"
            description = row.get("description")
            metadata = f"★{stars} · 更新:{pushed_date}"
            if isinstance(description, str) and description.strip():
                metadata = f"{metadata} · {description}"
            hits.append(
                _hit(
                    row.get("full_name") or row.get("name"),
                    row.get("html_url"),
                    metadata,
                    "GitHub",
                )
            )
        return _unique(hits, count)

    async def hacker_news() -> list[WebSearchHit]:
        response = await request(
            "GET",
            "https://hn.algolia.com/api/v1/search",
            params={"query": query, "hitsPerPage": count, "tags": "story"},
        )
        hits = []
        for row in _objects(_object(response.json()).get("hits")):
            item_id = row.get("objectID")
            url = row.get("url")
            if not url and isinstance(item_id, str) and item_id.isascii() and item_id.isdecimal():
                url = f"https://news.ycombinator.com/item?id={item_id}"
            hits.append(
                _hit(
                    row.get("title"),
                    url,
                    row.get("story_text") or row.get("comment_text"),
                    "Hacker News",
                )
            )
        return _unique(hits, count)

    async def attempt(fetch: Callable[[], Awaitable[list[WebSearchHit]]]) -> list[WebSearchHit]:
        try:
            async with asyncio.timeout(timeout):
                return await fetch()
        except (httpx.HTTPError, TimeoutError, ValueError, ET.ParseError):
            return []

    for provider, key, fetch in (
        ("tavily", settings.tavily_api_key, tavily),
        ("bocha", settings.bocha_api_key, bocha),
    ):
        if has_api_key(key) and (hits := await attempt(fetch)):
            return WebSearchResponse(provider, hits)
    batches = await asyncio.gather(attempt(arxiv), attempt(github), attempt(hacker_news))
    hits = _unique((hit for row in zip_longest(*batches) for hit in row), count)
    return WebSearchResponse("zero-key", hits, _ZERO_KEY_NOTE)


class WebSearchArguments(ToolArguments):
    query: Annotated[str, Field(min_length=1, max_length=500)]
    max_results: Annotated[int, Field(ge=1, le=MAX_WEB_RESULTS)] = 5


class IngestArguments(ToolArguments):
    url: Annotated[str, Field(min_length=1, max_length=8192)]


def register_web_tools(
    registry: ToolRegistry,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    embed_provider: EmbeddingProvider | None = None,
    vault: MarkdownVault | None = None,
) -> None:
    async def search(args: WebSearchArguments) -> dict:
        try:
            response = await web_search(args.query, settings=settings, max_results=args.max_results)
        except ValueError as error:
            raise ToolError(str(error)) from error
        return {
            "provider": response.provider,
            "note": response.note,
            "results": [
                asdict(hit) | {"snippet": hit.snippet[:MAX_TOOL_SNIPPET_LENGTH]}
                for hit in response.hits
            ],
        }

    async def archive(args: IngestArguments) -> dict:
        try:
            result = await ingest_url(
                args.url,
                db=db,
                settings=settings,
                router=router,
                embed_provider=embed_provider,
                vault=vault,
            )
        except IngestError as error:
            raise ToolError(str(error)) from error
        return {
            "doc_id": result.doc.doc_id,
            "title": result.doc.title,
            "summary": result.doc.summary,
            "source_url": result.doc.source_url,
            "already_exists": result.already_exists,
            "indexed_vectors": result.indexed_vectors,
        }

    registry.register(
        "web_search",
        "Search the live web for fresh or external information. Cite the URLs returned.",
        WebSearchArguments,
        search,
        timeout=3 * settings.web_search_timeout_seconds + 1,
    )
    registry.register(
        "ingest_url",
        "Read and archive a public HTTP(S) URL as a local knowledge note. "
        "Use only when the user asks to save, read, or summarize a specific link.",
        IngestArguments,
        archive,
        timeout=settings.llm_timeout_seconds + 6 * settings.http_timeout_seconds,
    )
