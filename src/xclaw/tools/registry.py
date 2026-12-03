"""Validate tool arguments and expose function schemas to the model."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionToolParam

Arguments = TypeVar("Arguments", bound=BaseModel)
ToolHandler = Callable[[dict[str, Any]], Awaitable[Any]]


class ToolError(ValueError):
    """A tool failure that can be reported to the model."""


@dataclass
class Tool:
    description: str
    schema: dict[str, Any]
    call: ToolHandler
    timeout: float | None = None


class ToolRegistry:
    def __init__(self, timeout: float = 20.0) -> None:
        self._tools: dict[str, Tool] = {}
        self._timeout = timeout

    def register(
        self,
        name: str,
        description: str,
        arguments: type[Arguments],
        handler: Callable[[Arguments], Awaitable[Any]],
        *,
        timeout: float | None = None,
    ) -> None:
        async def invoke(raw: dict[str, Any]) -> Any:
            try:
                parsed = arguments.model_validate(raw)
            except ValidationError as error:
                issues = error.errors(include_url=False, include_context=False, include_input=False)
                detail = ", ".join(
                    f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}" for issue in issues[:5]
                )
                raise ToolError(f"Invalid arguments: {detail}") from error
            return await handler(parsed)

        self.register_external(
            name, description, arguments.model_json_schema(), invoke, timeout=timeout
        )

    def register_external(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: ToolHandler,
        *,
        timeout: float | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise ValueError(f"Invalid tool name: {name!r}")
        if name in self._tools:
            raise ValueError(f"Duplicate tool name: {name}")
        if schema.get("type") != "object":
            raise ValueError(f"Tool {name} requires an object input schema")
        self._tools[name] = Tool(description, schema, handler, timeout)

    def schemas(self) -> list[ChatCompletionToolParam]:
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.description,
                    "parameters": tool.schema,
                },
            }
            for name, tool in self._tools.items()
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "error": f"Unknown tool: {name}"}
        try:
            result = await asyncio.wait_for(
                tool.call(arguments), timeout=tool.timeout or self._timeout
            )
            json.dumps(result, allow_nan=False)
        except ToolError as error:
            return {"ok": False, "error": str(error)}
        except TimeoutError:
            return {"ok": False, "error": f"{name} timed out"}
        except Exception as error:
            return {"ok": False, "error": f"{name} failed ({type(error).__name__})"}
        return {"ok": True, "result": result}
