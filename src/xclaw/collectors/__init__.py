"""Async intelligence collectors."""

from xclaw.collectors.arxiv import ArxivCollector
from xclaw.collectors.base import BaseCollector
from xclaw.collectors.github import GitHubReleasesCollector
from xclaw.collectors.registry import CollectorRegistry, create_default_registry
from xclaw.collectors.rss import RSSCollector

__all__ = [
    "ArxivCollector",
    "BaseCollector",
    "CollectorRegistry",
    "GitHubReleasesCollector",
    "RSSCollector",
    "create_default_registry",
]
