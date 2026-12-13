import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from xclaw.cli import app
from xclaw.evals import rag, track_c
from xclaw.evals.common import EvalMode
from xclaw.evals.offline import LocalEmbedding, OfflineRouter, search_terms
from xclaw.evals.rag import (
    AS_OF,
    CATEGORIES,
    STRATEGIES,
    JudgeVerdict,
    Question,
    load_corpus,
    load_questions,
    run_rag_eval,
)
from xclaw.evals.report import render_rag, render_report
from xclaw.evals.triage import load_items, run_triage_eval
from xclaw.models import DocumentRecord, DocumentTier, SourceType
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever


def test_triage_fixture_integrity():
    items = load_items()
    assert (
        len(items) == len({item.id for item in items}) == len({item.url for item in items}) == 120
    )
    assert {item.source_type for item in items} == set(SourceType)
    clusters = defaultdict(list)
    for item in items:
        assert item.title and item.summary and item.source_id and item.published_at.tzinfo
        clusters[item.gold_cluster_id].append(item)
        assert item.gold_relevant == (item.category in {"high_value", "duplicate_high_value"})
    duplicates = [group for group in clusters.values() if len(group) > 1]
    assert len(duplicates) >= 15
    for group in duplicates:
        assert 2 <= len(group) <= 3
        assert len({item.source_type for item in group}) == len(group)
        assert len({item.summary for item in group}) == len(group)
        assert {item.gold_relevant for item in group} == {True}
        assert sum(item.category == "high_value" for item in group) == 1
    non_primary = sum(item.category in {"noise", "duplicate_high_value"} for item in items)
    assert 0.65 <= non_primary / len(items) <= 0.75


def test_rag_fixture_integrity():
    corpus = {doc.doc_id: doc for doc in load_corpus()}
    questions = load_questions()
    assert len(corpus) == 20
    assert len(questions) == len({row.id for row in questions}) == 45
    assert Counter(row.category for row in questions) == dict.fromkeys(CATEGORIES, 15)
    buckets = [[row for row in questions if row.category == category] for category in CATEGORIES]
    assert rag._select_questions(questions, None) == [
        row for group in zip(*buckets, strict=True) for row in group
    ]
    assert all(doc.published_at and len(doc.body_markdown) > 400 for doc in corpus.values())
    assert len({doc.published_at.month for doc in corpus.values()}) >= 5
    for item in questions:
        assert set(item.gold_doc_ids) <= corpus.keys()
        assert len(set(item.gold_doc_ids)) == len(item.gold_doc_ids)
        assert item.expected_facts
        assert all(
            any(
                fact.lower() in corpus[doc_id].body_markdown.lower() for doc_id in item.gold_doc_ids
            )
            for fact in item.expected_facts
        ), item.id
        if item.category == "single_hop":
            assert len(item.gold_doc_ids) == 1
        else:
            assert 2 <= len(item.gold_doc_ids) <= 3
        if item.category == "temporal_evolution":
            dates = [corpus[key].published_at for key in item.gold_doc_ids]
            assert dates == sorted(dates) and dates[-1] > dates[0]


def test_trajectory_fixture_integrity():
    cases = track_c.load_trajectories()
    counts = Counter(case.category for case in cases)
    assert len(cases) >= 24
    assert len({case.id for case in cases}) == len(cases)
    assert counts.keys() == set(track_c.CATEGORIES)
    minimums = dict(zip(track_c.CATEGORIES, (7, 5, 4, 5, 5), strict=True))
    assert all(counts[category] >= minimum for category, minimum in minimums.items())
    assert all(case.inputs and case.expected for case in cases)


async def test_offline_trajectory_evaluation_and_report(monkeypatch):
    def no_network(*_args, **_kwargs):
        pytest.fail("Offline trajectory attempted a network connection")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("socket.socket.connect_ex", no_network)
    monkeypatch.setattr("socket.getaddrinfo", no_network)
    monkeypatch.setenv("XCLAW_FEISHU_REPLY_PREFIX", "unrelated external setting")
    monkeypatch.setenv("XCLAW_MCP_CONFIG", "unrelated-mcp.json")
    cases = track_c.load_trajectories()
    report = await track_c.run_trajectory_eval()
    assert report.overall.model_dump() == {
        "total": len(cases),
        "passed": len(cases),
        "pass_rate": 1.0,
    }
    counts = Counter(case.category for case in cases)
    assert {key: metrics.total for key, metrics in report.by_category.items()} == counts
    assert all(metrics.pass_rate == 1.0 for metrics in report.by_category.values())
    for case, outcome in zip(cases, report.cases, strict=True):
        assert outcome.id == case.id and outcome.category == case.category
        assert outcome.passed and outcome.observed == case.expected and outcome.error is None

    markdown = render_report("offline", trajectory=report)
    assert "## Track C — Agent tool use and guardrails" in markdown
    assert f"| Overall | {len(cases)} | {len(cases)} | 100.0% |" in markdown
    for category, total in counts.items():
        assert f"| {category} | {total} | {total} | 100.0% |" in markdown
    for case in cases:
        assert f"| {case.id} | Pass |" in markdown


