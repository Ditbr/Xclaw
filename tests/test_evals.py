from collections import Counter, defaultdict

import pytest
from typer.testing import CliRunner

from xclaw.cli import app
from xclaw.evals import track_c
from xclaw.evals.rag import CATEGORIES, STRATEGIES, load_corpus, load_questions, run_rag_eval
from xclaw.evals.report import render_report
from xclaw.evals.triage import load_items, run_triage_eval
from xclaw.models import SourceType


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
