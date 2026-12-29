"""Shared outbound proxy selection for Xclaw network operations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from sqlite3 import OperationalError
from typing import Literal

from pydantic import BaseModel, ConfigDict

from xclaw.config import Settings
from xclaw.proxy_runtime import (
    RuntimeStatus,
    disabled_runtime_status,
    managed_pool_endpoint,
    pool_label,
)
from xclaw.storage.db import Database

NETWORK_POLICY_KEY = "outbound_proxy_pool"
ProxyPool = Literal["direct", "ldy", "claw"]
PROXY_POOLS: tuple[ProxyPool, ...] = ("direct", "ldy", "claw")


class NetworkPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pool: ProxyPool


@dataclass(frozen=True)
class OutboundRoute:
    pool: ProxyPool | None
    proxy_url: str = ""
    trust_env: bool = True

    @property
    def cache_key(self) -> str:
        return self.pool or "legacy"

    @property
    def selected(self) -> bool:
        return self.pool is not None

    @property
    def is_http_proxy(self) -> bool:
        return self.proxy_url.startswith(("http://", "https://"))

    def client_kwargs(
        self, *, legacy_proxy_url: str = "", legacy_trust_env: bool = True,
    ) -> dict[str, object]:
        if self.selected:
            return {"proxy": self.proxy_url or None, "trust_env": False}
        options: dict[str, object] = {} if legacy_trust_env else {"trust_env": False}
        if legacy_proxy_url.strip():
            options["proxy"] = legacy_proxy_url.strip()
        return options


def load_proxy_pool(db: Database | None) -> ProxyPool | None:
    if db is None or not db.db_path.exists():
        return None
    try:
        value = db.get_app_setting(NETWORK_POLICY_KEY)
    except OperationalError as error:
        if "no such table" not in str(error):
            raise
        return None
    if value is None:
        return None
    if value not in PROXY_POOLS:
        raise ValueError("Invalid stored outbound proxy pool")
    return value


def pool_endpoint(settings: Settings, pool: ProxyPool) -> str:
    if pool == "direct":
        return ""
    return (
        settings.proxy_pool_ldy_url if pool == "ldy" else settings.proxy_pool_claw_url
    ).strip() or managed_pool_endpoint(settings, pool)


def llm_uses_dedicated_proxy(settings: Settings) -> bool:
    return bool(settings.llm_preserve_dedicated_proxy and settings.llm_proxy_url.strip())


def resolve_outbound_route(settings: Settings, db: Database | None) -> OutboundRoute:
    pool = load_proxy_pool(db)
    if pool is None:
        return OutboundRoute(None)
    endpoint = pool_endpoint(settings, pool)
    if pool != "direct" and not endpoint:
        raise ValueError(f"Proxy pool {pool} is not configured")
    return OutboundRoute(pool, endpoint, trust_env=False)


async def resolve_outbound_route_async(
    settings: Settings, db: Database | None,
) -> OutboundRoute:
    return await asyncio.to_thread(resolve_outbound_route, settings, db)


def network_policy_payload(
    settings: Settings, db: Database, runtime_status: RuntimeStatus | None = None,
) -> dict[str, object]:
    pool = load_proxy_pool(db)
    return {
        "pool": pool,
        "using_legacy_defaults": pool is None,
        "options": [
            {"id": item, "available": item == "direct" or bool(pool_endpoint(settings, item))}
            for item in PROXY_POOLS
        ],
        "pool_labels": {
            "direct": "不使用代理（直连）",
            "ldy": pool_label(settings, "ldy"),
            "claw": pool_label(settings, "claw"),
        },
        "llm_uses_dedicated_proxy": llm_uses_dedicated_proxy(settings),
        "runtime": (
            disabled_runtime_status(settings) if runtime_status is None else runtime_status
        ),
    }