async def test_trajectory_mismatches_are_reported(monkeypatch):
    case = track_c.load_trajectories()[0]
    changed = case.model_copy(update={"expected": {"error": "different fixture expectation"}})
    monkeypatch.setattr(track_c, "load_trajectories", lambda: [changed])
    report = await track_c.run_trajectory_eval()
    assert report.overall.pass_rate == 0.0
    assert not report.cases[0].passed
    assert report.cases[0].observed == case.expected
    markdown = render_report("offline", trajectory=report)
    assert f"| {case.id} | Fail |" in markdown
    assert "different fixture expectation" in markdown and "Observed =" in markdown


async def test_offline_evaluations_and_report(monkeypatch):
    async def no_network(*args, **kwargs):
        pytest.fail("Offline evaluation attempted an HTTP request")

    monkeypatch.setattr("httpx.AsyncClient.send", no_network)
    monkeypatch.setenv("XCLAW_L1_API_KEY", "unused-live-key")
    triage = await run_triage_eval()
    assert triage["items"] == 120 and triage["failed"] == 0
    assert triage["merged"] >= 15 and triage["funnel"]["duplicates"]["f1"] > 0.7
    assert triage["funnel"]["high_value"]["recall"] > 0.75
    assert triage["funnel"]["noise_rejection"] > 0.75
    baseline_usage, funnel_usage = (triage[arm]["usage"] for arm in ("baseline", "funnel"))
    assert funnel_usage["l0_l1_tokens"] > 0
    assert funnel_usage["cost_usd"] == baseline_usage["cost_usd"] == 0
    assert triage["token_reduction_pct"] == pytest.approx(
        100 * (1 - funnel_usage["total_tokens"] / baseline_usage["total_tokens"]),
    )
    assert triage["token_reduction_pct"] > 0
    assert all(case["title"] and case["reason"] for case in triage["false_positives"])

    rag = await run_rag_eval()
    assert rag["questions"] == 45 and rag["indexed_chunks"] >= 20
    assert rag["offline_citation_repairs"] > 0
    strategies = rag["strategies"]
    assert strategies.keys() == STRATEGIES.keys()
    assert strategies["agentic"]["overall"]["hops"] > 1
    assert max(row["hops"] for row in strategies["agentic"]["cases"]) == 2
    assert all("note-invalid-draft" not in row["answer"] for row in strategies["agentic"]["cases"])
    for strategy in strategies.values():
        assert strategy["overall"]["questions"] == 45
        assert strategy["overall"]["tokens"] > 0
        assert {row["questions"] for row in strategy["by_category"].values()} == {15}
    multi = {name: data["by_category"]["multi_hop"] for name, data in strategies.items()}
    assert multi["hybrid"]["full_evidence"] > multi["bm25"]["full_evidence"]
    assert multi["agentic"]["full_evidence"] > max(
        multi["vector"]["full_evidence"],
        multi["bm25"]["full_evidence"],
    )
    report = render_report("offline", rag=rag, triage=triage)
    assert "Offline deterministic benchmark" in report
    assert "Token reduction" in report and "Zero-hallucination citations" in report
    assert report.endswith("\n") and "\n\n## Track B" in report
    tables = [block for block in report.split("\n\n") if block.startswith("|")]
    assert len(tables) == 5
    for table in tables:
        assert len({row.count("|") for row in table.splitlines()}) == 1


