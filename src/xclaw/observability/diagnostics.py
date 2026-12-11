"""Dashboard health checks and optional TCP reachability probes."""

import asyncio
from datetime import datetime
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from xclaw.config import Settings
from xclaw.observability.runtime import unresolved_bot_error, utc_now
from xclaw.storage.db import Database

_CATEGORIES = ("hardware", "bots", "pipeline", "storage")
_PENALTIES = {"critical": 20, "warning": 8, "info": 2}
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443,
                  "socks5": 1080, "socks5h": 1080}
_LLM_ERROR_SUGGESTION = "检查上游 API 密钥、额度或代理连通性，查看下方错误链路详情"


async def probe_configured_endpoints(
    settings: Settings, *, timeout: float = 1.5,
) -> list[dict[str, Any]]:
    async def probe(name: str, url: str) -> dict[str, Any]:
        result = dict(name=name, target_masked=None, ok=False, latency_ms=None, error=None)
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            port = parsed.port if parsed.port is not None else _DEFAULT_PORTS.get(parsed.scheme)
            if parsed.scheme not in _DEFAULT_PORTS or not host or not port:
                raise ValueError("Invalid endpoint")
        except ValueError:
            result["error"] = "Invalid endpoint URL"
            return result

        formatted_host = f"[{host}]" if ":" in host else host
        result["target_masked"] = f"{parsed.scheme}://{formatted_host}:{port}"
        started = perf_counter()
        try:
            async with asyncio.timeout(timeout):
                _, writer = await asyncio.open_connection(host, port)
                result.update(ok=True, latency_ms=round((perf_counter() - started) * 1000, 2))
                writer.close()
                await writer.wait_closed()
        except (OSError, ValueError) as error:
            if not result["ok"]:
                result["error"] = type(error).__name__
        return result

    urls = (
        ("llm_proxy", settings.llm_proxy_url),
        ("image_gen_proxy", settings.image_gen_proxy_url),
        ("onebot_ws", settings.onebot_ws_url),
    )
    return await asyncio.gather(*(probe(name, url.strip()) for name, url in urls if url.strip()))


def _threshold(
    value: float | None, warning: float, critical: float | None = None,
) -> str:
    if value is None:
        return "skipped"
    if critical is not None and value >= critical:
        return "critical"
    return "warning" if value >= warning else "passed"


def _llm_error_level(metrics: dict[str, Any], minimum_calls: int) -> str:
    if metrics.get("calls_24h", 0) < minimum_calls:
        return "skipped"
    return _threshold(metrics.get("error_rate_24h"), 0.1, 0.25)


def _health_status(counts: dict[str, int], score: int = 100) -> str:
    if counts["critical"] or score < 60:
        return "critical"
    return "warning" if counts["warning"] or score < 85 else "healthy"


