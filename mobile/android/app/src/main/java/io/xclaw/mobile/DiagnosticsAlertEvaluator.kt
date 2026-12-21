package io.xclaw.mobile

import org.json.JSONObject
import java.security.MessageDigest
import java.util.Locale

internal data class DiagnosticsIssue(
    val id: String, val title: String, val severity: String, val category: String, val summary: String,
) {
    val rank get() = if (severity == "critical") 2 else 1
    val isNapCatRelated get() = listOf(id, title, category).any {
        it.contains("onebot", true) || it.contains("napcat", true)
    }
}

internal data class DiagnosticsReport(val score: Int, val status: String, val issues: List<DiagnosticsIssue>) {
    val summary get() = "健康评分 $score · $status · ${issues.size} 项告警"
}

internal data class DiagnosticsAlertState(
    val issueRanks: Map<String, Int> = emptyMap(),
    val lastAlertAt: Long = 0,
) {
    val fingerprint: String get() = DiagnosticsAlertEvaluator.hash(
        issueRanks.toSortedMap().entries.joinToString("|") { "${it.key}:${it.value}" },
    )
}

internal data class DiagnosticsAlertDecision(
    val report: DiagnosticsReport, val shouldNotify: Boolean, val nextState: DiagnosticsAlertState,
) {
    val openNapCat get() = report.issues.any { it.isNapCatRelated }
}

internal object DiagnosticsAlertEvaluator {
    const val COOLDOWN_MS = 4 * 60 * 60 * 1000L

    fun parse(raw: String): DiagnosticsReport {
        val json = JSONObject(raw)
        val issues = json.getJSONArray("issues")
        val selected = (0 until issues.length()).map { index ->
            val issue = issues.getJSONObject(index)
            DiagnosticsIssue(issue.getString("id"), issue.optString("title"),
                issue.getString("severity").lowercase(Locale.ROOT), issue.optString("category"),
                issue.optString("summary"))
        }.filter { it.id.isNotBlank() && it.severity in listOf("critical", "warning") }
        return DiagnosticsReport(json.getInt("score"), json.getString("status"), selected)
    }

    fun evaluate(raw: String, previous: DiagnosticsAlertState, now: Long): DiagnosticsAlertDecision {
        val report = parse(raw)
        if (report.issues.isEmpty()) return DiagnosticsAlertDecision(report, false, DiagnosticsAlertState())
        val ranks = report.issues.groupingBy { hash(it.id) }.fold(0) { rank, issue -> maxOf(rank, issue.rank) }
        val next = DiagnosticsAlertState(ranks, previous.lastAlertAt)
        val newOrEscalated = next.fingerprint != previous.fingerprint &&
            ranks.any { (id, rank) -> rank > (previous.issueRanks[id] ?: 0) }
        val notify = previous.issueRanks.isEmpty() || newOrEscalated ||
            now < previous.lastAlertAt || now - previous.lastAlertAt >= COOLDOWN_MS
        return DiagnosticsAlertDecision(report, notify, if (notify) next.copy(lastAlertAt = now) else next)
    }

    internal fun hash(value: String): String = MessageDigest.getInstance("SHA-256")
        .digest(value.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }
}
