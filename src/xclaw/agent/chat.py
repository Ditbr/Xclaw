"""Rich terminal frontend for the async agent."""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path

from openai import APIError
from rich.console import Console
from rich.control import strip_control_codes

from xclaw.agent.context import ContextManager
from xclaw.agent.loop import AgentLoop, AgentStop
from xclaw.config import Settings
from xclaw.llm.embeddings import configured_embeddings
from xclaw.llm.router import ModelRouter, ModelTier
from xclaw.storage.db import Database
from xclaw.tools.knowledge import register_knowledge_tools
from xclaw.tools.mcp import MCPConfigError, load_mcp_tools
from xclaw.tools.registry import ToolRegistry
from xclaw.tools.web import register_web_tools


async def run_chat(
    settings: Settings,
    db: Database,
    console: Console,
    *,
    ask: str | None,
    tier: ModelTier,
    max_steps: int,
    token_budget: int,
    mcp_config: Path | None,
) -> int:
    output_started = False

    def finish_line() -> None:
        nonlocal output_started
        if output_started:
            console.print()
            output_started = False

    def show_text(text: str) -> None:
        nonlocal output_started
        console.print(
            strip_control_codes(text), end="", markup=False, highlight=False, soft_wrap=True
        )
        output_started = True

    def show_tool(name: str, status: str) -> None:
        finish_line()
        console.print(
            strip_control_codes(f"Tool {name} · {status}"),
            style="dim",
            markup=False,
            highlight=False,
        )

    async with AsyncExitStack() as stack:
        context = stack.enter_context(ContextManager(settings.data_dir / "tool_outputs"))
        context.cleanup_stale(max_age_seconds=24 * 60 * 60)
        router = await stack.enter_async_context(ModelRouter(settings, db))
        provider = await stack.enter_async_context(configured_embeddings(settings, db))
        agent = AgentLoop(
            router, context, tier=tier, max_steps=max_steps, token_budget=token_budget
        )
        while True:
            try:
                question = ask if ask is not None else console.input("[bold cyan]You › [/]")
            except EOFError:
                return 0
            question = question.strip()
            if question in {"/exit", "/quit"}:
                return 0
            if not question:
                if ask is not None:
                    console.print("Enter a question.", style="yellow")
                    return 1
                continue

            registry = ToolRegistry(timeout=settings.http_timeout_seconds)
            register_knowledge_tools(
                registry, db, settings.sources_config, settings=settings, provider=provider
            )
            register_web_tools(
                registry, db=db, settings=settings, router=router, embed_provider=provider
            )
            context.register_tool(registry)
            try:
                async with load_mcp_tools(
                    registry, mcp_config, timeout=settings.http_timeout_seconds
                ):
                    await agent.run(question, registry, on_text=show_text, on_tool=show_tool)
            except (AgentStop, APIError, MCPConfigError, ValueError) as error:
                detail = (
                    f"Model request failed: {type(error).__name__}"
                    if isinstance(error, APIError)
                    else str(error)
                )
                finish_line()
                console.print(detail, style="yellow", markup=False, highlight=False)
                if ask is not None:
                    return 1
            finally:
                finish_line()
            if ask is not None:
                return 0