def evaluate_diagnostics(
    db: Database, settings: Settings, *, hardware: dict[str, Any], bots: dict[str, Any],
    llm: dict[str, Any], pipeline: dict[str, Any], probes: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = utc_now(now)
    checks: list[dict[str, Any]] = []

    def add(
        category: str, check: str, severity: str, message: str, title: str,
        suggestion: str, **details: Any,
    ) -> None:
        checks.append(dict(id=check, category=category, severity=severity, message=message,
                           title=title, details=details,
                           suggestion=suggestion if severity in _PENALTIES else None))

    memory = hardware.get("memory", {})
    ram_available, ram_percent = memory.get("ram_available_mb"), memory.get("ram_percent")
    ram_total = memory.get("ram_total_mb")
    if ram_total is not None and ram_total > 0:
        warning_mb = min(500.0, ram_total * 0.20)
        critical_mb = min(300.0, ram_total * 0.10)
    else:
        warning_mb, critical_mb = 500.0, 300.0
    ram_level = _threshold(ram_percent, 85, 92)
    if ram_available is not None:
        if ram_available < critical_mb:
            ram_level = "critical"
        elif ram_available < warning_mb and ram_level != "critical":
            ram_level = "warning"
        elif ram_level == "skipped":
            ram_level = "passed"
    add("hardware", "ram", ram_level, "Host memory availability and usage",
        "主机内存", "检查容器内存占用，必要时停用闲置通道或调低并发",
        available_mb=ram_available, percent=ram_percent)
    swap = memory.get("swap_percent") if (memory.get("swap_total_mb") or 0) > 0 else None
    add("hardware", "swap", _threshold(swap, 50, 80), "Swap usage",
        "交换空间", "检查高内存进程并降低并发，减少交换空间压力", percent=swap)
    disk = hardware.get("disk", {}).get("percent")
    add("hardware", "disk", _threshold(disk, 80, 90), "Workspace disk usage",
        "工作区磁盘", "检查磁盘占用，清理旧日志和生成文件或扩容", percent=disk)
    load = hardware.get("cpu", {}).get("load_ratio")
    add("hardware", "cpu_load", _threshold(load, 1.5, 2.5), "CPU load per core",
        "每核 CPU 负载", "定位高 CPU 进程，降低并发或错开定时任务", ratio=load)

    for bot in bots.get("bots", []):
        if not bot["configured"]:
            continue
        channel, name, runtime = bot["channel"], bot["display_name"], bot["runtime"]
        status = runtime.get("effective_status", runtime.get("status", "not_reported"))
        severity = {"offline": "critical", "stale": "critical", "degraded": "warning",
                    "connecting": "warning", "not_reported": "info"}.get(status, "passed")
        message = (
            f"{name} is awaiting a restart with telemetry enabled"
            if status == "not_reported" else f"{name} runtime is {status}"
        )
        add("bots", f"{channel}_runtime", severity, message, f"{name}状态",
            "检查对应机器人容器状态与日志，必要时重启服务", status=status)
        total_reconnects = runtime.get("reconnect_count", 0)
        reconnects = total_reconnects
        if "consecutive_reconnects" in runtime or "disconnect_count_1h" in runtime:
            reconnects = max(runtime.get("consecutive_reconnects", 0),
                             runtime.get("disconnect_count_1h", 0))
        add("bots", f"{channel}_reconnects", _threshold(reconnects, 5),
            f"{name} reconnect attempts", f"{name}重连次数",
            "检查网关连通性和连接日志，确认网络稳定后观察重连次数",
            count=reconnects, total_count=total_reconnects)
        errors, error = unresolved_bot_error(runtime, current)
        add("bots", f"{channel}_errors", "warning" if errors > 0 or error else "passed",
            f"{name} runtime errors", f"{name}运行错误",
            "查看最近错误和机器人日志，修复对应配置或服务", count=errors, last_error=error)
        metrics = bot["traces"]
        add("bots", f"{channel}_llm_errors", _llm_error_level(metrics, 3),
            f"{name} LLM error rate over 24 hours",
            f"{name}模型错误率", _LLM_ERROR_SUGGESTION,
            rate=metrics.get("error_rate_24h"), calls=metrics.get("calls_24h"))

    summary = llm.get("summary", {})
    add("pipeline", "llm_errors", _llm_error_level(summary, 5), "LLM error rate over 24 hours",
        "模型错误率", _LLM_ERROR_SUGGESTION,
        rate=summary.get("error_rate_24h"), calls=summary.get("calls_24h"))
    chat_p95 = summary.get("interactive_p95_latency_ms_24h")
    chat_threshold_ms = settings.dashboard_chat_p95_warning_ms
    chat_status = (
        "skipped" if chat_p95 is None else ("warning" if chat_p95 > chat_threshold_ms else "passed")
    )
    add("pipeline", "llm_chat_latency", chat_status, "Interactive LLM p95 latency over 24 hours",
        "实时对话 p95 延迟", "排查对话模型响应时间、工具调用耗时与上游代理链路",
        latency_ms=chat_p95, threshold_ms=chat_threshold_ms,
        calls=summary.get("interactive_calls_24h"))

    pipeline_p95 = summary.get("pipeline_p95_latency_ms_24h")
    if (
        "pipeline_p95_latency_ms_24h" not in summary
        and "interactive_p95_latency_ms_24h" not in summary
    ):
        pipeline_p95 = summary.get("p95_latency_ms_24h")
    threshold_ms = settings.dashboard_llm_p95_warning_ms
    latency_status = (
        "skipped" if pipeline_p95 is None
        else ("warning" if pipeline_p95 > threshold_ms else "passed")
    )
    pipeline_samples = (
        {"calls": summary["pipeline_calls_24h"]} if "pipeline_calls_24h" in summary else {}
    )
    add("pipeline", "llm_latency", latency_status, "Pipeline LLM p95 latency over 24 hours",
        "后台流水线 p95 延迟", "按模型和链路查看慢请求，检查上游响应时间与并发负载",
        latency_ms=pipeline_p95, threshold_ms=threshold_ms, **pipeline_samples)
    stuck = pipeline.get("stuck_runs", [])
    add("pipeline", "stuck_runs", "warning" if stuck else "passed",
        "Pipeline runs active for more than 30 minutes",
        "超时流水线", "查看运行日志和最后一个检查点，确认卡在哪一步", count=len(stuck),
        run_ids=[run["run_id"] for run in stuck[:5]])

    sources = pipeline.get("enabled_sources", [])
    latest = pipeline.get("latest_completed_run")
    age = latest.get("age_minutes") if latest else None
    max_age = max(2 * settings.heartbeat_interval_minutes, 120)
    freshness_status = "skipped"
    if sources:
        if latest is None:
            freshness_status = "info"
        elif age is not None:
            freshness_status = "warning" if age > max_age else "passed"
    add("pipeline", "heartbeat_freshness", freshness_status,
        "Latest completed heartbeat or digest" if latest else "No completed heartbeat or digest",
        "流水线心跳", "检查心跳调度和最近运行日志，确认调度服务正在运行",
        age_minutes=age, max_age_minutes=max_age)

    stale_sources = [source for source in sources if source.get("stale")]
    add("pipeline", "stale_sources", "warning" if stale_sources else "passed",
        "Enabled sources without a fetch in the past 24 hours",
        "信源采集过期", "检查过期信源的采集日志、连通性和访问配置", count=len(stale_sources),
        names=[source["name"] for source in stale_sources[:5]],
        recent_errors=pipeline.get("recent_source_errors", []))
    failed = pipeline.get("failed_raw_items", 0)
    add("pipeline", "failed_raw_items", _threshold(failed, 1), "Failed raw items",
        "原始条目处理失败", "查看失败条目的处理日志，修复原因后重新处理", count=failed)
    overdue = pipeline.get("overdue_watch_jobs", 0)
    add("pipeline", "overdue_watch_jobs", _threshold(overdue, 1),
        "Enabled watch jobs more than 15 minutes overdue",
        "监控任务逾期", "检查调度进程与任务的下次运行时间", count=overdue)
    for probe in probes or []:
        add("pipeline", f"endpoint_{probe['name']}", "passed" if probe["ok"] else "critical",
            f"TCP reachability for {probe['name']}", "外部端点连通性",
            "检查对应代理或 WebSocket 服务是否正在运行并监听目标端口", **probe)

    storage = hardware.get("storage", {})
    backup_age = storage.get("latest_backup_age_hours")
    if not storage.get("backups_count"):
        backup_status, backup_message = "warning", "No workspace backups found"
    else:
        backup_status = "skipped"
        if backup_age is not None:
            backup_status = "critical" if backup_age > 72 else (
                "warning" if backup_age > 36 else "passed"
            )
        backup_message = "Latest workspace backup age"
    add("storage", "backup_freshness", backup_status, backup_message,
        "备份时效", "执行 xclaw backup，检查备份任务与磁盘权限", age_hours=backup_age)
    wal = storage.get("db_wal_size_mb")
    wal_status = "skipped" if wal is None else ("warning" if wal > 50 else "passed")
    add("storage", "sqlite_wal", wal_status, "SQLite WAL file size",
        "SQLite WAL 大小", "检查长事务或等待 SQLite WAL checkpoint", size_mb=wal)
    coverage = pipeline.get("vector_coverage")
    coverage_status = "skipped"
    if pipeline.get("searchable_chunks", 0) > 0 and coverage is not None:
        coverage_status = "warning" if coverage < 0.9 else "passed"
    add("storage", "vector_coverage", coverage_status, "Searchable chunks with embeddings",
        "向量覆盖率", "检查嵌入任务和模型配置，补齐缺失向量",
        coverage=coverage, searchable_chunks=pipeline.get("searchable_chunks", 0))
    quota = storage.get("generated_quota_percent")
    add("storage", "generated_quota", _threshold(quota, 85), "Generated artifact quota usage",
        "生成文件配额", "等待自动清理任务或手动清理旧生成文件",
        percent=quota)

    def count_results(results: list[dict[str, Any]]) -> dict[str, int]:
        return {level: sum(check["severity"] == level for check in results)
                for level in (*_PENALTIES, "passed")}

    counts = count_results(checks)
    categories = {}
    for category in _CATEGORIES:
        category_counts = count_results(
            [check for check in checks if check["category"] == category]
        )
        categories[category] = {"status": _health_status(category_counts), **category_counts}
    issues = sorted(
        (check for check in checks if check["severity"] in _PENALTIES),
        key=lambda check: -_PENALTIES[check["severity"]],
    )
    score = max(0, 100 - sum(counts[level] * penalty for level, penalty in _PENALTIES.items()))
    return {
        "checked_at": current.isoformat(), "status": _health_status(counts, score),
        "score": score, "summary": counts, "categories": categories, "issues": issues,
        "checks": checks, "probes": probes or [],
    }
