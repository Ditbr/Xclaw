"""Web search, read-only research, and URL ingestion tools for AgentLoop."""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import count, islice, zip_longest
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx
from pydantic import Field

from xclaw.collectors.arxiv import ARXIV_API_URL, ArxivCollector
from xclaw.collectors.base import USER_AGENT, clean_text
from xclaw.collectors.github import GITHUB_API_BASE
from xclaw.config import Settings, has_api_key
from xclaw.network_policy import resolve_outbound_route_async
from xclaw.pipeline.ingest import IngestError, fetch_url_content, ingest_url
from xclaw.tools.knowledge import ToolArguments
from xclaw.tools.registry import ToolError, ToolRegistry

if TYPE_CHECKING:
    from xclaw.llm.embeddings import EmbeddingProvider
    from xclaw.llm.router import ModelRouter
    from xclaw.storage.db import Database
    from xclaw.storage.vault import MarkdownVault

logger = logging.getLogger(__name__)

TimeRange = Literal["day", "week", "month", "year"]
MAX_WEB_RESULTS = 8
MAX_TOOL_SNIPPET_LENGTH = 260
_MAX_RELEASES = 100
_TAVILY_ROTATION = count()
_TAVILY_ROTATION_LOCK = Lock()
_RANGE_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_BOCHA_FRESHNESS = {"day": "oneDay", "week": "oneWeek", "month": "oneMonth", "year": "oneYear"}
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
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
    time_range: TimeRange | None = None,
    client: httpx.AsyncClient | None = None,
    db: Database | None = None,
) -> WebSearchResponse:
    """Try configured general search providers, then independent public tech APIs."""
    query = query.strip()
    if not query:
        raise ValueError("Enter a web search query")
    if not 1 <= max_results <= MAX_WEB_RESULTS:
        raise ValueError(f"max_results must be between 1 and {MAX_WEB_RESULTS}")
    if time_range is not None and time_range not in _RANGE_DAYS:
        raise ValueError("time_range must be day, week, month, or year")
    if client is not None:
        return await _search(query, settings, max_results, time_range, client)
    route = await resolve_outbound_route_async(settings, db)
    async with httpx.AsyncClient(
        follow_redirects=False, **route.client_kwargs(),
    ) as owned_client:
        return await _search(query, settings, max_results, time_range, owned_client)


