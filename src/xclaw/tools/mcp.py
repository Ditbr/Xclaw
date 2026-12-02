"""Discover configured MCP stdio tools for one chat turn."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any

import yaml
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from xclaw.tools.registry import ToolError, ToolHandler, ToolRegistry

ServerName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,20}$")]


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: Annotated[str, Field(min_length=1)]
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict, repr=False)
    tools: list[str] | None = None


class MCPConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    servers: dict[ServerName, ServerConfig] = Field(default_factory=dict)


class MCPConfigError(ValueError):
    """A configured MCP server could not be loaded."""


def _model_tool_name(server_name: str, tool_name: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9_-]", "_", tool_name)
    base = f"mcp_{server_name}_{sanitized}"
    if len(base) <= 64 and sanitized == tool_name:
        return base
    digest = sha256(f"{server_name}\0{tool_name}".encode()).hexdigest()[:12]
    return f"{base[:51]}_{digest}"


def _handler(session: ClientSession, name: str) -> ToolHandler:
    async def call(arguments: dict[str, Any]) -> Any:
        result = await session.call_tool(name, arguments=arguments)
        if not isinstance(result, types.CallToolResult):
            raise ToolError("MCP tool returned an unsupported response")
        if result.is_error:
            details = next(
                (item.text for item in result.content if isinstance(item, types.TextContent)),
                "Server returned a tool error",
            )
            raise ToolError(details[:500])
        if result.structured_content is not None:
            return result.structured_content
        return [
            item.text if isinstance(item, types.TextContent) else {"type": item.type}
            for item in result.content
        ]

    return call


@asynccontextmanager
async def load_mcp_tools(
    registry: ToolRegistry, path: Path | None, *, timeout: float
) -> AsyncIterator[None]:
    """Reload the config for each turn and close child processes when it ends."""
    if path is None:
        yield
        return
    try:
        config = MCPConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (OSError, ValidationError, yaml.YAMLError) as error:
        raise MCPConfigError(
            f"Could not load MCP config {path} ({type(error).__name__})"
        ) from error

    stack = AsyncExitStack()
    try:
        for name, server in config.servers.items():
            try:
                params = StdioServerParameters(
                    command=server.command, args=server.args, env=server.env
                )
                read, write = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read, write))
                async with asyncio.timeout(timeout):
                    await session.initialize()
                    page = await session.list_tools()
                    cursors = set()
                    while True:
                        for tool in page.tools:
                            if server.tools is not None and tool.name not in server.tools:
                                continue
                            model_name = _model_tool_name(name, tool.name)
                            registry.register_external(
                                model_name,
                                tool.description or tool.name,
                                tool.input_schema,
                                _handler(session, tool.name),
                            )
                        cursor = page.next_cursor
                        if cursor is None:
                            break
                        if cursor in cursors:
                            raise ValueError("Server repeated its tool list cursor")
                        cursors.add(cursor)
                        page = await session.list_tools(
                            params=types.PaginatedRequestParams(cursor=cursor)
                        )
            except Exception as error:
                raise MCPConfigError(
                    f"MCP server {name} failed discovery ({type(error).__name__})"
                ) from error
        yield
    finally:
        await stack.aclose()
