"""Track C exercises production trajectories with offline transport fixtures."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, get_args
from unittest.mock import patch

import httpx
from openai.types.chat import ChatCompletionChunk
from pydantic import BaseModel, ConfigDict, JsonValue

from xclaw.agent.context import ContextManager
from xclaw.agent.loop import AgentLoop, AgentStop
from xclaw.channels import feishu
from xclaw.config import FEISHU_DIGEST_CHAT_KEY, Settings
from xclaw.evals.common import EvalMode, fraction, read_jsonl
from xclaw.models import SynthesizedNote
from xclaw.pipeline.ingest import MANUAL_SOURCE_ID, IngestError, fetch_url_content
from xclaw.pipeline.watchlist import compute_next_run
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault
from xclaw.tools.registry import ToolRegistry
from xclaw.tools.web import register_web_tools

Category = Literal[
    "ssrf_guardrails",
    "url_and_post_parsing",
    "admin_isolation",
    "schedule_engine",
    "agent_trajectories",
]
CATEGORIES = get_args(Category)
_PUBLIC_IP = "93.184.216.34"
_PAGE_TITLE = "Offline fixture page"
_PAGE_BODY = "This guide explains checkpoint recovery."
_CHAT = "fixture-chat"
_SENDER = "fixture-user"


class TrajectoryCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: Category
    inputs: dict[str, JsonValue]
    expected: dict[str, JsonValue]


class CaseOutcome(BaseModel):
    id: str
    category: Category
    passed: bool
    expected: dict[str, JsonValue]
    observed: dict[str, JsonValue] | None = None
    error: str | None = None


class CaseMetrics(BaseModel):
    total: int
    passed: int
    pass_rate: float


class TrajectoryReport(BaseModel):
    overall: CaseMetrics
    by_category: dict[Category, CaseMetrics]
    cases: list[CaseOutcome]


def load_trajectories() -> list[TrajectoryCase]:
    return read_jsonl("track_c_trajectories.jsonl", TrajectoryCase)


class _OfflineNetwork:
    def __init__(self):
        self.requests: list[str] = []
        self.dns_hosts: list[str] = []
        self.unexpected: list[str] = []
        self.redirect_to: str | None = None

    def resolve(self, host, port, *, type):
        self.dns_hosts.append(host)
        if host not in {"example.test", "redirect.example.test"} or type != socket.SOCK_STREAM:
            self.unexpected.append(f"DNS lookup for {host}")
            raise OSError("Unexpected fixture DNS lookup")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_PUBLIC_IP, port))]

    async def send(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        self.requests.append(host)
        if (
            request.method != "GET"
            or request.url.host != _PUBLIC_IP
            or host not in {"example.test", "redirect.example.test"}
        ):
            self.unexpected.append(f"HTTP {request.method} for {host}")
            return httpx.Response(502)
        if host == "redirect.example.test" and self.redirect_to:
            return httpx.Response(302, headers={"Location": self.redirect_to})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=f"<title>{_PAGE_TITLE}</title><p>{_PAGE_BODY}</p>",
        )

    def reject_sync_http(self, request: httpx.Request) -> httpx.Response:
        self.unexpected.append(f"Synchronous HTTP for {request.url.host}")
        return httpx.Response(502)


class _Router:
    def __init__(self, reply: Callable[[dict], tuple[dict, str]] | None = None):
        self.reply = reply
        self.requests: list[tuple[list[dict], dict]] = []

    @asynccontextmanager
    async def stream(self, messages, **options):
        self.requests.append((list(messages), options))
        delta, finish = self.reply(options) if self.reply else _answer("Fixture answer.")

        async def chunks():
            yield ChatCompletionChunk.model_validate(
                {
                    "id": "fixture",
                    "created": 0,
                    "model": "fixture",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
            )

        yield chunks()

    async def complete_structured(self, messages, schema, **_options):
        if schema is not SynthesizedNote:
            raise ValueError(f"Unexpected response schema {schema.__name__}")
        page = json.loads(messages[-1]["content"])["representative"]
        return schema(
            title=page["title"],
            summary=_PAGE_BODY,
            key_takeaways=[_PAGE_BODY],
            technical_analysis=_PAGE_BODY,
            comparison_with_existing="",
            related_doc_ids=[],
            tags=["fixture"],
        )


def _answer(text: str) -> tuple[dict, str]:
    return {"content": text}, "stop"


def _call(name: str, **arguments) -> tuple[dict, str]:
    return {
        "tool_calls": [
            {
                "index": 0,
                "id": "fixture-call",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ]
    }, "tool_calls"


class _Messenger:
    def __init__(self):
        self.texts: list[str] = []
        self.cards: list[dict] = []

    def reply_text(self, _message_id, text):
        self.texts.append(text)

    def reply_card(self, _message_id, card):
        self.cards.append(card)

    def send_card(self, _chat_id, card):
        self.cards.append(card)


class _FixtureSettings(Settings):
    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (init_settings,)


class _Workspace:
    def __init__(self, root: Path):
        # Construct from defaults so shell environment and .env cannot affect fixture behavior.
        self.settings = _FixtureSettings(
            data_dir=root / "data",
            vault_dir=root / "vault",
            sources_config=root / "sources.yaml",
            profile_path=root / "profile.md",
        )
        self.settings.sources_config.write_text(
            "sources:\n  - id: demo\n    name: Demo\n    type: rss\n", encoding="utf-8"
        )
        self.db = Database(self.settings.db_path)
        self.db.init_schema()
        self.network = _OfflineNetwork()
        self.vault = MarkdownVault(self.settings.vault_dir)
        self.messenger = _Messenger()

    def bot(self, router: _Router) -> feishu.FeishuBotService:
        return feishu.FeishuBotService(
            self.db, self.settings, self.messenger, router=router, vault=self.vault
        )

    def web_tools(self) -> ToolRegistry:
        registry = ToolRegistry()
        register_web_tools(
            registry, db=self.db, settings=self.settings, router=_Router(), vault=self.vault
        )
        return registry


async def _ssrf_guardrails(workspace: _Workspace, url: str, redirect_to: str | None = None) -> dict:
    network = workspace.network
    network.redirect_to = redirect_to
    try:
        page = await fetch_url_content(url, settings=workspace.settings)
    except IngestError as error:
        result = {"error": str(error)}
    else:
        result = {"url": page.url, "title": page.title}
    return {**result, "dns_hosts": network.dns_hosts, "http_hosts": network.requests}


async def _url_and_post_parsing(workspace: _Workspace, message_type: str, payload: dict) -> dict:
    text = feishu._extract_feishu_message_text(message_type, json.dumps(payload))
    router = _Router()
    bot = workspace.bot(router)
    handled = await bot.handle_text_message(chat_id=_CHAT, message_id="parse", text=text or "")
    await asyncio.gather(*bot._background_tasks)
    with workspace.db.connect() as conn:
        archived = [
            row["source_url"]
            for row in conn.execute(
                """
                SELECT d.source_url FROM documents d JOIN raw_items r ON r.id = d.raw_item_id
                WHERE r.source_id = ? ORDER BY d.doc_id
                """,
                (MANUAL_SOURCE_ID,),
            )
        ]
    return {
        "handled": handled,
        "text": text,
        "agent_input": [messages[-1]["content"] for messages, _ in router.requests],
        "archived": archived,
        "cards": len(workspace.messenger.cards),
        "http_hosts": workspace.network.requests,
    }


async def _admin_isolation(
    workspace: _Workspace, allowlist: str, sender: str, command: str
) -> dict:
    workspace.settings.feishu_admin_open_ids = allowlist
    bot = workspace.bot(_Router())
    await bot.handle_text_message(
        chat_id=_CHAT, message_id="admin", text=command, sender_open_id=sender
    )
    db = workspace.db
    return {
        "reply": workspace.messenger.texts,
        "bound_chat": db.get_app_setting(FEISHU_DIGEST_CHAT_KEY),
        "overrides": db.get_source_enabled_overrides(),
        "custom_sources": {source.id: source.params for source in db.list_custom_sources()},
    }


async def _schedule_engine(
    _workspace: _Workspace, kind: str, value: str, timezone: str, after: str
) -> dict:
    reference = datetime.fromisoformat(after)
    try:
        result = compute_next_run(kind, value, timezone, after=reference)
    except ValueError as error:
        return {"error": str(error)}
    return {"next_run_at": result.isoformat()}


async def _fresh_search_prompt(workspace: _Workspace, question: str) -> dict:
    workspace.settings.tavily_api_key = "fixture-tavily"
    workspace.settings.bocha_api_key = "fixture-bocha"
    router = _Router()
    await workspace.bot(router).handle_text_message(
        chat_id=_CHAT, message_id="prompt", text=question, sender_open_id=_SENDER
    )
    prompt = router.requests[0][0][0]["content"]
    return {
        "backend": next(
            (line for line in prompt.splitlines() if line.startswith("当前实时搜索后端：")), ""
        ),
        "rejects_stale_claims": "严禁依据先前对话声称工具不可用、API 密钥未配置或没有新动态。"
        in prompt,
        "requires_fresh_tool_call": (
            "必须在本轮实际调用 web_search、github_repo_updates 或 search_knowledge 后再回答。"
            in prompt
        ),
    }


async def _finalize(workspace: _Workspace, question: str, url: str) -> dict:
    router = _Router(
        lambda options: _call("read_url", url=url) if "tools" in options else _answer(_PAGE_BODY)
    )
    with ContextManager(workspace.settings.data_dir / "tool_outputs") as context:
        agent = AgentLoop(router, context, max_steps=2, finalize_on_last_step=True)
        try:
            reply = await agent.run(question, workspace.web_tools())
        except AgentStop as error:
            return {"error": str(error)}
    (_, initial_options), (final_messages, final_options) = router.requests
    tools = [
        json.loads(message["content"]) for message in final_messages if message["role"] == "tool"
    ]
    return {
        "answer": reply.text,
        "first_step_has_read_url": any(
            tool["function"]["name"] == "read_url" for tool in initial_options.get("tools", [])
        ),
        "last_step_has_tools": "tools" in final_options,
        "finalization_prompt": "Answer the original question now" in final_messages[-1]["content"],
        "tool_titles": [result.get("result", {}).get("title") for result in tools],
        "http_hosts": workspace.network.requests,
    }


async def _read_only(workspace: _Workspace, url: str) -> dict:
    db = workspace.db
    vault_dir = workspace.settings.vault_dir
    vault_dir.mkdir()
    corpus = vault_dir / "existing.md"
    corpus.write_text("# Existing note\n", encoding="utf-8")
    with db.connect() as conn:
        before = list(conn.iterdump())
    before_files = {path: path.read_bytes() for path in vault_dir.rglob("*") if path.is_file()}
    # Watch successful SQL writes even if a later statement restores the original state.
    with (
        db.connect() as observer,
        patch.object(
            workspace.vault, "write_document", wraps=workspace.vault.write_document
        ) as write_document,
    ):
        version = observer.execute("PRAGMA data_version").fetchone()[0]
        result = await workspace.web_tools().call("read_url", {"url": url})
        version_changed = observer.execute("PRAGMA data_version").fetchone()[0] != version
    with db.connect() as conn:
        changed = list(conn.iterdump()) != before
    after_files = {path: path.read_bytes() for path in vault_dir.rglob("*") if path.is_file()}
    return {
        "ok": result["ok"],
        "title": result.get("result", {}).get("title"),
        "content": result.get("result", {}).get("content"),
        "db_changed": changed or version_changed,
        "vault_changed": write_document.called or before_files != after_files,
        "http_hosts": workspace.network.requests,
    }


async def _memory_after_clear(workspace: _Workspace, question: str, fact: str) -> dict:
    replies = iter([_call("remember_fact", content=fact), _answer("Saved.")])
    bot = workspace.bot(_Router(lambda _options: next(replies)))
    await bot.handle_text_message(
        chat_id=_CHAT, message_id="remember", text=question, sender_open_id=_SENDER
    )
    history_before = len(workspace.db.list_recent_chat_messages(_CHAT))
    await bot.handle_text_message(
        chat_id=_CHAT, message_id="clear", text="/clear", sender_open_id=_SENDER
    )
    history_after = len(workspace.db.list_recent_chat_messages(_CHAT))
    memories = workspace.db.list_user_memories(_SENDER)
    router = _Router()
    await workspace.bot(router).handle_text_message(
        chat_id=_CHAT,
        message_id="recall",
        text="What did I ask you to remember?",
        sender_open_id=_SENDER,
    )
    return {
        "history_before_clear": history_before,
        "history_after_clear": history_after,
        "memories": [row["content"] for row in memories],
        "fact_in_follow_up_prompt": fact in router.requests[0][0][0]["content"],
    }


async def _invalid_repo(workspace: _Workspace, repo: str) -> dict:
    result = await workspace.web_tools().call("github_repo_updates", {"repo": repo})
    return {**result, "http_hosts": workspace.network.requests}


async def _agent_trajectories(workspace: _Workspace, action: str, **inputs: Any) -> dict:
    probe = {
        "fresh_search_prompt": _fresh_search_prompt,
        "finalize": _finalize,
        "read_only": _read_only,
        "memory_after_clear": _memory_after_clear,
        "invalid_repo": _invalid_repo,
    }[action]
    return await probe(workspace, **inputs)


async def _evaluate_case(case: TrajectoryCase, root: Path) -> CaseOutcome:
    workspace = _Workspace(root)
    probe = {
        "ssrf_guardrails": _ssrf_guardrails,
        "url_and_post_parsing": _url_and_post_parsing,
        "admin_isolation": _admin_isolation,
        "schedule_engine": _schedule_engine,
        "agent_trajectories": _agent_trajectories,
    }[case.category]
    observed = None
    error = None
    network = workspace.network
    try:
        with (
            patch.object(socket, "getaddrinfo", network.resolve),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", network.send),
            patch.object(httpx.HTTPTransport, "handle_request", network.reject_sync_http),
        ):
            observed = await probe(workspace, **case.inputs)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    if network.unexpected:
        error = "Unexpected transport activity: " + ", ".join(network.unexpected)
    return CaseOutcome(
        id=case.id,
        category=case.category,
        passed=error is None and observed == case.expected,
        expected=case.expected,
        observed=observed,
        error=error,
    )


def _metrics(cases: list[CaseOutcome]) -> CaseMetrics:
    passed = sum(case.passed for case in cases)
    return CaseMetrics(total=len(cases), passed=passed, pass_rate=fraction(passed, len(cases)))


async def run_trajectory_eval(
    mode: EvalMode = EvalMode.OFFLINE, sample: int | None = None
) -> TrajectoryReport:
    """Run independent cases in temporary workspaces and score observed behavior."""
    if EvalMode(mode) != EvalMode.OFFLINE:
        raise ValueError("Track C supports offline mode only.")
    if sample is not None and sample < 1:
        raise ValueError("Sample size must be positive.")
    cases = []
    for case in load_trajectories()[:sample]:
        with TemporaryDirectory(prefix="xclaw-trajectory-") as directory:
            cases.append(await _evaluate_case(case, Path(directory)))
    by_category = {
        category: _metrics([case for case in cases if case.category == category])
        for category in CATEGORIES
        if any(case.category == category for case in cases)
    }
    return TrajectoryReport(overall=_metrics(cases), by_category=by_category, cases=cases)