async def _search(
    query: str,
    settings: Settings,
    count: int,
    time_range: TimeRange | None,
    client: httpx.AsyncClient,
) -> WebSearchResponse:
    timeout = settings.web_search_timeout_seconds
    tavily_keys = settings.tavily_api_keys

    async def request(method: str, url: str, *, token: str = "", **kwargs: Any) -> httpx.Response:
        headers = {"User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token.strip()}"
        async with asyncio.timeout(timeout):
            response = await client.request(
                method, url, headers=headers, timeout=timeout, follow_redirects=False, **kwargs
            )
        response.raise_for_status()
        return response

    async def tavily() -> list[WebSearchHit]:
        payload: dict[str, Any] = {"query": query, "max_results": count}
        if time_range is not None:
            payload["time_range"] = time_range
        keys = tavily_keys
        if len(keys) > 1:
            with _TAVILY_ROTATION_LOCK:
                start = next(_TAVILY_ROTATION) % len(keys)
            keys = keys[start:] + keys[:start]

        last_error = None
        for key in keys:
            try:
                response = await request(
                    "POST", "https://api.tavily.com/search", token=key, json=payload
                )
                data = _object(response.json())
            except (httpx.HTTPError, TimeoutError, ValueError) as error:
                logger.debug("Tavily search attempt failed")
                last_error = error
                continue
            return _unique(
                (
                    _hit(row.get("title"), row.get("url"), row.get("content"), "Tavily")
                    for row in _objects(data.get("results"))
                ),
                count,
            )
        if last_error is not None:
            raise last_error
        return []

    async def bocha() -> list[WebSearchHit]:
        payload: dict[str, Any] = {"query": query, "summary": True, "count": count}
        if time_range is not None:
            payload["freshness"] = _BOCHA_FRESHNESS[time_range]
        response = await request(
            "POST",
            "https://api.bochaai.com/v1/web-search",
            token=settings.bocha_api_key,
            json=payload,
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
        github_query = f"{query} pushed:>{cutoff.date()}" if cutoff is not None else query
        response = await request(
            "GET",
            f"{GITHUB_API_BASE}/search/repositories",
            token=settings.github_token if has_api_key(settings.github_token) else "",
            params={"q": github_query, "per_page": count},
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
        params = {"query": query, "hitsPerPage": count, "tags": "story"}
        if cutoff is not None:
            params["numericFilters"] = f"created_at_i>{int(cutoff.timestamp())}"
        response = await request(
            "GET",
            "https://hn.algolia.com/api/v1/search",
            params=params,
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
            return await fetch()
        except (httpx.HTTPError, TimeoutError, ValueError, ET.ParseError):
            return []

    if tavily_keys and (hits := await attempt(tavily)):
        return WebSearchResponse("tavily", hits)
    if has_api_key(settings.bocha_api_key) and (hits := await attempt(bocha)):
        return WebSearchResponse("bocha", hits)
    cutoff = datetime.now(UTC) - timedelta(days=_RANGE_DAYS[time_range]) if time_range else None
    batches = await asyncio.gather(attempt(arxiv), attempt(github), attempt(hacker_news))
    hits = _unique((hit for row in zip_longest(*batches) for hit in row), count)
    note = _ZERO_KEY_NOTE
    if cutoff is not None:
        note += "时间筛选仅适用于 GitHub 和 Hacker News。"
    return WebSearchResponse("zero-key", hits, note)


async def fetch_github_repo_updates(
    repo: str,
    *,
    settings: Settings,
    limit: int = 5,
    client: httpx.AsyncClient | None = None,
    db: Database | None = None,
) -> dict:
    """Fetch GitHub repository metadata and recent releases without persisting them."""
    repo = repo.strip()
    if not _REPO_NAME.fullmatch(repo) or any(part in {".", ".."} for part in repo.split("/")):
        raise ToolError("Enter a GitHub repository in owner/name format")
    if not 1 <= limit <= _MAX_RELEASES:
        raise ToolError(f"limit must be between 1 and {_MAX_RELEASES}")

    target = f"{GITHUB_API_BASE}/repos/{repo}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    if has_api_key(settings.github_token):
        headers["Authorization"] = f"Bearer {settings.github_token.strip()}"
    timeout = settings.http_timeout_seconds

    async def fetch(session: httpx.AsyncClient, url: str, **kwargs: Any) -> Any:
        try:
            async with asyncio.timeout(timeout):
                response = await session.get(
                    url, headers=headers, timeout=timeout, follow_redirects=False, **kwargs
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            raise ToolError(f"GitHub returned HTTP {status} for {repo}") from error
        except (TimeoutError, httpx.TimeoutException) as error:
            raise ToolError(f"GitHub request timed out for {repo}") from error
        except httpx.HTTPError as error:
            raise ToolError(f"Could not reach GitHub for {repo}") from error
        except ValueError as error:
            raise ToolError(f"GitHub returned invalid JSON for {repo}") from error

    async def fetch_both(session: httpx.AsyncClient) -> tuple[Any, Any]:
        metadata, releases = await asyncio.gather(
            fetch(session, target),
            fetch(session, f"{target}/releases", params={"per_page": limit}),
            return_exceptions=True,
        )
        if isinstance(metadata, BaseException):
            raise metadata
        if isinstance(releases, BaseException) and not isinstance(releases, ToolError):
            raise releases
        return metadata, releases

    if client is None:
        route = await resolve_outbound_route_async(settings, db)
        async with httpx.AsyncClient(
            follow_redirects=False, **route.client_kwargs(),
        ) as owned_client:
            metadata, releases = await fetch_both(owned_client)
    else:
        metadata, releases = await fetch_both(client)
    if not isinstance(metadata, dict):
        raise ToolError(f"GitHub returned unexpected repository metadata for {repo}")

    description = metadata.get("description")
    return {
        "repo": metadata.get("full_name"),
        "url": metadata.get("html_url"),
        "stars": metadata.get("stargazers_count"),
        "pushed_at": metadata.get("pushed_at"),
        "description": description[:300] if isinstance(description, str) else "",
        "releases": [
            {
                "tag": release.get("tag_name"),
                "name": release.get("name"),
                "published_at": release.get("published_at"),
                "prerelease": bool(release.get("prerelease")),
                "url": release.get("html_url"),
                "notes": _text(release.get("body"))[:500],
            }
            for release in islice(_objects(releases), limit)
        ],
    }


class WebSearchArguments(ToolArguments):
    query: Annotated[str, Field(min_length=1, max_length=500)]
    max_results: Annotated[int, Field(ge=1, le=MAX_WEB_RESULTS)] = 5
    time_range: TimeRange | None = None


class UrlArguments(ToolArguments):
    url: Annotated[str, Field(min_length=1, max_length=8192)]


class GitHubRepoUpdatesArguments(ToolArguments):
    repo: Annotated[str, Field(description="GitHub repository in owner/name format")]
    limit: Annotated[int, Field(ge=1, le=_MAX_RELEASES)] = 5


def register_web_tools(
    registry: ToolRegistry,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    embed_provider: EmbeddingProvider | None = None,
    vault: MarkdownVault | None = None,
    allow_ingest: bool = True,
) -> None:
    async def search(args: WebSearchArguments) -> dict:
        try:
            response = await web_search(
                args.query,
                settings=settings,
                max_results=args.max_results,
                time_range=args.time_range,
                db=db,
            )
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

    async def read_url(args: UrlArguments) -> dict:
        try:
            page = await fetch_url_content(args.url, settings=settings, db=db)
        except IngestError as error:
            raise ToolError(str(error)) from error
        return {
            "url": page.url,
            "title": page.title,
            "summary": page.summary[:600],
            "content": page.content[:4000],
            "authors": page.authors,
            "published_at": page.published_at.isoformat() if page.published_at else None,
        }

    async def github_repo_updates(args: GitHubRepoUpdatesArguments) -> dict:
        return await fetch_github_repo_updates(
            args.repo, settings=settings, limit=args.limit, db=db,
        )

    async def archive(args: UrlArguments) -> dict:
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

    tavily_attempts = max(1, len(settings.tavily_api_keys))
    registry.register(
        "web_search",
        "Search the live web. Use time_range for recent results and cite the URLs returned.",
        WebSearchArguments,
        search,
        timeout=(tavily_attempts + 2) * settings.web_search_timeout_seconds + 1,
    )
    registry.register(
        "read_url",
        "Read a public webpage, paper, or repository to answer a question without archiving it.",
        UrlArguments,
        read_url,
        timeout=3 * settings.http_timeout_seconds + 1,
    )
    registry.register(
        "github_repo_updates",
        "Get recent releases and activity for a GitHub repository in owner/name format.",
        GitHubRepoUpdatesArguments,
        github_repo_updates,
        timeout=settings.http_timeout_seconds + 1,
    )
    if allow_ingest:
        registry.register(
            "ingest_url",
            "Read and archive a public HTTP(S) URL as a local knowledge note. "
            "Use when the user asks to save, archive, or deep-study a link in the knowledge base.",
            UrlArguments,
            archive,
            timeout=settings.llm_timeout_seconds + 6 * settings.http_timeout_seconds,
        )
