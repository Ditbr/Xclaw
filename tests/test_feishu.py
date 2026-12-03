"""Offline coverage for Feishu cards, callbacks, dispatch, and heartbeat cleanup."""

import asyncio
import json
import signal
from datetime import UTC, datetime

import pytest

from xclaw.agent.rag import AgenticRAG, GroundedAnswer
from xclaw.channels import feishu
from xclaw.channels.feishu import FeishuBotService, build_answer_card, build_digest_card
from xclaw.config import Settings
from xclaw.models import DigestStats, DocumentRecord, RawItem, SourceConfig
from xclaw.pipeline.heartbeat import DigestResult, Heartbeat
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever
from xclaw.storage.vault import MarkdownVault


class Messenger:
    def __init__(self):
        self.texts = []
        self.replies = []
        self.cards = []

    def send_card(self, chat_id, card):
        self.cards.append((chat_id, card))

    def reply_card(self, message_id, card):
        self.replies.append((message_id, card))

    def reply_text(self, message_id, text):
        self.texts.append((message_id, text))


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        feishu_default_chat_id=" default-chat ",
        embed_api_key="",
        retrieval_time_decay_weight=0,
    )
    db = Database(settings.db_path)
    db.init_schema()
    source = SourceConfig(id="demo", name="Demo", type="rss")
    db.upsert_source(source)
    raw_id, _ = db.insert_raw_item(
        RawItem(
            source_id="demo",
            source_type="rss",
            external_id="1",
            url="https://example.com/raw",
            title="Freshly collected",
        )
    )
    notes = [
        DocumentRecord(
            doc_id=f"note-{name}",
            title=f"Cursor {name}",
            source_type="rss",
            source_url=f"https://example.com/{name}",
            summary="Replay offsets",
            body_markdown="Cursor recovery details",
            tags=["replay"],
            raw_item_id=raw_id,
            vault_path=f"notes/{name}.md",
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        for name in ("a", "b")
    ]
    for note in notes:
        db.upsert_document_with_chunks(note, ["Cursor replay"])
    return db, settings, notes


def grounded_answer(question, note, *, unverified=None):
    return GroundedAnswer(
        question=question,
        answer=f"Cursor recovery [{note.doc_id}].",
        cited_doc_ids=[note.doc_id],
        ungrounded_citations=unverified or [],
        citation_precision=0.5 if unverified else 1.0,
        retrieved_doc_ids=[note.doc_id],
        sources=[{"title": note.title, "doc_id": note.doc_id, "source_url": note.source_url}],
        hops_used=2,
        run_id="rag-offline",
    )


def digest(notes):
    return DigestResult(
        "hb-offline", None, notes, DigestStats(fetched=4, synthesized=len(notes), prompt_tokens=7)
    )


def test_card_structure_and_action_values(workspace):
    _, _, notes = workspace
    note = notes[0]
    cards = [
        feishu.build_note_card(note),
        build_digest_card(digest([note])),
        build_answer_card(grounded_answer("How does replay work?", note, unverified=["doc-fake"])),
    ]
    for card in cards:
        assert card["config"]["wide_screen_mode"] is True
        assert card["header"]["title"]["tag"] == "plain_text"
        [row] = [element for element in card["elements"] if element["tag"] == "action"]
        assert [action["text"]["content"] for action in row["actions"]] == [
            "👍 很赞",
            "👎 降权",
            "🔍 展开深挖",
        ]
        assert [action["value"] for action in row["actions"]] == [
            {"action": action, "doc_id": note.doc_id} for action in ("like", "dislike", "deep_dive")
        ]
        assert note.source_url in json.dumps(card)
    assert "hb-offline" in cards[1]["elements"][0]["content"]
    assert "采集 `4`" in cards[1]["elements"][0]["content"]
    footer = cards[2]["elements"][-1]["elements"][0]["content"]
    assert "50%" in footer and "doc-fake" in footer
    assert "本轮没有新增" in build_digest_card(digest([]))["elements"][-1]["content"]


async def test_text_commands_mentions_dedup_and_rag_reply(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=object())
    calls = []

    async def answer(self, question, *, provider):
        calls.append(("answer", question))
        return grounded_answer(question, note)

    async def deep_dive(self, doc_id, *, provider, include_inbox):
        calls.append(("dive", doc_id))
        return grounded_answer(doc_id, note)

    monkeypatch.setattr(AgenticRAG, "answer", answer)
    monkeypatch.setattr(AgenticRAG, "deep_dive", deep_dive)

    async def send(message_id, text):
        return await service.handle_text_message(chat_id="chat", message_id=message_id, text=text)

    assert await send("1", "@_user_1  /status")
    assert "知识文档 2" in messenger.texts[-1][1]
    assert not await send("1", "/recent")
    assert not await send("blank", "@_user_1")
    assert await send("blank", "/recent")
    assert "Freshly collected" in messenger.texts[-1][1]
    assert await send("2", "/search\tcursor")
    assert note.doc_id in messenger.texts[-1][1]
    assert await send("3", "/search")
    assert "用法" in messenger.texts[-1][1]
    assert await send("4", f"/like {note.doc_id}")
    assert "👍 很赞" in messenger.texts[-1][1]
    assert await send("5", f"/dislike {note.doc_id}")
    assert "👎 降权" in messenger.texts[-1][1]
    assert await send("6", "/like note-missing")
    assert "未找到" in messenger.texts[-1][1]
    assert await send("7", f"/dive {note.doc_id}")
    assert await send("8", "How does @_user_1 replay work?")
    assert calls == [("dive", note.doc_id), ("answer", "How does replay work?")]
    assert [message_id for message_id, _ in messenger.replies] == ["7", "8"]
    for _, card in messenger.replies:
        assert f"[{note.doc_id}]" in card["elements"][0]["content"]
    assert db.get_feedback_scores([note.doc_id]) == {note.doc_id: 0}


async def test_card_feedback_is_idempotent_and_shifts_retrieval_and_l1(workspace):
    db, settings, [first, second] = workspace
    retriever = HybridRetriever(db, settings)
    assert (await retriever.search("cursor"))[0].doc_id == first.doc_id
    service = FeishuBotService(db, settings, Messenger())
    for action, note in (("dislike", first), ("like", second)):
        payload = {"action": action, "doc_id": note.doc_id}
        toast = service.handle_card_action(
            payload, chat_id="chat", open_id="ou_test", event_id=f"evt-{action}"
        )
        assert toast.toast_type == "success" and note.doc_id in toast.content
        restarted = FeishuBotService(db, settings, Messenger())
        assert (
            restarted.handle_card_action(
                payload,
                chat_id="chat",
                open_id="ou_test",
                event_id=f"evt-{action}",
            ).toast_type
            == "success"
        )

    hits = await retriever.search("cursor")
    assert [(hit.doc_id, hit.feedback_net) for hit in hits] == [
        (second.doc_id, 1),
        (first.doc_id, -1),
    ]
    assert db.recent_feedback_examples() == [
        {"action": "dislike", "title": first.title, "note": "feishu_open_id:ou_test"},
        {"action": "like", "title": second.title, "note": "feishu_open_id:ou_test"},
    ]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT channel, raw_item_id FROM feedback_events ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("feishu", first.raw_item_id)] * 2
    unknown = service.handle_card_action(
        {"action": "like", "doc_id": "note-missing"}, chat_id="chat"
    )
    assert unknown.toast_type == "warning"


