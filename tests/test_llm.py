"""Regression test for model routing and trace accounting across provider retries."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from pydantic import BaseModel, ValidationError

from xclaw.config import Settings
from xclaw.storage.db import Database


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

    class Score(BaseModel):
        score: int

    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        host = f"http://127.0.0.1:{server.server_port}"
        settings = Settings(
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


async def test_model_router_uses_llm_timeout(tmp_path: Path) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    settings = Settings(
        _env_file=None, http_timeout_seconds=0.25, llm_timeout_seconds=125.0,
        l1_api_key="test-fast", l2_api_key="test-strong",
    )
    async with ModelRouter(settings, Database(tmp_path / "test.db")) as router:
        for tier in ("fast", "strong"):
            client = router._client(tier, router._models[tier])
            assert client.timeout == 125.0
    assert settings.http_timeout_seconds == 0.25
