"""Exercise streamed tool calls, bounded context, and the MCP stdio lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from xclaw.config import load_sources
from xclaw.models import DocumentRecord, SourceType
from xclaw.storage.db import Database
from xclaw.tools.knowledge import register_knowledge_tools
from xclaw.tools.registry import ToolRegistry


class ScriptedRouter:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    @asynccontextmanager
    async def stream(self, messages, **kwargs):
        from openai.types.chat import ChatCompletionChunk

        self.requests.append((list(messages), kwargs))

        async def chunks():
            for payload in next(self.replies):
                yield ChatCompletionChunk.model_validate(
                    {
                        "id": "test",
                        "created": 0,
                        "model": "model",
                        "object": "chat.completion.chunk",
                        **payload,
                    }
                )

        yield chunks()


def choice(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def call_chunks(name, arguments, call_id):
    return [
        choice(
            {
                "reasoning_content": "thinking",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": arguments[:5]},
                    }
                ],
            }
        ),
        choice(
            {"tool_calls": [{"index": 0, "function": {"arguments": arguments[5:]}}]}, "tool_calls"
        ),
        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}},
    ]


async def test_agent_repairs_tool_errors_and_keeps_whole_turns(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop

    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    doc = DocumentRecord(
        doc_id="doc-test",
        title="Tool use",
        source_type=SourceType.RSS,
        source_url="https://example.test",
        summary="",
        body_markdown="项目知识" * 2000,
        vault_path="notes/test.md",
    )
    db.upsert_document_with_chunks(doc, ["tool-use"])
    context = ContextManager(tmp_path / "outputs")
    tools = ToolRegistry()
    register_knowledge_tools(tools, db, tmp_path / "sources.yaml")
    context.register_tool(tools)

    model = ScriptedRouter(
        [
            call_chunks("get_document", '{"wrong":1}', "call_1"),
            call_chunks("get_document", '{"doc_id":"doc-test"}', "call_2"),
            [
                choice({"content": "Read ", "reasoning_content": "final thought"}),
                choice({"content": "it."}, "stop"),
            ],
            [choice({"content": "Follow-up"}, "stop")],
        ]
    )
    agent = AgentLoop(model, context)
    rendered = []
    first = await agent.run("Find the note", tools, on_text=rendered.append)
    assert first.text == "Read it."
    assert rendered == ["Read ", "it."]
    assert model.requests[0][1]["tools"][0]["function"]["name"] == "search_knowledge"
    assert model.requests[0][1]["max_tokens"] > 0
    invalid = json.loads(model.requests[1][0][-1]["content"])
    assert invalid["ok"] is False
    assert "doc_id" in invalid["error"]

    tool_result = model.requests[2][0][-1]
    assert tool_result["tool_call_id"] == "call_2"
    assert model.requests[2][0][-2]["reasoning_content"] == "thinking"
    assert len(tool_result["content"].encode()) < 2400
    folded = json.loads(tool_result["content"])
    original = next((tmp_path / "outputs").rglob("*.json")).read_text()
    assert json.loads(original)["result"]["body_markdown"] == doc.body_markdown

    page = await tools.call("read_tool_output", {"output_id": folded["output_id"], "limit": 2000})
    assert len(page["result"]["text"].encode()) <= 800
    assert page["result"]["next_offset"] == len(page["result"]["text"])
    assert context.fold(page) == json.dumps(page, ensure_ascii=False)
    assert (await tools.call("read_tool_output", {"output_id": "../xclaw"}))["ok"] is False

    await agent.run("What was it?", tools)
    assert model.requests[3][0][1]["content"] == "Find the note"
    assert model.requests[3][0][-2]["content"] == "Read it."
    assert any(message["role"] == "tool" for message in model.requests[3][0])
    assert all("reasoning_content" not in message for message in model.requests[3][0])
    context.cleanup()


async def test_agent_hydrates_copied_history_and_uses_custom_prompt(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop

    router = ScriptedRouter([[choice({"content": "New answer"}, "stop")]])
    history = [
        [
            {"role": "user", "content": "Old question"},
            {"role": "assistant", "content": "Old answer"},
        ]
    ]
    with ContextManager(tmp_path) as context:
        agent = AgentLoop(router, context, system_prompt="Custom prompt", initial_history=history)
        history[0][-1]["content"] = "Changed externally"
        assert (await agent.run("New question", ToolRegistry())).text == "New answer"
    assert len(history) == 1
    assert router.requests[0][0] == [
        {"role": "system", "content": "Custom prompt"},
        {"role": "user", "content": "Old question"},
        {"role": "assistant", "content": "Old answer"},
        {"role": "user", "content": "New question"},
    ]


async def test_agent_omits_empty_tool_list(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import MAX_COMPLETION_TOKENS, AgentLoop

    model = ScriptedRouter([[choice({"content": "Hello"}, "stop")]])
    reply = await AgentLoop(model, ContextManager(tmp_path)).run("Hi", ToolRegistry())
    assert reply.text == "Hello"
    assert "tools" not in model.requests[0][1]
    assert model.requests[0][1]["max_tokens"] == MAX_COMPLETION_TOKENS == 16384


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("-inf"), float("nan")])
def test_agent_validates_step_timeout(tmp_path: Path, timeout: float) -> None:
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop

    with (
        ContextManager(tmp_path) as context,
        pytest.raises(ValueError, match="step_timeout_seconds must be finite and positive"),
    ):
        AgentLoop(ScriptedRouter([]), context, step_timeout_seconds=timeout)


@pytest.mark.parametrize("stall_on_entry", [True, False])
async def test_agent_times_out_and_closes_stalled_stream(tmp_path: Path, stall_on_entry) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop, AgentStop

    entered = asyncio.Event()
    cleared = asyncio.Event()
    stall = asyncio.Event()

    class StalledRouter(ScriptedRouter):
        @asynccontextmanager
        async def stream(self, messages, **kwargs):
            async with super().stream(messages, **kwargs) as original:
                async def chunks():
                    async for chunk in original:
                        yield chunk
                    await stall.wait()

                try:
                    entered.set()
                    if stall_on_entry:
                        await stall.wait()
                    yield chunks()
                finally:
                    cleared.set()

    router = StalledRouter([[choice({"content": "Partial response"})]])
    rendered = []
    with ContextManager(tmp_path) as context:
        agent = AgentLoop(router, context, step_timeout_seconds=0.01)
        async with asyncio.timeout(1):
            with pytest.raises(AgentStop, match="^Model response timed out$"):
                await agent.run("Hi", ToolRegistry(), on_text=rendered.append)

    assert entered.is_set() and cleared.is_set()
    assert rendered == ([] if stall_on_entry else ["Partial response"])


@pytest.mark.parametrize("finalize", [True, False])
async def test_agent_final_step_after_tool_round(tmp_path: Path, finalize: bool) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop, AgentStop

    second = (
        [choice({"content": "The tool found an answer."}, "stop")]
        if finalize else call_chunks("lookup", "{}", "another_call")
    )
    model = ScriptedRouter([
        call_chunks("lookup", "{}", "lookup_call"),
        second,
        [choice({"content": "Follow-up answer."}, "stop")],
    ])
    tools = ToolRegistry()
    calls = []

    async def lookup(args):
        calls.append(args)
        return "Found an answer."

    tools.register_external("lookup", "Find an answer.", {"type": "object"}, lookup)
    with ContextManager(tmp_path) as context:
        agent = AgentLoop(model, context, max_steps=2, finalize_on_last_step=finalize)
        if finalize:
            reply = await agent.run("Find an answer.", tools)
            assert reply.text == "The tool found an answer."
            await agent.run("What did you find?", tools)
        else:
            with pytest.raises(AgentStop, match="^Maximum model steps reached$"):
                await agent.run("Find an answer.", tools)

    assert calls == [{}]
    first_messages, first_options = model.requests[0]
    final_messages, final_options = model.requests[1]
    assert first_options["tools"] == tools.schemas()
    assert final_messages[:2] == first_messages
    tool_result = final_messages[3]
    assert tool_result["tool_call_id"] == "lookup_call"
    assert json.loads(tool_result["content"])["result"] == "Found an answer."
    if finalize:
        assert "tools" not in final_options
        reminder = final_messages[-1]
        assert reminder["role"] == "user"
        assert "Answer the original question" in reminder["content"]
        follow_up_messages, follow_up_options = model.requests[2]
        assert reminder not in follow_up_messages
        assert follow_up_messages[-2]["content"] == "The tool found an answer."
        assert follow_up_options["tools"] == tools.schemas()
    else:
        assert final_options["tools"] == tools.schemas()
        assert final_messages[-1] == tool_result


async def test_output_cleanup_is_scoped_to_one_session(tmp_path: Path) -> None:
    from xclaw.agent.context import ContextManager

    root = tmp_path / "outputs"
    result = {"ok": True, "result": "sample" * 500}
    with ContextManager(root) as active:
        active.fold(result)
        other_file = next(root.rglob("*.json"))
        with ContextManager(root) as closing:
            closing.fold(result)
            registry = ToolRegistry()
            closing.register_tool(registry)
            own_files = set(root.rglob("*.json")) - {other_file}
            assert len(own_files) == 1
        assert set(root.rglob("*.json")) == {other_file}
        file = own_files.pop()
        assert not file.parent.exists()
        response = await registry.call("read_tool_output", {"output_id": file.stem})
        assert response["ok"] is False
        closing.cleanup()
        assert other_file.is_file()
    assert not list(root.iterdir())


def test_stale_cleanup_skips_live_sessions_and_unowned_paths(tmp_path: Path) -> None:
    pytest.importorskip("fcntl")
    from xclaw.agent.context import ContextManager

    root = tmp_path / "outputs"
    with ContextManager(root) as active:
        active.fold({"ok": True, "result": "sample" * 500})
        live = next(root.iterdir())
        crashed = root / "xclaw-session-crashed"
        crashed.mkdir()
        (crashed / ".active").write_bytes((live / ".active").read_bytes())
        (crashed / "output.json").write_text("{}")

        unrelated = root / "xclaw-session-unrelated"
        unrelated.mkdir()
        (unrelated / ".active").write_bytes(b"unknown marker")
        outside = tmp_path / "unrelated"
        outside.mkdir()
        (root / "xclaw-session-link").symlink_to(outside, target_is_directory=True)
        old = time.time() - 120
        for directory in (live, crashed, unrelated):
            os.utime(directory, (old, old))

        assert active.cleanup_stale(60) == 1
        assert not crashed.exists()
        assert live.exists()
        assert unrelated.exists()
        assert outside.exists()
        assert (root / "xclaw-session-link").is_symlink()


async def test_agent_stops_repeated_calls_and_checks_budget_before_model(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.agent.context import ContextManager
    from xclaw.agent.loop import AgentLoop, AgentStop

    model = ScriptedRouter(
        [
            call_chunks("missing", '{"a":1,"b":2}', "call_1"),
            call_chunks("missing", '{"b":2,"a":1}', "call_2"),
            call_chunks("missing", '{"a": 1, "b": 2}', "call_3"),
        ]
    )
    tools = ToolRegistry()
    context = ContextManager(tmp_path)
    with pytest.raises(AgentStop, match="identical tool calls"):
        await AgentLoop(model, context).run("Question", tools)
    assert "Repeated tool call" in model.requests[-1][0][-1]["content"]

    with pytest.raises(AgentStop, match="before the next model request"):
        await AgentLoop(model, context, token_budget=100).run("Question", tools)
    assert len(model.requests) == 3

    capped = ScriptedRouter([call_chunks("missing", "{}", "call_1")])
    with pytest.raises(AgentStop, match="Maximum model steps"):
        await AgentLoop(capped, context, max_steps=1).run("Question", tools)


async def test_knowledge_source_override_survives_sync(tmp_path: Path) -> None:
    cfg = tmp_path / "sources.yaml"
    cfg.write_text("sources: [{id: blog, name: Blog, type: rss}]", encoding="utf-8")
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    registry = ToolRegistry()
    register_knowledge_tools(registry, db, cfg)
    await registry.call("manage_sources", {"action": "disable", "source_id": "blog"})
    assert db.upsert_source(load_sources(cfg)[0]) is False
    listed = await registry.call("manage_sources", {})
    assert listed["result"][0]["enabled"] is False
    await registry.call("manage_sources", {"action": "reset", "source_id": "blog"})
    assert db.upsert_source(load_sources(cfg)[0]) is True


async def test_mcp_tool_discovery_and_config_reload(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from xclaw.tools.mcp import _model_tool_name, load_mcp_tools

    long_names = ["lookup_" + "a" * 65 + suffix for suffix in ("_one", "_two")]
    script = tmp_path / "server.py"
    script.write_text(
        "from mcp.server import MCPServer\n"
        "server = MCPServer('demo', log_level='ERROR')\n"
        "@server.tool()\n"
        "def echo(text: str) -> str:\n"
        "    return f'echo: {text}'\n"
        f"@server.tool(name={long_names[0]!r})\n"
        "def first() -> str:\n"
        "    return 'first'\n"
        f"@server.tool(name={long_names[1]!r})\n"
        "def second() -> str:\n"
        "    return 'second'\n"
        "server.run()\n",
        encoding="utf-8",
    )
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps({"servers": {"demo": {"command": sys.executable, "args": [str(script)]}}}),
        encoding="utf-8",
    )
    registry = ToolRegistry()
    async with load_mcp_tools(registry, path, timeout=10):
        assert registry.schemas()[0]["function"]["name"] == "mcp_demo_echo"
        response = await registry.call("mcp_demo_echo", {"text": "hello"})
        assert response["ok"] is True
        assert "echo: hello" in json.dumps(response["result"])
        aliases = [_model_tool_name("demo", name) for name in long_names]
        assert len(set(aliases)) == 2
        assert all(len(name) <= 64 for name in aliases)
        assert set(aliases) <= {tool["function"]["name"] for tool in registry.schemas()}
        for alias, expected in zip(aliases, ["first", "second"], strict=True):
            result = await registry.call(alias, {})
            assert result["ok"] is True
            assert expected in json.dumps(result["result"])

    path.write_text("{}", encoding="utf-8")
    reloaded = ToolRegistry()
    async with load_mcp_tools(reloaded, path, timeout=10):
        assert reloaded.schemas() == []
