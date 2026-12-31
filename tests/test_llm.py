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
            l2_stream_structured=False,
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
    monkeypatch.delenv("XCLAW_L2_STREAM_STRUCTURED", raising=False)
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


def _structured_stream(*events):
    chunks = [
        "data: " + json.dumps({
            "id": "structured-stream",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "streamed-model",
            **event,
        })
        for event in events
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="\n\n".join([*chunks, "data: [DONE]", ""]),
    )


def _content_chunk(content, *, index=0):
    return {"choices": [{"index": index, "delta": {"content": content}}]}


async def test_complete_structured_streams_choice_zero_and_records_usage(structured_provider):
    make_router, provider, db = structured_provider
    provider.return_value = _structured_stream(
        {"choices": [{"index": 0, "delta": {"reasoning_content": "Ignore this draft."}}]},
        {"choices": [
            {"index": 1, "delta": {"content": "Ignore this choice."}},
            {"index": 0, "delta": {"content": '{"sco'}},
        ]},
        _content_chunk('re": 7}', index=1),
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 40},
        }},
    )
    async with make_router(
        l2_api_key="test", l2_input_usd_per_million=2.0,
        l2_cached_input_usd_per_million=0.5, l2_output_usd_per_million=3.0,
    ) as router:
        result = await router.complete_structured(
            [], Score, tier="strong", run_id="stream-run", response_format={"type": "json_object"}
        )

    assert result == Score(score=7)
    request = json.loads(provider.call_args.args[0].content)
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}
    assert request["response_format"] == {"type": "json_object"}
    with db.connect() as conn:
        trace = conn.execute("SELECT * FROM traces").fetchone()
    assert (trace["run_id"], trace["span_name"], trace["status"], trace["model"]) == (
        "stream-run", "llm.complete", "ok", "streamed-model"
    )
    assert (trace["prompt_tokens"], trace["completion_tokens"]) == (100, 20)
    assert trace["cost_usd"] == pytest.approx(0.00020)
    metadata = json.loads(trace["meta_json"])
    assert metadata["streamed"] is metadata["usage_reported"] is True
    assert metadata["cached_prompt_tokens"] == 40


async def test_complete_structured_repairs_streamed_output(structured_provider):
    make_router, provider, db = structured_provider
    invalid = '{"score": "wrong"}'
    provider.side_effect = [
        _structured_stream(_content_chunk(invalid)),
        _structured_stream(_content_chunk('{"score":'), _content_chunk('7}')),
    ]
    async with make_router(l2_api_key="test", l2_stream_structured=True) as router:
        assert await router.complete_structured([], Score, tier="strong") == Score(score=7)

    first, repair = [json.loads(call.args[0].content) for call in provider.call_args_list]
    assert first["stream"] is repair["stream"] is True
    assert repair["messages"][-2] == {"role": "assistant", "content": invalid}
    assert "score: Input should be a valid integer" in repair["messages"][-1]["content"]
    with db.connect() as conn:
        traces = conn.execute("SELECT status, meta_json FROM traces ORDER BY id").fetchall()
    assert [trace["status"] for trace in traces] == ["invalid_output", "ok"]
    initial_meta, repair_meta = [json.loads(trace["meta_json"]) for trace in traces]
    assert initial_meta["streamed"] is repair_meta["streamed"] is True
    assert initial_meta["usage_reported"] is repair_meta["usage_reported"] is False
    assert "structured_repair" not in initial_meta
    assert repair_meta["structured_repair"] is True


@pytest.mark.parametrize("content", [None, " \n"])
async def test_complete_structured_rejects_empty_stream(structured_provider, content):
    from xclaw.llm.router import StructuredOutputError

    make_router, provider, db = structured_provider
    provider.return_value = _structured_stream(_content_chunk(content))
    async with make_router(l2_api_key="test", l2_stream_structured=True) as router:
        with pytest.raises(StructuredOutputError, match="Model returned no structured content"):
            await router.complete_structured([], Score, tier="strong", repair_attempts=0)

    with db.connect() as conn:
        trace = conn.execute("SELECT status, meta_json FROM traces").fetchone()
    assert trace["status"] == "invalid_output"
    metadata = json.loads(trace["meta_json"])
    assert metadata["error_type"] == "StructuredOutputError"
    assert metadata["streamed"] is True
    assert metadata["usage_reported"] is False