def test_card_write_lock_returns_warning(workspace, caplog):
    db, settings, [note, _] = workspace
    service = FeishuBotService(db, settings, Messenger())
    with db.connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        toast = service.handle_card_action(
            {"action": "like", "doc_id": note.doc_id}, chat_id="chat"
        )
    assert toast.toast_type == "warning"
    assert "Could not record Feishu feedback" in caplog.text
    assert db.get_feedback_scores([note.doc_id]) == {}


async def test_deep_dive_card_callback_acknowledges_before_model_finishes(workspace, monkeypatch):
    _, settings, [note, _] = workspace
    db = Database(settings.db_path)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    started, release = asyncio.Event(), asyncio.Event()

    async def deep_dive(doc_id):
        assert doc_id == note.doc_id
        started.set()
        await release.wait()
        return grounded_answer("Deep dive", note)

    monkeypatch.setattr(service, "_run_deep_dive", deep_dive)
    payload = {"action": "deep_dive", "doc_id": note.doc_id}
    toast = service.handle_card_action(payload, chat_id="chat", event_id="evt-dive")
    assert toast.toast_type == "info" and "正在深挖" in toast.content
    await asyncio.wait_for(started.wait(), timeout=2)
    assert not messenger.cards
    duplicate = service.handle_card_action(payload, chat_id="chat", event_id="evt-dive")
    assert "已接收" in duplicate.content
    [task] = service._background_tasks
    release.set()
    await asyncio.wait_for(task, timeout=2)
    [(target, card)] = messenger.cards
    assert target == "chat"
    assert f"[{note.doc_id}]" in card["elements"][0]["content"]
    assert not service._background_tasks


def test_push_digest_requires_notes_and_a_target(workspace):
    db, settings, notes = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    assert not service.push_digest(digest([]))
    assert service.push_digest(digest(notes))
    assert service.push_digest(digest(notes), chat_id="override")
    settings.feishu_default_chat_id = ""
    assert not service.push_digest(digest(notes))
    assert [chat for chat, _ in messenger.cards] == ["default-chat", "override"]