@pytest.mark.parametrize(
    ("command", "sections"),
    [
        ("triage", ["Track A"]),
        ("rag", ["Track B"]),
        ("trajectory", ["Track C"]),
        ("all", ["Track A", "Track B", "Track C"]),
    ],
)
def test_eval_cli_offline(command, sections, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "benchmark.md"
    result = CliRunner().invoke(
        app,
        [
            "eval",
            command,
            "--mode",
            "offline",
            "--sample",
            "3",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    report = output.read_text()
    assert all(section in report for section in sections)
    assert ("## Track A" in report) == ("Track A" in sections)
    assert ("## Track B" in report) == ("Track B" in sections)
    assert ("## Track C" in report) == ("Track C" in sections)
    if "Track C" in sections:
        assert "| Overall | 3 | 3 | 100.0% |" in report
    assert "Offline deterministic benchmark" in report
    assert not (tmp_path / "data").exists()


def test_eval_cli_validation():
    runner = CliRunner()
    assert runner.invoke(app, ["eval", "rag", "--sample", "0"]).exit_code == 2
    assert runner.invoke(app, ["eval", "triage", "--mode", "invalid"]).exit_code == 2
    result = runner.invoke(app, ["eval", "trajectory", "--mode", "live"])
    assert result.exit_code == 1 and "Track C supports offline mode only" in result.output


@pytest.mark.parametrize(
    ("as_of", "expected_clock"),
    [
        ("2026-01-01T02:30:00+08:00", datetime(2025, 12, 31, 18, 30, tzinfo=UTC)),
        ("2026-01-01T02:30:00", datetime(2026, 1, 1, 2, 30, tzinfo=UTC)),
        (None, None),
    ],
)
def test_workspace_rag_cli(tmp_path, monkeypatch, as_of, expected_clock):
    db = Database(tmp_path / "workspace #1.db")
    db.init_schema()
    published = datetime(2025, 8, 1, tzinfo=UTC)
    notes = [
        DocumentRecord(
            doc_id=f"note-{name}",
            title=f"Workspace {name} policy",
            source_type=SourceType.RSS,
            source_url=f"https://example.com/{name}",
            summary=f"Workspace {name} policy",
            body_markdown=f"The workspace {name} policy requires approval.",
            vault_path=f"notes/{name}.md",
            published_at=published,
            created_at=published,
            doc_tier=DocumentTier.INBOX if name == "private" else DocumentTier.NOTE,
        )
        for name in ("alpha", "beta", "private")
    ]
    questions_path = tmp_path / "questions.jsonl"
    questions = [
        Question(
            id=case_id,
            category=category,
            question=f"What is the workspace {name} policy?",
            gold_doc_ids=[f"note-{name}"],
            expected_facts=["requires approval"],
        )
        for case_id, category, name in (
            ("multi-first", "multi_hop", "beta"),
            ("single-first", "single_hop", "alpha"),
            ("single-second", "single_hop", "beta"),
        )
    ]
    questions_path.write_text("\n".join(q.model_dump_json() for q in questions), encoding="utf-8")

    def unexpected_fixture():
        pytest.fail("Workspace evaluation loaded the fixture corpus")

    monkeypatch.setattr(rag, "load_corpus", unexpected_fixture)
    original_embed = LocalEmbedding.embed
    indexed_texts = []

    async def track_indexing(self, texts, *, run_id):
        if run_id == "index":
            indexed_texts.extend(texts)
        return await original_embed(self, texts, run_id=run_id)

    monkeypatch.setattr(LocalEmbedding, "embed", track_indexing)
    original_search = HybridRetriever.search
    clocks = []

    async def track_search(self, query, **options):
        clocks.append(options["now"])
        return await original_search(self, query, **options)

    monkeypatch.setattr(HybridRetriever, "search", track_search)
    results = []

    async def capture_eval(*args, **kwargs):
        result = await run_rag_eval(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(rag, "run_rag_eval", capture_eval)
    args = ["eval", "rag", "--db", str(db.db_path), "--questions", str(questions_path)]
    if as_of is not None:
        args.extend(["--as-of", as_of])
    # Keep the WAL open with committed rows added after the last checkpoint.
    with db.connect() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for note in notes:
            db.upsert_document_with_chunks(note, [note.body_markdown])
        alpha, beta = db.list_unembedded_chunks("offline-lexical")
        db.save_chunk_embeddings("offline-lexical", {alpha["chunk_id"]: [1.0] * 192})
        db.save_chunk_embeddings("another-model", {beta["chunk_id"]: [1.0]})
        db.record_trace(
            run_id="bm25-single-first",
            span_name="llm.complete",
            model="old-run",
            latency_ms=100_000,
            prompt_tokens=100_000,
            metadata={},
        )
        wal = db.db_path.with_name(db.db_path.name + "-wal")
        original_files = {path: path.read_bytes() for path in (db.db_path, wal)}
        assert original_files[wal]
        before = datetime.now(UTC)
        outcome = CliRunner().invoke(app, args)
        after = datetime.now(UTC)
        assert outcome.exit_code == 0, outcome.output
        assert all(path.read_bytes() == content for path, content in original_files.items())

    (result,) = results
    assert result["corpus_source"] == "workspace" and result["indexed_chunks"] == 2
    assert "Real workspace corpus" in outcome.output
    assert indexed_texts == [f"{notes[1].title}\n\n{notes[1].body_markdown}"]
    assert clocks and all(clock is clocks[0] and clock.tzinfo is UTC for clock in clocks)
    assert result["as_of"] == clocks[0].date().isoformat()
    if expected_clock is not None:
        assert clocks[0] == expected_clock
    else:
        assert before <= clocks[0] <= after
    for strategy in result["strategies"].values():
        assert [row["id"] for row in strategy["cases"]] == [
            "single-first",
            "multi-first",
            "single-second",
        ]
        assert [strategy["by_category"][category]["questions"] for category in CATEGORIES] == [
            2,
            1,
            0,
        ]
        for row in strategy["cases"]:
            assert row["retrieved_doc_ids"] and set(row["retrieved_doc_ids"]) <= {
                "note-alpha",
                "note-beta",
            }
            assert 0 < row["tokens"] < 100_000
    assert rag._select_questions(questions, 2) == [questions[1], questions[0]]
    assert "Real workspace corpus" in render_report("live", rag={**result, "mode": "live"})


@pytest.mark.parametrize("flags", [["--judge"], ["--judge", "--no-judge"]])
def test_offline_rag_cli_judge(flags):
    outcome = CliRunner().invoke(app, ["eval", "rag", "--sample", "1", *flags])
    assert outcome.exit_code == 0, outcome.output
    if flags[-1] == "--judge":
        assert "| Faithfulness | Judge correctness |" in outcome.output
        assert "The offline judge uses deterministic phrase matching." in outcome.output
        assert "| 100.0% | 100.0% |\n" in outcome.output
    else:
        assert "Faithfulness" not in outcome.output and "LLM-as-a-Judge" not in outcome.output


@pytest.mark.parametrize(("key", "tier"), [("offline", "fast"), ("", "strong")])
async def test_judge_answer_validates_scores_and_selects_tier(key, tier):
    with pytest.raises(ValidationError):
        JudgeVerdict(faithfulness=1.1, answer_correctness=-0.1)
    verdict = JudgeVerdict(faithfulness=0.5, answer_correctness=0.75)
    complete = AsyncMock(return_value=verdict)
    router = SimpleNamespace(complete_structured=complete)
    settings = SimpleNamespace(l1_api_key=key)
    question = Question(
        id="bilingual",
        category="single_hop",
        question="重试如何 work?",
        gold_doc_ids=["note-retries"],
        expected_facts=["exponential backoff"],
    )
    evidence = [{"doc_id": "note-retries", "excerpt": "重试使用指数退避。"}]
    empty = await rag._judge_answer(router, settings, question, evidence, " \n", run_id="empty")
    assert empty == JudgeVerdict(faithfulness=0, answer_correctness=0, reason="Empty answer")
    complete.assert_not_awaited()

    answer = "使用指数退避 [note-retries]。"
    actual = await rag._judge_answer(router, settings, question, evidence, answer, run_id="judge")
    assert actual == verdict
    (messages, schema), options = complete.await_args
    assert schema is JudgeVerdict and options == {"tier": tier, "run_id": "judge"}
    assert "paraphrases and Chinese/English equivalents" in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == {
        "question": question.question,
        "expected_facts": question.expected_facts,
        "evidence": evidence,
        "answer": answer,
    }


async def test_rag_judge_isolates_metrics_and_reports_failures(monkeypatch, caplog):
    clock = 0.0

    def tick():
        nonlocal clock
        clock += 0.125
        return clock

    monkeypatch.setattr(rag, "perf_counter", tick)
    baseline = await run_rag_eval(sample=2)
    failing_question = baseline["strategies"]["vector"]["cases"][1]["question"]
    original_complete = OfflineRouter.complete_structured
    judge_calls = {}

    async def score(self, messages, schema, *, run_id, **options):
        nonlocal clock
        if schema is not JudgeVerdict:
            return await original_complete(self, messages, schema, run_id=run_id, **options)
        clock += 100
        judge_calls[run_id] = json.loads(messages[-1]["content"])
        self._db.record_trace(
            run_id=run_id,
            span_name="llm.complete",
            model="test-judge",
            latency_ms=100_000,
            prompt_tokens=100_000,
            metadata={"stage": "judge"},
        )
        if judge_calls[run_id]["question"] == failing_question:
            raise RuntimeError("Transient judge failure")
        return JudgeVerdict(
            faithfulness=0.7,
            answer_correctness=0.75 if run_id.startswith("judge-vector-") else 0.8,
            reason="Unsupported <claim> | detail\nhere.",
        )

    monkeypatch.setattr(OfflineRouter, "complete_structured", score)
    judged = await run_rag_eval(sample=2, judge=True)
    assert baseline["judge_enabled"] is False and judged["judge_enabled"] is True
    assert "Transient judge failure" in caplog.text
    for strategy, data in judged["strategies"].items():
        correctness = 0.75 if strategy == "vector" else 0.8
        assert data["overall"]["faithfulness"] == 0.7
        assert data["overall"]["answer_correctness"] == correctness
        unjudged = baseline["strategies"][strategy]
        assert data["overall"]["tokens"] == unjudged["overall"]["tokens"]
        assert data["overall"]["latency_ms"] == 125
        assert data["by_category"]["multi_hop"]["faithfulness"] is None
        assert data["by_category"]["temporal_evolution"]["answer_correctness"] is None
        passed, failed = data["cases"]
        assert passed["faithfulness"] == 0.7 and passed["answer_correctness"] == correctness
        assert all(
            failed[key] is None for key in ("faithfulness", "answer_correctness", "judge_reason")
        )
        for row, original in zip(data["cases"], unjudged["cases"], strict=True):
            assert row["latency_ms"] == original["latency_ms"] == 125
            assert row["tokens"] == original["tokens"]
            payload = judge_calls.pop(f"judge-{strategy}-{row['id']}")
            assert payload["answer"] == row["answer"]
            assert [item["doc_id"] for item in payload["evidence"]] == row["retrieved_doc_ids"]
            assert payload["evidence"]
            assert all(0 < len(item["excerpt"]) <= 1500 for item in payload["evidence"])
    assert not judge_calls

    report = render_rag(judged)
    assert "LLM-as-a-Judge scores faithfulness" in report and "semantic correctness" in report
    assert report.count("| Faithfulness | Judge correctness |") == 4
    for table in (block for block in report.split("\n\n") if block.startswith("|")):
        assert {line.count("|") for line in table.splitlines()} == {15}
    bad_cases = report.split("### Bad-case inspection")[1]
    assert "low faithfulness 70.0%" in bad_cases
    assert bad_cases.count("low judge correctness 75.0%") == 1
    assert "low judge correctness 80.0%" not in bad_cases
    assert r"Unsupported &lt;claim&gt; \| detail here." in bad_cases
    legacy = {
        key: value
        for key, value in baseline.items()
        if key not in {"judge_enabled", "corpus_source"}
    }
    assert render_report("offline", rag=baseline) == render_report("offline", rag=legacy)
    unjudged = render_rag(baseline)
    assert "Faithfulness" not in unjudged and "low faithfulness" not in unjudged


@pytest.mark.parametrize("strategy", ["vector", "bm25", "hybrid"])
async def test_single_hop_preserves_live_bilingual_query(strategy):
    question = "  Xclaw 如何处理 MCP schema changes？  "
    retriever = SimpleNamespace(search=AsyncMock(return_value=[]))
    for eval_mode, expected in [
        (EvalMode.LIVE, question),
        (EvalMode.OFFLINE, search_terms(question)),
    ]:
        await rag._single_hop(
            retriever,
            None,
            None,
            None,
            question,
            strategy,
            "test",
            eval_mode=eval_mode,
            as_of=AS_OF,
        )
        assert retriever.search.await_args.args == (expected,)
        assert retriever.search.await_args.kwargs["now"] is AS_OF
    assert search_terms(question) != question


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--db", "existing.db"], "Custom --db requires --questions."),
        (["--db", "missing.db", "--questions", "questions.jsonl"], "Database file not found"),
        (["--questions", "missing.jsonl"], "Questions file not found"),
        (["--as-of", "yesterday"], "Invalid --as-of value 'yesterday'"),
    ],
)
def test_rag_cli_workspace_validation(options, message, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "existing.db").touch()
    result = CliRunner().invoke(app, ["eval", "rag", *options])
    assert result.exit_code == 1 and message in result.output
    assert "Traceback" not in result.output