@pytest.mark.parametrize(("tier", "setting", "override", "streamed"), [
    ("fast", True, None, False),
    ("fast", True, True, True),
    ("strong", False, None, False),
    ("strong", False, True, True),
    ("strong", True, False, False),
])
async def test_complete_structured_stream_selection(
    structured_provider, monkeypatch, tier, setting, override, streamed,
):
    make_router, provider, _ = structured_provider
    monkeypatch.setenv("XCLAW_L2_STREAM_STRUCTURED", str(setting))
    content = '{"score": 7}'
    provider.return_value = (
        _structured_stream(_content_chunk(content)) if streamed else _structured_response(content)
    )
    options = {} if override is None else {"stream": override}
    async with make_router(l2_api_key="test") as router:
        assert await router.complete_structured([], Score, tier=tier, **options) == Score(score=7)
    request = json.loads(provider.call_args.args[0].content)
    assert request.get("stream", False) is streamed
    assert ("stream_options" in request) is streamed


@pytest.mark.parametrize("stream_error", ["api", "transport"])
@pytest.mark.parametrize("repair", [False, True])
async def test_complete_structured_falls_back_after_stream_failure(
    structured_provider, stream_error, repair,
):
    make_router, provider, db = structured_provider
    partial = _content_chunk('{"score":')

    class DroppedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = {
                "id": "test", "object": "chat.completion.chunk", "created": 0,
                "model": "streamed-model", **partial,
            }
            yield ("data: " + json.dumps(event) + "\n\n").encode()
            raise httpx.RemoteProtocolError("stream dropped")

    if stream_error == "api":
        streamed = _structured_stream(partial, {"error": {"message": "stream dropped"}})
    else:
        streamed = httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=DroppedStream(),
        )
    fallback_content = '{"score": "invalid"}' if repair else '{"score": 7}'
    responses = [streamed, _structured_response(fallback_content)]
    if repair:
        responses.append(_structured_response('{"score": 7}'))
    provider.side_effect = responses
    async with make_router(l2_api_key="test", l2_stream_structured=True) as router:
        result = await router.complete_structured(
            [{"role": "user", "content": "Score this"}], Score, tier="strong",
            run_id="fallback-run", repair_attempts=int(repair),
        )
    assert result == Score(score=7)
    requests = [json.loads(call.args[0].content) for call in provider.call_args_list]
    first, fallback, *repairs = requests
    assert first["stream"] is True and fallback["stream"] is False
    assert first["messages"] == fallback["messages"]
    assert "stream_options" not in fallback
    if repair:
        [repaired] = repairs
        assert repaired["stream"] is False
        assert repaired["messages"][-2]["content"] == '{"score": "invalid"}'
    with db.connect() as conn:
        traces = conn.execute("SELECT run_id, model, status, meta_json FROM traces ORDER BY id")
        traces = traces.fetchall()
    assert [trace["status"] for trace in traces] == (
        ["error", "invalid_output", "ok"] if repair else ["error", "ok"]
    )
    assert all(trace["run_id"] == "fallback-run" for trace in traces)
    assert traces[0]["model"] == "streamed-model"
    stream_meta, fallback_meta, *repair_metadata = [json.loads(t["meta_json"]) for t in traces]
    assert stream_meta["streamed"] is True and "stream_fallback" not in stream_meta
    if stream_error == "api":
        assert stream_meta["error_type"] == "APIError"
    else:
        assert stream_meta["error_type"] in {"APIConnectionError", "RemoteProtocolError"}
    assert fallback_meta["stream_fallback"] is True and "streamed" not in fallback_meta
    assert "structured_repair" not in fallback_meta
    if repair:
        assert repair_metadata[0]["structured_repair"] is True


@pytest.mark.parametrize("stream", [False, True])
async def test_complete_structured_does_not_retry_failed_nonstreaming(structured_provider, stream):
    sdk = pytest.importorskip("openai")
    make_router, provider, _ = structured_provider
    provider.side_effect = [
        httpx.Response(503, json={"error": {"message": "Unavailable"}})
        for _ in range(2 if stream else 1)
    ]
    async with make_router(l2_api_key="test") as router:
        with pytest.raises(sdk.InternalServerError):
            await router.complete_structured([], Score, tier="strong", stream=stream)
    requests = [json.loads(call.args[0].content) for call in provider.call_args_list]
    assert [request["stream"] for request in requests] == ([True, False] if stream else [False])