async def test_openapi_messenger_builds_send_and_reply_requests(monkeypatch):
    pytest.importorskip("lark_oapi")
    requests = []

    def take(request):
        requests.append(request)
        return type("Response", (), {"success": lambda self: True})()

    messenger = feishu.LarkAPIMessenger("cli_test", "offline")
    monkeypatch.setattr(messenger._client.im.v1.message, "create", take)
    monkeypatch.setattr(messenger._client.im.v1.message, "reply", take)
    card = {"elements": []}
    messenger.send_card("oc_test", card)
    messenger.reply_card("om_test", card)
    messenger.reply_text("om_test", "hello")
    create, reply, plain = requests
    assert create.queries == [("receive_id_type", "chat_id")]
    assert create.body.receive_id == "oc_test"
    assert reply.paths["message_id"] == plain.paths["message_id"] == "om_test"
    assert [req.body.msg_type for req in requests] == ["interactive", "interactive", "text"]
    assert [json.loads(req.body.content) for req in (create, reply)] == [card, card]
    assert json.loads(plain.body.content) == {"text": "hello"}


def test_websocket_dispatch_and_signal_shutdown(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    settings.feishu_app_id = "cli_offline"
    settings.feishu_app_secret = "offline"
    messenger = Messenger()
    calls = []

    # Import the SDK on an owned loop, as the server does.
    async def import_sdk():
        return pytest.importorskip("lark_oapi.ws.client")

    sdk_ws = asyncio.run(import_sdk())
    original_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(feishu, "LarkAPIMessenger", lambda *a, **kw: messenger)

    async def run_heartbeat(self, *, interval_minutes, on_result, handle_signals):
        assert interval_minutes == 5 and handle_signals is False
        try:
            await on_result(digest([note]))
            calls.append("heartbeat")
            await asyncio.Future()
        finally:
            calls.append("heartbeat-cancelled")

    monkeypatch.setattr(Heartbeat, "run_forever", run_heartbeat)

    async def disconnect(self):
        assert not self._auto_reconnect
        calls.append("disconnect")

    def start(self):
        async def dispatch():
            client = self._event_handler

            def event(event_type, event_id, payload):
                return json.dumps(
                    {
                        "schema": "2.0",
                        "header": {"event_type": event_type, "event_id": event_id},
                        "event": payload,
                    }
                ).encode()

            action = event(
                "card.action.trigger",
                "evt",
                {
                    "context": {"open_chat_id": "chat"},
                    "action": {"value": {"action": "like", "doc_id": note.doc_id}},
                },
            )
            assert client._do_without_validation(action).toast.type == "success"
            text = event(
                "im.message.receive_v1",
                "evt-msg",
                {
                    "message": {
                        "message_type": "text",
                        "message_id": "om_test",
                        "chat_id": "chat",
                        "content": json.dumps({"text": "@_user_1 /status"}),
                    },
                },
            )
            client._do_without_validation(text)
            async with asyncio.timeout(2):
                while not messenger.texts or "heartbeat" not in calls:
                    await asyncio.sleep(0.001)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.Future()

        sdk_ws.loop.run_until_complete(dispatch())

    monkeypatch.setattr(sdk_ws.Client, "start", start)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", disconnect)
    feishu.run_feishu_server(
        settings, db, MarkdownVault(settings.vault_dir), with_heartbeat=True, interval_minutes=5
    )
    assert calls == ["heartbeat", "heartbeat-cancelled", "disconnect"]
    assert signal.getsignal(signal.SIGTERM) == original_handler
    assert db.get_feedback_scores([note.doc_id]) == {note.doc_id: 1}
    assert messenger.texts[0][0] == "om_test"
    assert messenger.cards[0][0] == "default-chat"


def test_websocket_startup_error_closes_provider_and_owned_loop(workspace, monkeypatch):
    from contextlib import asynccontextmanager

    db, settings, _ = workspace
    settings.feishu_app_id = "cli_offline"
    settings.feishu_app_secret = "offline"
    calls = []
    loops = []

    async def import_sdk():
        return pytest.importorskip("lark_oapi.ws.client")

    sdk_ws = asyncio.run(import_sdk())
    previous_loop = sdk_ws.loop

    @asynccontextmanager
    async def embeddings(*args):
        calls.append("provider-open")
        try:
            yield None
        finally:
            calls.append("provider-closed")

    def start(self):
        loops.append(sdk_ws.loop)
        raise RuntimeError("offline startup failure")

    async def disconnect(self):
        calls.append("disconnect")

    monkeypatch.setattr(feishu, "configured_embeddings", embeddings)
    monkeypatch.setattr(sdk_ws.Client, "start", start)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", disconnect)
    with pytest.raises(RuntimeError, match="Feishu WebSocket failed.*offline startup failure"):
        feishu.run_feishu_server(settings, db, MarkdownVault(settings.vault_dir))
    assert calls == ["provider-open", "disconnect", "provider-closed"]
    assert loops[0].is_closed()
    assert sdk_ws.loop is previous_loop
