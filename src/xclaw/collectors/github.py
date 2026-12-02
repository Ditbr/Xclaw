"""Async GitHub Releases collector."""

from __future__ import annotations

import asyncio

import httpx

from xclaw.collectors.base import BaseCollector, clean_text, parse_datetime
from xclaw.models import RawItem, SourceConfig, SourceType

GITHUB_API_BASE = "https://api.github.com"


class GitHubReleasesCollector(BaseCollector):
    """Fetch recent releases for configured GitHub repositories."""

    def __init__(self, token: str = "") -> None:
        self.token = token.strip()

    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient
    ) -> list[RawItem]:
        repos: list[str] = list(source.params.get("repos", []))
        max_per_repo: int = int(source.params.get("max_per_repo", 5))

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "xclaw/0.1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        tasks = [
            self._fetch_repo(source.id, repo, max_per_repo, headers, client)
            for repo in repos
        ]
        results = await asyncio.gather(*tasks)
        items: list[RawItem] = []
        for batch in results:
            items.extend(batch)
        return items

    @staticmethod
    async def _fetch_repo(
        source_id: str,
        repo: str,
        max_per_repo: int,
        headers: dict[str, str],
        client: httpx.AsyncClient,
    ) -> list[RawItem]:
        url = f"{GITHUB_API_BASE}/repos/{repo}/releases"
        response = await client.get(url, params={"per_page": max_per_repo}, headers=headers)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            return []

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
        return items
