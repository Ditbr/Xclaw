"""Render evaluation results as Markdown without trusting fixture or model text as markup."""

import json
from typing import TYPE_CHECKING

from xclaw.evals.rag import CATEGORIES, STRATEGIES

if TYPE_CHECKING:
    from xclaw.evals.track_c import TrajectoryReport


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def _number(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value:,.{digits}f}"


def _text(value: str) -> str:
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return value.replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def render_triage(result: dict) -> str:
    baseline, funnel = result["baseline"], result["funnel"]
    lines = [
        "## Track A — Triage funnel",
        "",
        f"{result['items']} reports. L0 semantic clustering "
        f"{'enabled' if result['semantic_dedup'] else 'disabled'}. "
        f"L0 merged {result['merged']}, L1 filtered {result['filtered']}, and "
        f"{result['failed']} reports failed scoring.",
        "",
        "| Metric | All to L2 | L0 + L1 + selected L2 |",
        "| --- | ---: | ---: |",
    ]
    for field, label in (
        ("duplicates", "Duplicate pairwise"),
        ("high_value", "High-value event"),
        ("high_value_items", "High-value item"),
    ):
        for metric in ("precision", "recall", "f1"):
            left, right = (_percent(arm[field][metric]) for arm in (baseline, funnel))
            lines.append(f"| {label} {metric} | {left} | {right} |")
    lines.extend(
        (
            f"| Noise rejection | {_percent(baseline['noise_rejection'])} "
            f"| {_percent(funnel['noise_rejection'])} |",
            f"| Reports sent to L2 | {baseline['selected']} | {funnel['selected']} |",
        )
    )
    left, right = baseline["usage"], funnel["usage"]
    for field, label, digits in (
        ("l0_l1_tokens", "L0/L1 tokens", 0),
        ("l2_input_tokens", "Estimated L2 input tokens", 0),
        ("l2_output_tokens", "Estimated L2 output tokens", 0),
        ("total_tokens", "Total tokens", 0),
        ("cost_usd", "Known cost subtotal (USD)", 6),
        ("unpriced_calls", "Unpriced calls (including projected L2)", 0),
    ):
        lines.append(
            f"| {label} | {_number(left[field], digits)} | {_number(right[field], digits)} |"
        )
    cost_reduction = (
        1 - right["cost_usd"] / left["cost_usd"]
        if left["cost_usd"] and not (left["unpriced_calls"] or right["unpriced_calls"])
        else None
    )
    lines.extend(
        (
            f"| Token reduction | — | **{result['token_reduction_pct']:.4f}%** |",
            f"| Cost reduction | — | {_percent(cost_reduction)} |",
            f"| Wall time through L2 selection (ms) | — | {result['latency_ms']:.1f} |",
            "",
            "High-value event recall credits any selected report covering a relevant event. "
            "Item recall shows how many individual reports survived. "
            "Borderline items count as noise. "
            "Baseline assigns a singleton to every report. The funnel uses the fixture profile "
            "and one batch sized to the sample, so the production per-run L2 cap does not "
            "truncate the comparison.",
            "",
            "L2 projections count a 500-token prompt allowance plus the item metadata estimate and "
            "a 500-token output allowance per call. L2 calls, context/history lookup, and L2 wall "
            "time are outside this run. Live L0/L1 tokens use reported usage when available. "
            "Offline provider tokens use one token per four UTF-8 bytes, rounded up with message "
            "overhead. A cost subtotal can be incomplete when pricing or usage is missing.",
            "",
            "### Bad cases",
            "",
        )
    )
    for label, key in (
        ("Missed high-value events", "false_negatives"),
        ("Non-relevant reports sent to L2", "false_positives"),
    ):
        cases = result[key]
        lines.append(f"**{label} ({len(cases)})**")
        lines.append("")
        lines.extend(
            f"- {case['id']} · {_text(case['title'])} — {_text(case['reason'] or 'No L1 reason')}"
            for case in cases
        )
        if not cases:
            lines.append("None.")
        lines.append("")
    return "\n".join(lines).rstrip()


def _low_judge_scores(row: dict) -> list[str]:
    return [
        f"{label} {_percent(score)}"
        for field, label in (
            ("faithfulness", "low faithfulness"),
            ("answer_correctness", "low judge correctness"),
        )
        if (score := row.get(field)) is not None and score < 0.8
    ]


