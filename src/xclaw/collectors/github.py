"""Async GitHub Releases collector."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass

import httpx

from xclaw.collectors.base import (
    USER_AGENT,
    BaseCollector,
    clean_text,
    parse_datetime,
    request_with_retry,
)
from xclaw.models import RawItem, SourceConfig, SourceType

GITHUB_API_BASE = "https://api.github.com"
logger = logging.getLogger(__name__)


@dataclass
class ReleaseBatch:
    items: list[RawItem]
    etags: dict[str, str | None]
    repo_errors: dict[str, str]


class GitHubReleasesCollector(BaseCollector):
    """Fetch recent releases for configured GitHub repositories."""

    def __init__(self, token: str = "") -> None:
        self.token = token.strip()

    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient
    ) -> list[RawItem]:
        batch = await self.fetch_releases(source, client, etags={})
        if batch.repo_errors and not batch.etags:
            raise RuntimeError(f"All GitHub repositories failed: {batch.repo_errors}")
        for repo, error in batch.repo_errors.items():
            logger.warning("GitHub releases fetch failed for %s/%s: %s", source.id, repo, error)
        return batch.items

    def cache_key(self, source: SourceConfig, mode: str) -> str:
        auth = hashlib.sha256(self.token.encode()).hexdigest() if self.token else "anonymous"
        return f"{self._page_size(source)}:{auth}:{mode}"

    @staticmethod
    def _page_size(source: SourceConfig) -> int:
        return int(source.params.get("max_per_repo", 5))

    async def fetch_releases(
        self, source: SourceConfig, client: httpx.AsyncClient, *, etags: dict[str, str]
    ) -> ReleaseBatch:
        repos: list[str] = list(dict.fromkeys(source.params.get("repos", [])))
        max_per_repo = self._page_size(source)

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        tasks = [
            self._fetch_repo(source.id, repo, max_per_repo, headers, client, etags.get(repo))
            for repo in repos
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        batch = ReleaseBatch(items=[], etags={}, repo_errors={})
        for repo, result in zip(repos, results, strict=True):
            if isinstance(result, Exception):
                batch.repo_errors[repo] = f"{type(result).__name__}: {result}"
            elif isinstance(result, BaseException):
                raise result
            else:
                items, etag = result
                batch.items.extend(items)
                batch.etags[repo] = etag
        return batch

    @staticmethod
    async def _fetch_repo(
        source_id: str,
        repo: str,
        max_per_repo: int,
        headers: dict[str, str],
        client: httpx.AsyncClient,
        etag: str | None,
    ) -> tuple[list[RawItem], str | None]:
        url = f"{GITHUB_API_BASE}/repos/{repo}/releases"
        if etag:
            headers = {**headers, "If-None-Match": etag}
        try:
            response = await request_with_retry(
                lambda: client.get(url, params={"per_page": max_per_repo}, headers=headers)
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 304 and etag:
                return [], exc.response.headers.get("ETag", etag)
            raise
        payload = response.json()
        if not isinstance(payload, list):
            raise ValueError("Expected a list of GitHub releases")

        items: list[RawItem] = []
        for rel in payload:
            if rel.get("draft"):
                continue
            html_url = str(rel.get("html_url") or "").strip()
            tag_name = str(rel.get("tag_name") or "").strip()
            rel_name = str(rel.get("name") or tag_name).strip()
            if not html_url or not rel_name:
                continue

            body = str(rel.get("body") or "").strip()
            summary = clean_text(body)[:500]
            author_login = str((rel.get("author") or {}).get("login") or "").strip()
            published = parse_datetime(rel.get("published_at") or rel.get("created_at"))

            items.append(
                RawItem(
                    source_id=source_id,
                    source_type=SourceType.GITHUB_RELEASES,
                    external_id=f"{repo}@{tag_name or rel.get('id')}",
                    url=html_url,
                    title=f"{repo} {rel_name}",
                    summary=summary,
                    content=body,
                    authors=[author_login] if author_login else [],
                    tags=[repo, "release", *(["prerelease"] if rel.get("prerelease") else [])],
                    published_at=published,
                    extra={"repo": repo, "tag_name": tag_name},
                )
            )
        return items, response.headers.get("ETag")
