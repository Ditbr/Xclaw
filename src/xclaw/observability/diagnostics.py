"""Dashboard health checks and optional TCP reachability probes."""

import asyncio
import shlex
from datetime import datetime, timedelta
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from xclaw.config import Settings
from xclaw.network_policy import llm_uses_dedicated_proxy, resolve_outbound_route
from xclaw.observability import queries
from xclaw.observability.actions import actions_for_check
from xclaw.observability.hardware import workspace_file_details
from xclaw.observability.runtime import sanitize_error, unresolved_bot_error, utc_now
from xclaw.proxy_runtime import RuntimeStatus, disabled_runtime_status
from xclaw.storage.db import Database

_CATEGORIES = ("hardware", "bots", "pipeline", "storage")
_HARDWARE_THRESHOLDS = {
    "ram": (85, 92), "swap": (50, 80), "disk": (80, 90), "cpu_load": (1.5, 2.5),
}
_LLM_ERROR_THRESHOLDS = (0.1, 0.25)
_PENALTIES = {"critical": 20, "warning": 8, "info": 2}
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443,
                  "socks5": 1080, "socks5h": 1080}
_LLM_ERROR_SUGGESTION = "检查上游 API 密钥、额度或代理连通性，查看下方错误链路详情"


async def probe_configured_endpoints(
    settings: Settings, *, timeout: float = 1.5, db: Database | None = None,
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
        except (OSError, TimeoutError, ValueError) as error:
            if not result["ok"]:
                result["error"] = type(error).__name__
        return result

    route = resolve_outbound_route(settings, db)
    urls = (
        (("outbound_pool", route.proxy_url), ("onebot_ws", settings.onebot_ws_url))
        if route.selected
        else (
            ("llm_proxy", settings.llm_proxy_url),
            ("image_gen_proxy", settings.image_gen_proxy_url),
            ("outbound_proxy", settings.outbound_proxy_url),
            ("onebot_ws", settings.onebot_ws_url),
        )
    )
    if route.selected and llm_uses_dedicated_proxy(settings):
        urls += (("llm_proxy", settings.llm_proxy_url),)
    return await asyncio.gather(*(probe(name, url.strip()) for name, url in urls if url.strip()))


def _threshold(
    value: float | None, warning: float, critical: float | None = None,
) -> str:
    if value is None:
        return "skipped"
    if critical is not None and value >= critical:
        return "critical"
    return "warning" if value >= warning else "passed"


def _ram_thresholds(total_mb: float | None) -> tuple[float, float]:
    if total_mb is not None and total_mb > 0:
        return min(500.0, total_mb * 0.20), min(300.0, total_mb * 0.10)
    return 500.0, 300.0


def _llm_error_level(metrics: dict[str, Any], minimum_calls: int) -> str:
    if metrics.get("calls_24h", 0) < minimum_calls:
        return "skipped"
    return _threshold(metrics.get("error_rate_24h"), *_LLM_ERROR_THRESHOLDS)


def _health_status(counts: dict[str, int], score: int = 100) -> str:
    if counts["critical"] or score < 60:
        return "critical"
    return "warning" if counts["warning"] or score < 85 else "healthy"


def evaluate_diagnostics(
    db: Database, settings: Settings, *, hardware: dict[str, Any], bots: dict[str, Any],
    llm: dict[str, Any], pipeline: dict[str, Any], probes: list[dict[str, Any]] | None = None,
    now: datetime | None = None, runtime_status: RuntimeStatus | None = None,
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
    warning_mb, critical_mb = _ram_thresholds(memory.get("ram_total_mb"))
    ram_level = _threshold(ram_percent, *_HARDWARE_THRESHOLDS["ram"])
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
    add("hardware", "swap", _threshold(swap, *_HARDWARE_THRESHOLDS["swap"]), "Swap usage",
        "交换空间", "检查高内存进程并降低并发，减少交换空间压力", percent=swap)
    disk = hardware.get("disk", {}).get("percent")
    disk_suggestion = "检查磁盘占用，清理旧日志和生成文件或扩容"
    if settings.onebot_ws_url.strip():
        disk_suggestion += "；如果 NapCat 缓存占用较高，可执行缓存清理"
    add("hardware", "disk", _threshold(disk, *_HARDWARE_THRESHOLDS["disk"]), "Workspace disk usage",
        "工作区磁盘", disk_suggestion, percent=disk)
    load = hardware.get("cpu", {}).get("load_ratio")
    add("hardware", "cpu_load", _threshold(load, *_HARDWARE_THRESHOLDS["cpu_load"]),
        "CPU load per core", "每核 CPU 负载",
        "定位高 CPU 进程，降低并发或错开定时任务", ratio=load)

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
    baseline_since = summary.get("latency_baseline_at")
    baseline_details = {"baseline_since": baseline_since} if baseline_since else {}
    add("pipeline", "llm_errors", _llm_error_level(summary, 5), "LLM error rate over 24 hours",
        "模型错误率", _LLM_ERROR_SUGGESTION,
        rate=summary.get("error_rate_24h"), calls=summary.get("calls_24h"))
    chat_p95 = summary.get("interactive_p95_latency_ms_24h")
    chat_threshold_ms = settings.dashboard_chat_p95_warning_ms
    chat_calls = summary.get("interactive_calls_24h")
    chat_p50 = summary.get("interactive_p50_latency_ms_24h")
    chat_second_max = summary.get("interactive_second_max_latency_ms_24h")
    chat_details = dict(latency_ms=chat_p95, threshold_ms=chat_threshold_ms, calls=chat_calls)
    if chat_p50 is not None:
        chat_details["p50_latency_ms"] = chat_p50
    if chat_second_max is not None:
        chat_details["second_max_latency_ms"] = chat_second_max
    if chat_p95 is None or (chat_calls is not None and chat_calls < 2):
        chat_status = "skipped"
    elif chat_calls is not None and chat_calls < 20 and chat_second_max is not None:
        chat_status = "warning" if chat_second_max > chat_threshold_ms else "passed"
        if chat_status == "passed" and chat_p95 > chat_threshold_ms:
            chat_details["outlier_exempted"] = True
    else:
        chat_status = "warning" if chat_p95 > chat_threshold_ms else "passed"
    add("pipeline", "llm_chat_latency", chat_status, "Interactive LLM p95 latency over 24 hours",
        "实时对话 p95 延迟", "排查对话模型响应时间、工具调用耗时与上游代理链路",
        **chat_details, **baseline_details)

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
        latency_ms=pipeline_p95, threshold_ms=threshold_ms, **pipeline_samples, **baseline_details)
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
    if settings.proxy_runtime_enabled:
        runtime = disabled_runtime_status(settings) if runtime_status is None else runtime_status
        state = runtime["state"]
        pools = [pool for pool in runtime["pools"].values() if pool["configured"]]
        listening_count = sum(pool["listening"] for pool in pools)
        if state in {"error", "stopped", "disabled"}:
            severity = "critical"
        elif state == "running" and listening_count == len(pools) and pools:
            severity = "passed"
        else:
            severity = "warning"
        add("pipeline", "proxy_runtime", severity, "Managed proxy pool runtime",
            "内置代理池", "检查代理池来源和监听状态，必要时重新加载或启动运行模块",
            state=state, configured_pools=len(pools), listening_pools=listening_count)
    for probe in probes or []:
        probe = {**probe, "error": sanitize_error(probe.get("error"))}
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


_TARGET_LABELS = {
    "hardware": "查看硬件与存储", "bots": "查看机器人", "analytics": "查看模型分析",
    "runs": "查看流水线运行", "jobs": "查看监控任务", "diagnostics": "查看诊断",
}
_TRACE_COLUMNS = [
    ("created_at", "时间", "time"), ("run_id", "运行 ID", "code"),
    ("span_name", "调用类型", "code"), ("model", "模型", "text"),
    ("status", "状态", "badge"), ("latency_ms", "耗时", "ms"),
    ("error_summary", "错误摘要", "text"),
]
_FILE_COLUMNS = [
    ("name", "文件名", "text"), ("size_mb", "大小 (MB)", "num"),
    ("modified_at", "修改时间", "time"),
]


def _display(value: Any, unit: str = "") -> str:
    if value is None:
        return "暂无数据"
    if isinstance(value, float):
        value = round(value, 2)
    return f"{value}{unit}"


def _kv(title: str, fields: dict[str, Any]) -> dict[str, Any]:
    return dict(title=title, kind="kv", items=[
        dict(label=label, value=_display(value)) for label, value in fields.items()
    ])


def _table(
    title: str, columns: list[tuple[str, str, str]], rows: list[dict[str, Any]], empty_text: str,
) -> dict[str, Any]:
    return dict(
        title=title, kind="table", rows=rows, empty_text=empty_text,
        columns=[dict(key=key, label=label, format=fmt) for key, label, fmt in columns],
    )


def _evidence(
    view: str, summary: str, sections: list[dict[str, Any]],
    commands: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    return dict(
        target_view=view, target_label=_TARGET_LABELS[view], summary=summary, sections=sections,
        commands=[dict(label=label, command=command) for label, command in commands],
    )


def _hardware_evidence(check: dict[str, Any], hardware: dict[str, Any]) -> dict[str, Any]:
    key = check["id"]
    warning, critical = _HARDWARE_THRESHOLDS[key]
    unit = "" if key == "cpu_load" else "%"
    fields = {
        "警告阈值": f"≥ {warning}{unit}", "严重阈值": f"≥ {critical}{unit}",
    }
    commands = (("查看容器资源", "docker stats --no-stream"),)
    if key in ("ram", "swap"):
        memory = hardware["memory"]
        total = memory.get(f"{key}_total_mb")
        available = memory.get("ram_available_mb" if key == "ram" else "swap_free_mb")
        percent = check["details"]["percent"]
        fields.update({
            "总量 (MB)": total, "已用 (MB)": memory.get(f"{key}_used_mb"),
            "可用 (MB)": available, "使用率": _display(percent, "%"),
        })
        if key == "ram":
            warn_mb, crit_mb = _ram_thresholds(total)
            fields.update({
                "可用内存警告阈值": f"< {warn_mb:g} MB", "可用内存严重阈值": f"< {crit_mb:g} MB",
            })
        summary = (f"{check['title']}可用 {_display(available, ' MB')}，"
                   f"使用率 {_display(percent, '%')}。")
        if key == "swap" and not total:
            summary = "未检测到可用的交换空间，已跳过使用率检查。"
        commands += (("查看内存", "free -h"),)
    elif key == "disk":
        disk = hardware["disk"]
        fields.update({
            "总量 (GB)": disk.get("total_gb"), "可用 (GB)": disk.get("free_gb"),
            "已用 (GB)": disk.get("used_gb"), "使用率": _display(disk.get("percent"), "%"),
        })
        summary = (f"工作区磁盘使用率 {_display(disk.get('percent'), '%')}，"
                   f"剩余 {_display(disk.get('free_gb'), ' GB')}。")
        commands = (("查看磁盘空间", "df -h"),)
    else:
        cpu = hardware["cpu"]
        fields.update({
            "核心数": cpu.get("cores"), "使用率": _display(cpu.get("cpu_percent"), "%"),
            "1 分钟负载": cpu.get("load_1m"), "5 分钟负载": cpu.get("load_5m"),
            "15 分钟负载": cpu.get("load_15m"), "每核负载": cpu.get("load_ratio"),
        })
        summary = f"1 分钟每核负载为 {_display(cpu.get('load_ratio'))}，警告阈值为 {warning}。"
        commands += (("查看系统负载", "uptime"),)
    return _evidence("hardware", summary, [_kv(check["title"], fields)], commands)


def _trace_metrics(metrics: dict[str, Any], minimum: int) -> dict[str, Any]:
    warning, critical = _LLM_ERROR_THRESHOLDS
    return {
        "模型调用次数": metrics["calls_24h"], "失败次数": metrics["errors_24h"],
        "错误率": f"{metrics['error_rate_24h']:.2%}", "最少调用次数": minimum,
        "错误率警告阈值": f"≥ {warning:.0%}", "错误率严重阈值": f"≥ {critical:.0%}",
        "令牌数": metrics["tokens_24h"], "平均耗时 (ms)": metrics["avg_latency_ms_24h"],
        "成功调用 p95 (ms)": metrics["p95_latency_ms_24h"],
    }


def _bot_evidence(db: Database, bot: dict[str, Any], now: datetime) -> dict[str, Any]:
    runtime, metrics = bot["runtime"], bot["traces"]
    count, error = unresolved_bot_error(runtime, now)
    status = runtime["effective_status"]
    channel = bot["channel"]
    pid = runtime.get("pid")
    process_mode = None
    if runtime.get("shared_process"):
        shared_channels = runtime["shared_process_channels"]
        process_mode = f"共享进程（PID {pid}，共 {len(shared_channels)} 通道）"
    elif pid is not None:
        process_mode = f"独立进程（PID {pid}）"
    summary = (
        f"{bot['display_name']} 当前状态为 {status}，未解决错误 {count} 次。"
        f"近 24 小时模型调用 {metrics['calls_24h']} 次，失败 {metrics['errors_24h']} 次。"
    )
    return _evidence("bots", summary, [
        _kv("通道运行状态", {
            "通道": channel, "状态": status, "模式": runtime["mode"], "进程模式": process_mode,
            "上次心跳": runtime["updated_at"], "距上次心跳 (秒)": runtime["heartbeat_age_seconds"],
            "连续重连次数": runtime["consecutive_reconnects"],
            "近 1 小时断开次数": runtime["disconnect_count_1h"],
            "累计重连次数": runtime["reconnect_count"],
            "上次连接": runtime["last_connected_at"], "上次断开": runtime["last_disconnected_at"],
            "未解决错误数": count, "当前错误": error or "无",
            "当前错误时间": runtime["active_error_at"], "上次错误时间": runtime["last_error_at"],
        }),
        _kv("近 24 小时活动", {
            "消息数": bot["messages"]["last_24h"], "活跃会话": bot["sessions"]["active_24h"],
            **_trace_metrics(metrics, 3),
        }),
        _table("通道最近失败的调用", _TRACE_COLUMNS,
               queries.diagnostic_traces(db, now, channel=channel), "暂无失败调用"),
    ])


def _llm_evidence(
    db: Database, settings: Settings, check: dict[str, Any], metrics: dict[str, Any], now: datetime,
) -> dict[str, Any]:
    fields = _trace_metrics(metrics, 5)
    baseline_since = metrics.get("latency_baseline_at")
    if baseline_since:
        fields["延迟基线起点"] = baseline_since
    fields.update({
        "实时对话调用次数": metrics["interactive_calls_24h"],
        "实时对话 p95 (ms)": metrics["interactive_p95_latency_ms_24h"],
        "实时对话警告阈值 (ms)": settings.dashboard_chat_p95_warning_ms,
        "后台流水线调用次数": metrics["pipeline_calls_24h"],
        "后台流水线 p95 (ms)": metrics["pipeline_p95_latency_ms_24h"],
        "后台流水线警告阈值 (ms)": settings.dashboard_llm_p95_warning_ms,
    })
    if (p50 := metrics.get("interactive_p50_latency_ms_24h")) is not None:
        fields["实时对话中位延迟 p50 (ms)"] = p50
    if (second_max := metrics.get("interactive_second_max_latency_ms_24h")) is not None:
        fields["实时对话次慢调用 (ms)"] = second_max
    if metrics.get("batch_calls_24h", 0) > 0:
        fields.update({
            "批处理/周报调用次数": metrics["batch_calls_24h"],
            "批处理/周报 p95 (ms)": metrics.get("batch_p95_latency_ms_24h"),
        })
    latency = {"llm_chat_latency": "interactive", "llm_latency": "pipeline"}.get(check["id"])
    latency_since = None
    if latency:
        details = check["details"]
        calls = details.get("calls")
        latency_ms = details["latency_ms"]
        latency_since = baseline_since or (now - timedelta(days=1)).isoformat()
        period = "基线重置后" if baseline_since else "近 24 小时"
        summary = (f"{period}{check['title']}为 {_display(latency_ms, ' ms')}，"
                   f"超过 {details['threshold_ms']} ms 时告警。")
        if baseline_since and (calls == 0 or latency_ms is None):
            summary = (f"延迟告警窗口已于 {baseline_since} 重置，重置后暂无新的成功调用，"
                       "待新请求进入后自动评估。")
        elif baseline_since and latency == "interactive" and calls == 1:
            summary = (f"延迟告警窗口已于 {baseline_since} 重置，"
                       "重置后仅有 1 次成功的实时对话调用，样本不足 2 次，暂跳过 p95 延迟告警。")
        elif latency == "interactive":
            if calls is not None and calls < 2:
                summary = (
                    f"近 24 小时仅有 {calls} 次成功的实时对话调用，"
                    "样本不足 2 次，跳过 p95 延迟告警。"
                )
            elif details.get("outlier_exempted"):
                summary = (
                    f"{period}实时对话原始 p95 为 {_display(latency_ms, ' ms')}，"
                    "受单次离群长调用影响。次慢调用与中位延迟均未超过警告阈值，本次通过。"
                )
        title = "实时对话最慢的成功调用" if latency == "interactive" else "后台流水线最慢的成功调用"
    else:
        summary = (f"近 24 小时共调用 {metrics['calls_24h']} 次，失败 {metrics['errors_24h']} 次，"
                   f"错误率 {metrics['error_rate_24h']:.2%}。")
        title = "最近失败的调用"
    return _evidence("analytics", summary, [
        _kv("近 24 小时模型调用", fields),
        _table(title, _TRACE_COLUMNS,
               queries.diagnostic_traces(db, now, latency=latency, latency_since=latency_since),
               "近 24 小时没有符合条件的调用"),
    ])


def _run_evidence(db: Database, check: dict[str, Any], now: datetime) -> dict[str, Any]:
    stuck = check["id"] == "stuck_runs"
    details = check["details"]
    rows, resume_id = queries.diagnostic_runs(db, now, stuck_first=stuck)
    commands = (("运行心跳", "xclaw run-heartbeat"),)
    if resume_id:
        commands += (("恢复流水线", f"xclaw resume {shlex.quote(resume_id)}"),)
    if stuck:
        summary = f"共有 {details['count']} 条流水线已运行超过 30 分钟。"
    elif details["age_minutes"] is None:
        summary = "暂无已完成的心跳或摘要运行时间记录。"
    else:
        summary = (f"距上次完成心跳或摘要已过去 {_display(details['age_minutes'])} 分钟，"
                   f"警告阈值为 {details['max_age_minutes']} 分钟。")
    return _evidence("runs", summary, [
        _table("最近的心跳与摘要运行", [
            ("run_id", "运行 ID", "code"), ("pipeline_type", "类型", "text"),
            ("status", "状态", "badge"), ("started_at", "开始时间", "time"),
            ("finished_at", "结束时间", "time"), ("last_checkpoint", "最后检查点", "code"),
            ("error", "错误", "text"),
        ], rows, "暂无心跳或摘要运行记录"),
    ], commands)


def _source_evidence(pipeline: dict[str, Any], count: int) -> dict[str, Any]:
    errors = pipeline["recent_source_errors"]
    by_id = {e["source_id"]: e for e in errors if e["source_id"]}
    by_name = {e["name"]: e for e in errors if e["name"] and not e["source_id"]}
    rows = []
    for source in sorted(pipeline["enabled_sources"], key=lambda s: not s["stale"]):
        issue = by_id.get(source["id"]) or by_name.get(source["name"], {})
        error = issue.get("error")
        if not error and issue.get("repo_errors_count"):
            error = f"{issue['repo_errors_count']} 个仓库采集失败"
        rows.append(dict(
            id=source["id"], name=source["name"], last_fetched_at=source["last_fetched_at"],
            status="过期" if source["stale"] else "正常", error=sanitize_error(error),
        ))
    summary = f"已启用 {len(rows)} 个信源，其中 {count} 个在近 24 小时内没有采集记录。"
    return _evidence("runs", summary, [
        _table("已启用的信源", [
            ("id", "信源 ID", "code"), ("name", "名称", "text"), ("status", "状态", "badge"),
            ("last_fetched_at", "上次采集", "time"), ("error", "最近采集错误", "text"),
        ], rows, "暂无启用的信源"),
    ], (("采集信源", "xclaw collect"),))


def _storage_evidence(
    db: Database, settings: Settings, key: str, storage: dict[str, Any], pipeline: dict[str, Any],
) -> dict[str, Any]:
    if key == "backup_freshness":
        count = storage["backups_count"]
        age = storage["latest_backup_age_hours"]
        summary = (f"共 {count} 份备份，距最近备份已过去 {_display(age)} 小时。"
                   if count else "工作区中尚无备份。")
        sections = [
            _kv("备份概况", {
                "备份数": count, "总大小 (MB)": storage["backups_size_mb"],
                "最新备份": storage["latest_backup_name"], "备份时间": storage["latest_backup_at"],
                "距最近备份 (小时)": age, "警告阈值": "> 36 小时", "严重阈值": "> 72 小时",
            }),
            _table("最近的备份", _FILE_COLUMNS, workspace_file_details(settings, backups=True),
                   "暂无备份文件"),
        ]
        offsite = storage.get("offsite_backup")
        if isinstance(offsite, dict):
            encrypted = offsite["encrypted"]
            commit = offsite["commit_sha"]
            sections.append(_kv("异地灾备同步", {
                "状态": "正常" if offsite["ok"] else "失败",
                "同步归档": offsite["archive_name"],
                "分支": offsite["branch"],
                "加密": {True: "AES-256-CBC (PBKDF2)", False: "未加密"}.get(encrypted),
                "提交": commit[:8] if commit else None,
                "同步时间": offsite["synced_at"],
                **({"错误": offsite["error"]} if offsite["error"] else {}),
            }))
        return _evidence("hardware", summary, sections, (("备份工作区", "xclaw backup"),))
    if key == "sqlite_wal":
        size = storage["db_wal_size_mb"]
        return _evidence("hardware", f"SQLite WAL 当前为 {size} MB，超过 50 MB 时告警。", [
            _kv("SQLite 文件大小", {
                "数据库 (MB)": storage["db_size_mb"], "WAL (MB)": size,
                "SHM (MB)": storage["db_shm_size_mb"],
            }),
        ], (("查看工作区状态", "xclaw status"),))
    if key == "vector_coverage":
        total, embedded = pipeline["searchable_chunks"], pipeline["embedded_chunks"]
        coverage = f"{pipeline['vector_coverage']:.2%}" if total else "暂无数据"
        summary = (f"可检索的 {total} 个分块中，已有 {embedded} 个具备当前模型的向量。"
                   if total else "暂无可检索的文档分块。")
        return _evidence("hardware", summary, [
            _kv("向量覆盖率", {
                "嵌入模型": settings.embed_model, "已嵌入分块": embedded,
                "可检索分块": total, "覆盖率": coverage, "警告阈值": "< 90%",
            }),
            _table("缺少向量的文档", [
                ("doc_id", "文档 ID", "code"), ("title", "标题", "text"),
                ("doc_tier", "层级", "badge"), ("missing_chunks", "缺失分块", "num"),
                ("created_at", "创建时间", "time"),
            ], queries.diagnostic_missing_vectors(db, settings.embed_model), "暂无缺少向量的文档"),
        ], (("补齐向量", "xclaw index-vectors"),))
    percent = storage["generated_quota_percent"]
    count = storage["generated_file_count"]
    return _evidence("hardware", f"共 {count} 个生成文件，配额使用率为 {percent}%。", [
        _kv("生成文件配额", {
            "已用空间 (MB)": storage["generated_size_mb"],
            "容量上限 (MB)": storage["generated_max_total_mb"], "配额使用率": f"{percent}%",
            "文件数": count, "文件数上限": storage["generated_max_files"], "警告阈值": "≥ 85%",
        }),
        _table("最大的生成文件", _FILE_COLUMNS, workspace_file_details(settings, backups=False),
               "暂无生成文件"),
    ])


def build_diagnostic_detail(
    db: Database, settings: Settings, check: dict[str, Any], *, now: datetime,
    hardware: dict[str, Any], bots: dict[str, Any], llm: dict[str, Any], pipeline: dict[str, Any],
) -> dict[str, Any]:
    """Enrich a single evaluated check using the same sample and time boundaries."""
    key, details = check["id"], check["details"]
    if check["category"] == "hardware":
        evidence = _hardware_evidence(check, hardware)
    elif check["category"] == "bots":
        channel = key.split("_", 1)[0]
        bot = next(bot for bot in bots["bots"] if bot["channel"] == channel)
        evidence = _bot_evidence(db, bot, now)
    elif check["category"] == "storage":
        evidence = _storage_evidence(db, settings, key, hardware["storage"], pipeline)
    elif key.startswith("llm_"):
        evidence = _llm_evidence(db, settings, check, llm["summary"], now)
    elif key in ("stuck_runs", "heartbeat_freshness"):
        evidence = _run_evidence(db, check, now)
    elif key == "stale_sources":
        evidence = _source_evidence(pipeline, details["count"])
    elif key == "failed_raw_items":
        evidence = _evidence("runs", f"当前有 {details['count']} 条原始条目处理失败。", [
            _table("最近失败的原始条目", [
                ("id", "条目 ID", "num"), ("source_id", "信源 ID", "code"),
                ("title", "标题", "text"), ("l1_reason", "失败原因", "text"),
                ("fetched_at", "采集时间", "time"),
            ], queries.diagnostic_failed_items(db), "暂无失败条目"),
        ])
    elif key == "overdue_watch_jobs":
        evidence = _evidence("jobs", f"有 {details['count']} 个启用的监控任务逾期超过 15 分钟。", [
            _table("已启用的监控任务", [
                ("id", "任务 ID", "num"), ("name", "名称", "text"), ("channel", "通道", "text"),
                ("schedule", "计划", "text"), ("next_run_at", "下次运行", "time"),
                ("last_run_at", "上次运行", "time"), ("status", "状态", "badge"),
            ], queries.diagnostic_jobs(db, now), "暂无启用的监控任务"),
        ])
    elif key.startswith("endpoint_"):
        result = "成功" if details["ok"] else "失败"
        evidence = _evidence("diagnostics", f"{details['name']} 的 TCP 连接测试{result}。", [
            _kv("端点探测", {
                "端点": details["name"], "目标": details["target_masked"], "连接结果": result,
                "耗时 (ms)": details["latency_ms"],
                "错误": sanitize_error(details["error"]) or "无",
            }),
        ])
    else:
        raise ValueError(f"Unsupported diagnostic check: {key}")
    return {"checked_at": now.isoformat(), "check": check, **evidence,
            "actions": actions_for_check(key, settings)}