@pytest.mark.parametrize(("status", "error_type"), [
    (400, "BadRequestError"), (401, "AuthenticationError"), (403, "PermissionDeniedError"),
    (404, "NotFoundError"), (422, "UnprocessableEntityError"),
])
async def test_complete_structured_records_rejected_stream_options(
    structured_provider, status, error_type,
):
    sdk = pytest.importorskip("openai")
    make_router, provider, db = structured_provider
    provider.return_value = httpx.Response(status, json={"error": {"message": "Rejected"}})
    async with make_router(l2_api_key="test", l2_stream_structured=True) as router:
        with pytest.raises(getattr(sdk, error_type)):
            await router.complete_structured([], Score, tier="strong")
    provider.assert_called_once()
    with db.connect() as conn:
        trace = conn.execute("SELECT status, meta_json FROM traces").fetchone()
    assert trace["status"] == "error"
    metadata = json.loads(trace["meta_json"])
    assert metadata["streamed"] is True
    assert metadata["usage_reported"] is False
    assert "stream_fallback" not in metadata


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


async def test_model_router_reuses_clients_per_proxy_pool(tmp_path, monkeypatch):
    pytest.importorskip("openai")
    from xclaw.llm import router as router_module
    from xclaw.llm.router import ModelRouter
    from xclaw.network_policy import NETWORK_POLICY_KEY

    db = Database(tmp_path / "test.db")
    db.init_schema()
    settings = Settings(
        _env_file=None, l1_api_key="test", llm_proxy_url="http://legacy.example.test:8080",
        proxy_pool_ldy_url="http://ldy.example.test:18082",
    )
    original_client = router_module.httpx.AsyncClient
    options = []

    class RecordClient(original_client):
        def __init__(self, **kwargs):
            options.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(router_module.httpx, "AsyncClient", RecordClient)
    async with ModelRouter(settings, db) as router:
        config = router._models["fast"]
        legacy = await router._client("fast", config)
        db.set_app_setting(NETWORK_POLICY_KEY, "direct")
        direct = await router._client("fast", config)
        db.set_app_setting(NETWORK_POLICY_KEY, "ldy")
        ldy = await router._client("fast", config)
        db.set_app_setting(NETWORK_POLICY_KEY, "direct")
        assert await router._client("fast", config) is direct

    assert len({id(legacy), id(direct), id(ldy)}) == 3
    assert options[0]["proxy"] == "http://legacy.example.test:8080"
    assert options[1] == {
        "proxy": None, "trust_env": False, "timeout": settings.llm_timeout_seconds,
    }
    assert options[2]["proxy"] == "http://ldy.example.test:18082"
    assert options[2]["trust_env"] is False


async def test_model_router_preserves_dedicated_proxy_across_pool_switches(tmp_path, monkeypatch):
    pytest.importorskip("openai")
    from xclaw.llm import router as router_module
    from xclaw.llm.router import ModelRouter
    from xclaw.network_policy import NETWORK_POLICY_KEY

    db = Database(tmp_path / "test.db")
    db.init_schema()
    settings = Settings(
        _env_file=None, l1_api_key="test", l2_api_key="test",
        llm_proxy_url=" http://dedicated.example.test:8080 ", llm_preserve_dedicated_proxy=True,
        proxy_pool_ldy_url="http://ldy.example.test:18082",
    )
    original_client = router_module.httpx.AsyncClient
    options = []

    class RecordClient(original_client):
        def __init__(self, **kwargs):
            options.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(router_module.httpx, "AsyncClient", RecordClient)
    async with ModelRouter(settings, db) as router:
        fast = await router._client("fast", router._models["fast"])
        strong = await router._client("strong", router._models["strong"])
        for pool in ("direct", "ldy", "claw"):
            db.set_app_setting(NETWORK_POLICY_KEY, pool)
            assert await router._client("fast", router._models["fast"]) is fast
            assert await router._client("strong", router._models["strong"]) is strong
        assert set(router._clients) == {("fast", "dedicated"), ("strong", "dedicated")}
    assert options == [{
        "proxy": "http://dedicated.example.test:8080", "trust_env": False,
        "timeout": settings.llm_timeout_seconds,
    }] * 2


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
