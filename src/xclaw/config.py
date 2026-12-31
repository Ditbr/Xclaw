"""Application settings and YAML source loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from xclaw.models import SourceConfig, SourcesFile

if TYPE_CHECKING:
    from xclaw.storage.db import Database

PROFILE_OVERRIDE_KEY = "profile_override"
FEISHU_DIGEST_CHAT_KEY = "feishu_digest_chat_id"
QQ_DIGEST_CHAT_KEY = "qq_digest_chat_id"
ONEBOT_DIGEST_CHAT_KEY = "onebot_digest_chat_id"
FEISHU_REPLY_PREFIX_KEY = "feishu_reply_prefix"
QQ_REPLY_PREFIX_KEY = "qq_reply_prefix"
ONEBOT_REPLY_PREFIX_KEY = "onebot_reply_prefix"


def has_api_key(value: str) -> bool:
    return value.strip() not in {"", "your_api_key_here", "your_embedding_api_key_here"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="XCLAW_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Storage & config paths
    data_dir: Path = Field(default=Path("./data"))
    vault_dir: Path = Field(default=Path("./vault"))
    vault_git_remote: str = ""
    vault_git_branch: str = "main"
    checkpoint_retention_days: int = Field(default=14, ge=0)
    trace_retention_days: int = Field(default=90, ge=0)
    backup_git_remote: str = Field(default="", repr=False)
    backup_git_branch: str = "backup"
    backup_passphrase: str = Field(default="", repr=False)
    sources_config: Path = Field(default=Path("./config/sources.yaml"))
    profile_path: Path = Field(default=Path("./config/profile.md"))
    mcp_config: Path | None = None
    dashboard_token: str = ""
    dashboard_enable_actions: bool = False
    dashboard_napcat_url: str = ""
    dashboard_napcat_token: str = Field(default="", repr=False)
    dashboard_napcat_timeout_seconds: float = Field(
        default=10.0, gt=0, le=60.0, allow_inf_nan=False,
    )
    dashboard_offsite_backup_mode: Literal["disabled", "trigger", "script"] = "disabled"
    dashboard_offsite_backup_script: Path | None = None
    dashboard_offsite_backup_timeout_seconds: float = Field(
        default=60.0, gt=0, le=300.0, allow_inf_nan=False,
    )
    dashboard_chat_p95_warning_ms: float = Field(default=45_000.0, gt=0, allow_inf_nan=False)
    dashboard_llm_p95_warning_ms: float = Field(default=90_000.0, gt=0, allow_inf_nan=False)
    dashboard_alert_enabled: bool = True
    dashboard_alert_interval_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    dashboard_alert_grace_seconds: float = Field(default=60.0, ge=0.0, allow_inf_nan=False)
    dashboard_alert_cooldown_seconds: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    dashboard_alert_min_severity: Literal["warning", "critical"] = "warning"
    dashboard_alert_probe_endpoints: bool = True
    android_update_manifest_url: str = (
        "https://github.com/Ditbr/Xclaw/releases/download/android-latest/update-manifest.json"
    )
    android_update_mirrors: Annotated[list[str], NoDecode] = Field(default_factory=lambda: [
        "https://gh-proxy.org/", "https://hk.gh-proxy.org/", "https://cdn.gh-proxy.org/",
    ])
    android_update_cache_ttl_seconds: float = Field(
        default=300.0, ge=0.0, le=86400.0, allow_inf_nan=False,
    )
    android_update_proxy_url: str = Field(default="", repr=False)
    generated_artifact_max_age_days: int = Field(default=14, ge=1)
    generated_artifact_max_files: int = Field(default=50, ge=1)
    generated_artifact_max_total_mb: int = Field(default=100, ge=1)

    # LLM routing (OpenAI-compatible)
    llm_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    llm_max_retries: int = Field(default=1, ge=0, le=5)
    llm_structured_max_retries: int = Field(default=1, ge=0, le=3)
    llm_proxy_url: str = Field(default="", repr=False)
    llm_preserve_dedicated_proxy: bool = False
    l1_base_url: str = "https://api.deepseek.com/v1"
    l1_api_key: str = ""
    l1_model: str = "deepseek-chat"
    l1_input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    l1_cached_input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    l1_output_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    l2_base_url: str = "https://api.deepseek.com/v1"
    l2_api_key: str = ""
    l2_model: str = "deepseek-reasoner"
    l2_stream_structured: bool = True
    l2_input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    l2_cached_input_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    l2_output_usd_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    embed_base_url: str = "https://api.siliconflow.cn/v1"
    embed_api_key: str = ""
    embed_model: str = "BAAI/bge-m3"

    vision_base_url: str = "https://api.siliconflow.cn/v1"
    vision_api_key: str = ""
    vision_model: str = "Qwen/Qwen3-VL-30B-A3B-Instruct"
    vision_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)

    image_gen_base_url: str = ""
    image_gen_api_key: str = Field(default="", repr=False)
    image_gen_model: str = "qwen-image-2.1"
    image_edit_model: str = ""
    image_gen_proxy_url: str = Field(default="", repr=False)
    image_gen_timeout_seconds: float = Field(default=90.0, gt=0, allow_inf_nan=False)

    dedup_similarity_threshold: float = Field(default=0.86, gt=0, le=1)
    dedup_window_days: int = Field(default=7, ge=1)
    l1_min_score: float = Field(default=6.5, ge=0, le=10)
    l1_concurrency: int = Field(default=2, ge=1, le=16)
    l2_concurrency: int = Field(default=2, ge=1, le=8)
    l2_max_items: int = Field(default=8, ge=1)
    l2_candidate_window_days: int = Field(default=30, ge=1)
    arxiv_fulltext_enabled: bool = True
    arxiv_fulltext_max_chars: int = Field(default=16_000, ge=2_000, le=40_000)
    arxiv_fulltext_timeout_seconds: float = Field(default=12.0, gt=0, le=60.0, allow_inf_nan=False)
    arxiv_fulltext_failure_threshold: int = Field(default=3, ge=1, le=20)
    arxiv_fulltext_cooldown_seconds: float = Field(
        default=600.0, ge=0.0, le=3600.0, allow_inf_nan=False,
    )
    heartbeat_interval_minutes: int = Field(default=360, ge=1)

    # Hybrid retrieval (Stage 4)
    rrf_k: int = Field(default=60, ge=1)
    retrieval_time_decay_half_life_days: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    # A 5% maximum recency penalty fits below the 5/(60+6) rank-1 to rank-6 gap.
    retrieval_time_decay_weight: float = Field(default=0.05, ge=0.0, le=1.0, allow_inf_nan=False)
    retrieval_feedback_weight: float = Field(default=0.15, ge=0.0, le=0.5, allow_inf_nan=False)

    # Collector settings
    github_token: str = ""
    http_timeout_seconds: float = Field(default=20.0, gt=0, allow_inf_nan=False)
    outbound_proxy_url: str = Field(default="", repr=False)
    proxy_pool_ldy_url: str = Field(default="", repr=False)
    proxy_pool_claw_url: str = Field(default="", repr=False)
    proxy_pool_ldy_label: str = "灵动云代理池"
    proxy_pool_claw_label: str = "独角兽代理池"
    proxy_runtime_enabled: bool = False
    proxy_runtime_bin: str = "/usr/local/bin/sing-box"
    proxy_runtime_config_dir: Path | None = None
    proxy_pool_ldy_source: Path | None = Field(default=None, repr=False)
    proxy_pool_claw_source: Path | None = Field(default=None, repr=False)
    proxy_pool_ldy_listen: str = "0.0.0.0:18082"
    proxy_pool_claw_listen: str = "0.0.0.0:18083"
    proxy_runtime_dns_server: str = "223.5.5.5"
    proxy_runtime_lkg_dns_domain: str = Field(default="", repr=False)
    proxy_runtime_lkg_dns_upstreams: str = Field(default="", repr=False)
    proxy_runtime_lkg_dns_seed_file: Path | None = Field(default=None, repr=False)
    proxy_runtime_lkg_dns_tag: str = "ldy-node-dns"
    max_concurrent_collectors: int = 4
    collect_max_age_days: int = Field(default=30, ge=0)

    tavily_api_key: str = Field(default="", repr=False)
    bocha_api_key: str = ""
    web_search_timeout_seconds: float = Field(default=15.0, gt=0, allow_inf_nan=False)

    # Shared bot runtime
    bot_thread_pool_workers: int = Field(default=16, ge=4, le=64)
    chat_concurrency: int = Field(default=10, ge=1, le=64)

    # Feishu bot (Stage 4)
    feishu_transport: Literal["lite", "sdk"] = "lite"
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_default_chat_id: str = ""
    feishu_reply_prefix: str = ""
    feishu_admin_open_ids: str = ""

    # QQ Official Bot
    qq_app_id: str = ""
    qq_app_secret: str = Field(default="", repr=False)
    qq_sandbox: bool = False
    qq_admin_open_ids: str = ""
    qq_sanitize_urls: bool = True
    qq_progress_notice_seconds: float = Field(default=12.0, ge=0.0, allow_inf_nan=False)

    # OneBot v11 (personal QQ)
    onebot_mode: Literal["casual", "full"] = "casual"
    onebot_ws_url: str = ""
    onebot_access_token: str = Field(default="", repr=False)
    onebot_admin_user_ids: str = ""
    onebot_allowed_groups: str = ""
    onebot_allowed_users: str = ""
    onebot_plugin_paths: Annotated[list[str], NoDecode] = Field(default_factory=list)
    onebot_sanitize_urls: bool = False
    onebot_emoji_ack_enabled: bool = True
    onebot_emoji_ack_id: str = "128064"
    onebot_poke_reply_enabled: bool = True
    onebot_poke_cooldown_seconds: float = Field(
        default=15.0, ge=0.0, le=3600.0, allow_inf_nan=False,
    )
    onebot_long_reply_forward_threshold: int = Field(default=1200, ge=0, le=20_000)
    onebot_offline_alert_seconds: float = Field(default=30.0, ge=0.0, allow_inf_nan=False)
    onebot_alert_cooldown_seconds: float = Field(default=3600.0, ge=0.0, allow_inf_nan=False)

    # Optional PushPlus delivery for OneBot and dashboard alerts
    pushplus_token: str = Field(default="", repr=False)
    pushplus_topic: str = ""
    pushplus_channel: str = "wechat"

    @field_validator("android_update_mirrors", "onebot_plugin_paths", mode="before")
    @classmethod
    def parse_string_list(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if value.startswith("["):
                return json.loads(value)
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def tavily_api_keys(self) -> tuple[str, ...]:
        keys = map(str.strip, self.tavily_api_key.split(","))
        return tuple(dict.fromkeys(filter(has_api_key, keys)))

    @property
    def admin_open_id_set(self) -> frozenset[str]:
        return frozenset(filter(None, map(str.strip, self.feishu_admin_open_ids.split(","))))

    @property
    def qq_admin_open_id_set(self) -> frozenset[str]:
        return frozenset(filter(None, map(str.strip, self.qq_admin_open_ids.split(","))))

    @property
    def onebot_admin_user_id_set(self) -> frozenset[str]:
        return frozenset(filter(None, map(str.strip, self.onebot_admin_user_ids.split(","))))

    @property
    def onebot_allowed_group_set(self) -> frozenset[str]:
        return frozenset(filter(None, map(str.strip, self.onebot_allowed_groups.split(","))))

    @property
    def onebot_allowed_user_set(self) -> frozenset[str]:
        return frozenset(filter(None, map(str.strip, self.onebot_allowed_users.split(","))))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "xclaw.db"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "inbox").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "notes").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "digests").mkdir(parents=True, exist_ok=True)


def load_effective_profile(settings: Settings, db: Database | None = None) -> str:
    """Prefer a runtime override to the profile in the config directory."""
    if db is not None:
        override = db.get_app_setting(PROFILE_OVERRIDE_KEY)
        if override and override.strip():
            return override.strip()
    try:
        return settings.profile_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def load_sources(path: Path) -> list[SourceConfig]:
    """Load and validate intelligence sources from a YAML file."""
    if not path.exists():
        raise FileNotFoundError(f"Sources config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    parsed = SourcesFile.model_validate(raw)
    return parsed.sources


def load_effective_sources(path: Path, db: Database | None = None) -> list[SourceConfig]:
    """Merge runtime sources with the YAML configuration, which takes precedence."""
    sources = load_sources(path)
    if db is None:
        return sources
    yaml_ids = {source.id for source in sources}
    return sources + [
        source.model_copy(update={"public_url_only": True})
        for source in db.list_custom_sources()
        if source.id not in yaml_ids
    ]