def render_rag(result: dict) -> str:
    judge = result.get("judge_enabled", False)
    workspace = result.get("corpus_source") == "workspace"
    query_description = "use the same keyword rewrite"
    if result["mode"] == "live" and (workspace or judge):
        query_description = "search with the original question"
    lines = [
        "## Track B — Knowledge-base RAG",
        "",
        f"{result['questions']} questions, {result['indexed_chunks']} indexed chunks, "
        f"retrieval clock frozen at {result['as_of']}.",
        "",
        f"Single-hop strategies {query_description} and return up to five distinct notes. "
        "Agentic RAG can fetch five notes per query and use up to ten for synthesis over two hops. "
        "Full-evidence recall uses the evidence passed to synthesis. Full evidence @5 controls "
        "for that larger budget. MRR uses the first gold rank in the available list.",
        "",
        "Citation precision is the mean share of distinct cited IDs present in the evidence. "
        "A citation-free answer scores zero on both citation metrics. The zero-hallucination "
        "citation metric requires at least one verified ID and no invalid IDs. Key-fact coverage "
        "uses normalized phrase matches and measures a different property from citation validity.",
        "",
    ]
    if judge:
        lines.extend(
            (
                "LLM-as-a-Judge scores faithfulness to the retrieved excerpts and semantic "
                "correctness against the expected facts.",
                "",
            )
        )
        if result["mode"] == "offline":
            lines.extend(("The offline judge uses deterministic phrase matching.", ""))
    if result["mode"] == "offline":
        lines.extend(
            (
                f"Offline citation repair ran {result['offline_citation_repairs']} times. "
                "The stub injects invalid IDs on a deterministic subset of initial agentic drafts. "
                "The answer scorer uses only the final draft.",
                "",
            )
        )
    judge_columns = " Faithfulness | Judge correctness |" if judge else ""
    for section in ("overall", *CATEGORIES):
        lines.extend(
            (
                f"### {section.replace('_', ' ').capitalize()}",
                "",
                "| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | "
                "Citation precision | Zero-hallucination citations | Key-fact coverage | "
                "Avg hops | "
                "Avg ms | Avg tokens |" + judge_columns,
                "| --- " + "| ---: " * (13 if judge else 11) + "|",
            )
        )
        for strategy, label in STRATEGIES.items():
            data = result["strategies"][strategy]
            scores = data["overall"] if section == "overall" else data["by_category"][section]
            values = [
                label,
                str(scores["questions"]),
                _percent(scores["recall_at_5"]),
                _number(scores["mrr"], 3),
                *(
                    _percent(scores[field])
                    for field in (
                        "full_evidence",
                        "full_evidence_at_5",
                        "citation_precision",
                        "zero_hallucination_citation",
                        "key_fact_coverage",
                    )
                ),
                _number(scores["hops"], 2),
                _number(scores["latency_ms"]),
                _number(scores["tokens"], 0),
            ]
            if judge:
                values.extend(
                    _percent(scores.get(field)) for field in ("faithfulness", "answer_correctness")
                )
            lines.append("| " + " | ".join(values) + " |")
        lines.append("")
    lines.extend(("### Bad-case inspection", ""))
    for strategy, label in STRATEGIES.items():
        rows = result["strategies"][strategy]["cases"]
        missing = sum(bool(row["missing_docs"]) for row in rows)
        incomplete = sum(bool(row["missing_facts"]) for row in rows)
        citation = sum(not row["zero_hallucination_citation"] for row in rows)
        lines.append(
            f"**{label}** — {missing} evidence misses, {incomplete} incomplete fact sets, "
            f"{citation} citation failures."
        )
        lines.append("")
        ranked = sorted(
            rows,
            key=lambda row: (
                judge and not _low_judge_scores(row),
                -len(row["missing_docs"]),
                -len(row["missing_facts"]),
                row["id"],
            ),
        )
        for row in ranked[:3]:
            issues = []
            if row["missing_docs"]:
                issues.append("missing evidence " + ", ".join(row["missing_docs"]))
            if row["missing_facts"]:
                issues.append("missing facts " + ", ".join(row["missing_facts"]))
            if row["invalid_citations"]:
                issues.append("invalid IDs " + ", ".join(row["invalid_citations"]))
            if row["missing_citations"]:
                issues.append("no verified citations")
            if judge:
                issues.extend(_low_judge_scores(row))
            if issues:
                if judge and row.get("judge_reason"):
                    issues.append("judge reason — " + row["judge_reason"].removesuffix("."))
                lines.append(
                    f"- {row['id']} · {_text(row['question'])} — {_text(', '.join(issues))}."
                )
        lines.append("")
    return "\n".join(lines).rstrip()


def render_trajectory(result: "TrajectoryReport") -> str:
    lines = [
        "## Track C — Agent tool use and guardrails",
        "",
        "Production Feishu routing, URL validation, scheduling, and agent tool calls run against "
        "isolated SQLite and Vault fixtures with scripted model responses and mocked DNS and HTTP.",
        "",
        "| Category | Cases | Passed | Pass rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, metrics in [("Overall", result.overall), *result.by_category.items()]:
        lines.append(
            f"| {name} | {metrics.total} | {metrics.passed} | {_percent(metrics.pass_rate)} |"
        )
    lines.extend(("", "### Case outcomes", "", "| Case | Result |", "| --- | --- |"))
    for case in result.cases:
        lines.append(f"| {_text(case.id)} | {'Pass' if case.passed else 'Fail'} |")
    failures = [case for case in result.cases if not case.passed]
    if failures:
        lines.extend(("", "### Failure details"))
        for case in failures:
            lines.extend(("", f"**{_text(case.id)}**", ""))
            for label, result_value in (
                ("Expected", case.expected),
                ("Observed", case.observed),
                ("Error", case.error),
            ):
                lines.append(f"    {label} = {json.dumps(result_value, ensure_ascii=False)}")
    return "\n".join(lines)


def render_report(
    mode: str,
    *,
    triage: dict | None = None,
    rag: dict | None = None,
    trajectory: "TrajectoryReport | None" = None,
) -> str:
    title = "# Xclaw benchmark\n\n"
    workspace = rag is not None and rag.get("corpus_source") == "workspace"
    if mode == "offline" and workspace:
        intro = (
            "**Offline benchmark.** Real workspace corpus and local providers. "
            "Wall-clock timings vary by machine. API spend was $0."
        )
    elif mode == "offline":
        intro = (
            "**Offline deterministic benchmark.** Fictional fixtures and local providers. "
            "Metrics and token estimates are reproducible. Wall-clock timings vary by machine. "
            "API spend was $0. No live benchmark was run."
        )
    else:
        corpus = "Real workspace corpus" if workspace else "Fictional fixtures"
        intro = (
            f"**Live provider benchmark.** {corpus} with configured model APIs. "
            "Provider behavior, usage, and wall-clock measurements can vary across runs."
        )
    sections = [intro]
    if triage is not None:
        sections.append(render_triage(triage))
    if rag is not None:
        sections.append(render_rag(rag))
    if trajectory is not None:
        sections.append(render_trajectory(trajectory))
    return title + "\n\n".join(sections) + "\n"
