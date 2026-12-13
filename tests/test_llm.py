"""Regression test for model routing and trace accounting across provider retries."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from xclaw.config import Settings
from xclaw.storage.db import Database


class Score(BaseModel):
    score: int


async def test_model_router_retries_validates_and_records_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request))
            if request.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": "Hello ",
                                    "reasoning_content": "thinking",
                                },
                            }
                        ]
                    },
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "content": "world",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "function": {
                                                "arguments": "{}",
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 30,
                            "completion_tokens": 10,
                            "total_tokens": 40,
                        },
                    },
                ]
                for event in events:
                    chunk = {
                        "id": "stream",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": request["model"],
                        **event,
                    }
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            status = 200
            if len(calls) == 1:
                status = 429
                response = {"error": {"message": "Retry"}}
            elif len(calls) == 4:
                status = 400
                response = {"error": {"message": "Rejected"}}
            else:
                content = (
                    '```json\n{"score": 7}\n```' if len(calls) == 2 else '{"score": "invalid"}'
                )
                response = {
                    "id": "test",
                    "object": "chat.completion",
                    "created": 0,
                    "model": request["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": content},
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                }
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "0.01")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        host = f"http://127.0.0.1:{server.server_port}"
        settings = Settings(
            llm_proxy_url="",
            llm_structured_max_retries=0,
            l1_base_url=f"{host}/fast",
            l1_api_key="test",
            l1_model="fast-model",
            l1_input_usd_per_million=1.0,
            l1_output_usd_per_million=2.0,
            l2_base_url=f"{host}/strong",
            l2_api_key="test",
            l2_model="strong-model",
            l2_input_usd_per_million=None,
            l2_output_usd_per_million=None,
        )
        messages = [{"role": "user", "content": "Score this item."}]
        tools = [{"type": "function", "function": {"name": "search_knowledge"}}]
        try:
            async with ModelRouter(settings, db) as router:
                score = await router.complete_structured(
                    messages, Score, run_id="test-run", response_format={"type": "json_object"}
                )
                assert score.score == 7
                with pytest.raises(ValidationError):
                    await router.complete_structured(messages, Score, tier="strong")
                with pytest.raises(sdk.BadRequestError):
                    await router.complete(
                        messages, tier="strong", tools=tools, tool_choice="auto", temperature=0.3
                    )
                async with router.stream(messages, tools=tools) as chunks:
                    parts = [chunk async for chunk in chunks]
                deltas = [choice.delta for chunk in parts for choice in chunk.choices]
                assert "".join(delta.content or "" for delta in deltas) == "Hello world"
                assert deltas[1].tool_calls[0].function.arguments == "{}"
                assert deltas[0].model_extra["reasoning_content"] == "thinking"
                async with router.stream(messages, include_usage=False) as chunks:
                    await anext(chunks)
        finally:
            server.shutdown()
            thread.join()

    assert [path for path, _ in calls] == [
        "/fast/chat/completions",
        "/fast/chat/completions",
        "/strong/chat/completions",
        "/strong/chat/completions",
        "/fast/chat/completions",
        "/fast/chat/completions",
    ]
    assert calls[1][1]["messages"][0]["role"] == "system"
    assert '"score"' in calls[1][1]["messages"][0]["content"]
    assert calls[1][1]["response_format"] == {"type": "json_object"}
    assert calls[3][1]["tools"] == tools
    assert calls[3][1]["tool_choice"] == "auto"
    assert calls[3][1]["temperature"] == 0.3
    assert calls[4][1]["stream"] is True
    assert calls[4][1]["stream_options"] == {"include_usage": True}
    assert calls[4][1]["tools"] == tools
    assert "stream_options" not in calls[5][1]
    with db.connect() as conn:
        traces = conn.execute("SELECT * FROM traces ORDER BY id").fetchall()
    fast, strong, failed, streamed, interrupted = traces
    assert fast["run_id"] == "test-run"
    assert fast["model"] == "fast-model"
    assert (fast["prompt_tokens"], fast["completion_tokens"]) == (100, 20)
    assert fast["cost_usd"] == pytest.approx(0.00014)
    assert strong["model"] == "strong-model"
    assert json.loads(strong["meta_json"])["cost_known"] is False
    assert strong["status"] == "invalid_output"
    assert strong["completion_tokens"] == 20
    assert failed["status"] == "error"
    assert streamed["status"] == "ok"
    assert streamed["span_name"] == "llm.stream"
    assert (streamed["prompt_tokens"], streamed["completion_tokens"]) == (30, 10)
    assert streamed["cost_usd"] == pytest.approx(0.00005)
    assert interrupted["status"] == "interrupted"
    assert json.loads(interrupted["meta_json"])["usage_reported"] is False


@pytest.fixture
def structured_provider(tmp_path, monkeypatch):
    sdk = pytest.importorskip("openai")
    from xclaw.llm import router as router_module

    monkeypatch.delenv("XCLAW_LLM_STRUCTURED_MAX_RETRIES", raising=False)
    provider = Mock()

    def make_client(**options):
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        return sdk.AsyncOpenAI(http_client=http_client, **options)

    monkeypatch.setattr(router_module, "AsyncOpenAI", make_client)
    db = Database(tmp_path / "structured.db")
    db.init_schema()

    def make_router(**options):
        settings = Settings(
            _env_file=None, llm_proxy_url="", llm_max_retries=0,
            l1_base_url="https://provider.test/v1", l1_api_key="test", **options,
        )
        return router_module.ModelRouter(settings, db)

    return make_router, provider, db


@pytest.mark.parametrize(
    ("tier", "cache_usage", "cached_rate", "expected_cached", "expected_cost"),
    [
        pytest.param(
            "fast", {"prompt_tokens_details": {"cached_tokens": 40}}, 0.5, 40, 0.00020,
            id="openai",
        ),
        pytest.param(
            "strong", {"prompt_cache_hit_tokens": 40}, 0.5, 40, 0.00020,
            id="deepseek",
        ),
        pytest.param(
            "fast", {"prompt_tokens_details": {"cached_tokens": 40}}, None, 40, 0.00026,
            id="no-cached-rate",
        ),
        pytest.param(
            "fast", {"prompt_tokens_details": {"cached_tokens": 150}}, 0.5, 100, 0.00011,
            id="clamped",
        ),
        pytest.param("fast", {}, 0.5, None, 0.00026, id="no-cache-usage"),
    ],
)
async def test_model_router_bills_cached_prompt_tokens(
    structured_provider, tier, cache_usage, cached_rate, expected_cached, expected_cost,
):
    make_router, provider, db = structured_provider
    provider.return_value = httpx.Response(200, json={
        "id": "cached-completion",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            **cache_usage,
        },
    })
    prefix = "l1" if tier == "fast" else "l2"
    async with make_router(l2_api_key="test", **{
        f"{prefix}_input_usd_per_million": 2.0,
        f"{prefix}_output_usd_per_million": 3.0,
        f"{prefix}_cached_input_usd_per_million": cached_rate,
    }) as router:
        await router.complete([], tier=tier)

    with db.connect() as conn:
        trace = conn.execute("SELECT * FROM traces").fetchone()
    assert (trace["prompt_tokens"], trace["completion_tokens"]) == (100, 20)
    assert trace["cost_usd"] == pytest.approx(expected_cost)
    metadata = json.loads(trace["meta_json"])
    assert metadata["cost_known"] is True
    if expected_cached is None:
        assert "cached_prompt_tokens" not in metadata
    else:
        assert metadata["cached_prompt_tokens"] == expected_cached


@pytest.mark.parametrize("invalid_count", ["40", True, -1])
def test_cached_prompt_tokens_ignores_invalid_counts(invalid_count):
    pytest.importorskip("openai")
    from openai.types import CompletionUsage
    from openai.types.completion_usage import PromptTokensDetails

    from xclaw.llm.router import _cached_prompt_tokens

    details = PromptTokensDetails()
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=20,
        total_tokens=120,
        prompt_tokens_details=details,
    )
    # Assign after construction to bypass the SDK's coercion.
    details.cached_tokens = invalid_count
    assert _cached_prompt_tokens(usage) == 0


def _structured_response(content: str | None) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": content},
        }],
    })


@pytest.mark.parametrize("content", [
    'Examples: ' + '{draft} ' * 8 + '```json\n{}\n```\nAnswer:\n```json\n{"score": 7}\n```\nDone.',
    'Draft {placeholder}: {"score": "wrong"}. Final answer: {"score": 7}. Done.',
])
async def test_complete_structured_extracts_embedded_json(structured_provider, content):
    make_router, provider, _ = structured_provider
    provider.return_value = _structured_response(content)
    async with make_router() as router:
        result = await router.complete_structured([], Score)
    assert result.score == 7
    provider.assert_called_once()


@pytest.mark.parametrize(("content", "error_type", "feedback"), [
    (
        '{"score": "' + 'x' * 2100 + '"}',
        "ValidationError",
        "score: Input should be a valid integer",
    ),
    (None, "StructuredOutputError", "Model returned no structured content"),
])
async def test_complete_structured_repairs_with_feedback(
    structured_provider, content, error_type, feedback,
):
    make_router, provider, db = structured_provider
    provider.side_effect = [_structured_response(content), _structured_response('{"score": 7}')]
    user_message = {"role": "user", "content": "Score this item."}
    response_format = {"type": "json_object"}
    async with make_router() as router:
        result = await router.complete_structured(
            iter([user_message]), Score, run_id="repair-run", response_format=response_format,
        )
    assert result.score == 7
    assert provider.call_count == 2
    initial, repair = [json.loads(call.args[0].content) for call in provider.call_args_list]
    assert len(initial["messages"]) == 2
    assert initial["messages"][1] == user_message
    assert initial["response_format"] == repair["response_format"] == response_format
    assert repair["messages"][:2] == initial["messages"]
    extra_messages = repair["messages"][2:]
    if content is None:
        assert len(extra_messages) == 1
    else:
        assert len(extra_messages) == 2
        assert extra_messages[0] == {"role": "assistant", "content": content[:2000]}
    assert extra_messages[-1]["role"] == "user"
    assert "return only valid JSON matching the schema" in extra_messages[-1]["content"]
    assert feedback in extra_messages[-1]["content"]

    with db.connect() as conn:
        traces = conn.execute(
            "SELECT run_id, span_name, status, meta_json FROM traces ORDER BY id"
        ).fetchall()
    assert [tuple(trace)[:3] for trace in traces] == [
        ("repair-run", "llm.complete", "invalid_output"),
        ("repair-run", "llm.complete", "ok"),
    ]
    initial_meta, repair_meta = [json.loads(trace["meta_json"]) for trace in traces]
    assert initial_meta["error_type"] == error_type
    assert "structured_repair" not in initial_meta
    assert repair_meta["error_type"] is None
    assert repair_meta["structured_repair"] is True


@pytest.mark.parametrize(("retries", "override", "attempts"), [(2, None, 3), (0, 1, 2)])
async def test_complete_structured_stops_after_repair_budget(
    structured_provider, retries, override, attempts,
):
    make_router, provider, _ = structured_provider
    content = '{draft} ' * 8 + '{"score": 7}'
    provider.side_effect = [_structured_response(content) for _ in range(attempts)]
    async with make_router(llm_structured_max_retries=retries) as router:
        with pytest.raises(ValidationError) as error:
            await router.complete_structured([], Score, repair_attempts=override)
    assert error.value.errors()[0]["type"] == "json_invalid"
    assert provider.call_count == attempts


async def test_complete_structured_does_not_repair_bad_request(structured_provider):
    sdk = pytest.importorskip("openai")
    make_router, provider, _ = structured_provider
    provider.return_value = httpx.Response(400, json={"error": {"message": "Rejected"}})
    async with make_router() as router:
        with pytest.raises(sdk.BadRequestError):
            await router.complete_structured([], Score)
    provider.assert_called_once()


@pytest.mark.parametrize(("retries", "override"), [(0, None), (1, -1)])
async def test_complete_structured_does_not_repair_with_zero_budget(
    structured_provider, retries, override,
):
    make_router, provider, _ = structured_provider
    provider.return_value = _structured_response('{"score": "wrong"}')
    async with make_router(llm_structured_max_retries=retries) as router:
        with pytest.raises(ValidationError):
            await router.complete_structured([], Score, repair_attempts=override)
    provider.assert_called_once()


@pytest.mark.parametrize("retries", [0, 5])
async def test_model_router_uses_llm_timeout_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retries: int
) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    monkeypatch.setenv("XCLAW_LLM_MAX_RETRIES", str(retries))
    settings = Settings(
        _env_file=None, http_timeout_seconds=0.25, llm_timeout_seconds=125.0,
        l1_api_key="test-fast", l2_api_key="test-strong", llm_proxy_url="",
    )
    async with ModelRouter(settings, Database(tmp_path / "test.db")) as router:
        for tier in ("fast", "strong"):
            client = await router._client(tier, router._models[tier])
            assert client.timeout == 125.0
            assert client.max_retries == retries
    assert settings.http_timeout_seconds == 0.25


@pytest.mark.parametrize("proxy_url", ["", "  ", "http://proxy.test:18080", "socks5://proxy.test:1080"])
async def test_model_router_configures_and_closes_proxy_clients(
    proxy_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("openai")
    from xclaw.llm import router as router_module

    sdk_client = Mock(close=AsyncMock())
    sdk_factory = Mock(return_value=sdk_client)
    http_factory = Mock(wraps=httpx.AsyncClient)
    monkeypatch.setattr(router_module, "AsyncOpenAI", sdk_factory)
    monkeypatch.setattr(httpx, "AsyncClient", http_factory)
    monkeypatch.setenv("XCLAW_LLM_PROXY_URL", f" {proxy_url} ")
    settings = Settings(_env_file=None, l1_api_key="test-fast", l2_api_key="test-strong")

    http_clients = []
    async with router_module.ModelRouter(settings, Database(tmp_path / "test.db")) as router:
        for tier in ("fast", "strong"):
            assert await router._client(tier, router._models[tier]) is sdk_client
            sdk_options = sdk_factory.call_args.kwargs
            if proxy_url.strip():
                http_factory.assert_called_with(
                    proxy=proxy_url, timeout=settings.llm_timeout_seconds, trust_env=False
                )
                http_client = sdk_options["http_client"]
                assert not http_client.is_closed
                http_clients.append(http_client)
            else:
                assert "http_client" not in sdk_options

    assert sdk_factory.call_count == 2
    if http_clients:
        assert http_factory.call_count == 2
        assert http_clients[0] is not http_clients[1]
        assert all(client.is_closed for client in http_clients)
    else:
        http_factory.assert_not_called()
        assert sdk_client.close.await_count == 2


async def test_model_router_hides_invalid_proxy_credentials(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    settings = Settings(
        _env_file=None, l1_api_key="test", llm_proxy_url="ftp://proxy-user:proxy-pass@proxy.test"
    )
    assert "proxy-user" not in repr(settings)
    async with ModelRouter(settings, Database(tmp_path / "test.db")) as router:
        with pytest.raises(ValueError, match="^Invalid or unsupported XCLAW_LLM_PROXY_URL$") as exc:
            await router.complete([])
    assert exc.value.__suppress_context__
